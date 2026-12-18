import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from alembic.config import Config
from sqlalchemy import event, insert, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from alembic import command
from app.db.session import get_engine
from app.main import app
from app.modules.auth.service import register_user
from app.modules.boards.models import Board, BoardColumn
from app.modules.companies.models import CompanyMember, CompanyRole
from app.modules.projects.models import Project, ProjectMember
from app.modules.tasks.models import Task, TaskEvent
from app.modules.users.models import User
from tests.db_guard import reset_test_database_schema

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
PASSWORD = "Проектный пароль 12345"
CSRF_SECRET = "test-csrf-secret-for-tests-only-32-chars"


@pytest.fixture
def project_database(
    test_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> str:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("CSRF_SECRET", CSRF_SECRET)
    monkeypatch.setenv("SESSION_COOKIE_NAME", "brighttodo_session")
    monkeypatch.setenv("CSRF_COOKIE_NAME", "brighttodo_csrf")
    monkeypatch.setenv("SESSION_TTL_SECONDS", "604800")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "20")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "900")
    run_async(reset_test_database_schema(test_database_url))
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    return test_database_url


def _client(base_url: str = "http://test") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


@asynccontextmanager
async def _db_session(database_url: str) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()


def _csrf_from_html(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


async def _create_user(
    database_url: str,
    email: str,
    *,
    display_name: str = "",
    password: str = PASSWORD,
) -> User:
    async with _db_session(database_url) as db:
        return await register_user(
            db,
            email=email,
            password=password,
            display_name=display_name or None,
        )


async def _login_client(client: httpx.AsyncClient, email: str, password: str = PASSWORD) -> str:
    login_page = await client.get("/login")
    csrf = _csrf_from_html(login_page.text)
    response = await client.post(
        "/login",
        data={"csrf_token": csrf, "email": email, "password": password},
    )
    assert response.status_code == 303
    dashboard = await client.get("/dashboard")
    assert dashboard.status_code == 200
    return _csrf_from_html(dashboard.text)


def _headers(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


async def _delete_json(
    client: httpx.AsyncClient,
    url: str,
    csrf: str,
    payload: dict,
) -> httpx.Response:
    return await client.request(
        "DELETE",
        url,
        headers={**_headers(csrf), "Content-Type": "application/json"},
        content=json.dumps(payload),
    )


async def _create_company(
    client: httpx.AsyncClient, csrf: str, name: str = "Компания"
) -> uuid.UUID:
    response = await client.post(
        "/companies",
        data={"csrf_token": csrf, "name": name, "description": ""},
    )
    assert response.status_code == 303
    return uuid.UUID(response.headers["location"].rsplit("/", 1)[1])


async def _role_by_key(
    database_url: str,
    company_id: uuid.UUID,
    system_key: str,
) -> CompanyRole:
    async with _db_session(database_url) as db:
        role = (
            await db.execute(
                select(CompanyRole).where(
                    CompanyRole.company_id == company_id,
                    CompanyRole.system_key == system_key,
                )
            )
        ).scalar_one()
        return role


async def _add_company_member(
    database_url: str,
    company_id: uuid.UUID,
    email: str,
    role_key: str = "viewer",
    display_name: str = "",
) -> tuple[User, CompanyMember]:
    user = await _create_user(database_url, email, display_name=display_name)
    role = await _role_by_key(database_url, company_id, role_key)
    async with _db_session(database_url) as db:
        member = CompanyMember(
            company_id=company_id,
            user_id=user.id,
            role_id=role.id,
            joined_at=datetime.now(UTC),
        )
        db.add(member)
        await db.commit()
    return user, member


async def _create_custom_company_role(
    database_url: str,
    company_id: uuid.UUID,
    name: str,
    permissions: list[str],
) -> CompanyRole:
    from app.modules.companies.models import CompanyRolePermission

    async with _db_session(database_url) as db:
        role = CompanyRole(
            company_id=company_id,
            name=name,
            system_key=None,
            created_at=datetime.now(UTC),
        )
        db.add(role)
        await db.flush()
        for permission in permissions:
            db.add(CompanyRolePermission(role_id=role.id, permission=permission))
        await db.commit()
        return role


async def _add_company_member_with_role(
    database_url: str,
    company_id: uuid.UUID,
    email: str,
    role: CompanyRole,
    display_name: str = "",
) -> tuple[User, CompanyMember]:
    user = await _create_user(database_url, email, display_name=display_name)
    async with _db_session(database_url) as db:
        member = CompanyMember(
            company_id=company_id,
            user_id=user.id,
            role_id=role.id,
            joined_at=datetime.now(UTC),
        )
        db.add(member)
        await db.commit()
    return user, member


async def _create_project(
    client: httpx.AsyncClient,
    csrf: str,
    company_id: uuid.UUID,
    name: str = "Проект",
    *,
    visibility: str = "open",
    description: str | None = None,
) -> dict:
    response = await client.post(
        f"/api/v1/companies/{company_id}/projects",
        headers=_headers(csrf),
        json={"name": name, "visibility": visibility, "description": description},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _board_by_project(database_url: str, project_id: uuid.UUID) -> Board:
    async with _db_session(database_url) as db:
        return (await db.execute(select(Board).where(Board.project_id == project_id))).scalar_one()


async def _columns(database_url: str, board_id: uuid.UUID) -> list[BoardColumn]:
    async with _db_session(database_url) as db:
        result = await db.execute(
            select(BoardColumn)
            .where(BoardColumn.board_id == board_id)
            .order_by(BoardColumn.position, BoardColumn.id)
        )
        return list(result.scalars().all())


async def _get_board(client: httpx.AsyncClient, project_id: uuid.UUID) -> dict:
    response = await client.get(f"/api/v1/projects/{project_id}/board")
    assert response.status_code == 200, response.text
    return response.json()


async def _create_task(
    client: httpx.AsyncClient,
    csrf: str,
    project_id: uuid.UUID,
    title: str = "Задача",
    **kwargs,
) -> httpx.Response:
    payload = {"title": title, **kwargs}
    return await client.post(
        f"/api/v1/projects/{project_id}/tasks",
        headers=_headers(csrf),
        json=payload,
    )


async def _move_task(
    client: httpx.AsyncClient,
    csrf: str,
    task_id: uuid.UUID,
    *,
    column_id: uuid.UUID,
    position: int,
    task_version: int,
    board_version: int,
) -> httpx.Response:
    return await client.post(
        f"/api/v1/tasks/{task_id}/move",
        headers=_headers(csrf),
        json={
            "target_column_id": str(column_id),
            "target_position": position,
            "expected_task_version": task_version,
            "expected_board_version": board_version,
        },
    )


async def _task_row(database_url: str, task_id: uuid.UUID) -> Task | None:
    async with _db_session(database_url) as db:
        return await db.get(Task, task_id)


async def _events(database_url: str, task_id: uuid.UUID) -> list[TaskEvent]:
    async with _db_session(database_url) as db:
        result = await db.execute(
            select(TaskEvent)
            .where(TaskEvent.task_id == task_id)
            .order_by(TaskEvent.created_at, TaskEvent.id)
        )
        return list(result.scalars().all())


def test_project_creation_board_columns_and_validation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        user = await _create_user(project_database, "owner@example.com", display_name="Владелец")
        async with _client() as client:
            csrf = await _login_client(client, user.email)
            company_id = await _create_company(client, csrf)
            project = await _create_project(
                client,
                csrf,
                company_id,
                "  Первый проект  ",
                description="  Описание  ",
            )
            project_id = uuid.UUID(project["id"])
            assert project["name"] == "Первый проект"
            assert project["visibility"] == "open"
            assert project["description"] == "Описание"
            assert project["created_by"] == str(user.id)

            listed = await client.get(f"/api/v1/companies/{company_id}/projects")
            assert listed.status_code == 200
            assert [item["id"] for item in listed.json()] == [str(project_id)]
            detail = await client.get(f"/api/v1/projects/{project_id}")
            assert detail.status_code == 200
            assert detail.json()["name"] == "Первый проект"

            board = await _get_board(client, project_id)
            assert board["project_id"] == str(project_id)
            assert board["version"] == 1
            assert [column["name"] for column in board["columns"]] == [
                "Нужно сделать",
                "В работе",
                "На проверке",
                "Готово",
            ]
            assert [column["position"] for column in board["columns"]] == [0, 1, 2, 3]
            assert [column["is_completed"] for column in board["columns"]] == [
                False,
                False,
                False,
                True,
            ]

            invalid_name = await client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers=_headers(csrf),
                json={"name": "A", "visibility": "open"},
            )
            assert invalid_name.status_code == 422
            long_description = await client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers=_headers(csrf),
                json={
                    "name": "Проект 2",
                    "description": "О" * 2001,
                    "visibility": "open",
                },
            )
            assert long_description.status_code == 422
            bad_visibility = await client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers=_headers(csrf),
                json={"name": "Проект 3", "visibility": "secret"},
            )
            assert bad_visibility.status_code == 422

    run_async(scenario())


def test_private_project_access_and_visibility_change(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "owner@example.com")
        # Компания создаётся владельцем, затем участники добавляются в неё.
        async with _client() as owner_client:
            owner_csrf = await _login_client(owner_client, owner.email)
            company_id = await _create_company(owner_client, owner_csrf)
            admin_user = await _create_user(project_database, "admin@example.com")
            manager_user = await _create_user(project_database, "manager@example.com")
            admin_role = await _role_by_key(project_database, company_id, "admin")
            manager_role = await _role_by_key(project_database, company_id, "manager")
            async with _db_session(project_database) as db:
                admin_member = CompanyMember(
                    company_id=company_id,
                    user_id=admin_user.id,
                    role_id=admin_role.id,
                    joined_at=datetime.now(UTC),
                )
                manager_member = CompanyMember(
                    company_id=company_id,
                    user_id=manager_user.id,
                    role_id=manager_role.id,
                    joined_at=datetime.now(UTC),
                )
                db.add_all([admin_member, manager_member])
                await db.commit()
                admin_member_id = admin_member.id
                manager_member_id = manager_member.id

            private_project = await _create_project(
                owner_client,
                owner_csrf,
                company_id,
                "Закрытый проект",
                visibility="private",
            )
            private_id = uuid.UUID(private_project["id"])
            async with _db_session(project_database) as db:
                members = list(
                    (
                        await db.execute(
                            select(ProjectMember).where(ProjectMember.project_id == private_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(members) == 1
                assert (
                    members[0].company_member_id
                    == (
                        await db.execute(
                            select(CompanyMember.id).where(
                                CompanyMember.company_id == company_id,
                                CompanyMember.user_id == owner.id,
                            )
                        )
                    ).scalar_one()
                )

            async with _client() as admin_client:
                await _login_client(admin_client, "admin@example.com")
                projects = await admin_client.get(f"/api/v1/companies/{company_id}/projects")
                assert projects.status_code == 200
                assert "Закрытый проект" not in [item["name"] for item in projects.json()]
                assert (await admin_client.get(f"/api/v1/projects/{private_id}")).status_code == 404
                assert (
                    await admin_client.get(f"/api/v1/projects/{private_id}/board")
                ).status_code == 404
                assert (
                    await admin_client.get(f"/api/v1/projects/{private_id}/members")
                ).status_code == 404

            # Открытый проект, созданный менеджером, после закрытия сохраняет доступ создателю.
            async with _client() as manager_client:
                manager_csrf = await _login_client(manager_client, "manager@example.com")
                open_project = await _create_project(
                    manager_client,
                    manager_csrf,
                    company_id,
                    "Открытый проект менеджера",
                )
                open_id = uuid.UUID(open_project["id"])
                changed = await manager_client.patch(
                    f"/api/v1/projects/{open_id}",
                    headers=_headers(manager_csrf),
                    json={"visibility": "private"},
                )
                assert changed.status_code == 200
                assert changed.json()["visibility"] == "private"
                assert (await manager_client.get(f"/api/v1/projects/{open_id}")).status_code == 200

            # Владелец добавляет администратора в участники закрытого проекта.
            added = await owner_client.post(
                f"/api/v1/projects/{private_id}/members",
                headers=_headers(owner_csrf),
                json={"company_member_id": str(admin_member_id)},
            )
            assert added.status_code == 201
            duplicate = await owner_client.post(
                f"/api/v1/projects/{private_id}/members",
                headers=_headers(owner_csrf),
                json={"company_member_id": str(admin_member_id)},
            )
            assert duplicate.status_code == 409

            async with _client() as admin_client:
                await _login_client(admin_client, "admin@example.com")
                assert (await admin_client.get(f"/api/v1/projects/{private_id}")).status_code == 200
                assert (
                    await admin_client.get(f"/api/v1/projects/{private_id}/board")
                ).status_code == 200
                members_list = await admin_client.get(f"/api/v1/projects/{private_id}/members")
                assert members_list.status_code == 200
                assert len(members_list.json()) == 2

            removed = await owner_client.delete(
                f"/api/v1/projects/{private_id}/members/{admin_member_id}",
                headers=_headers(owner_csrf),
            )
            assert removed.status_code == 204
            async with _client() as admin_client:
                await _login_client(admin_client, "admin@example.com")
                assert (await admin_client.get(f"/api/v1/projects/{private_id}")).status_code == 404
            assert manager_member_id

    run_async(scenario())


def test_project_update_archive_restore_delete_and_permissions(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "owner@example.com")
        async with _client() as owner_client:
            csrf = await _login_client(owner_client, owner.email)
            company_id = await _create_company(owner_client, csrf)
            other_project = await _create_project(
                owner_client,
                csrf,
                company_id,
                "Другой проект",
            )
            other_id = uuid.UUID(other_project["id"])
            project = await _create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await _board_by_project(project_database, project_id)
            columns = await _columns(project_database, board.id)
            task_response = await _create_task(
                owner_client,
                csrf,
                project_id,
                "Задача для каскада",
                column_id=str(columns[0].id),
            )
            assert task_response.status_code == 201
            task_id = uuid.UUID(task_response.json()["id"])

            updated = await owner_client.patch(
                f"/api/v1/projects/{project_id}",
                headers=_headers(csrf),
                json={"name": "Обновлённый проект", "description": "Новое описание"},
            )
            assert updated.status_code == 200
            assert updated.json()["name"] == "Обновлённый проект"
            archived = await owner_client.post(
                f"/api/v1/projects/{project_id}/archive",
                headers=_headers(csrf),
            )
            assert archived.status_code == 200
            assert archived.json()["archived_at"] is not None
            blocked_create = await _create_task(
                owner_client,
                csrf,
                project_id,
                "Нельзя",
                column_id=str(columns[0].id),
            )
            assert blocked_create.status_code == 409
            blocked_column = await owner_client.post(
                f"/api/v1/boards/{board.id}/columns",
                headers=_headers(csrf),
                json={"name": "Нельзя"},
            )
            assert blocked_column.status_code == 409
            blocked_update = await owner_client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=_headers(csrf),
                json={"title": "Нельзя"},
            )
            assert blocked_update.status_code == 409
            assert (await owner_client.get(f"/api/v1/projects/{project_id}")).status_code == 200
            restored = await owner_client.post(
                f"/api/v1/projects/{project_id}/restore",
                headers=_headers(csrf),
            )
            assert restored.status_code == 200
            assert restored.json()["archived_at"] is None

            viewer_user, _ = await _add_company_member(
                project_database,
                company_id,
                "viewer@example.com",
                "viewer",
            )
            async with _client() as viewer_client:
                viewer_csrf = await _login_client(viewer_client, viewer_user.email)
                denied_patch = await viewer_client.patch(
                    f"/api/v1/projects/{project_id}",
                    headers=_headers(viewer_csrf),
                    json={"name": "Нельзя"},
                )
                assert denied_patch.status_code == 403
                denied_delete = await _delete_json(
                    viewer_client,
                    f"/api/v1/projects/{project_id}",
                    viewer_csrf,
                    {"confirm_name": "Обновлённый проект"},
                )
                assert denied_delete.status_code == 403

            bad_confirm = await _delete_json(
                owner_client,
                f"/api/v1/projects/{project_id}",
                csrf,
                {"confirm_name": "Неверно"},
            )
            assert bad_confirm.status_code == 400
            deleted = await _delete_json(
                owner_client,
                f"/api/v1/projects/{project_id}",
                csrf,
                {"confirm_name": "Обновлённый проект"},
            )
            assert deleted.status_code == 204
            assert (await owner_client.get(f"/api/v1/projects/{project_id}")).status_code == 404
            assert (await owner_client.get(f"/api/v1/projects/{other_id}")).status_code == 200
            async with _db_session(project_database) as db:
                assert await db.get(Project, project_id) is None
                assert (
                    await db.scalar(select(Board.id).where(Board.project_id == project_id))
                ) is None
                assert await db.get(Task, task_id) is None
                assert (
                    await db.scalar(
                        select(TaskEvent.id).where(TaskEvent.task_id == task_id).limit(1)
                    )
                ) is None

    run_async(scenario())


def test_columns_lifecycle_and_completion_sync(project_database: str, run_async) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "owner@example.com")
        async with _client() as client:
            csrf = await _login_client(client, owner.email)
            company_id = await _create_company(client, csrf)
            project = await _create_project(client, csrf, company_id, "Колонки")
            project_id = uuid.UUID(project["id"])
            board_data = await _get_board(client, project_id)
            board_id = uuid.UUID(board_data["id"])
            todo_id = uuid.UUID(board_data["columns"][0]["id"])
            done_id = uuid.UUID(board_data["columns"][3]["id"])
            task_response = await _create_task(
                client,
                csrf,
                project_id,
                "Задача в колонке",
                column_id=str(todo_id),
            )
            assert task_response.status_code == 201
            task_id = uuid.UUID(task_response.json()["id"])

            created = await client.post(
                f"/api/v1/boards/{board_id}/columns",
                headers=_headers(csrf),
                json={"name": "  Ожидание  ", "is_completed": False},
            )
            assert created.status_code == 201
            new_column = created.json()
            assert new_column["name"] == "Ожидание"
            assert new_column["position"] == 4
            assert new_column["board_version"] == 3
            new_column_id = uuid.UUID(new_column["id"])

            renamed = await client.patch(
                f"/api/v1/columns/{new_column_id}",
                headers=_headers(csrf),
                json={"name": "Пауза", "expected_board_version": 3},
            )
            assert renamed.status_code == 200
            assert renamed.json()["name"] == "Пауза"
            assert renamed.json()["board_version"] == 4

            moved_column = await client.post(
                f"/api/v1/columns/{new_column_id}/move",
                headers=_headers(csrf),
                json={"position": 0, "expected_board_version": 4},
            )
            assert moved_column.status_code == 200
            assert moved_column.json()["position"] == 0
            assert moved_column.json()["board_version"] == 5
            board_after_move = await _get_board(client, project_id)
            assert [column["name"] for column in board_after_move["columns"]] == [
                "Пауза",
                "Нужно сделать",
                "В работе",
                "На проверке",
                "Готово",
            ]
            assert [column["position"] for column in board_after_move["columns"]] == [
                0,
                1,
                2,
                3,
                4,
            ]

            nonempty_delete = await client.delete(
                f"/api/v1/columns/{todo_id}",
                headers=_headers(csrf),
            )
            assert nonempty_delete.status_code == 409
            empty_delete = await client.delete(
                f"/api/v1/columns/{new_column_id}",
                headers=_headers(csrf),
            )
            assert empty_delete.status_code == 204
            board_after_delete = await _get_board(client, project_id)
            assert [column["position"] for column in board_after_delete["columns"]] == [
                0,
                1,
                2,
                3,
            ]

            # Синхронизация completed_at при изменении признака завершения.
            set_completed = await client.patch(
                f"/api/v1/columns/{todo_id}",
                headers=_headers(csrf),
                json={"is_completed": True},
            )
            assert set_completed.status_code == 200
            task_row = await _task_row(project_database, task_id)
            assert task_row is not None and task_row.completed_at is not None
            completed_at_value = task_row.completed_at
            set_reopened = await client.patch(
                f"/api/v1/columns/{todo_id}",
                headers=_headers(csrf),
                json={"is_completed": False},
            )
            assert set_reopened.status_code == 200
            task_row = await _task_row(project_database, task_id)
            assert task_row is not None and task_row.completed_at is None
            events = await _events(project_database, task_id)
            assert any(event.event_type == "completed" for event in events)
            assert any(event.event_type == "reopened" for event in events)
            assert completed_at_value is not None
            assert done_id

    run_async(scenario())


def test_task_lifecycle_assign_history_and_validation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "owner@example.com")
        async with _client() as client:
            csrf = await _login_client(client, owner.email)
            company_id = await _create_company(client, csrf)
            employee, employee_member = await _add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
                "Сотрудник",
            )
            viewer, viewer_member = await _add_company_member(
                project_database,
                company_id,
                "viewer@example.com",
                "viewer",
                "Наблюдатель",
            )
            project = await _create_project(client, csrf, company_id, "Задачи")
            project_id = uuid.UUID(project["id"])
            board_data = await _get_board(client, project_id)
            todo_id = uuid.UUID(board_data["columns"][0]["id"])
            done_id = uuid.UUID(board_data["columns"][3]["id"])

            created = await _create_task(
                client,
                csrf,
                project_id,
                "  Подготовить отчёт  ",
                description="Текст задачи",
                column_id=str(todo_id),
                priority="high",
                due_date="2026-12-31",
            )
            assert created.status_code == 201
            created_payload = created.json()
            task_id = uuid.UUID(created_payload["id"])
            assert created_payload["title"] == "Подготовить отчёт"
            assert created_payload["creator_id"] == str(owner.id)
            assert created_payload["position"] == 0
            assert created_payload["version"] == 1
            assert created_payload["priority"] == "high"
            assert created_payload["due_date"] == "2026-12-31"
            assert created_payload["completed_at"] is None
            assert created_payload["board_version"] == 2

            # Запрещённые поля отклоняются.
            spoof = await client.post(
                f"/api/v1/projects/{project_id}/tasks",
                headers=_headers(csrf),
                json={
                    "title": "Подмена",
                    "column_id": str(todo_id),
                    "creator_id": str(viewer.id),
                    "version": 100,
                },
            )
            assert spoof.status_code == 422
            empty_title = await _create_task(
                client,
                csrf,
                project_id,
                "   ",
                column_id=str(todo_id),
            )
            assert empty_title.status_code == 422
            long_description = await _create_task(
                client,
                csrf,
                project_id,
                "Длинное описание",
                description="О" * 10001,
                column_id=str(todo_id),
            )
            assert long_description.status_code == 422

            fetched = await client.get(f"/api/v1/tasks/{task_id}")
            assert fetched.status_code == 200
            assert fetched.json()["description"] == "Текст задачи"
            assert fetched.json()["board_version"] == 2

            updated = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=_headers(csrf),
                json={
                    "title": "Новое название",
                    "description": None,
                    "priority": "urgent",
                    "due_date": None,
                    "expected_task_version": 1,
                },
            )
            assert updated.status_code == 200
            assert updated.json()["title"] == "Новое название"
            assert updated.json()["description"] is None
            assert updated.json()["priority"] == "urgent"
            assert updated.json()["due_date"] is None
            assert updated.json()["version"] == 2
            assert updated.json()["board_version"] == 3

            stale = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=_headers(csrf),
                json={"title": "Устаревшее", "expected_task_version": 1},
            )
            assert stale.status_code == 409
            assert stale.json()["task_version"] == 2
            assert stale.json()["board_version"] == 3
            no_op = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=_headers(csrf),
                json={
                    "title": "Новое название",
                    "expected_task_version": 2,
                },
            )
            assert no_op.status_code == 200
            assert no_op.json()["version"] == 2
            assert no_op.json()["board_version"] == 3
            forbidden_patch = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=_headers(csrf),
                json={"assignee_member_id": str(employee_member.id)},
            )
            assert forbidden_patch.status_code == 422

            assigned = await client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=_headers(csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 2,
                },
            )
            assert assigned.status_code == 200
            assert assigned.json()["assignee_member_id"] == str(employee_member.id)
            assert assigned.json()["version"] == 3
            assert assigned.json()["board_version"] == 4

            unassigned = await client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=_headers(csrf),
                json={"assignee_member_id": None, "expected_task_version": 3},
            )
            assert unassigned.status_code == 200
            assert unassigned.json()["assignee_member_id"] is None
            assert unassigned.json()["version"] == 4

            # Назначение участника другой компании и без права task.view запрещено.
            other_company = await _create_company(client, csrf, "Другая")
            other_user, other_member = await _add_company_member(
                project_database,
                other_company,
                "other@example.com",
                "viewer",
            )
            foreign_assign = await client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=_headers(csrf),
                json={"assignee_member_id": str(other_member.id)},
            )
            assert foreign_assign.status_code == 404
            assert other_user
            no_task_view_role = await _create_custom_company_role(
                project_database,
                company_id,
                "Без просмотра задач",
                ["company.view", "project.view"],
            )
            _, no_view_member = await _add_company_member_with_role(
                project_database,
                company_id,
                "noview@example.com",
                no_task_view_role,
            )
            invalid_assignee = await client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=_headers(csrf),
                json={"assignee_member_id": str(no_view_member.id)},
            )
            assert invalid_assignee.status_code == 400
            assert viewer_member.id

            archived = await client.post(
                f"/api/v1/tasks/{task_id}/archive",
                headers=_headers(csrf),
                json={"expected_task_version": 4},
            )
            assert archived.status_code == 200
            assert archived.json()["archived_at"] is not None
            assert archived.json()["version"] == 5
            board_after_archive = await _get_board(client, project_id)
            assert board_after_archive["columns"][0]["tasks"] == []
            restored = await client.post(
                f"/api/v1/tasks/{task_id}/restore",
                headers=_headers(csrf),
                json={"expected_task_version": 5},
            )
            assert restored.status_code == 200
            assert restored.json()["archived_at"] is None
            assert restored.json()["position"] == 0
            assert restored.json()["version"] == 6

            history = await client.get(f"/api/v1/tasks/{task_id}/history")
            assert history.status_code == 200
            event_types = [item["event_type"] for item in history.json()["items"]]
            assert "created" in event_types
            assert "updated" in event_types
            assert "assignee_changed" in event_types
            assert "archived" in event_types
            assert "restored" in event_types
            updated_event = next(
                item for item in history.json()["items"] if item["event_type"] == "updated"
            )
            assert set(updated_event["changes"]) == {
                "title",
                "description",
                "priority",
                "due_date",
            }
            page = await client.get(f"/api/v1/tasks/{task_id}/history?limit=2&offset=0")
            assert page.status_code == 200
            assert len(page.json()["items"]) == 2
            assert page.json()["total"] >= 5

            no_confirm = await client.delete(
                f"/api/v1/tasks/{task_id}",
                headers=_headers(csrf),
            )
            assert no_confirm.status_code == 400
            deleted = await _delete_json(
                client,
                f"/api/v1/tasks/{task_id}",
                csrf,
                {"confirm": True, "expected_task_version": 6},
            )
            assert deleted.status_code == 204
            assert (await client.get(f"/api/v1/tasks/{task_id}")).status_code == 404
            assert await _events(project_database, task_id) == []
            assert done_id

        # Проверяем, что в завершённой колонке при создании ставится completed_at.
        async with _client() as client:
            csrf = await _login_client(client, owner.email)
            completed_task = await _create_task(
                client,
                csrf,
                project_id,
                "Сразу завершена",
                column_id=str(done_id),
            )
            assert completed_task.status_code == 201
            assert completed_task.json()["completed_at"] is not None

    run_async(scenario())


def test_task_move_positions_completion_and_conflicts(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "owner@example.com")
        async with _client() as client:
            csrf = await _login_client(client, owner.email)
            company_id = await _create_company(client, csrf)
            project = await _create_project(client, csrf, company_id, "Перемещение")
            project_id = uuid.UUID(project["id"])
            board_data = await _get_board(client, project_id)
            board_id = uuid.UUID(board_data["id"])
            columns = board_data["columns"]
            todo_id = uuid.UUID(columns[0]["id"])
            progress_id = uuid.UUID(columns[1]["id"])
            review_id = uuid.UUID(columns[2]["id"])
            done_id = uuid.UUID(columns[3]["id"])
            create_a = await _create_task(client, csrf, project_id, "A", column_id=str(todo_id))
            create_b = await _create_task(client, csrf, project_id, "B", column_id=str(todo_id))
            create_c = await _create_task(client, csrf, project_id, "C", column_id=str(todo_id))
            assert create_a.status_code == create_b.status_code == create_c.status_code == 201
            a = create_a.json()
            b = create_b.json()
            create_c.json()
            task_a_id = uuid.UUID(a["id"])
            board = await _get_board(client, project_id)
            initial_board_version = board["version"]

            # A -> конец колонки "В работе" (в пустую колонку).
            move_a = await _move_task(
                client,
                csrf,
                task_a_id,
                column_id=progress_id,
                position=0,
                task_version=a["version"],
                board_version=initial_board_version,
            )
            assert move_a.status_code == 200
            move_payload = move_a.json()
            assert move_payload["column_id"] == str(progress_id)
            assert move_payload["position"] == 0
            assert move_payload["board_version"] == initial_board_version + 1
            assert move_payload["task_version"] == a["version"] + 1

            board = await _get_board(client, project_id)
            assert [task["title"] for task in board["columns"][0]["tasks"]] == ["B", "C"]
            assert [task["position"] for task in board["columns"][0]["tasks"]] == [0, 1]
            assert [task["title"] for task in board["columns"][1]["tasks"]] == ["A"]

            # Внутри одной колонки: B -> конец (позиция 1).
            task_b_view = next(
                task for task in board["columns"][0]["tasks"] if task["id"] == b["id"]
            )
            move_b = await _move_task(
                client,
                csrf,
                uuid.UUID(b["id"]),
                column_id=todo_id,
                position=1,
                task_version=task_b_view["version"],
                board_version=move_payload["board_version"],
            )
            assert move_b.status_code == 200
            board = await _get_board(client, project_id)
            assert [task["title"] for task in board["columns"][0]["tasks"]] == ["C", "B"]
            assert [task["position"] for task in board["columns"][0]["tasks"]] == [0, 1]

            # Перемещение в начало целевой колонки и в завершённую колонку.
            task_c = board["columns"][0]["tasks"][0]
            move_c_to_progress = await _move_task(
                client,
                csrf,
                uuid.UUID(task_c["id"]),
                column_id=progress_id,
                position=0,
                task_version=task_c["version"],
                board_version=board["version"],
            )
            assert move_c_to_progress.status_code == 200
            board = await _get_board(client, project_id)
            assert [task["title"] for task in board["columns"][1]["tasks"]] == ["C", "A"]
            assert [task["position"] for task in board["columns"][1]["tasks"]] == [0, 1]

            task_c_progress = board["columns"][1]["tasks"][0]
            move_c_done = await _move_task(
                client,
                csrf,
                uuid.UUID(task_c_progress["id"]),
                column_id=done_id,
                position=0,
                task_version=task_c_progress["version"],
                board_version=board["version"],
            )
            assert move_c_done.status_code == 200
            assert move_c_done.json()["completed_at"] is not None
            completed_at_c = move_c_done.json()["completed_at"]
            board = await _get_board(client, project_id)
            task_c_done = board["columns"][3]["tasks"][0]
            assert task_c_done["completed_at"] == completed_at_c

            # Перемещение между двумя завершёнными колонками сохраняет completed_at.
            completed_column = await client.post(
                f"/api/v1/boards/{board_id}/columns",
                headers=_headers(csrf),
                json={"name": "Выпущено", "is_completed": True},
            )
            assert completed_column.status_code == 201
            extra_done_id = uuid.UUID(completed_column.json()["id"])
            move_c_extra_done = await _move_task(
                client,
                csrf,
                uuid.UUID(task_c_done["id"]),
                column_id=extra_done_id,
                position=0,
                task_version=task_c_done["version"],
                board_version=completed_column.json()["board_version"],
            )
            assert move_c_extra_done.status_code == 200
            assert move_c_extra_done.json()["completed_at"] == completed_at_c

            board = await _get_board(client, project_id)
            task_c_extra = board["columns"][4]["tasks"][0]
            # Возврат в незавершённую колонку очищает completed_at.
            move_c_back = await _move_task(
                client,
                csrf,
                uuid.UUID(task_c_extra["id"]),
                column_id=todo_id,
                position=0,
                task_version=task_c_extra["version"],
                board_version=board["version"],
            )
            assert move_c_back.status_code == 200
            assert move_c_back.json()["completed_at"] is None

            # Устаревшие версии и неверная позиция.
            board = await _get_board(client, project_id)
            task_a_view = next(
                task
                for column in board["columns"]
                for task in column["tasks"]
                if task["title"] == "A"
            )
            stale_board = await _move_task(
                client,
                csrf,
                uuid.UUID(task_a_view["id"]),
                column_id=review_id,
                position=0,
                task_version=task_a_view["version"],
                board_version=board["version"] + 99,
            )
            assert stale_board.status_code == 409
            assert stale_board.json()["board_version"] == board["version"]
            stale_task = await _move_task(
                client,
                csrf,
                uuid.UUID(task_a_view["id"]),
                column_id=review_id,
                position=0,
                task_version=task_a_view["version"] + 10,
                board_version=board["version"],
            )
            assert stale_task.status_code == 409
            assert stale_task.json()["task_version"] == task_a_view["version"]
            invalid_position = await _move_task(
                client,
                csrf,
                uuid.UUID(task_a_view["id"]),
                column_id=review_id,
                position=5,
                task_version=task_a_view["version"],
                board_version=board["version"],
            )
            assert invalid_position.status_code == 422
            board_after_errors = await _get_board(client, project_id)
            assert board_after_errors["version"] == board["version"]

            # Перемещение в колонку другой доски запрещено.
            other_project = await _create_project(client, csrf, company_id, "Другая доска")
            other_board = await _get_board(client, uuid.UUID(other_project["id"]))
            other_column_id = uuid.UUID(other_board["columns"][0]["id"])
            cross_board = await _move_task(
                client,
                csrf,
                uuid.UUID(task_a_view["id"]),
                column_id=other_column_id,
                position=0,
                task_version=task_a_view["version"],
                board_version=board["version"],
            )
            assert cross_board.status_code == 404

            # Перемещение без изменения позиции не создаёт событие и не меняет версии.
            board = await _get_board(client, project_id)
            task_a_progress = next(
                task
                for column in board["columns"]
                for task in column["tasks"]
                if task["title"] == "A"
            )
            events_before = len(await _events(project_database, uuid.UUID(task_a_progress["id"])))
            no_op = await _move_task(
                client,
                csrf,
                uuid.UUID(task_a_progress["id"]),
                column_id=progress_id,
                position=0,
                task_version=task_a_progress["version"],
                board_version=board["version"],
            )
            assert no_op.status_code == 200
            assert no_op.json()["board_version"] == board["version"]
            assert no_op.json()["task_version"] == task_a_progress["version"]
            assert (
                len(await _events(project_database, uuid.UUID(task_a_progress["id"])))
                == events_before
            )

            # Позиции активных карточек каждой колонки остаются уникальными и непрерывными.
            for column in board["columns"]:
                positions = [task["position"] for task in column["tasks"]]
                assert positions == list(range(len(positions)))

    run_async(scenario())


def test_concurrent_task_changes_and_moves(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "owner@example.com")
        async with _client() as client:
            csrf = await _login_client(client, owner.email)
            company_id = await _create_company(client, csrf)
            project = await _create_project(client, csrf, company_id, "Конкурентность")
            project_id = uuid.UUID(project["id"])
            board_data = await _get_board(client, project_id)
            todo_id = uuid.UUID(board_data["columns"][0]["id"])
            progress_id = uuid.UUID(board_data["columns"][1]["id"])
            first = (
                await _create_task(client, csrf, project_id, "Первая", column_id=str(todo_id))
            ).json()
            second = (
                await _create_task(client, csrf, project_id, "Вторая", column_id=str(todo_id))
            ).json()

        async with _client() as client_one, _client() as client_two:
            csrf_one = await _login_client(client_one, owner.email)
            csrf_two = await _login_client(client_two, owner.email)
            # Конкурентное изменение содержимого одной задачи.
            first_patch = await client_one.patch(
                f"/api/v1/tasks/{first['id']}",
                headers=_headers(csrf_one),
                json={"title": "Первая (1)", "expected_task_version": first["version"]},
            )
            assert first_patch.status_code == 200
            second_patch = await client_two.patch(
                f"/api/v1/tasks/{first['id']}",
                headers=_headers(csrf_two),
                json={"title": "Первая (2)", "expected_task_version": first["version"]},
            )
            assert second_patch.status_code == 409

            # Конкурентное перемещение разных задач с одинаковой ожидаемой версией доски.
            board_before = await _get_board(client_one, project_id)
            task_one = next(
                task
                for column in board_before["columns"]
                for task in column["tasks"]
                if task["id"] == first["id"]
            )
            task_two = next(
                task
                for column in board_before["columns"]
                for task in column["tasks"]
                if task["id"] == second["id"]
            )
            response_one, response_two = await asyncio.gather(
                _move_task(
                    client_one,
                    csrf_one,
                    uuid.UUID(task_one["id"]),
                    column_id=progress_id,
                    position=0,
                    task_version=task_one["version"],
                    board_version=board_before["version"],
                ),
                _move_task(
                    client_two,
                    csrf_two,
                    uuid.UUID(task_two["id"]),
                    column_id=progress_id,
                    position=1,
                    task_version=task_two["version"],
                    board_version=board_before["version"],
                ),
            )
            assert sorted([response_one.status_code, response_two.status_code]) == [200, 409]
            board_after = await _get_board(client_one, project_id)
            for column in board_after["columns"]:
                positions = [task["position"] for task in column["tasks"]]
                assert positions == list(range(len(positions)))

    run_async(scenario())


def test_api_csrf_authentication_permissions_and_isolation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "owner@example.com")
        outsider = await _create_user(project_database, "outsider@example.com")
        async with _client() as owner_client:
            csrf = await _login_client(owner_client, owner.email)
            company_id = await _create_company(owner_client, csrf, "Основная компания")
            viewer_user, viewer_member = await _add_company_member(
                project_database,
                company_id,
                "viewer@example.com",
                "viewer",
                "Наблюдатель",
            )
            project = await _create_project(owner_client, csrf, company_id, "Открытый проект")
            project_id = uuid.UUID(project["id"])
            board = await _get_board(owner_client, project_id)
            board_id = uuid.UUID(board["id"])
            todo_id = uuid.UUID(board["columns"][0]["id"])
            created = await _create_task(
                owner_client,
                csrf,
                project_id,
                "Видимая задача",
                column_id=str(todo_id),
            )
            assert created.status_code == 201
            task_id = uuid.UUID(created.json()["id"])

            private_project = await _create_project(
                owner_client,
                csrf,
                company_id,
                "Закрытый проект",
                visibility="private",
            )
            private_id = uuid.UUID(private_project["id"])
            private_board = await _get_board(owner_client, private_id)
            private_column_id = uuid.UUID(private_board["columns"][0]["id"])
            private_task_response = await _create_task(
                owner_client,
                csrf,
                private_id,
                "Секретная задача",
                column_id=str(private_column_id),
            )
            assert private_task_response.status_code == 201
            private_task_id = uuid.UUID(private_task_response.json()["id"])

            async with _client() as guest:
                for path in (
                    f"/api/v1/projects/{project_id}",
                    f"/api/v1/projects/{project_id}/board",
                    f"/api/v1/tasks/{task_id}",
                    f"/api/v1/tasks/{task_id}/history",
                ):
                    response = await guest.get(path)
                    assert response.status_code == 401
                    assert "detail" in response.json()
                html_guest = await guest.get(f"/projects/{project_id}")
                assert html_guest.status_code == 303
                assert html_guest.headers["location"] == "/login"

            missing_csrf = await owner_client.post(
                f"/api/v1/projects/{project_id}/tasks",
                json={"title": "Без CSRF", "column_id": str(todo_id)},
            )
            assert missing_csrf.status_code == 403
            wrong_csrf = await owner_client.post(
                f"/api/v1/projects/{project_id}/tasks",
                headers={"X-CSRF-Token": "not-a-valid-token"},
                json={"title": "Неверный CSRF", "column_id": str(todo_id)},
            )
            assert wrong_csrf.status_code == 403
            query_csrf = await owner_client.post(
                f"/api/v1/projects/{project_id}/tasks?csrf_token={csrf}",
                json={"title": "CSRF в query", "column_id": str(todo_id)},
            )
            assert query_csrf.status_code == 403
            with_header = await _create_task(
                owner_client,
                csrf,
                project_id,
                "С корректным CSRF",
                column_id=str(todo_id),
            )
            assert with_header.status_code == 201
            extra_field = await owner_client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=_headers(csrf),
                json={"title": "Подмена", "creator_id": str(owner.id)},
            )
            assert extra_field.status_code == 422
            form_without_csrf = await owner_client.post(
                f"/companies/{company_id}/projects",
                data={"name": "Форма без CSRF", "visibility": "open"},
            )
            assert form_without_csrf.status_code == 403
            assert "CSRF" in form_without_csrf.text

            async with _client() as viewer_client:
                viewer_csrf = await _login_client(viewer_client, viewer_user.email)
                assert (
                    await viewer_client.get(f"/api/v1/projects/{project_id}")
                ).status_code == 200
                assert (
                    await viewer_client.get(f"/api/v1/projects/{project_id}/board")
                ).status_code == 200
                assert (await viewer_client.get(f"/api/v1/tasks/{task_id}")).status_code == 200
                assert (
                    await viewer_client.get(f"/api/v1/tasks/{task_id}/history")
                ).status_code == 200
                listed = await viewer_client.get(f"/api/v1/companies/{company_id}/projects")
                assert listed.status_code == 200
                assert [item["name"] for item in listed.json()] == ["Открытый проект"]

                for private_path in (
                    f"/api/v1/projects/{private_id}",
                    f"/api/v1/projects/{private_id}/board",
                    f"/api/v1/projects/{private_id}/members",
                    f"/api/v1/tasks/{private_task_id}",
                    f"/api/v1/tasks/{private_task_id}/history",
                ):
                    response = await viewer_client.get(private_path)
                    assert response.status_code == 404
                    assert "Секретная задача" not in response.text
                private_page = await viewer_client.get(f"/projects/{private_id}")
                assert private_page.status_code == 404
                assert "Секретная задача" not in private_page.text

                denied_calls = [
                    await viewer_client.patch(
                        f"/api/v1/projects/{project_id}",
                        headers=_headers(viewer_csrf),
                        json={"name": "Нельзя"},
                    ),
                    await viewer_client.post(
                        f"/api/v1/boards/{board_id}/columns",
                        headers=_headers(viewer_csrf),
                        json={"name": "Нельзя"},
                    ),
                    await viewer_client.patch(
                        f"/api/v1/columns/{todo_id}",
                        headers=_headers(viewer_csrf),
                        json={"name": "Нельзя"},
                    ),
                    await viewer_client.post(
                        f"/api/v1/projects/{project_id}/tasks",
                        headers=_headers(viewer_csrf),
                        json={"title": "Нельзя", "column_id": str(todo_id)},
                    ),
                    await viewer_client.patch(
                        f"/api/v1/tasks/{task_id}",
                        headers=_headers(viewer_csrf),
                        json={"title": "Нельзя"},
                    ),
                    await viewer_client.post(
                        f"/api/v1/tasks/{task_id}/assign",
                        headers=_headers(viewer_csrf),
                        json={"assignee_member_id": None},
                    ),
                    await viewer_client.post(
                        f"/api/v1/tasks/{task_id}/move",
                        headers=_headers(viewer_csrf),
                        json={
                            "target_column_id": str(todo_id),
                            "target_position": 0,
                            "expected_task_version": 1,
                            "expected_board_version": 1,
                        },
                    ),
                    await viewer_client.post(
                        f"/api/v1/tasks/{task_id}/archive",
                        headers=_headers(viewer_csrf),
                    ),
                    await viewer_client.post(
                        f"/api/v1/tasks/{task_id}/restore",
                        headers=_headers(viewer_csrf),
                    ),
                    await _delete_json(
                        viewer_client,
                        f"/api/v1/tasks/{task_id}",
                        viewer_csrf,
                        {"confirm": True},
                    ),
                    await viewer_client.post(
                        f"/api/v1/projects/{project_id}/archive",
                        headers=_headers(viewer_csrf),
                    ),
                    await _delete_json(
                        viewer_client,
                        f"/api/v1/projects/{project_id}",
                        viewer_csrf,
                        {"confirm_name": "Открытый проект"},
                    ),
                ]
                assert [response.status_code for response in denied_calls] == [403] * len(
                    denied_calls
                )
                assert viewer_member.id

            async with _client() as outsider_client:
                outsider_csrf = await _login_client(outsider_client, outsider.email)
                await _create_company(outsider_client, outsider_csrf, "Чужая компания")
                for path in (
                    f"/api/v1/projects/{project_id}",
                    f"/api/v1/projects/{project_id}/board",
                    f"/api/v1/projects/{private_id}",
                    f"/api/v1/tasks/{task_id}",
                    f"/api/v1/tasks/{task_id}/history",
                    f"/api/v1/tasks/{private_task_id}",
                ):
                    response = await outsider_client.get(path)
                    assert response.status_code == 404
                    assert "Секретная задача" not in response.text
                outsider_patch = await outsider_client.patch(
                    f"/api/v1/tasks/{private_task_id}",
                    headers=_headers(outsider_csrf),
                    json={"title": "Чужое изменение"},
                )
                assert outsider_patch.status_code == 404
                outsider_move = await outsider_client.post(
                    f"/api/v1/tasks/{private_task_id}/move",
                    headers=_headers(outsider_csrf),
                    json={
                        "target_column_id": str(private_column_id),
                        "target_position": 0,
                        "expected_task_version": 1,
                        "expected_board_version": 1,
                    },
                )
                assert outsider_move.status_code == 404

    run_async(scenario())


def test_role_permissions_assignment_rules_and_effective_owner_role(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "owner@example.com")
        employee_user = await _create_user(project_database, "employee@example.com")
        manager_user = await _create_user(project_database, "manager@example.com")
        admin_user = await _create_user(project_database, "admin@example.com")
        system_owner_user = await _create_user(project_database, "sysowner@example.com")
        no_task_user = await _create_user(project_database, "projectviewer@example.com")
        async with _client() as owner_client:
            csrf = await _login_client(owner_client, owner.email)
            company_id = await _create_company(owner_client, csrf, "Роли и права")
            employee_role = await _role_by_key(project_database, company_id, "employee")
            manager_role = await _role_by_key(project_database, company_id, "manager")
            admin_role = await _role_by_key(project_database, company_id, "admin")
            owner_role = await _role_by_key(project_database, company_id, "owner")
            no_task_role = await _create_custom_company_role(
                project_database,
                company_id,
                "Только просмотр проекта",
                ["company.view", "project.view"],
            )
            async with _db_session(project_database) as db:
                employee_member = CompanyMember(
                    company_id=company_id,
                    user_id=employee_user.id,
                    role_id=employee_role.id,
                    joined_at=datetime.now(UTC),
                )
                manager_member = CompanyMember(
                    company_id=company_id,
                    user_id=manager_user.id,
                    role_id=manager_role.id,
                    joined_at=datetime.now(UTC),
                )
                admin_member = CompanyMember(
                    company_id=company_id,
                    user_id=admin_user.id,
                    role_id=admin_role.id,
                    joined_at=datetime.now(UTC),
                )
                system_owner_member = CompanyMember(
                    company_id=company_id,
                    user_id=system_owner_user.id,
                    role_id=owner_role.id,
                    joined_at=datetime.now(UTC),
                )
                no_task_member = CompanyMember(
                    company_id=company_id,
                    user_id=no_task_user.id,
                    role_id=no_task_role.id,
                    joined_at=datetime.now(UTC),
                )
                db.add_all(
                    [
                        employee_member,
                        manager_member,
                        admin_member,
                        system_owner_member,
                        no_task_member,
                    ]
                )
                await db.commit()
                employee_member_id = employee_member.id
                system_owner_member_id = system_owner_member.id
                no_task_member_id = no_task_member.id
                manager_member_id = manager_member.id

            project = await _create_project(owner_client, csrf, company_id, "Рабочий проект")
            project_id = uuid.UUID(project["id"])
            board = await _get_board(owner_client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            assigned_task_response = await _create_task(
                owner_client,
                csrf,
                project_id,
                "Задача сотрудника",
                column_id=str(todo_id),
                assignee_member_id=str(employee_member_id),
            )
            assert assigned_task_response.status_code == 201
            assigned_task = assigned_task_response.json()
            assigned_task_id = uuid.UUID(assigned_task["id"])
            free_task_response = await _create_task(
                owner_client,
                csrf,
                project_id,
                "Свободная задача",
                column_id=str(todo_id),
            )
            assert free_task_response.status_code == 201
            free_task_id = uuid.UUID(free_task_response.json()["id"])

            assign_system_owner = await owner_client.post(
                f"/api/v1/tasks/{free_task_id}/assign",
                headers=_headers(csrf),
                json={"assignee_member_id": str(system_owner_member_id)},
            )
            assert assign_system_owner.status_code == 400
            assign_no_task = await owner_client.post(
                f"/api/v1/tasks/{free_task_id}/assign",
                headers=_headers(csrf),
                json={"assignee_member_id": str(no_task_member_id)},
            )
            assert assign_no_task.status_code == 400
            assert manager_member_id

            private_project = await _create_project(
                owner_client,
                csrf,
                company_id,
                "Закрытый рабочий проект",
                visibility="private",
            )
            private_id = uuid.UUID(private_project["id"])
            private_board = await _get_board(owner_client, private_id)
            private_column_id = uuid.UUID(private_board["columns"][0]["id"])
            private_task_response = await _create_task(
                owner_client,
                csrf,
                private_id,
                "Закрытая задача",
                column_id=str(private_column_id),
            )
            assert private_task_response.status_code == 201
            private_task_id = uuid.UUID(private_task_response.json()["id"])
            assign_outside_private = await owner_client.post(
                f"/api/v1/tasks/{private_task_id}/assign",
                headers=_headers(csrf),
                json={"assignee_member_id": str(employee_member_id)},
            )
            assert assign_outside_private.status_code == 400
            add_member = await owner_client.post(
                f"/api/v1/projects/{private_id}/members",
                headers=_headers(csrf),
                json={"company_member_id": str(employee_member_id)},
            )
            assert add_member.status_code == 201
            assign_private = await owner_client.post(
                f"/api/v1/tasks/{private_task_id}/assign",
                headers=_headers(csrf),
                json={"assignee_member_id": str(employee_member_id)},
            )
            assert assign_private.status_code == 200
            remove_member = await owner_client.delete(
                f"/api/v1/projects/{private_id}/members/{employee_member_id}",
                headers=_headers(csrf),
            )
            assert remove_member.status_code == 204
            private_task_after = await owner_client.get(f"/api/v1/tasks/{private_task_id}")
            assert private_task_after.status_code == 200
            assert private_task_after.json()["assignee_member_id"] is None
            assert private_task_after.json()["version"] == 3
            private_history = await owner_client.get(f"/api/v1/tasks/{private_task_id}/history")
            assert any(
                item["event_type"] == "assignee_removed" for item in private_history.json()["items"]
            )
            open_task_after = await owner_client.get(f"/api/v1/tasks/{assigned_task_id}")
            assert open_task_after.json()["assignee_member_id"] == str(employee_member_id)

            async with _client() as employee_client:
                employee_csrf = await _login_client(employee_client, employee_user.email)
                assert (
                    await employee_client.get(f"/api/v1/tasks/{assigned_task_id}")
                ).status_code == 200
                assert (
                    await employee_client.get(f"/api/v1/tasks/{assigned_task_id}/history")
                ).status_code == 200
                employee_board = await _get_board(employee_client, project_id)
                employee_task = next(
                    task
                    for column in employee_board["columns"]
                    for task in column["tasks"]
                    if task["id"] == str(assigned_task_id)
                )
                moved_by_employee = await _move_task(
                    employee_client,
                    employee_csrf,
                    assigned_task_id,
                    column_id=progress_id,
                    position=0,
                    task_version=employee_task["version"],
                    board_version=employee_board["version"],
                )
                assert moved_by_employee.status_code == 200
                current_board = await _get_board(employee_client, project_id)
                free_task_view = next(
                    task
                    for column in current_board["columns"]
                    for task in column["tasks"]
                    if task["id"] == str(free_task_id)
                )
                move_free_denied = await _move_task(
                    employee_client,
                    employee_csrf,
                    free_task_id,
                    column_id=progress_id,
                    position=0,
                    task_version=free_task_view["version"],
                    board_version=current_board["version"],
                )
                assert move_free_denied.status_code == 403
                edit_denied = await employee_client.patch(
                    f"/api/v1/tasks/{assigned_task_id}",
                    headers=_headers(employee_csrf),
                    json={"title": "Нельзя"},
                )
                assert edit_denied.status_code == 403
                assign_denied = await employee_client.post(
                    f"/api/v1/tasks/{assigned_task_id}/assign",
                    headers=_headers(employee_csrf),
                    json={"assignee_member_id": str(employee_member_id)},
                )
                assert assign_denied.status_code == 403
                create_denied = await _create_task(
                    employee_client,
                    employee_csrf,
                    project_id,
                    "Нельзя",
                    column_id=str(todo_id),
                )
                assert create_denied.status_code == 403
                delete_denied = await _delete_json(
                    employee_client,
                    f"/api/v1/tasks/{assigned_task_id}",
                    employee_csrf,
                    {"confirm": True},
                )
                assert delete_denied.status_code == 403
                private_denied = await employee_client.get(f"/api/v1/projects/{private_id}")
                assert private_denied.status_code == 404
                private_task_denied = await employee_client.get(f"/api/v1/tasks/{private_task_id}")
                assert private_task_denied.status_code == 404
                assert "Закрытая задача" not in private_task_denied.text

            async with _client() as manager_client:
                manager_csrf = await _login_client(manager_client, manager_user.email)
                manager_project = await _create_project(
                    manager_client,
                    manager_csrf,
                    company_id,
                    "Проект менеджера",
                )
                manager_project_id = uuid.UUID(manager_project["id"])
                manager_board = await _get_board(manager_client, manager_project_id)
                manager_column_id = manager_board["columns"][0]["id"]
                created_by_manager = await _create_task(
                    manager_client,
                    manager_csrf,
                    manager_project_id,
                    "Задача менеджера",
                    column_id=manager_column_id,
                )
                assert created_by_manager.status_code == 201
                manager_task_id = created_by_manager.json()["id"]
                edited_by_manager = await manager_client.patch(
                    f"/api/v1/tasks/{manager_task_id}",
                    headers=_headers(manager_csrf),
                    json={"title": "Изменено менеджером", "expected_task_version": 1},
                )
                assert edited_by_manager.status_code == 200
                manager_assign = await manager_client.post(
                    f"/api/v1/tasks/{manager_task_id}/assign",
                    headers=_headers(manager_csrf),
                    json={
                        "assignee_member_id": str(employee_member_id),
                        "expected_task_version": 2,
                    },
                )
                assert manager_assign.status_code == 200
                manager_delete_task = await _delete_json(
                    manager_client,
                    f"/api/v1/tasks/{manager_task_id}",
                    manager_csrf,
                    {"confirm": True},
                )
                assert manager_delete_task.status_code == 403
                manager_delete_project = await _delete_json(
                    manager_client,
                    f"/api/v1/projects/{manager_project_id}",
                    manager_csrf,
                    {"confirm_name": "Проект менеджера"},
                )
                assert manager_delete_project.status_code == 403

                async with _client() as admin_client:
                    admin_csrf = await _login_client(admin_client, admin_user.email)
                    assert (
                        await admin_client.get(f"/api/v1/projects/{project_id}")
                    ).status_code == 200
                    admin_delete = await _delete_json(
                        admin_client,
                        f"/api/v1/projects/{manager_project_id}",
                        admin_csrf,
                        {"confirm_name": "Проект менеджера"},
                    )
                    assert admin_delete.status_code == 204

            async with _client() as no_task_client:
                no_task_csrf = await _login_client(no_task_client, no_task_user.email)
                assert (
                    await no_task_client.get(f"/api/v1/projects/{project_id}")
                ).status_code == 200
                assert (
                    await no_task_client.get(f"/api/v1/projects/{project_id}/board")
                ).status_code == 403
                assert (
                    await no_task_client.get(f"/api/v1/tasks/{assigned_task_id}")
                ).status_code == 403
                project_page = await no_task_client.get(f"/projects/{project_id}")
                assert project_page.status_code == 200
                assert "Недостаточно прав для просмотра задач" in project_page.text
                assert "Задача сотрудника" not in project_page.text
                assert no_task_csrf

            async with _client() as system_owner_client:
                await _login_client(system_owner_client, system_owner_user.email)
                assert (
                    await system_owner_client.get(f"/api/v1/companies/{company_id}/projects")
                ).status_code == 403
                assert (
                    await system_owner_client.get(f"/api/v1/projects/{project_id}")
                ).status_code == 403

    run_async(scenario())


def test_remove_and_leave_member_clear_assignments_and_project_memberships(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "owner@example.com")
        async with _client() as owner_client:
            csrf = await _login_client(owner_client, owner.email)
            company_id = await _create_company(owner_client, csrf, "Компания удаления")
            employee_user, employee_member = await _add_company_member(
                project_database,
                company_id,
                "employee-remove@example.com",
                "employee",
            )
            project_one = await _create_project(owner_client, csrf, company_id, "Первый")
            project_two = await _create_project(owner_client, csrf, company_id, "Второй")
            project_private = await _create_project(
                owner_client,
                csrf,
                company_id,
                "Закрытый",
                visibility="private",
            )
            project_one_id = uuid.UUID(project_one["id"])
            project_two_id = uuid.UUID(project_two["id"])
            project_private_id = uuid.UUID(project_private["id"])
            board_one = await _get_board(owner_client, project_one_id)
            board_two = await _get_board(owner_client, project_two_id)
            board_private = await _get_board(owner_client, project_private_id)
            todo_one = board_one["columns"][0]["id"]
            todo_two = board_two["columns"][0]["id"]
            todo_private = board_private["columns"][0]["id"]
            add_private_member = await owner_client.post(
                f"/api/v1/projects/{project_private_id}/members",
                headers=_headers(csrf),
                json={"company_member_id": str(employee_member.id)},
            )
            assert add_private_member.status_code == 201

            task_one = await _create_task(
                owner_client,
                csrf,
                project_one_id,
                "Задача один",
                column_id=todo_one,
                assignee_member_id=str(employee_member.id),
            )
            archived_task = await _create_task(
                owner_client,
                csrf,
                project_one_id,
                "Архивная задача",
                column_id=todo_one,
                assignee_member_id=str(employee_member.id),
            )
            task_two = await _create_task(
                owner_client,
                csrf,
                project_two_id,
                "Задача два",
                column_id=todo_two,
                assignee_member_id=str(employee_member.id),
            )
            private_task = await _create_task(
                owner_client,
                csrf,
                project_private_id,
                "Закрытая задача",
                column_id=todo_private,
                assignee_member_id=str(employee_member.id),
            )
            assert (
                task_one.status_code
                == archived_task.status_code
                == task_two.status_code
                == private_task.status_code
                == 201
            )
            archive_response = await owner_client.post(
                f"/api/v1/tasks/{archived_task.json()['id']}/archive",
                headers=_headers(csrf),
                json={"expected_task_version": 1},
            )
            assert archive_response.status_code == 200

            task_ids = [
                uuid.UUID(task_one.json()["id"]),
                uuid.UUID(archived_task.json()["id"]),
                uuid.UUID(task_two.json()["id"]),
                uuid.UUID(private_task.json()["id"]),
            ]
            versions_before = {
                task_id: (await _task_row(project_database, task_id)).version
                for task_id in task_ids
            }
            board_ids = {
                project_one_id: (await _board_by_project(project_database, project_one_id)).id,
                project_two_id: (await _board_by_project(project_database, project_two_id)).id,
                project_private_id: (
                    await _board_by_project(project_database, project_private_id)
                ).id,
            }
            board_versions_before = {
                project_id: (await _board_by_project(project_database, project_id)).version
                for project_id in board_ids
            }
            remove_response = await owner_client.post(
                f"/companies/{company_id}/members/{employee_member.id}/remove",
                data={"csrf_token": csrf},
            )
            assert remove_response.status_code == 303
            assert remove_response.headers["location"].endswith("member_removed=1")

            async with _db_session(project_database) as db:
                assert await db.get(CompanyMember, employee_member.id) is None
                project_members = list(
                    (
                        await db.execute(
                            select(ProjectMember).where(
                                ProjectMember.company_member_id == employee_member.id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert project_members == []
                for task_id in task_ids:
                    task_row = await db.get(Task, task_id)
                    assert task_row is not None
                    assert task_row.assignee_member_id is None
                    assert task_row.version == versions_before[task_id] + 1
                for project_id, board_id in board_ids.items():
                    board_row = await db.get(Board, board_id)
                    assert board_row is not None
                    assert board_row.version == board_versions_before[project_id] + 1

            for task_id in task_ids:
                events = await _events(project_database, task_id)
                removal_events = [
                    event for event in events if event.event_type == "assignee_removed"
                ]
                assert removal_events
                assert removal_events[-1].actor_id == owner.id
                assert removal_events[-1].changes == {"assignee_member_id": None}

            async with _client() as employee_client:
                await _login_client(employee_client, employee_user.email)
                denied_project = await employee_client.get(f"/api/v1/projects/{project_one_id}")
                assert denied_project.status_code == 404
                denied_private = await employee_client.get(f"/api/v1/projects/{project_private_id}")
                assert denied_private.status_code == 404
                denied_task = await employee_client.get(f"/api/v1/tasks/{task_ids[0]}")
                assert denied_task.status_code == 404
                assert "Задача один" not in denied_task.text

            company_leave = await _create_company(owner_client, csrf, "Компания выхода")
            leaver_user, leaver_member = await _add_company_member(
                project_database,
                company_leave,
                "leaver@example.com",
                "employee",
            )
            leave_project = await _create_project(
                owner_client, csrf, company_leave, "Проект выхода"
            )
            leave_private = await _create_project(
                owner_client,
                csrf,
                company_leave,
                "Закрытый проект выхода",
                visibility="private",
            )
            leave_project_id = uuid.UUID(leave_project["id"])
            leave_private_id = uuid.UUID(leave_private["id"])
            leave_board = await _get_board(owner_client, leave_project_id)
            leave_private_board = await _get_board(owner_client, leave_private_id)
            add_leaver_private = await owner_client.post(
                f"/api/v1/projects/{leave_private_id}/members",
                headers=_headers(csrf),
                json={"company_member_id": str(leaver_member.id)},
            )
            assert add_leaver_private.status_code == 201
            leave_task = await _create_task(
                owner_client,
                csrf,
                leave_project_id,
                "Задача выходящего",
                column_id=leave_board["columns"][0]["id"],
                assignee_member_id=str(leaver_member.id),
            )
            leave_private_task = await _create_task(
                owner_client,
                csrf,
                leave_private_id,
                "Закрытая задача выходящего",
                column_id=leave_private_board["columns"][0]["id"],
                assignee_member_id=str(leaver_member.id),
            )
            assert leave_task.status_code == leave_private_task.status_code == 201
            leave_task_ids = [
                uuid.UUID(leave_task.json()["id"]),
                uuid.UUID(leave_private_task.json()["id"]),
            ]
            leave_task_versions = {
                task_id: (await _task_row(project_database, task_id)).version
                for task_id in leave_task_ids
            }
            leave_board_versions = {
                leave_project_id: (
                    await _board_by_project(project_database, leave_project_id)
                ).version,
                leave_private_id: (
                    await _board_by_project(project_database, leave_private_id)
                ).version,
            }

            async with _client() as leaver_client:
                leaver_csrf = await _login_client(leaver_client, leaver_user.email)
                leave_response = await leaver_client.post(
                    f"/companies/{company_leave}/leave",
                    data={"csrf_token": leaver_csrf},
                )
                assert leave_response.status_code == 303
                assert leave_response.headers["location"] == "/dashboard?left_company=1"

            async with _db_session(project_database) as db:
                assert await db.get(CompanyMember, leaver_member.id) is None
                memberships = list(
                    (
                        await db.execute(
                            select(ProjectMember).where(
                                ProjectMember.company_member_id == leaver_member.id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert memberships == []
                for task_id in leave_task_ids:
                    task_row = await db.get(Task, task_id)
                    assert task_row is not None
                    assert task_row.assignee_member_id is None
                    assert task_row.version == leave_task_versions[task_id] + 1
                for project_id, board_id in (
                    (leave_project_id, leave_board["id"]),
                    (leave_private_id, leave_private_board["id"]),
                ):
                    board_row = await db.get(Board, uuid.UUID(board_id))
                    assert board_row is not None
                    assert board_row.version == leave_board_versions[project_id] + 1

            for task_id in leave_task_ids:
                events = await _events(project_database, task_id)
                removal_events = [
                    event for event in events if event.event_type == "assignee_removed"
                ]
                assert removal_events[-1].actor_id == leaver_user.id
                assert removal_events[-1].changes == {"assignee_member_id": None}

            for task_id in leave_task_ids:
                checked = await owner_client.get(f"/api/v1/tasks/{task_id}")
                assert checked.status_code == 200
                assert checked.json()["assignee_member_id"] is None

    run_async(scenario())


def test_html_project_and_task_workflows_with_history_pagination(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "html-owner@example.com")
        async with _client() as client:
            csrf = await _login_client(client, owner.email)
            company_id = await _create_company(client, csrf, "HTML компания")
            viewer_user, viewer_member = await _add_company_member(
                project_database,
                company_id,
                "html-viewer@example.com",
                "viewer",
                "Наблюдатель Проекта",
            )
            company_page = await client.get(f"/companies/{company_id}")
            assert company_page.status_code == 200
            assert f'href="/companies/{company_id}/projects/new"' in company_page.text
            assert "Проекты" in company_page.text

            new_page = await client.get(f"/companies/{company_id}/projects/new")
            assert new_page.status_code == 200
            assert "Создание проекта" in new_page.text
            form_without_csrf = await client.post(
                f"/companies/{company_id}/projects",
                data={"name": "Нельзя", "visibility": "private"},
            )
            assert form_without_csrf.status_code == 403
            create_project_response = await client.post(
                f"/companies/{company_id}/projects",
                data={
                    "csrf_token": csrf,
                    "name": "HTML проект",
                    "description": "Описание проекта",
                    "visibility": "private",
                },
            )
            assert create_project_response.status_code == 303
            project_location = create_project_response.headers["location"]
            project_id = uuid.UUID(project_location.rsplit("/", 1)[1])
            project_page = await client.get(project_location)
            assert project_page.status_code == 200
            assert "HTML проект" in project_page.text
            assert "Описание проекта" in project_page.text
            assert "Участники закрытого проекта" in project_page.text
            assert "Нужно сделать" in project_page.text
            assert f'action="/projects/{project_id}/tasks"' in project_page.text

            async with _client() as guest:
                guest_project = await guest.get(project_location)
                assert guest_project.status_code == 303
                assert guest_project.headers["location"] == "/login"

            add_member_response = await client.post(
                f"/projects/{project_id}/members",
                data={
                    "csrf_token": csrf,
                    "company_member_id": str(viewer_member.id),
                },
            )
            assert add_member_response.status_code == 303
            project_page = await client.get(project_location)
            assert "Наблюдатель Проекта" in project_page.text

            board = await _get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            create_task_response = await client.post(
                f"/projects/{project_id}/tasks",
                data={
                    "csrf_token": csrf,
                    "title": "HTML задача",
                    "description": "Текст HTML задачи",
                    "column_id": str(todo_id),
                    "assignee_member_id": str(viewer_member.id),
                    "priority": "high",
                    "due_date": "2026-12-31",
                },
            )
            assert create_task_response.status_code == 303
            task_location = create_task_response.headers["location"]
            task_id = uuid.UUID(task_location.rsplit("/", 1)[1])
            task_page = await client.get(task_location)
            assert task_page.status_code == 200
            assert "HTML задача" in task_page.text
            assert "Текст HTML задачи" in task_page.text
            assert "Наблюдатель Проекта" in task_page.text
            assert "Создание задачи" in task_page.text
            assert "История изменений" in task_page.text

            edit_response = await client.post(
                f"/tasks/{task_id}/edit",
                data={
                    "csrf_token": csrf,
                    "title": "Изменённая HTML задача",
                    "description": "Новое описание",
                    "priority": "urgent",
                    "due_date": "",
                    "expected_task_version": "1",
                },
            )
            assert edit_response.status_code == 303
            assert edit_response.headers["location"] == f"/tasks/{task_id}?updated=1"
            task_after_edit = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert task_after_edit["title"] == "Изменённая HTML задача"
            assert task_after_edit["description"] == "Новое описание"
            assert task_after_edit["priority"] == "urgent"
            assert task_after_edit["due_date"] is None
            assert task_after_edit["version"] == 2

            assign_response = await client.post(
                f"/tasks/{task_id}/assign",
                data={
                    "csrf_token": csrf,
                    "assignee_member_id": "",
                    "expected_task_version": "2",
                },
            )
            assert assign_response.status_code == 303
            task_after_assign = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert task_after_assign["assignee_member_id"] is None
            assert task_after_assign["version"] == 3
            board = await _get_board(client, project_id)
            move_response = await client.post(
                f"/tasks/{task_id}/move",
                data={
                    "csrf_token": csrf,
                    "target_column_id": str(progress_id),
                    "target_position": "0",
                    "expected_task_version": str(task_after_assign["version"]),
                    "expected_board_version": str(board["version"]),
                },
            )
            assert move_response.status_code == 303
            moved_task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert moved_task["column_id"] == str(progress_id)
            assert moved_task["version"] == 4

            archive_response = await client.post(
                f"/tasks/{task_id}/archive",
                data={
                    "csrf_token": csrf,
                    "expected_task_version": str(moved_task["version"]),
                },
            )
            assert archive_response.status_code == 303
            archived_task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert archived_task["archived_at"] is not None
            archived_page = await client.get(task_location)
            assert "в архиве" in archived_page.text
            restore_response = await client.post(
                f"/tasks/{task_id}/restore",
                data={
                    "csrf_token": csrf,
                    "expected_task_version": str(archived_task["version"]),
                },
            )
            assert restore_response.status_code == 303
            restored_task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert restored_task["archived_at"] is None

            current_version = restored_task["version"]
            for index in range(5):
                updated = await client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers=_headers(csrf),
                    json={
                        "title": f"Изменение {index}",
                        "expected_task_version": current_version,
                    },
                )
                assert updated.status_code == 200
                current_version = updated.json()["version"]
            history_page_one = await client.get(f"/tasks/{task_id}")
            assert history_page_one.status_code == 200
            assert "Страница 1 из 2" in history_page_one.text
            assert f"/tasks/{task_id}?history_page=2" in history_page_one.text
            history_page_two = await client.get(f"/tasks/{task_id}?history_page=2")
            assert history_page_two.status_code == 200
            assert "Страница 2 из 2" in history_page_two.text
            assert "Создание задачи" in history_page_two.text

            delete_task_response = await client.post(
                f"/tasks/{task_id}/delete",
                data={
                    "csrf_token": csrf,
                    "confirm": "1",
                    "expected_task_version": str(current_version),
                },
            )
            assert delete_task_response.status_code == 303
            assert delete_task_response.headers["location"] == f"/projects/{project_id}"
            assert (await client.get(f"/api/v1/tasks/{task_id}")).status_code == 404

            remove_member_response = await client.post(
                f"/projects/{project_id}/members/{viewer_member.id}/remove",
                data={"csrf_token": csrf},
            )
            assert remove_member_response.status_code == 303
            members_after = await client.get(f"/api/v1/projects/{project_id}/members")
            assert members_after.status_code == 200
            assert all(
                item["company_member_id"] != str(viewer_member.id) for item in members_after.json()
            )

            edit_project_response = await client.post(
                f"/projects/{project_id}/edit",
                data={
                    "csrf_token": csrf,
                    "name": "Обновлённый HTML проект",
                    "description": "",
                    "visibility": "open",
                },
            )
            assert edit_project_response.status_code == 303
            company_page = await client.get(f"/companies/{company_id}")
            assert "Обновлённый HTML проект" in company_page.text
            archive_project_response = await client.post(
                f"/projects/{project_id}/archive",
                data={"csrf_token": csrf},
            )
            assert archive_project_response.status_code == 303
            archived_project_page = await client.get(f"/projects/{project_id}")
            assert archived_project_page.status_code == 200
            assert "Проект в архиве" in archived_project_page.text
            restore_project_response = await client.post(
                f"/projects/{project_id}/restore",
                data={"csrf_token": csrf},
            )
            assert restore_project_response.status_code == 303
            restored_project_page = await client.get(f"/projects/{project_id}")
            assert restored_project_page.status_code == 200

            wrong_delete = await client.post(
                f"/projects/{project_id}/delete",
                data={"csrf_token": csrf, "confirm_name": "Неверное название"},
            )
            assert wrong_delete.status_code == 400
            delete_project_response = await client.post(
                f"/projects/{project_id}/delete",
                data={"csrf_token": csrf, "confirm_name": "Обновлённый HTML проект"},
            )
            assert delete_project_response.status_code == 303
            assert delete_project_response.headers["location"] == f"/companies/{company_id}"
            assert (await client.get(f"/api/v1/projects/{project_id}")).status_code == 404
            assert viewer_user

    run_async(scenario())


async def _table_names(database_url: str) -> set[str]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(
                lambda sync_connection: set(inspect(sync_connection).get_table_names())
            )
    finally:
        await engine.dispose()


def test_e04_migration_downgrade_and_upgrade(
    test_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    run_async(reset_test_database_schema(test_database_url))
    config = Config(str(ALEMBIC_INI))
    e03_tables = {
        "alembic_version",
        "users",
        "user_sessions",
        "companies",
        "company_members",
        "company_roles",
        "company_role_permissions",
        "company_invitations",
    }
    e04_tables = {
        "projects",
        "project_members",
        "boards",
        "board_columns",
        "tasks",
        "task_events",
    }
    command.upgrade(config, "head")
    tables = run_async(_table_names(test_database_url))
    assert e03_tables <= tables
    assert e04_tables <= tables

    command.downgrade(config, "d91105109334")
    tables = run_async(_table_names(test_database_url))
    assert e03_tables <= tables
    assert not (e04_tables & tables)

    command.upgrade(config, "head")
    tables = run_async(_table_names(test_database_url))
    assert e04_tables <= tables
    command.check(config)


def test_e04_database_constraints(project_database: str, run_async) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "constraints@example.com")
        async with _client() as client:
            csrf = await _login_client(client, owner.email)
            company_id = await _create_company(client, csrf, "Ограничения БД")
            project_one = await _create_project(client, csrf, company_id, "Первый БД")
            project_two = await _create_project(client, csrf, company_id, "Второй БД")
            board_one = await _board_by_project(project_database, uuid.UUID(project_one["id"]))
            board_two = await _board_by_project(project_database, uuid.UUID(project_two["id"]))
            columns_one = await _columns(project_database, board_one.id)
            now = datetime.now(UTC)

            def task_values(**overrides):
                values = {
                    "id": uuid.uuid4(),
                    "board_id": board_one.id,
                    "column_id": columns_one[0].id,
                    "title": "Задача БД",
                    "description": None,
                    "creator_id": owner.id,
                    "assignee_member_id": None,
                    "priority": "normal",
                    "due_date": None,
                    "position": 0,
                    "version": 1,
                    "created_at": now,
                    "updated_at": now,
                    "completed_at": None,
                    "archived_at": None,
                }
                values.update(overrides)
                return values

            async with _db_session(project_database) as db:
                db.add(Task(**task_values()))
                await db.commit()

            with pytest.raises(IntegrityError, match="uq_tasks_column_position_active"):
                async with _db_session(project_database) as db:
                    db.add(Task(**task_values()))
                    await db.commit()

            async with _db_session(project_database) as db:
                db.add(Task(**task_values(archived_at=now)))
                await db.commit()

            with pytest.raises(IntegrityError, match="ck_tasks_title_not_blank"):
                async with _db_session(project_database) as db:
                    db.add(Task(**task_values(position=1, title="   ")))
                    await db.commit()

            with pytest.raises(IntegrityError, match="fk_tasks_column_board"):
                async with _db_session(project_database) as db:
                    db.add(
                        Task(
                            **task_values(
                                board_id=board_two.id,
                                column_id=columns_one[0].id,
                                position=2,
                            )
                        )
                    )
                    await db.commit()

            with pytest.raises(IntegrityError, match="uq_board_columns_board_position"):
                async with _db_session(project_database) as db:
                    db.add(
                        BoardColumn(
                            board_id=board_one.id,
                            name="Дубль",
                            position=0,
                            is_completed=False,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    await db.commit()

            async with _db_session(project_database) as db:
                tasks = list(
                    (await db.execute(select(Task).where(Task.column_id == columns_one[0].id)))
                    .scalars()
                    .all()
                )
                assert len(tasks) == 2
                assert {task.position for task in tasks} == {0}
            assert board_one.id != board_two.id

    run_async(scenario())


def test_performance_board_and_move_scale_with_constant_queries(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "performance@example.com")
        async with _client() as client:
            csrf = await _login_client(client, owner.email)
            company_id = await _create_company(client, csrf, "Производительность")
            sync_engine = get_engine().sync_engine
            statements: list[str] = []

            def before_cursor_execute(
                _conn,
                _cursor,
                statement,
                _parameters,
                _context,
                _executemany,
            ) -> None:
                statements.append(statement)

            event.listen(sync_engine, "before_cursor_execute", before_cursor_execute)
            results: list[tuple[int, int, int, float, float, float, float]] = []
            sample_count = 5
            try:
                for task_count in (10, 100, 1000):
                    project = await _create_project(
                        client,
                        csrf,
                        company_id,
                        f"Нагрузка {task_count}",
                    )
                    project_id = uuid.UUID(project["id"])
                    board_row = await _board_by_project(project_database, project_id)
                    columns = await _columns(project_database, board_row.id)
                    now = datetime.now(UTC)
                    rows = [
                        {
                            "id": uuid.uuid4(),
                            "board_id": board_row.id,
                            "column_id": columns[0].id,
                            "title": f"Задача {position}",
                            "description": None,
                            "creator_id": owner.id,
                            "assignee_member_id": None,
                            "priority": "normal",
                            "due_date": None,
                            "position": position,
                            "version": 1,
                            "created_at": now,
                            "updated_at": now,
                            "completed_at": None,
                            "archived_at": None,
                        }
                        for position in range(task_count)
                    ]
                    async with _db_session(project_database) as db:
                        await db.execute(insert(Task), rows)
                        await db.commit()

                    warmup = await client.get(f"/api/v1/projects/{project_id}/board")
                    assert warmup.status_code == 200
                    get_times: list[float] = []
                    move_times: list[float] = []
                    get_queries = 0
                    move_queries = 0
                    board_payload = warmup.json()
                    first_task = board_payload["columns"][0]["tasks"][0]
                    task_version = first_task["version"]
                    board_version = board_payload["version"]
                    for sample in range(sample_count):
                        statements.clear()
                        started = time.perf_counter()
                        board_response = await client.get(f"/api/v1/projects/{project_id}/board")
                        get_times.append(time.perf_counter() - started)
                        current_get_queries = len(statements)
                        assert board_response.status_code == 200
                        board_payload = board_response.json()
                        assert len(board_payload["columns"][0]["tasks"]) == task_count
                        if sample == 0:
                            get_queries = current_get_queries
                        else:
                            assert current_get_queries == get_queries

                        target_position = task_count - 1 if sample % 2 == 0 else 0
                        statements.clear()
                        started = time.perf_counter()
                        move_response = await _move_task(
                            client,
                            csrf,
                            uuid.UUID(first_task["id"]),
                            column_id=columns[0].id,
                            position=target_position,
                            task_version=task_version,
                            board_version=board_version,
                        )
                        move_times.append(time.perf_counter() - started)
                        current_move_queries = len(statements)
                        assert move_response.status_code == 200
                        moved_payload = move_response.json()
                        assert moved_payload["position"] == target_position
                        if sample == 0:
                            move_queries = current_move_queries
                        else:
                            assert current_move_queries == move_queries
                        task_version = moved_payload["task_version"]
                        board_version = moved_payload["board_version"]

                    def percentile(values: list[float], fraction: float) -> float:
                        ordered = sorted(values)
                        index = min(
                            len(ordered) - 1,
                            max(0, round(fraction * (len(ordered) - 1))),
                        )
                        return ordered[index] * 1000.0

                    results.append(
                        (
                            task_count,
                            get_queries,
                            move_queries,
                            percentile(get_times, 0.5),
                            percentile(get_times, 0.95),
                            percentile(move_times, 0.5),
                            percentile(move_times, 0.95),
                        )
                    )
                print("\nPERF_RESULTS " + repr(results), flush=True)
                assert len({result[1] for result in results}) == 1
                assert len({result[2] for result in results}) == 1
                assert results[0][1] <= 20
                assert results[0][2] <= 25
            finally:
                event.remove(sync_engine, "before_cursor_execute", before_cursor_execute)

    run_async(scenario())


def test_company_delete_cascades_projects_boards_columns_tasks_and_memberships(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await _create_user(project_database, "cascade-owner@example.com")
        async with _client() as client:
            csrf = await _login_client(client, owner.email)
            company_id = await _create_company(client, csrf, "Каскадная компания")
            viewer_user, viewer_member = await _add_company_member(
                project_database,
                company_id,
                "cascade-viewer@example.com",
                "viewer",
            )
            public_project = await _create_project(client, csrf, company_id, "Каскадный открытый")
            private_project = await _create_project(
                client,
                csrf,
                company_id,
                "Каскадный закрытый",
                visibility="private",
            )
            private_id = uuid.UUID(private_project["id"])
            public_id = uuid.UUID(public_project["id"])
            add_private = await client.post(
                f"/api/v1/projects/{private_id}/members",
                headers=_headers(csrf),
                json={"company_member_id": str(viewer_member.id)},
            )
            assert add_private.status_code == 201
            public_board = await _get_board(client, public_id)
            private_board = await _get_board(client, private_id)
            created_public = await _create_task(
                client,
                csrf,
                public_id,
                "Каскадная задача 1",
                column_id=public_board["columns"][0]["id"],
                assignee_member_id=str(viewer_member.id),
            )
            created_private = await _create_task(
                client,
                csrf,
                private_id,
                "Каскадная задача 2",
                column_id=private_board["columns"][0]["id"],
                assignee_member_id=str(viewer_member.id),
            )
            assert created_public.status_code == created_private.status_code == 201
            task_ids = [
                uuid.UUID(created_public.json()["id"]),
                uuid.UUID(created_private.json()["id"]),
            ]
            board_ids = [
                uuid.UUID(public_board["id"]),
                uuid.UUID(private_board["id"]),
            ]
            delete_response = await client.post(
                f"/companies/{company_id}/delete",
                data={
                    "csrf_token": csrf,
                    "confirm_name": "Каскадная компания",
                    "password": PASSWORD,
                    "confirm": "1",
                },
            )
            assert delete_response.status_code == 303
            assert delete_response.headers["location"] == "/dashboard?company_deleted=1"

            async with _db_session(project_database) as db:
                assert await db.get(Project, public_id) is None
                assert await db.get(Project, private_id) is None
                for board_id in board_ids:
                    assert await db.get(Board, board_id) is None
                for task_id in task_ids:
                    assert await db.get(Task, task_id) is None
                    event_ids = list(
                        (await db.execute(select(TaskEvent.id).where(TaskEvent.task_id == task_id)))
                        .scalars()
                        .all()
                    )
                    assert event_ids == []
                project_members = list(
                    (
                        await db.execute(
                            select(ProjectMember).where(ProjectMember.company_id == company_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert project_members == []
                assert await db.get(CompanyMember, viewer_member.id) is None
            assert viewer_user

    run_async(scenario())
