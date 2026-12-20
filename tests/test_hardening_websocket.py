import asyncio
import json
import re
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from app.modules.companies.models import CompanyMember
from app.modules.realtime.manager import ConnectionState, RealtimeManager
from tests import project_support as support
from tests.server_support import LiveServer


def _csrf(text: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', text)
    assert match is not None
    return match.group(1)


def _cookie_header(client: httpx.AsyncClient) -> str:
    return "; ".join(f"{name}={value}" for name, value in client.cookies.items())


def _ws_url(server: LiveServer, project_id: uuid.UUID | str) -> str:
    return f"ws://127.0.0.1:{server.port}/api/v1/projects/{project_id}/board/ws"


async def _login_live(base_url: str, email: str, password: str = support.PASSWORD):
    client = httpx.AsyncClient(base_url=base_url, follow_redirects=False, timeout=10)
    page = await client.get("/login")
    csrf = _csrf(page.text)
    response = await client.post(
        "/login",
        data={"csrf_token": csrf, "email": email, "password": password},
    )
    assert response.status_code == 303, response.text
    dashboard = await client.get("/dashboard")
    assert dashboard.status_code == 200
    return client, _csrf(dashboard.text)


async def _connect_once(server: LiveServer, project_id, client: httpx.AsyncClient):
    ws = await connect(
        _ws_url(server, project_id),
        origin=server.base_url,
        additional_headers={"Cookie": _cookie_header(client)},
        open_timeout=5,
    )
    try:
        message = json.loads(await asyncio.wait_for(ws.recv(), timeout=4))
    except ConnectionClosed as exc:
        await ws.close()
        if exc.rcvd is not None and exc.rcvd.code == 1013:
            return None
        raise
    assert message == {"type": "sync.required", "reason": "connected"}, message
    return ws


async def _open_ws(
    server: LiveServer,
    project_id,
    client: httpx.AsyncClient,
    *,
    timeout: float = 5.0,
):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        ws = await _connect_once(server, project_id, client)
        if ws is not None:
            return ws
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("WebSocket connection was rejected by connection limit")
        await asyncio.sleep(0.1)


async def _expect_rejected(
    server: LiveServer,
    project_id,
    client: httpx.AsyncClient,
) -> int:
    ws = await connect(
        _ws_url(server, project_id),
        origin=server.base_url,
        additional_headers={"Cookie": _cookie_header(client)},
        open_timeout=5,
    )
    try:
        with pytest.raises(ConnectionClosed) as exc_info:
            await asyncio.wait_for(ws.recv(), timeout=4)
    finally:
        await ws.close()
    assert exc_info.value.rcvd is not None
    return exc_info.value.rcvd.code


async def _expect_closed(ws, *, code: int, timeout: float = 6.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            message = await asyncio.wait_for(ws.recv(), timeout=0.4)
        except ConnectionClosed as exc:
            if exc.rcvd is None:
                assert code == 1006
                return
            assert exc.rcvd.code == code, exc
            return
        except TimeoutError:
            continue
        if isinstance(message, str):
            payload = json.loads(message)
            if payload.get("type") == "sync.required":
                continue
    raise AssertionError(f"WebSocket did not close with code {code}")


async def _setup_workspace(database_url: str, prefix: str, users: int = 1):
    suffix = uuid.uuid4().hex[:8]
    owner = await support._create_user(
        database_url, f"{prefix}-owner-{suffix}@example.com", display_name="Владелец WS"
    )
    async with support._client() as client:
        csrf = await support._login_client(client, owner.email)
        company_id = await support._create_company(client, csrf, f"WS Co {suffix}")
        projects = [
            await support._create_project(client, csrf, company_id, f"WS Project {index}")
            for index in range(2)
        ]
    other_users = [owner]
    for index in range(users - 1):
        user = await support._create_user(
            database_url, f"{prefix}-user-{index}-{suffix}@example.com"
        )
        viewer_role = await support._role_by_key(database_url, company_id, "viewer")
        async with support._db_session(database_url) as db:
            db.add(
                CompanyMember(
                    company_id=company_id,
                    user_id=user.id,
                    role_id=viewer_role.id,
                    joined_at=datetime.now(UTC),
                )
            )
            await db.commit()
        other_users.append(user)
    return {
        "owner": owner,
        "users": other_users,
        "company_id": company_id,
        "project_ids": [uuid.UUID(project["id"]) for project in projects],
        "suffix": suffix,
    }


def test_websocket_per_user_limit_tabs_release_after_disconnect_and_error(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        workspace = await _setup_workspace(project_database, "ws-user")
        server = LiveServer(
            project_database,
            revalidate_seconds=1,
            extra_env={
                "WS_MAX_CONNECTIONS_PER_USER": "2",
                "WS_MAX_CONNECTIONS_PER_IP": "100",
                "WS_MAX_CONNECTIONS_TOTAL": "100",
            },
        )
        server.start()
        client = None
        try:
            client, _ = await _login_live(server.base_url, workspace["owner"].email)
            first = await _open_ws(server, workspace["project_ids"][0], client)
            second = await _open_ws(server, workspace["project_ids"][1], client)
            rejected_code = await _expect_rejected(server, workspace["project_ids"][0], client)
            assert rejected_code == 1013

            await first.close()
            await asyncio.sleep(0.2)
            replacement = await _open_ws(server, workspace["project_ids"][0], client)
            # Серверное закрытие из-за слишком большого сообщения освобождает слот.
            await replacement.send("x" * 2048)
            await _expect_closed(replacement, code=1009)
            third = await _open_ws(server, workspace["project_ids"][0], client)
            await second.close()
            await third.close()
        finally:
            if client is not None:
                await client.aclose()
            server.stop()

    run_async(scenario())


def test_websocket_per_ip_limit_allows_multiple_users_and_tabs(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        workspace = await _setup_workspace(project_database, "ws-ip", users=3)
        server = LiveServer(
            project_database,
            revalidate_seconds=1,
            extra_env={
                "WS_MAX_CONNECTIONS_PER_USER": "2",
                "WS_MAX_CONNECTIONS_PER_IP": "3",
                "WS_MAX_CONNECTIONS_TOTAL": "100",
            },
        )
        server.start()
        clients: list[httpx.AsyncClient] = []
        sockets = []
        try:
            live_clients = []
            for user in workspace["users"]:
                live_client, _ = await _login_live(server.base_url, user.email)
                clients.append(live_client)
                live_clients.append(live_client)
            sockets.append(await _open_ws(server, workspace["project_ids"][0], live_clients[0]))
            sockets.append(await _open_ws(server, workspace["project_ids"][1], live_clients[0]))
            sockets.append(await _open_ws(server, workspace["project_ids"][0], live_clients[1]))
            # Три соединения с одного IP уже заняты; третий пользователь получает 1013.
            assert (
                await _expect_rejected(server, workspace["project_ids"][0], live_clients[2]) == 1013
            )
            await sockets[0].close()
            await asyncio.sleep(0.2)
            replacement = await _open_ws(server, workspace["project_ids"][0], live_clients[1])
            sockets.append(replacement)
            for socket in sockets[1:]:
                await socket.close()
        finally:
            for client in clients:
                await client.aclose()
            server.stop()

    run_async(scenario())


def test_websocket_total_limit_and_release_after_disconnect(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        workspace = await _setup_workspace(project_database, "ws-total", users=3)
        server = LiveServer(
            project_database,
            revalidate_seconds=1,
            extra_env={
                "WS_MAX_CONNECTIONS_PER_USER": "2",
                "WS_MAX_CONNECTIONS_PER_IP": "4",
                "WS_MAX_CONNECTIONS_TOTAL": "4",
            },
        )
        server.start()
        clients: list[httpx.AsyncClient] = []
        sockets = []
        try:
            live_clients = []
            for user in workspace["users"]:
                live_client, _ = await _login_live(server.base_url, user.email)
                clients.append(live_client)
                live_clients.append(live_client)
            sockets.append(await _open_ws(server, workspace["project_ids"][0], live_clients[0]))
            sockets.append(await _open_ws(server, workspace["project_ids"][1], live_clients[0]))
            sockets.append(await _open_ws(server, workspace["project_ids"][0], live_clients[1]))
            sockets.append(await _open_ws(server, workspace["project_ids"][1], live_clients[1]))
            assert (
                await _expect_rejected(server, workspace["project_ids"][0], live_clients[2]) == 1013
            )
            await sockets[0].close()
            await asyncio.sleep(0.2)
            replacement = await _open_ws(server, workspace["project_ids"][0], live_clients[2])
            sockets.append(replacement)
            for socket in sockets[1:]:
                await socket.close()
        finally:
            for client in clients:
                await client.aclose()
            server.stop()

    run_async(scenario())


def test_websocket_releases_slot_after_logout_and_access_revocation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        workspace = await _setup_workspace(project_database, "ws-revoke")
        owner = workspace["owner"]
        company_id = workspace["company_id"]
        project_id = workspace["project_ids"][0]
        manager, manager_member = await support._add_company_member(
            project_database,
            company_id,
            f"ws-manager-{workspace['suffix']}@example.com",
            "manager",
        )
        server = LiveServer(
            project_database,
            revalidate_seconds=1,
            extra_env={
                "WS_MAX_CONNECTIONS_PER_USER": "1",
                "WS_MAX_CONNECTIONS_PER_IP": "100",
                "WS_MAX_CONNECTIONS_TOTAL": "100",
            },
        )
        server.start()
        manager_client = None
        owner_client = None
        try:
            owner_client, owner_csrf = await _login_live(server.base_url, owner.email)
            manager_client, manager_csrf = await _login_live(server.base_url, manager.email)
            socket = await _open_ws(server, project_id, manager_client)
            logout = await manager_client.post("/logout", data={"csrf_token": manager_csrf})
            assert logout.status_code == 303
            await _expect_closed(socket, code=4001)
            await manager_client.aclose()
            manager_client, _ = await _login_live(server.base_url, manager.email)
            reconnected = await _open_ws(server, project_id, manager_client)
            await reconnected.close()
            await asyncio.sleep(0.2)

            # Отзыв членства закрывает сокет; после возврата доступа слот не потерян.
            socket = await _open_ws(server, project_id, manager_client)
            removed = await owner_client.post(
                f"/companies/{company_id}/members/{manager_member.id}/remove",
                data={"csrf_token": owner_csrf},
            )
            assert removed.status_code == 303, removed.text
            await _expect_closed(socket, code=4003, timeout=8.0)
            role = await support._role_by_key(project_database, company_id, "manager")
            async with support._db_session(project_database) as db:
                db.add(
                    CompanyMember(
                        company_id=company_id,
                        user_id=manager.id,
                        role_id=role.id,
                        joined_at=datetime.now(UTC),
                    )
                )
                await db.commit()
            again = await _open_ws(server, project_id, manager_client)
            await again.close()
        finally:
            if manager_client is not None:
                await manager_client.aclose()
            if owner_client is not None:
                await owner_client.aclose()
            server.stop()

    run_async(scenario())


def test_websocket_manager_registration_is_idempotent_and_close_all_clears_counts(
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("WS_MAX_CONNECTIONS_PER_USER", "1")
    monkeypatch.setenv("WS_MAX_CONNECTIONS_PER_IP", "2")
    monkeypatch.setenv("WS_MAX_CONNECTIONS_TOTAL", "2")

    class FakeWebSocket:
        application_state = None

    async def scenario() -> None:
        from starlette.websockets import WebSocketState

        FakeWebSocket.application_state = WebSocketState.DISCONNECTED
        manager = RealtimeManager()
        user_a = uuid.uuid4()
        user_b = uuid.uuid4()
        user_c = uuid.uuid4()
        board_id = uuid.uuid4()
        project_id = uuid.uuid4()
        company_id = uuid.uuid4()

        def connection(user_id, ip):
            return ConnectionState(
                websocket=FakeWebSocket(),
                board_id=board_id,
                project_id=project_id,
                company_id=company_id,
                user_id=user_id,
                session_token_hash="hash",
                signature=(),
                client_ip=ip,
            )

        first = connection(user_a, "203.0.113.70")
        assert manager.register(first) is True
        # Повторная регистрация того же объекта не удваивает счётчики.
        assert manager.register(first) is True
        assert manager.connection_count() == 1
        assert manager.connection_counts() == {"total": 1, "by_user": 1, "by_ip": 1}

        second_same_user = connection(user_a, "203.0.113.70")
        assert manager.register(second_same_user) is False
        second = connection(user_b, "203.0.113.70")
        assert manager.register(second) is True
        assert manager.connection_count() == 2
        third = connection(user_c, "203.0.113.70")
        assert manager.register(third) is False

        manager.unregister(first)
        manager.unregister(first)
        assert manager.connection_counts() == {"total": 1, "by_user": 1, "by_ip": 1}
        assert manager.register(third) is True
        await manager.close_all()
        assert manager.connection_count() == 0
        assert manager.connection_counts() == {"total": 0, "by_user": 0, "by_ip": 0}
        rejected_after_stop = connection(uuid.uuid4(), "203.0.113.71")
        assert manager.register(rejected_after_stop) is False
        assert manager.connection_count() == 0

    run_async(scenario())


def test_websocket_sender_exception_does_not_leak_manager_counters(
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("WS_MAX_CONNECTIONS_PER_USER", "10")
    monkeypatch.setenv("WS_MAX_CONNECTIONS_PER_IP", "100")
    monkeypatch.setenv("WS_MAX_CONNECTIONS_TOTAL", "100")

    class RaisingWebSocket:
        application_state = None

        async def send_json(self, payload):
            raise RuntimeError("send failed")

    async def scenario() -> None:
        from starlette.websockets import WebSocketState

        RaisingWebSocket.application_state = WebSocketState.DISCONNECTED
        manager = RealtimeManager()
        connection = ConnectionState(
            websocket=RaisingWebSocket(),
            board_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            company_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            session_token_hash="hash",
            signature=(),
            client_ip="203.0.113.72",
        )
        assert manager.register(connection) is True
        connection.offer_sync("connected")
        await asyncio.sleep(0.05)
        assert connection.sender_task is not None
        assert connection.sender_task.done()
        manager.unregister(connection)
        assert manager.connection_counts() == {"total": 0, "by_user": 0, "by_ip": 0}

    run_async(scenario())
