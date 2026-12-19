import asyncio
import json
import re
import uuid
from contextlib import asynccontextmanager

import httpx
import psycopg
import pytest
from sqlalchemy.engine import make_url
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from tests import project_support as support
from tests.server_support import LiveServer


def _psycopg_dsn(database_url: str) -> str:
    parsed = make_url(database_url)
    if parsed.drivername == "postgresql+psycopg":
        parsed = parsed.set(drivername="postgresql")
    return parsed.render_as_string(hide_password=False)


def _csrf_from_html(text: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', text)
    assert match is not None
    return match.group(1)


def _meta_csrf(text: str) -> str:
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', text)
    assert match is not None
    return match.group(1)


async def _login_live(base_url: str, email: str, password: str = support.PASSWORD):
    client = httpx.AsyncClient(base_url=base_url, follow_redirects=False)
    page = await client.get("/login")
    csrf = _csrf_from_html(page.text)
    response = await client.post(
        "/login", data={"csrf_token": csrf, "email": email, "password": password}
    )
    assert response.status_code == 303, response.text
    dashboard = await client.get("/dashboard")
    assert dashboard.status_code == 200
    return client, _meta_csrf(dashboard.text)


def _cookie_header(client: httpx.AsyncClient) -> str:
    return "; ".join(f"{name}={value}" for name, value in client.cookies.items())


def _ws_url(server: LiveServer, project_id: uuid.UUID | str) -> str:
    return f"ws://127.0.0.1:{server.port}/api/v1/projects/{project_id}/board/ws"


@asynccontextmanager
async def _websocket(
    server: LiveServer,
    project_id: uuid.UUID | str,
    *,
    client: httpx.AsyncClient,
    origin: str | None = None,
    cookie_header: str | None = None,
):
    headers = {"Cookie": cookie_header if cookie_header is not None else _cookie_header(client)}
    ws = await connect(
        _ws_url(server, project_id),
        origin=origin or server.base_url,
        additional_headers=headers,
        open_timeout=4,
    )
    try:
        yield ws
    finally:
        await ws.close()


async def _expect_sync_required(ws, reason: str | None = None, timeout: float = 4.0) -> dict:
    message = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
    assert message.get("type") == "sync.required", message
    if reason is not None:
        assert message.get("reason") == reason, message
    return message


async def _expect_board_changed(
    ws, *, board_id: str, version: int | None = None, timeout: float = 4.0
):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError("board.changed did not arrive")
        message = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        if message.get("type") == "board.changed":
            assert set(message) == {"type", "board_id", "board_version"}, message
            assert message["board_id"] == board_id, message
            if version is not None:
                assert message["board_version"] == version, message
            return message


async def _expect_closed(ws, *, code: int | set[int], timeout: float = 5.0) -> None:
    expected_codes = {code} if isinstance(code, int) else code
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            message = await asyncio.wait_for(ws.recv(), timeout=0.5)
        except ConnectionClosed as exc:
            if exc.rcvd is None:
                assert 1006 in expected_codes, exc
                return
            assert exc.rcvd.code in expected_codes, exc
            return
        except TimeoutError:
            continue
        if isinstance(message, str):
            payload = json.loads(message)
            if payload.get("type") == "sync.required":
                continue
    raise AssertionError(f"WebSocket did not close with code {expected_codes}")


@pytest.mark.parametrize("origin", ["http://evil.example", "null", "https://127.0.0.1:9999"])
def test_websocket_rejects_bad_origin(
    project_database: str,
    run_async,
    origin: str,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, f"ws-origin-{uuid.uuid4().hex}@example.com"
        )
        async with support._client() as setup_client:
            csrf = await support._login_client(setup_client, owner.email)
            company_id = await support._create_company(setup_client, csrf, "WS Origin")
            project = await support._create_project(setup_client, csrf, company_id, "WS Origin")
        server = LiveServer(project_database)
        server.start()
        client = None
        try:
            client, _ = await _login_live(server.base_url, owner.email)
            with pytest.raises(InvalidStatus) as exc_info:
                async with _websocket(server, project["id"], client=client, origin=origin):
                    pass
            assert exc_info.value.response.status_code == 403
        finally:
            if client is not None:
                await client.aclose()
            server.stop()

    run_async(scenario())


def test_websocket_authentication_permissions_and_board_isolation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        suffix = uuid.uuid4().hex[:8]
        owner = await support._create_user(
            project_database, f"ws-owner-{suffix}@example.com", display_name="Владелец WS"
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания WS")
            project = await support._create_project(owner_client, csrf, company_id, "Открытый WS")
            project_id = uuid.UUID(project["id"])
            other_project = await support._create_project(
                owner_client, csrf, company_id, "Второй WS"
            )
            private_project = await support._create_project(
                owner_client, csrf, company_id, "Закрытый WS", visibility="private"
            )
            private_project_id = uuid.UUID(private_project["id"])
            board = await support._get_board(owner_client, project_id)
            other_board = await support._get_board(owner_client, uuid.UUID(other_project["id"]))
            template_column = board["columns"][0]["id"]

        # Create members via direct DB/support helpers so exact roles are deterministic.
        employee_user, _ = await support._add_company_member(
            project_database,
            company_id,
            f"ws-employee3-{suffix}@example.com",
            "employee",
            "Сотрудник",
        )
        viewer_user, _ = await support._add_company_member(
            project_database,
            company_id,
            f"ws-viewer3-{suffix}@example.com",
            "viewer",
            "Наблюдатель",
        )
        admin_user, _ = await support._add_company_member(
            project_database,
            company_id,
            f"ws-admin-{suffix}@example.com",
            "admin",
            "Администратор",
        )
        manager_user, manager_member = await support._add_company_member(
            project_database,
            company_id,
            f"ws-manager-{suffix}@example.com",
            "manager",
            "Менеджер",
        )
        no_task_role = await support._create_custom_company_role(
            project_database,
            company_id,
            "Без задач",
            ["company.view", "project.view"],
        )
        no_task_user, _ = await support._add_company_member_with_role(
            project_database,
            company_id,
            f"ws-no-task-{suffix}@example.com",
            no_task_role,
        )
        outsider = await support._create_user(project_database, f"ws-outsider-{suffix}@example.com")
        async with support._client() as outsider_client:
            outsider_csrf = await support._login_client(outsider_client, outsider.email)
            await support._create_company(outsider_client, outsider_csrf, "Чужая компания")
        # Explicitly add manager to the private project.
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            added = await owner_client.post(
                f"/api/v1/projects/{private_project_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(manager_member.id)},
            )
            assert added.status_code == 201, added.text
            # An explicit task for notifications.
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача для WS",
                column_id=template_column,
            )
            assert created.status_code == 201, created.text
            task_payload = created.json()

        server = LiveServer(project_database)
        server.start()
        clients: list[httpx.AsyncClient] = []
        try:
            owner_client, owner_csrf = await _login_live(server.base_url, owner.email)
            clients.append(owner_client)
            employee_client, _ = await _login_live(server.base_url, employee_user.email)
            clients.append(employee_client)
            viewer_client, _ = await _login_live(server.base_url, viewer_user.email)
            clients.append(viewer_client)
            admin_client, _ = await _login_live(server.base_url, admin_user.email)
            clients.append(admin_client)
            manager_client, _ = await _login_live(server.base_url, manager_user.email)
            clients.append(manager_client)
            no_task_client, _ = await _login_live(server.base_url, no_task_user.email)
            clients.append(no_task_client)
            outsider_client, _ = await _login_live(server.base_url, outsider.email)
            clients.append(outsider_client)

            # Unauthenticated and unauthorized connections are rejected before accept.
            async with httpx.AsyncClient(base_url=server.base_url) as anonymous:
                with pytest.raises(InvalidStatus):
                    async with _websocket(server, project_id, client=anonymous):
                        pass
            for denied_client, denied_project in (
                (employee_client, private_project_id),
                (viewer_client, private_project_id),
                (admin_client, private_project_id),
                (outsider_client, project_id),
                (no_task_client, project_id),
            ):
                with pytest.raises(InvalidStatus):
                    async with _websocket(server, denied_project, client=denied_client):
                        pass

            async with _websocket(server, project_id, client=owner_client) as owner_ws:
                await _expect_sync_required(owner_ws, "connected")
                async with _websocket(server, project_id, client=employee_client) as employee_ws:
                    await _expect_sync_required(employee_ws, "connected")

                    updated = await owner_client.patch(
                        f"/api/v1/tasks/{task_payload['id']}",
                        headers={"X-CSRF-Token": owner_csrf},
                        json={"title": "Изменено для WS", "expected_task_version": 1},
                    )
                    assert updated.status_code == 200, updated.text
                    updated_payload = updated.json()
                    message = await _expect_board_changed(
                        owner_ws, board_id=board["id"], version=updated_payload["board_version"]
                    )
                    assert "title" not in json.dumps(message, ensure_ascii=False)
                    await _expect_board_changed(
                        employee_ws, board_id=board["id"], version=updated_payload["board_version"]
                    )

                    # A change in another board must not leak to subscribers of the first board.
                    other_task = await owner_client.post(
                        f"/api/v1/projects/{other_project['id']}/tasks",
                        headers={"X-CSRF-Token": owner_csrf},
                        json={
                            "title": "Другая доска",
                            "column_id": other_board["columns"][0]["id"],
                        },
                    )
                    assert other_task.status_code == 201, other_task.text
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(owner_ws.recv(), timeout=0.5)
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(employee_ws.recv(), timeout=0.5)

                    # The owner of the second board receives its own notification.
                    async with _websocket(
                        server, other_project["id"], client=owner_client
                    ) as other_ws:
                        await _expect_sync_required(other_ws, "connected")
                        next_task = await owner_client.post(
                            f"/api/v1/projects/{other_project['id']}/tasks",
                            headers={"X-CSRF-Token": owner_csrf},
                            json={
                                "title": "Ещё одна задача",
                                "column_id": other_board["columns"][0]["id"],
                            },
                        )
                        assert next_task.status_code == 201
                        await _expect_board_changed(
                            other_ws,
                            board_id=other_board["id"],
                            version=next_task.json()["board_version"],
                        )

            # Explicitly added manager can subscribe to the private project.
            async with _websocket(server, private_project_id, client=manager_client) as ws:
                await _expect_sync_required(ws, "connected")

            # Malformed/huge client messages are handled in a controlled way.
            async with _websocket(server, project_id, client=owner_client) as ws:
                await _expect_sync_required(ws, "connected")
                await ws.send(json.dumps({"type": "unknown"}))
                await ws.send("x" * 2048)
                await _expect_closed(ws, code=1009)

            # Binary frames are rejected with unsupported data close code.
            async with _websocket(server, project_id, client=owner_client) as ws:
                await _expect_sync_required(ws, "connected")
                await ws.send(b"binary")
                await _expect_closed(ws, code=1003)
        finally:
            for client in clients:
                await client.aclose()
            server.stop()

    run_async(scenario())


def test_websocket_access_changes_session_revocation_and_role_updates(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        suffix = uuid.uuid4().hex[:8]
        owner = await support._create_user(
            project_database, f"revoke-owner-{suffix}@example.com", display_name="Владелец"
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания отзыва")
            project = await support._create_project(owner_client, csrf, company_id, "Проект отзыва")
            project_id = uuid.UUID(project["id"])
        employee, employee_member = await support._add_company_member(
            project_database,
            company_id,
            f"revoke-employee-{suffix}@example.com",
            "employee",
            "Сотрудник",
        )
        manager, manager_member = await support._add_company_member(
            project_database,
            company_id,
            f"revoke-manager-{suffix}@example.com",
            "manager",
            "Менеджер",
        )
        viewer_role = await support._role_by_key(project_database, company_id, "viewer")
        # Attach employee to private project? Open project is enough; test removal from company.
        server = LiveServer(project_database, revalidate_seconds=1)
        server.start()
        clients: list[httpx.AsyncClient] = []
        try:
            owner_client, owner_csrf = await _login_live(server.base_url, owner.email)
            clients.append(owner_client)
            employee_client, _ = await _login_live(server.base_url, employee.email)
            clients.append(employee_client)
            manager_client, manager_csrf = await _login_live(server.base_url, manager.email)
            clients.append(manager_client)

            async with _websocket(server, project_id, client=employee_client) as employee_ws:
                await _expect_sync_required(employee_ws, "connected")
                # Changing a role without losing task.view sends access_changed sync signal.
                page = await owner_client.get(f"/companies/{company_id}?section=members")
                assert page.status_code == 200
                role_csrf = _csrf_from_html(page.text)
                changed = await owner_client.post(
                    f"/companies/{company_id}/members/{employee_member.id}/role",
                    data={"csrf_token": role_csrf, "role_id": str(viewer_role.id)},
                )
                assert changed.status_code == 303, changed.text
                message = await _expect_sync_required(employee_ws, "access_changed")
                assert message["reason"] == "access_changed"
                board = await employee_client.get(f"/api/v1/projects/{project_id}/board")
                assert board.status_code == 200
                permissions = board.json()["permissions"]
                assert permissions["editTask"] is False
                assert permissions["moveAssigned"] is False
                assert permissions["viewTasks"] is True

                # Removing the member closes the subscription and stops notifications.
                removed = await owner_client.post(
                    f"/companies/{company_id}/members/{employee_member.id}/remove",
                    data={"csrf_token": role_csrf},
                )
                assert removed.status_code == 303, removed.text
                await _expect_closed(employee_ws, code=4003)
                denied = await employee_client.get(f"/api/v1/projects/{project_id}/board")
                assert denied.status_code in {403, 404}

                # Logout revokes the session and closes another user's socket with 4001.
                async with _websocket(server, project_id, client=manager_client) as manager_ws:
                    await _expect_sync_required(manager_ws, "connected")
                    logout = await manager_client.post(
                        "/logout",
                        data={
                            "csrf_token": _csrf_from_html(
                                (await manager_client.get("/dashboard")).text
                            )
                        },
                    )
                    assert logout.status_code == 303
                    await _expect_closed(manager_ws, code=4001)

                # Existing owner socket stays alive and sees the next mutation.
                async with _websocket(server, project_id, client=owner_client) as owner_ws:
                    await _expect_sync_required(owner_ws, "connected")
                    created = await owner_client.post(
                        f"/api/v1/projects/{project_id}/tasks",
                        headers={"X-CSRF-Token": owner_csrf},
                        json={
                            "title": "После отзыва",
                            "column_id": board.json()["columns"][0]["id"],
                        },
                    )
                    assert created.status_code == 201, created.text
                    await _expect_board_changed(
                        owner_ws,
                        board_id=board.json()["id"],
                        version=created.json()["board_version"],
                    )
        finally:
            for client in clients:
                await client.aclose()
            server.stop()

    run_async(scenario())


def test_listener_reconnect_resync_and_expired_session_close(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        suffix = uuid.uuid4().hex[:8]
        owner = await support._create_user(
            project_database, f"listener-owner-{suffix}@example.com", display_name="Владелец LISTEN"
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания LISTEN")
            project = await support._create_project(owner_client, csrf, company_id, "Проект LISTEN")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = board["columns"][0]["id"]
        server = LiveServer(project_database, revalidate_seconds=1)
        server.start()
        client = None
        try:
            client, csrf = await _login_live(server.base_url, owner.email)
            async with _websocket(server, project_id, client=client) as ws:
                await _expect_sync_required(ws, "connected")
                dsn = _psycopg_dsn(project_database)
                with psycopg.connect(dsn, autocommit=True) as conn:
                    listener_pid = conn.execute(
                        "SELECT pid FROM pg_stat_activity "
                        "WHERE application_name = 'brighttodo_realtime_listener' "
                        "AND datname = current_database() AND pid <> pg_backend_pid() "
                        "ORDER BY backend_start DESC LIMIT 1"
                    ).fetchone()
                    assert listener_pid is not None, "listener connection not found"
                    conn.execute("SELECT pg_terminate_backend(%s)", (listener_pid[0],))
                await _expect_sync_required(ws, "listener_reconnected", timeout=8.0)
                created = await client.post(
                    f"/api/v1/projects/{project_id}/tasks",
                    headers={"X-CSRF-Token": csrf},
                    json={"title": "После переподключения LISTEN", "column_id": todo_id},
                )
                assert created.status_code == 201, created.text
                await _expect_board_changed(
                    ws,
                    board_id=board["id"],
                    version=created.json()["board_version"],
                )
                with psycopg.connect(dsn, autocommit=True) as conn:
                    conn.execute(
                        "UPDATE user_sessions SET expires_at = now() - interval '1 minute' "
                        "WHERE user_id = %s",
                        (owner.id,),
                    )
                await _expect_closed(ws, code=4001, timeout=6.0)
        finally:
            if client is not None:
                await client.aclose()
            server.stop()

    run_async(scenario())


def test_realtime_multiprocess_delivery_and_board_isolation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        suffix = uuid.uuid4().hex[:8]
        owner = await support._create_user(
            project_database, f"multi-owner-{suffix}@example.com", display_name="Владелец Процессов"
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания процессов")
            project = await support._create_project(
                owner_client, csrf, company_id, "Проект процессов"
            )
            project_id = uuid.UUID(project["id"])
            second_project = await support._create_project(
                owner_client, csrf, company_id, "Второй проект процессов"
            )
            board = await support._get_board(owner_client, project_id)
            second_board = await support._get_board(owner_client, uuid.UUID(second_project["id"]))
            todo_id = board["columns"][0]["id"]
            second_todo_id = second_board["columns"][0]["id"]

        server_one = LiveServer(project_database)
        server_two = LiveServer(project_database)
        server_one.start()
        server_two.start()
        clients: list[httpx.AsyncClient] = []
        try:
            client_one, csrf_one = await _login_live(server_one.base_url, owner.email)
            clients.append(client_one)
            client_two, csrf_two = await _login_live(server_two.base_url, owner.email)
            clients.append(client_two)

            async with _websocket(server_one, project_id, client=client_one) as ws_one:
                await _expect_sync_required(ws_one, "connected")
                async with _websocket(server_two, project_id, client=client_two) as ws_two:
                    await _expect_sync_required(ws_two, "connected")

                    created_one = await client_one.post(
                        f"/api/v1/projects/{project_id}/tasks",
                        headers={"X-CSRF-Token": csrf_one},
                        json={"title": "Через процесс 1", "column_id": todo_id},
                    )
                    assert created_one.status_code == 201, created_one.text
                    version_one = created_one.json()["board_version"]
                    await _expect_board_changed(ws_one, board_id=board["id"], version=version_one)
                    await _expect_board_changed(ws_two, board_id=board["id"], version=version_one)

                    created_two = await client_two.post(
                        f"/api/v1/projects/{project_id}/tasks",
                        headers={"X-CSRF-Token": csrf_two},
                        json={"title": "Через процесс 2", "column_id": todo_id},
                    )
                    assert created_two.status_code == 201, created_two.text
                    version_two = created_two.json()["board_version"]
                    await _expect_board_changed(ws_one, board_id=board["id"], version=version_two)
                    await _expect_board_changed(ws_two, board_id=board["id"], version=version_two)

                    # No cross-board leakage through either process.
                    other_task = await client_two.post(
                        f"/api/v1/projects/{second_project['id']}/tasks",
                        headers={"X-CSRF-Token": csrf_two},
                        json={"title": "Другая доска процессов", "column_id": second_todo_id},
                    )
                    assert other_task.status_code == 201, other_task.text
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(ws_one.recv(), timeout=0.5)
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(ws_two.recv(), timeout=0.5)

                    # If one server process stops, the other process still delivers.
                    server_one.stop()
                    await _expect_closed(ws_one, code={1001, 1006, 1012}, timeout=6.0)
                    created_after_stop = await client_two.post(
                        f"/api/v1/projects/{project_id}/tasks",
                        headers={"X-CSRF-Token": csrf_two},
                        json={"title": "После остановки процесса 1", "column_id": todo_id},
                    )
                    assert created_after_stop.status_code == 201, created_after_stop.text
                    await _expect_board_changed(
                        ws_two,
                        board_id=board["id"],
                        version=created_after_stop.json()["board_version"],
                    )
        finally:
            for client in clients:
                await client.aclose()
            server_one.stop()
            server_two.stop()

    run_async(scenario())
