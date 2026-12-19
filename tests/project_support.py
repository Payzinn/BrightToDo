import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.main import app
from app.modules.auth.service import register_user
from app.modules.boards.models import Board, BoardColumn
from app.modules.companies.models import CompanyMember, CompanyRole
from app.modules.tasks.models import Task, TaskEvent
from app.modules.users.models import User

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
PASSWORD = "Проектный пароль 12345"
CSRF_SECRET = "test-csrf-secret-for-tests-only-32-chars"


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


async def _table_names(database_url: str) -> set[str]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(
                lambda sync_connection: set(inspect(sync_connection).get_table_names())
            )
    finally:
        await engine.dispose()
