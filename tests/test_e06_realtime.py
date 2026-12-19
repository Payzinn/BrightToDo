import json
import uuid
from datetime import UTC, datetime

import psycopg
from sqlalchemy.engine import make_url

from app.modules.realtime.notifications import (
    ACCESS_CHANNEL,
    BOARD_CHANNEL,
    publish_access_changed,
    publish_board_changed,
)
from tests import project_support as support


def _psycopg_dsn(database_url: str) -> str:
    parsed = make_url(database_url)
    if parsed.drivername == "postgresql+psycopg":
        parsed = parsed.set(drivername="postgresql")
    return parsed.render_as_string(hide_password=False)


async def _drain_notifications(conn: psycopg.AsyncConnection, wait: float = 0.35) -> list[dict]:
    notifications: list[dict] = []
    loop = __import__("asyncio").get_running_loop()
    deadline = loop.time() + wait
    while loop.time() < deadline:
        async for notify in conn.notifies(timeout=0.05):
            if notify.channel == BOARD_CHANNEL:
                notifications.append(json.loads(notify.payload))
        if notifications:
            break
    return notifications


async def _read_channel(
    conn: psycopg.AsyncConnection,
    expected_count: int,
    *,
    timeout: float = 3.0,
) -> list[dict]:
    import asyncio

    notifications: list[dict] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while len(notifications) < expected_count and loop.time() < deadline:
        async for notify in conn.notifies(timeout=0.05):
            payload = json.loads(notify.payload)
            payload["_channel"] = notify.channel
            notifications.append(payload)
    return notifications


async def _clear_notifications(conn: psycopg.AsyncConnection) -> None:
    await _read_channel(conn, 1000, timeout=0.15)


def test_board_notifications_are_transactional_and_cover_mutations(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, "notify-owner@example.com", display_name="Владелец Уведомлений"
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания уведомлений")
            project = await support._create_project(
                owner_client, csrf, company_id, "Проект уведомлений"
            )
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            board_id = board["id"]
            todo_id = board["columns"][0]["id"]
            done_id = board["columns"][3]["id"]
            other_project = await support._create_project(
                owner_client, csrf, company_id, "Другой проект"
            )
            other_project_id = uuid.UUID(other_project["id"])
            other_board = await support._get_board(owner_client, other_project_id)
            other_todo_id = other_board["columns"][0]["id"]

            viewer_user, _ = await support._add_company_member(
                project_database,
                company_id,
                "notify-viewer@example.com",
                "viewer",
            )

            listener = await psycopg.AsyncConnection.connect(
                _psycopg_dsn(project_database), autocommit=True
            )
            try:
                await listener.execute(f"LISTEN {BOARD_CHANNEL}")
                await listener.execute(f"LISTEN {ACCESS_CHANNEL}")

                created = await support._create_task(
                    owner_client,
                    csrf,
                    project_id,
                    "Уведомляемая задача",
                    column_id=todo_id,
                )
                assert created.status_code == 201, created.text
                created_payload = created.json()
                task_id = uuid.UUID(created_payload["id"])
                events = await _read_channel(listener, 1)
                assert len(events) == 1, events
                assert events[0] == {
                    "type": "board.changed",
                    "board_id": board_id,
                    "board_version": created_payload["board_version"],
                    "_channel": BOARD_CHANNEL,
                }
                assert "Уведомляемая задача" not in json.dumps(events, ensure_ascii=False)

                updated = await owner_client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers=support._headers(csrf),
                    json={"title": "Новое имя", "expected_task_version": 1},
                )
                assert updated.status_code == 200, updated.text
                updated_payload = updated.json()
                events = await _read_channel(listener, 1)
                assert events[0]["board_id"] == board_id
                assert events[0]["board_version"] == updated_payload["board_version"]

                # No-op update and stale version do not publish anything.
                noop = await owner_client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers=support._headers(csrf),
                    json={
                        "title": "Новое имя",
                        "expected_task_version": updated_payload["version"],
                    },
                )
                assert noop.status_code == 200
                assert noop.json()["board_version"] == updated_payload["board_version"]
                assert await _drain_notifications(listener) == []

                stale = await owner_client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers=support._headers(csrf),
                    json={"title": "Конфликт", "expected_task_version": 1},
                )
                assert stale.status_code == 409
                assert await _drain_notifications(listener) == []

                async with support._client() as viewer_client:
                    await support._login_client(viewer_client, viewer_user.email)
                    forbidden = await viewer_client.patch(
                        f"/api/v1/tasks/{task_id}",
                        headers=support._headers(csrf),
                        json={"title": "Нельзя", "expected_task_version": 2},
                    )
                    # Foreign CSRF is invalid for the viewer session, so use viewer csrf token.
                    assert forbidden.status_code in {403, 422}
                assert await _drain_notifications(listener) == []

                moved = await support._move_task(
                    owner_client,
                    csrf,
                    task_id,
                    column_id=uuid.UUID(done_id),
                    position=0,
                    task_version=2,
                    board_version=updated_payload["board_version"],
                )
                assert moved.status_code == 200, moved.text
                events = await _read_channel(listener, 1)
                assert events[0]["board_version"] == moved.json()["board_version"]

                archived = await owner_client.post(
                    f"/api/v1/tasks/{task_id}/archive",
                    headers=support._headers(csrf),
                    json={"expected_task_version": moved.json()["task_version"]},
                )
                assert archived.status_code == 200, archived.text
                archived_payload = archived.json()
                events = await _read_channel(listener, 1)
                assert events[0]["board_version"] == archived_payload["board_version"]

                restored = await owner_client.post(
                    f"/api/v1/tasks/{task_id}/restore",
                    headers=support._headers(csrf),
                    json={"expected_task_version": archived_payload["version"]},
                )
                assert restored.status_code == 200, restored.text
                restored_payload = restored.json()
                events = await _read_channel(listener, 1)
                assert events[0]["board_version"] == restored_payload["board_version"]

                deleted = await owner_client.request(
                    "DELETE",
                    f"/api/v1/tasks/{task_id}",
                    headers={**support._headers(csrf), "Content-Type": "application/json"},
                    content=json.dumps(
                        {"confirm": True, "expected_task_version": restored_payload["version"]}
                    ),
                )
                assert deleted.status_code == 204, deleted.text
                events = await _read_channel(listener, 1)
                assert events[0]["board_id"] == board_id

                column_created = await owner_client.post(
                    f"/api/v1/boards/{board_id}/columns",
                    headers=support._headers(csrf),
                    json={
                        "name": "Новая колонка",
                        "is_completed": False,
                        "expected_board_version": events[0]["board_version"],
                    },
                )
                assert column_created.status_code == 201, column_created.text
                column_id = column_created.json()["id"]
                events = await _read_channel(listener, 1)
                assert events[0]["board_version"] == column_created.json()["board_version"]

                column_renamed = await owner_client.patch(
                    f"/api/v1/columns/{column_id}",
                    headers=support._headers(csrf),
                    json={
                        "name": "Переименованная",
                        "expected_board_version": column_created.json()["board_version"],
                    },
                )
                assert column_renamed.status_code == 200, column_renamed.text
                events = await _read_channel(listener, 1)

                column_noop = await owner_client.patch(
                    f"/api/v1/columns/{column_id}",
                    headers=support._headers(csrf),
                    json={
                        "name": "Переименованная",
                        "expected_board_version": column_renamed.json()["board_version"],
                    },
                )
                assert column_noop.status_code == 200
                assert await _drain_notifications(listener) == []

                column_moved = await owner_client.post(
                    f"/api/v1/columns/{column_id}/move",
                    headers=support._headers(csrf),
                    json={
                        "position": 0,
                        "expected_board_version": column_renamed.json()["board_version"],
                    },
                )
                assert column_moved.status_code == 200, column_moved.text
                events = await _read_channel(listener, 1)

                column_deleted = await owner_client.delete(
                    f"/api/v1/columns/{column_id}?expected_board_version={column_moved.json()['board_version']}",
                    headers=support._headers(csrf),
                )
                assert column_deleted.status_code == 204, column_deleted.text
                events = await _read_channel(listener, 1)
                assert events[0]["board_id"] == board_id

                other_task = await support._create_task(
                    owner_client,
                    csrf,
                    other_project_id,
                    "Задача другого проекта",
                    column_id=other_todo_id,
                )
                assert other_task.status_code == 201
                events = await _read_channel(listener, 1)
                assert events[0]["board_id"] == other_board["id"]

                # A rolled back transaction must not leak a notification.
                async with support._db_session(project_database) as db_session:
                    await publish_board_changed(db_session, uuid.UUID(board_id), 999)
                    await db_session.rollback()
                    await publish_access_changed(db_session, company_id=uuid.UUID(str(company_id)))
                    await db_session.rollback()
                assert await _read_channel(listener, 2, timeout=0.35) == []
            finally:
                await listener.close()

    run_async(scenario())


def test_access_events_notify_scope_changes_without_leaking_data(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, "access-owner@example.com", display_name="Владелец Доступа"
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания доступа")
            manager, manager_member = await support._add_company_member(
                project_database, company_id, "access-manager@example.com", "manager"
            )
            _, viewer_member = await support._add_company_member(
                project_database, company_id, "access-viewer@example.com", "viewer"
            )
            project = await support._create_project(
                owner_client, csrf, company_id, "Проект доступа"
            )
            project_id = uuid.UUID(project["id"])
            await support._add_company_member(
                project_database,
                company_id,
                "access-other@example.com",
                "employee",
            )

            listener = await psycopg.AsyncConnection.connect(
                _psycopg_dsn(project_database), autocommit=True
            )
            try:
                await listener.execute(f"LISTEN {ACCESS_CHANNEL}")

                # Failed/no-op operations publish no access event.
                same_update = await owner_client.patch(
                    f"/api/v1/projects/{project_id}",
                    headers=support._headers(csrf),
                    json={"name": "Проект доступа"},
                )
                assert same_update.status_code == 200
                assert await _read_channel(listener, 1, timeout=0.25) == []

                updated = await owner_client.patch(
                    f"/api/v1/projects/{project_id}",
                    headers=support._headers(csrf),
                    json={"name": "Проект доступа 2"},
                )
                assert updated.status_code == 200, updated.text
                events = await _read_channel(listener, 1)
                assert events == [
                    {
                        "type": "access.changed",
                        "project_id": str(project_id),
                        "_channel": ACCESS_CHANNEL,
                    }
                ]

                archived = await owner_client.post(
                    f"/api/v1/projects/{project_id}/archive",
                    headers=support._headers(csrf),
                )
                assert archived.status_code == 200, archived.text
                events = await _read_channel(listener, 1)
                assert events[0]["project_id"] == str(project_id)

                restored = await owner_client.post(
                    f"/api/v1/projects/{project_id}/restore",
                    headers=support._headers(csrf),
                )
                assert restored.status_code == 200, restored.text
                events = await _read_channel(listener, 1)
                assert events[0]["project_id"] == str(project_id)

                # Role assignment publishes a company-scoped event only when changed.
                role_status = await owner_client.get(f"/companies/{company_id}?section=members")
                assert role_status.status_code == 200
                viewer_id = str(viewer_member.id)
                admin_role = await support._role_by_key(project_database, company_id, "admin")
                admin_role_id = str(admin_role.id)
                same_role = await owner_client.post(
                    f"/companies/{company_id}/members/{viewer_id}/role",
                    data={"csrf_token": csrf, "role_id": viewer_member.role_id},
                )
                assert same_role.status_code == 303
                assert await _read_channel(listener, 1, timeout=0.25) == []
                changed_role = await owner_client.post(
                    f"/companies/{company_id}/members/{viewer_id}/role",
                    data={"csrf_token": csrf, "role_id": admin_role_id},
                )
                assert changed_role.status_code == 303
                events = await _read_channel(listener, 1)
                assert events == [
                    {
                        "type": "access.changed",
                        "company_id": str(company_id),
                        "_channel": ACCESS_CHANNEL,
                    }
                ]

                removed = await owner_client.post(
                    f"/companies/{company_id}/members/{viewer_id}/remove",
                    data={"csrf_token": csrf},
                )
                assert removed.status_code == 303
                events = await _read_channel(listener, 1)
                assert events[0]["company_id"] == str(company_id)

                deleted = await owner_client.request(
                    "DELETE",
                    f"/api/v1/projects/{project_id}",
                    headers={**support._headers(csrf), "Content-Type": "application/json"},
                    content=json.dumps({"confirm_name": "Проект доступа 2"}),
                )
                assert deleted.status_code == 204, deleted.text
                events = await _read_channel(listener, 1)
                assert events == [
                    {
                        "type": "access.changed",
                        "project_id": str(project_id),
                        "_channel": ACCESS_CHANNEL,
                    }
                ]

                # Logout emits a user-scoped access event after its transaction commits.
                logout = await owner_client.post("/logout", data={"csrf_token": csrf})
                assert logout.status_code == 303
                events = await _read_channel(listener, 1)
                assert events == [
                    {
                        "type": "access.changed",
                        "user_id": str(owner.id),
                        "_channel": ACCESS_CHANNEL,
                    }
                ]

                async with support._db_session(project_database) as db_session:
                    await publish_access_changed(db_session, user_id=manager.id)
                    await db_session.rollback()
                assert await _read_channel(listener, 2, timeout=0.3) == []
            finally:
                await listener.close()

    run_async(scenario())


def test_board_api_exposes_project_metadata_and_effective_permissions(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, "meta-owner@example.com", display_name="Владелец Метаданных"
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания метаданных")
            project = await support._create_project(
                owner_client, csrf, company_id, "Проект метаданных", visibility="private"
            )
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            assert board["project_name"] == "Проект метаданных"
            assert board["project_visibility"] == "private"
            assert board["project_archived"] is False
            assert board["today"] == datetime.now(UTC).date().isoformat()
            assert board["permissions"] == {
                "viewTasks": True,
                "createTask": True,
                "editTask": True,
                "deleteTask": True,
                "assignTask": True,
                "moveAll": True,
                "moveAssigned": True,
                "manageColumns": True,
                "editProject": True,
                "deleteProject": True,
            }

            viewer_user, _ = await support._add_company_member(
                project_database,
                company_id,
                "meta-viewer@example.com",
                "viewer",
            )
            async with support._client() as viewer_client:
                await support._login_client(viewer_client, viewer_user.email)
                denied = await viewer_client.get(f"/api/v1/projects/{project_id}/board")
                assert denied.status_code == 404

            manager_user, manager_member = await support._add_company_member(
                project_database,
                company_id,
                "meta-manager@example.com",
                "manager",
                "Менеджер проекта",
            )
            add_manager = await owner_client.post(
                f"/api/v1/projects/{project_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(manager_member.id)},
            )
            assert add_manager.status_code == 201, add_manager.text
            async with support._client() as manager_client:
                await support._login_client(manager_client, manager_user.email)
                visible = await manager_client.get(f"/api/v1/projects/{project_id}/board")
                assert visible.status_code == 200, visible.text
                manager_board = visible.json()
                assert manager_board["project_name"] == "Проект метаданных"
                assert manager_board["permissions"]["viewTasks"] is True
                assert manager_board["permissions"]["editTask"] is True
                assert manager_board["permissions"]["moveAll"] is True
                assert manager_board["permissions"]["deleteTask"] is False
                assert manager_board["permissions"]["editProject"] is True
                assert manager_board["permissions"]["deleteProject"] is False

    run_async(scenario())
