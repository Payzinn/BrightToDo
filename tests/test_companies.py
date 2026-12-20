import asyncio
import hashlib
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from alembic.config import Config
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from alembic import command
from app.db.session import get_engine
from app.main import app
from app.modules.companies.models import (
    Company,
    CompanyInvitation,
    CompanyMember,
    CompanyRole,
    CompanyRolePermission,
)
from app.modules.companies.permissions import (
    ALL_PERMISSIONS,
    PERMISSION_GROUPS,
    STANDARD_ROLE_NAMES,
    STANDARD_ROLE_PERMISSIONS,
)
from app.modules.users.models import User
from tests.db_guard import reset_test_database_schema

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
TEST_CSRF_SECRET = "test-csrf-secret-for-tests-only-32-chars"
SESSION_COOKIE_NAME = "brighttodo_session"
CSRF_COOKIE_NAME = "brighttodo_csrf"
INVITATION_COOKIE_NAME = "brighttodo_invitation"
CREATED_INVITATION_COOKIE_NAME = "brighttodo_created_invitation"
PASSWORD = "Компанийный пароль 12345"
OWNER_EMAIL = "owner@example.com"
OWNER_NAME = "Владелец Компании"


@pytest.fixture
def company_database(
    test_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> str:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("CSRF_SECRET", TEST_CSRF_SECRET)
    monkeypatch.setenv("SESSION_TTL_SECONDS", "604800")
    monkeypatch.setenv("SESSION_COOKIE_NAME", SESSION_COOKIE_NAME)
    monkeypatch.setenv("CSRF_COOKIE_NAME", CSRF_COOKIE_NAME)
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "900")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS", "900")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_WINDOW_SECONDS", "1800")
    monkeypatch.setenv("INVITATION_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("INVITATION_RATE_LIMIT_WINDOW_SECONDS", "600")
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


def _csrf_from_html(response: httpx.Response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match is not None
    return match.group(1)


def _header_cookie(response: httpx.Response, name: str) -> str | None:
    prefix = f"{name}="
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(prefix):
            return header
    return None


def _cookie_value(header: str) -> str:
    return header.split(";", 1)[0].split("=", 1)[1]


async def _register(
    client: httpx.AsyncClient,
    *,
    email: str,
    password: str = PASSWORD,
    display_name: str = "",
    csrf_token: str | None = None,
) -> httpx.Response:
    if csrf_token is None:
        page = await client.get("/register")
        csrf_token = _csrf_from_html(page)
    return await client.post(
        "/register",
        data={
            "csrf_token": csrf_token,
            "email": email,
            "display_name": display_name,
            "password": password,
            "password_confirmation": password,
        },
    )


async def _login(
    client: httpx.AsyncClient,
    *,
    email: str,
    password: str = PASSWORD,
    csrf_token: str | None = None,
) -> httpx.Response:
    if csrf_token is None:
        page = await client.get("/login")
        csrf_token = _csrf_from_html(page)
    return await client.post(
        "/login",
        data={"csrf_token": csrf_token, "email": email, "password": password},
    )


async def _signup_and_login(
    client: httpx.AsyncClient,
    *,
    email: str,
    password: str = PASSWORD,
    display_name: str = "",
) -> str:
    registered = await _register(
        client,
        email=email,
        password=password,
        display_name=display_name,
    )
    assert registered.status_code == 303
    logged_in = await _login(client, email=email, password=password)
    assert logged_in.status_code == 303
    dashboard = await client.get("/dashboard")
    assert dashboard.status_code == 200
    return _csrf_from_html(dashboard)


async def _create_company(
    client: httpx.AsyncClient,
    csrf_token: str,
    name: str,
    description: str = "",
) -> uuid.UUID:
    response = await client.post(
        "/companies",
        data={
            "csrf_token": csrf_token,
            "name": name,
            "description": description,
        },
    )
    assert response.status_code == 303
    location = response.headers["location"]
    return uuid.UUID(location.rsplit("/", 1)[1])


async def _invite(
    client: httpx.AsyncClient,
    csrf_token: str,
    company_id: uuid.UUID,
    role_id: uuid.UUID,
) -> str:
    response = await client.post(
        f"/companies/{company_id}/invitations",
        data={"csrf_token": csrf_token, "role_id": str(role_id)},
    )
    assert response.status_code == 303
    created_header = _header_cookie(response, CREATED_INVITATION_COOKIE_NAME)
    assert created_header is not None
    return _cookie_value(created_header)


async def _accept_invitation(
    client: httpx.AsyncClient,
    csrf_token: str,
    raw_token: str,
) -> httpx.Response:
    page = await client.get(f"/invitations/{raw_token}")
    assert page.status_code == 200
    return await client.post(
        "/invitations/accept",
        data={"csrf_token": csrf_token, "token": raw_token},
    )


async def _users(database_url: str, email: str | None = None) -> list[User]:
    async with _db_session(database_url) as db:
        statement = select(User)
        if email is not None:
            statement = statement.where(User.email == email)
        result = await db.execute(statement)
        return list(result.scalars().all())


async def _company(database_url: str, company_id: uuid.UUID) -> Company | None:
    async with _db_session(database_url) as db:
        return await db.get(Company, company_id)


async def _roles(database_url: str, company_id: uuid.UUID) -> list[CompanyRole]:
    async with _db_session(database_url) as db:
        result = await db.execute(select(CompanyRole).where(CompanyRole.company_id == company_id))
        return list(result.scalars().all())


async def _role_by_key(
    database_url: str,
    company_id: uuid.UUID,
    system_key: str,
) -> CompanyRole:
    roles = await _roles(database_url, company_id)
    for role in roles:
        if role.system_key == system_key:
            return role
    raise AssertionError(f"Роль {system_key} не найдена")


async def _permissions(database_url: str, role_id: uuid.UUID) -> set[str]:
    async with _db_session(database_url) as db:
        result = await db.execute(
            select(CompanyRolePermission.permission).where(CompanyRolePermission.role_id == role_id)
        )
        return set(result.scalars().all())


async def _members(database_url: str, company_id: uuid.UUID) -> list[CompanyMember]:
    async with _db_session(database_url) as db:
        result = await db.execute(
            select(CompanyMember).where(CompanyMember.company_id == company_id)
        )
        return list(result.scalars().all())


async def _invitations(
    database_url: str,
    company_id: uuid.UUID,
) -> list[CompanyInvitation]:
    async with _db_session(database_url) as db:
        result = await db.execute(
            select(CompanyInvitation).where(CompanyInvitation.company_id == company_id)
        )
        return list(result.scalars().all())


async def _count_sessions(database_url: str) -> int:
    async with _db_session(database_url) as db:
        result = await db.execute(text("SELECT count(*) FROM user_sessions"))
        return int(result.scalar_one())


async def _add_invited_member(
    inviter_client: httpx.AsyncClient,
    inviter_csrf: str,
    database_url: str,
    company_id: uuid.UUID,
    role_id: uuid.UUID,
    invitee_email: str,
    invitee_name: str = "",
) -> tuple[uuid.UUID, uuid.UUID]:
    raw_token = await _invite(inviter_client, inviter_csrf, company_id, role_id)
    async with _client() as invitee:
        invitee_csrf = await _signup_and_login(
            invitee,
            email=invitee_email,
            display_name=invitee_name,
        )
        accepted = await _accept_invitation(invitee, invitee_csrf, raw_token)
        assert accepted.status_code == 303
    user = (await _users(database_url, invitee_email))[0]
    member = next(
        member for member in await _members(database_url, company_id) if member.user_id == user.id
    )
    return user.id, member.id


def test_registration_display_name_and_profile_update(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as client:
            registered = await _register(
                client,
                email="anna@example.com",
                display_name="  Анна  ",
            )
            assert registered.status_code == 303
        user = (await _users(company_database, "anna@example.com"))[0]
        assert user.display_name == "Анна"

        async with _client() as client:
            logged_in = await _login(client, email="anna@example.com")
            assert logged_in.status_code == 303
            dashboard = await client.get("/dashboard")
            assert dashboard.status_code == 200
            assert "Анна" in dashboard.text
            csrf_token = _csrf_from_html(dashboard)

            updated = await client.post(
                "/dashboard/profile",
                data={"csrf_token": csrf_token, "display_name": "  Мария  "},
            )
            assert updated.status_code == 303
            assert updated.headers["location"] == "/dashboard?profile_updated=1"
            updated_dashboard = await client.get("/dashboard?profile_updated=1")
            assert "Мария" in updated_dashboard.text
            assert "Имя профиля обновлено" in updated_dashboard.text

            blank = await client.post(
                "/dashboard/profile",
                data={"csrf_token": csrf_token, "display_name": "   "},
            )
            assert blank.status_code == 400
            assert "Имя не может быть пустым" in blank.text
        user = (await _users(company_database, "anna@example.com"))[0]
        assert user.display_name == "Мария"

        async with _client() as client:
            bad_registration = await _register(
                client,
                email="blank@example.com",
                display_name="   ",
            )
            assert bad_registration.status_code == 400
            assert "Имя не может быть пустым" in bad_registration.text
            long_registration = await _register(
                client,
                email="long@example.com",
                display_name="Я" * 51,
            )
            assert long_registration.status_code == 400
            assert "50" in long_registration.text
        assert await _users(company_database, "blank@example.com") == []
        assert await _users(company_database, "long@example.com") == []

        async with _client() as client:
            no_name = await _register(client, email="noname@example.com")
            assert no_name.status_code == 303
        noname = (await _users(company_database, "noname@example.com"))[0]
        assert noname.display_name is None

    run_async(scenario())


def test_create_company_creates_owner_roles_and_membership(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as client:
            csrf_token = await _signup_and_login(
                client,
                email=OWNER_EMAIL,
                display_name=OWNER_NAME,
            )
            company_id = await _create_company(
                client,
                csrf_token,
                "  Моя компания  ",
                "  Описание компании  ",
            )
            company_page = await client.get(f"/companies/{company_id}")
            assert company_page.status_code == 200
            assert "Моя компания" in company_page.text
            assert "Описание компании" in company_page.text
            assert "Владелец" in company_page.text
            assert "Участники" in company_page.text
            assert "Роли и права" in company_page.text
            assert "Приглашения" in company_page.text

            second_id = await _create_company(
                client,
                csrf_token,
                "Моя компания",
            )
            assert second_id != company_id
            dashboard = await client.get("/dashboard")
            assert dashboard.status_code == 200
            assert dashboard.text.count("Моя компания") == 2

        owner = (await _users(company_database, OWNER_EMAIL))[0]
        company = await _company(company_database, company_id)
        assert company is not None
        assert company.owner_id == owner.id
        assert company.name == "Моя компания"
        assert company.description == "Описание компании"

        roles = await _roles(company_database, company_id)
        assert len(roles) == 5
        assert {role.system_key for role in roles} == set(STANDARD_ROLE_PERMISSIONS)
        for role in roles:
            assert role.name == STANDARD_ROLE_NAMES[role.system_key]
            assert await _permissions(company_database, role.id) == set(
                STANDARD_ROLE_PERMISSIONS[role.system_key]
            )
        assert await _permissions(
            company_database,
            (await _role_by_key(company_database, company_id, "owner")).id,
        ) == set(ALL_PERMISSIONS)
        assert await _permissions(
            company_database,
            (await _role_by_key(company_database, company_id, "admin")).id,
        ) == set(ALL_PERMISSIONS)

        members = await _members(company_database, company_id)
        assert len(members) == 1
        owner_role = await _role_by_key(company_database, company_id, "owner")
        assert members[0].user_id == owner.id
        assert members[0].role_id == owner_role.id
        assert len(await _roles(company_database, second_id)) == 5

    run_async(scenario())


def test_company_validation_and_edit_permissions(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            short = await owner.post(
                "/companies",
                data={"csrf_token": owner_csrf, "name": "A", "description": ""},
            )
            assert short.status_code == 400
            assert "не менее 2" in short.text
            long_name = await owner.post(
                "/companies",
                data={"csrf_token": owner_csrf, "name": "A" * 101, "description": ""},
            )
            assert long_name.status_code == 400
            long_description = await owner.post(
                "/companies",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Компания",
                    "description": "О" * 501,
                },
            )
            assert long_description.status_code == 400
            assert await _users(company_database) != []
            assert not await _company(company_database, uuid.uuid4())

            company_id = await _create_company(
                owner,
                owner_csrf,
                "Старое название",
                "Старое описание",
            )
            updated = await owner.post(
                f"/companies/{company_id}/settings",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Новое название",
                    "description": "Новое описание",
                },
            )
            assert updated.status_code == 303
            assert updated.headers["location"] == f"/companies/{company_id}?updated=1"

        company = await _company(company_database, company_id)
        assert company is not None
        assert company.name == "Новое название"
        assert company.description == "Новое описание"

        viewer_role = await _role_by_key(company_database, company_id, "viewer")
        async with _client() as owner_client:
            assert (await _login(owner_client, email=OWNER_EMAIL)).status_code == 303
            owner_csrf = _csrf_from_html(await owner_client.get("/dashboard"))
            raw_token = await _invite(
                owner_client,
                owner_csrf,
                company_id,
                viewer_role.id,
            )
            async with _client() as viewer:
                viewer_csrf = await _signup_and_login(viewer, email="viewer@example.com")
                accepted = await _accept_invitation(viewer, viewer_csrf, raw_token)
                assert accepted.status_code == 303
                forbidden = await viewer.post(
                    f"/companies/{company_id}/settings",
                    data={
                        "csrf_token": viewer_csrf,
                        "name": "Взлом",
                        "description": "",
                    },
                )
                assert forbidden.status_code == 403
        company = await _company(company_database, company_id)
        assert company is not None
        assert company.name == "Новое название"

    run_async(scenario())


def test_custom_roles_create_edit_protect_system_and_delete(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания ролей")

            new_page = await owner.get(f"/companies/{company_id}/roles/new")
            assert new_page.status_code == 200
            for group in PERMISSION_GROUPS:
                assert group.title in new_page.text
            assert "Просмотр компании" in new_page.text
            assert 'name="permissions"' in new_page.text

            created = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "  Редактор  ",
                    "permissions": ["company.view", "project.view"],
                },
            )
            assert created.status_code == 303
            assert created.headers["location"] == f"/companies/{company_id}?role_created=1"
            roles = await _roles(company_database, company_id)
            custom_role = next(role for role in roles if role.name == "Редактор")
            assert custom_role.system_key is None
            assert await _permissions(company_database, custom_role.id) == {
                "company.view",
                "project.view",
            }

            duplicate = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "РЕДАКТОР",
                    "permissions": ["company.view"],
                },
            )
            assert duplicate.status_code == 409
            unknown = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Неизвестная",
                    "permissions": ["unknown.permission"],
                },
            )
            assert unknown.status_code == 400
            assert "неизвестное разрешение" in unknown.text.lower()

            edit_page = await owner.get(f"/companies/{company_id}/roles/{custom_role.id}/edit")
            assert edit_page.status_code == 200
            assert "Редактор" in edit_page.text
            assert "Компания" in edit_page.text
            assert "Участники" in edit_page.text

            edited = await owner.post(
                f"/companies/{company_id}/roles/{custom_role.id}",
                data={
                    "csrf_token": owner_csrf,
                    "name": "  Наблюдатель проектов  ",
                    "permissions": ["company.view", "project.view", "task.view"],
                },
            )
            assert edited.status_code == 303
            assert edited.headers["location"] == f"/companies/{company_id}?role_updated=1"
            updated_roles = await _roles(company_database, company_id)
            renamed = next(role for role in updated_roles if role.id == custom_role.id)
            assert renamed.name == "Наблюдатель проектов"
            assert await _permissions(company_database, renamed.id) == {
                "company.view",
                "project.view",
                "task.view",
            }

            admin_role = await _role_by_key(company_database, company_id, "admin")
            owner_role = await _role_by_key(company_database, company_id, "owner")
            rename_system = await owner.post(
                f"/companies/{company_id}/roles/{admin_role.id}",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Другое имя",
                    "permissions": sorted(ALL_PERMISSIONS),
                },
            )
            assert rename_system.status_code == 400
            assert "Системную роль нельзя переименовать" in rename_system.text
            edit_owner_role = await owner.post(
                f"/companies/{company_id}/roles/{owner_role.id}",
                data={
                    "csrf_token": owner_csrf,
                    "permissions": ["company.view"],
                },
            )
            assert edit_owner_role.status_code == 400
            assert "Роль владельца нельзя изменять" in edit_owner_role.text
            delete_owner_role = await owner.post(
                f"/companies/{company_id}/roles/{owner_role.id}/delete",
                data={"csrf_token": owner_csrf},
            )
            assert delete_owner_role.status_code == 400
            assert "Системные роли нельзя удалять" in delete_owner_role.text
            delete_admin_role = await owner.post(
                f"/companies/{company_id}/roles/{admin_role.id}/delete",
                data={"csrf_token": owner_csrf},
            )
            assert delete_admin_role.status_code == 400

            assigned_raw = await _invite(
                owner,
                owner_csrf,
                company_id,
                renamed.id,
            )
            async with _client() as invitee:
                invitee_csrf = await _signup_and_login(
                    invitee,
                    email="member-role@example.com",
                )
                accepted = await _accept_invitation(invitee, invitee_csrf, assigned_raw)
                assert accepted.status_code == 303
            delete_assigned = await owner.post(
                f"/companies/{company_id}/roles/{renamed.id}/delete",
                data={"csrf_token": owner_csrf},
            )
            assert delete_assigned.status_code == 409
            assert "назначенную участникам" in delete_assigned.text

            unused = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Временная роль",
                    "permissions": ["company.view"],
                },
            )
            assert unused.status_code == 303
            unused_role = next(
                role
                for role in await _roles(company_database, company_id)
                if role.name == "Временная роль"
            )
            deleted = await owner.post(
                f"/companies/{company_id}/roles/{unused_role.id}/delete",
                data={"csrf_token": owner_csrf},
            )
            assert deleted.status_code == 303
            assert all(
                role.id != unused_role.id for role in await _roles(company_database, company_id)
            )

    run_async(scenario())


def test_role_with_active_invitation_cannot_be_deleted(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания")
            create = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Приглашаемая",
                    "permissions": ["company.view"],
                },
            )
            assert create.status_code == 303
            role = next(
                role
                for role in await _roles(company_database, company_id)
                if role.name == "Приглашаемая"
            )
            raw_token = await _invite(owner, owner_csrf, company_id, role.id)
            invitation = (await _invitations(company_database, company_id))[0]

            blocked = await owner.post(
                f"/companies/{company_id}/roles/{role.id}/delete",
                data={"csrf_token": owner_csrf},
            )
            assert blocked.status_code == 409
            assert "действующими приглашениями" in blocked.text

            revoked = await owner.post(
                f"/companies/{company_id}/invitations/{invitation.id}/revoke",
                data={"csrf_token": owner_csrf},
            )
            assert revoked.status_code == 303
            deleted = await owner.post(
                f"/companies/{company_id}/roles/{role.id}/delete",
                data={"csrf_token": owner_csrf},
            )
            assert deleted.status_code == 303
            assert all(item.id != role.id for item in await _roles(company_database, company_id))
            assert raw_token

    run_async(scenario())


def test_member_role_change_updates_access_and_owner_protected(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания")
            owner_user = (await _users(company_database, OWNER_EMAIL))[0]
            owner_member = next(
                member
                for member in await _members(company_database, company_id)
                if member.user_id == owner_user.id
            )
            owner_role = await _role_by_key(company_database, company_id, "owner")
            change_owner = await owner.post(
                f"/companies/{company_id}/members/{owner_member.id}/role",
                data={"csrf_token": owner_csrf, "role_id": str(owner_role.id)},
            )
            assert change_owner.status_code == 403
            remove_owner = await owner.post(
                f"/companies/{company_id}/members/{owner_member.id}/remove",
                data={"csrf_token": owner_csrf},
            )
            assert remove_owner.status_code == 403
            leave_owner = await owner.post(
                f"/companies/{company_id}/leave",
                data={"csrf_token": owner_csrf},
            )
            assert leave_owner.status_code == 400
            assert "не может покинуть компанию" in leave_owner.text

            create_editor = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Редактор настроек",
                    "permissions": [
                        "company.view",
                        "company.edit",
                        "member.view",
                    ],
                },
            )
            assert create_editor.status_code == 303
            editor_role = next(
                role
                for role in await _roles(company_database, company_id)
                if role.name == "Редактор настроек"
            )
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            user_b_id, member_b_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                viewer_role.id,
                "member-b@example.com",
                "Участник Б",
            )

        async with _client() as member_b:
            member_b_csrf = await _login(member_b, email="member-b@example.com")
            assert member_b_csrf.status_code == 303
            dashboard = await member_b.get("/dashboard")
            member_b_csrf = _csrf_from_html(dashboard)
            before = await member_b.post(
                f"/companies/{company_id}/settings",
                data={"csrf_token": member_b_csrf, "name": "Нельзя", "description": ""},
            )
            assert before.status_code == 403

            async with _client() as owner:
                await _login(owner, email=OWNER_EMAIL)
                owner_dash = await owner.get("/dashboard")
                owner_csrf = _csrf_from_html(owner_dash)
                changed = await owner.post(
                    f"/companies/{company_id}/members/{member_b_id}/role",
                    data={
                        "csrf_token": owner_csrf,
                        "role_id": str(editor_role.id),
                    },
                )
                assert changed.status_code == 303
            after = await member_b.post(
                f"/companies/{company_id}/settings",
                data={"csrf_token": member_b_csrf, "name": "Новое имя", "description": ""},
            )
            assert after.status_code == 303
        company = await _company(company_database, company_id)
        assert company is not None
        assert company.name == "Новое имя"
        members = await _members(company_database, company_id)
        member_b = next(member for member in members if member.user_id == user_b_id)
        assert member_b.role_id == editor_role.id

    run_async(scenario())


def test_leave_and_remove_member_revoke_invitations_and_preserve_account(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_one = await _create_company(owner, owner_csrf, "Первая")
            company_two = await _create_company(owner, owner_csrf, "Вторая")
            admin_role = await _role_by_key(company_database, company_one, "admin")
            viewer_role = await _role_by_key(company_database, company_one, "viewer")
            viewer_role_two = await _role_by_key(company_database, company_two, "viewer")
            user_b_id, member_one_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_one,
                admin_role.id,
                "member-b@example.com",
                "Участник Б",
            )

            async with _client() as member_b:
                await _login(member_b, email="member-b@example.com")
                dashboard = await member_b.get("/dashboard")
                member_b_csrf = _csrf_from_html(dashboard)
                created_invite = await member_b.post(
                    f"/companies/{company_one}/invitations",
                    data={
                        "csrf_token": member_b_csrf,
                        "role_id": str(viewer_role.id),
                    },
                )
                assert created_invite.status_code == 303

            invitations_before = await _invitations(company_database, company_one)
            invitations_by_b = [
                invitation
                for invitation in invitations_before
                if invitation.created_by == user_b_id
            ]
            assert invitations_by_b
            assert all(invitation.revoked_at is None for invitation in invitations_by_b)

            async with _client() as owner_client:
                await _login(owner_client, email=OWNER_EMAIL)
                owner_client_csrf = _csrf_from_html(await owner_client.get("/dashboard"))
                removed = await owner_client.post(
                    f"/companies/{company_one}/members/{member_one_id}/remove",
                    data={"csrf_token": owner_client_csrf},
                )
                assert removed.status_code == 303

            invitations_by_b_after = [
                invitation
                for invitation in await _invitations(company_database, company_one)
                if invitation.id in {item.id for item in invitations_by_b}
            ]
            assert all(invitation.revoked_at is not None for invitation in invitations_by_b_after)

            async with _client() as member_b:
                await _login(member_b, email="member-b@example.com")
                denied = await member_b.get(f"/companies/{company_one}")
                assert denied.status_code in {403, 404}
                own_account = await member_b.get("/api/v1/users/me")
                assert own_account.status_code == 200
                assert (await member_b.get("/dashboard")).status_code == 200

            raw_two = await _invite(
                owner,
                owner_csrf,
                company_two,
                viewer_role_two.id,
            )
            async with _client() as member_b:
                await _login(member_b, email="member-b@example.com")
                dash_b = await member_b.get("/dashboard")
                member_b_csrf = _csrf_from_html(dash_b)
                accepted_two = await _accept_invitation(member_b, member_b_csrf, raw_two)
                assert accepted_two.status_code == 303
                left = await member_b.post(
                    f"/companies/{company_two}/leave",
                    data={"csrf_token": member_b_csrf},
                )
                assert left.status_code == 303
                assert left.headers["location"] == "/dashboard?left_company=1"
                assert (await member_b.get(f"/companies/{company_two}")).status_code in {
                    403,
                    404,
                }
                assert (await member_b.get("/api/v1/users/me")).status_code == 200
        assert (
            any(
                member.user_id == user_b_id
                for member in await _members(company_database, company_one)
            )
            is False
        )
        assert all(
            member.user_id != user_b_id for member in await _members(company_database, company_two)
        )

    run_async(scenario())


def test_transfer_ownership_and_owner_only_actions(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Передача")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            user_b_id, member_b_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                viewer_role.id,
                "member-b@example.com",
                "Новый владелец",
            )
            owner_user = (await _users(company_database, OWNER_EMAIL))[0]
            owner_member = next(
                member
                for member in await _members(company_database, company_id)
                if member.user_id == owner_user.id
            )
            assert owner_member.id
            wrong_password = await owner.post(
                f"/companies/{company_id}/transfer",
                data={
                    "csrf_token": owner_csrf,
                    "member_id": str(member_b_id),
                    "password": "Неверный пароль 12345",
                    "confirm": "1",
                },
            )
            assert wrong_password.status_code == 400
            no_confirm = await owner.post(
                f"/companies/{company_id}/transfer",
                data={
                    "csrf_token": owner_csrf,
                    "member_id": str(member_b_id),
                    "password": PASSWORD,
                },
            )
            assert no_confirm.status_code == 400
            self_transfer = await owner.post(
                f"/companies/{company_id}/transfer",
                data={
                    "csrf_token": owner_csrf,
                    "member_id": str(owner_member.id),
                    "password": PASSWORD,
                    "confirm": "1",
                },
            )
            assert self_transfer.status_code == 400
            company = await _company(company_database, company_id)
            assert company is not None and company.owner_id == owner_user.id

        async with _client() as member_b:
            await _login(member_b, email="member-b@example.com")
            member_b_csrf = _csrf_from_html(await member_b.get("/dashboard"))
            not_owner = await member_b.post(
                f"/companies/{company_id}/transfer",
                data={
                    "csrf_token": member_b_csrf,
                    "member_id": str(member_b_id),
                    "password": PASSWORD,
                    "confirm": "1",
                },
            )
            assert not_owner.status_code == 403

        async with _client() as owner:
            await _login(owner, email=OWNER_EMAIL)
            owner_csrf = _csrf_from_html(await owner.get("/dashboard"))
            transferred = await owner.post(
                f"/companies/{company_id}/transfer",
                data={
                    "csrf_token": owner_csrf,
                    "member_id": str(member_b_id),
                    "password": PASSWORD,
                    "confirm": "1",
                },
            )
            assert transferred.status_code == 303
            assert (
                transferred.headers["location"]
                == f"/companies/{company_id}?ownership_transferred=1"
            )
            no_longer_owner = await owner.post(
                f"/companies/{company_id}/delete",
                data={
                    "csrf_token": owner_csrf,
                    "confirm_name": "Передача",
                    "password": PASSWORD,
                    "confirm": "1",
                },
            )
            assert no_longer_owner.status_code == 403

        company = await _company(company_database, company_id)
        assert company is not None
        assert company.owner_id == user_b_id
        owner_role = await _role_by_key(company_database, company_id, "owner")
        admin_role = await _role_by_key(company_database, company_id, "admin")
        members = {
            member.user_id: member for member in await _members(company_database, company_id)
        }
        assert members[user_b_id].role_id == owner_role.id
        assert members[owner_user.id].role_id == admin_role.id
        assert sum(1 for member in members.values() if member.role_id == owner_role.id) == 1

        async with _client() as member_b:
            await _login(member_b, email="member-b@example.com")
            page = await member_b.get(f"/companies/{company_id}")
            assert page.status_code == 200
            assert "Передача владения" not in page.text
            assert "Удаление компании" not in page.text
            settings_page = await member_b.get(f"/companies/{company_id}?section=settings")
            assert settings_page.status_code == 200
            assert "Передача владения" in settings_page.text
            assert "Удаление компании" in settings_page.text

    run_async(scenario())


def test_delete_company_requires_owner_confirmations_and_is_isolated(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_one = await _create_company(owner, owner_csrf, "Удаляемая")
            company_two = await _create_company(owner, owner_csrf, "Остающаяся")
            viewer_role = await _role_by_key(company_database, company_one, "viewer")
            owner_user = (await _users(company_database, OWNER_EMAIL))[0]
            await _invite(owner, owner_csrf, company_one, viewer_role.id)
            user_b_id, _ = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_one,
                viewer_role.id,
                "member-b@example.com",
                "Участник Б",
            )
            wrong_name = await owner.post(
                f"/companies/{company_one}/delete",
                data={
                    "csrf_token": owner_csrf,
                    "confirm_name": "Неверно",
                    "password": PASSWORD,
                    "confirm": "1",
                },
            )
            assert wrong_name.status_code == 400
            wrong_password = await owner.post(
                f"/companies/{company_one}/delete",
                data={
                    "csrf_token": owner_csrf,
                    "confirm_name": "Удаляемая",
                    "password": "Неверный пароль 12345",
                    "confirm": "1",
                },
            )
            assert wrong_password.status_code == 400
            no_confirm = await owner.post(
                f"/companies/{company_one}/delete",
                data={
                    "csrf_token": owner_csrf,
                    "confirm_name": "Удаляемая",
                    "password": PASSWORD,
                },
            )
            assert no_confirm.status_code == 400
            assert await _company(company_database, company_one) is not None

        async with _client() as member_b:
            await _login(member_b, email="member-b@example.com")
            member_b_csrf = _csrf_from_html(await member_b.get("/dashboard"))
            denied = await member_b.post(
                f"/companies/{company_one}/delete",
                data={
                    "csrf_token": member_b_csrf,
                    "confirm_name": "Удаляемая",
                    "password": PASSWORD,
                    "confirm": "1",
                },
            )
            assert denied.status_code == 403

        async with _client() as owner:
            await _login(owner, email=OWNER_EMAIL)
            owner_csrf = _csrf_from_html(await owner.get("/dashboard"))
            deleted = await owner.post(
                f"/companies/{company_one}/delete",
                data={
                    "csrf_token": owner_csrf,
                    "confirm_name": "Удаляемая",
                    "password": PASSWORD,
                    "confirm": "1",
                },
            )
            assert deleted.status_code == 303
            assert deleted.headers["location"] == "/dashboard?company_deleted=1"

        assert await _company(company_database, company_one) is None
        assert await _roles(company_database, company_one) == []
        assert await _members(company_database, company_one) == []
        assert await _invitations(company_database, company_one) == []
        remaining = await _company(company_database, company_two)
        assert remaining is not None
        assert remaining.owner_id == owner_user.id
        assert len(await _roles(company_database, company_two)) == 5
        other_user = await _users(company_database, "member-b@example.com")
        assert other_user and other_user[0].id == user_b_id

        async with _client() as member_b:
            await _login(member_b, email="member-b@example.com")
            assert (await member_b.get("/api/v1/users/me")).status_code == 200
            assert (await member_b.get("/dashboard")).status_code == 200

    run_async(scenario())


def test_invitation_creation_link_guest_page_and_db_hash(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(
                owner,
                email=OWNER_EMAIL,
                display_name=OWNER_NAME,
            )
            company_id = await _create_company(owner, owner_csrf, "Компания приглашений")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            response = await owner.post(
                f"/companies/{company_id}/invitations",
                data={"csrf_token": owner_csrf, "role_id": str(viewer_role.id)},
            )
            assert response.status_code == 303
            assert response.headers["location"] == f"/companies/{company_id}?invitation_created=1"
            created_header = _header_cookie(response, CREATED_INVITATION_COOKIE_NAME)
            assert created_header is not None
            raw_token = _cookie_value(created_header)
            assert len(raw_token) >= 43

            page = await owner.get(response.headers["location"])
            assert page.status_code == 200
            assert "Ссылка-приглашение создана" in page.text
            assert f"/invitations/{raw_token}" in page.text
            assert "Наблюдатель" in page.text
            assert "активно" in page.text
            deleted_header = _header_cookie(page, CREATED_INVITATION_COOKIE_NAME)
            assert deleted_header is not None
            assert "max-age=0" in deleted_header.lower()

            second_page = await owner.get(f"/companies/{company_id}")
            assert second_page.status_code == 200
            assert raw_token not in second_page.text

        invitations = await _invitations(company_database, company_id)
        assert len(invitations) == 1
        invitation = invitations[0]
        assert invitation.role_id == viewer_role.id
        assert invitation.token_hash == hashlib.sha256(raw_token.encode()).hexdigest()
        assert invitation.token_hash != raw_token
        assert raw_token not in invitation.token_hash
        assert invitation.expires_at - invitation.created_at == timedelta(hours=24)
        assert invitation.used_at is None
        assert invitation.revoked_at is None
        assert invitation.accepted_by is None
        owner_user = (await _users(company_database, OWNER_EMAIL))[0]
        assert invitation.created_by == owner_user.id

        async with _client() as guest:
            invite_page = await guest.get(f"/invitations/{raw_token}")
            assert invite_page.status_code == 200
            assert "Компания приглашений" in invite_page.text
            assert "Наблюдатель" in invite_page.text
            assert "Войти" in invite_page.text
            assert "Зарегистрироваться" in invite_page.text
            assert invite_page.headers["referrer-policy"] == "no-referrer"
            assert invite_page.headers["cache-control"] == "no-store"
            invite_cookie = _header_cookie(invite_page, INVITATION_COOKIE_NAME)
            assert invite_cookie is not None
            assert _cookie_value(invite_cookie) == raw_token

            invalid = await guest.get("/invitations/not-a-valid-token")
            assert invalid.status_code == 404
            assert "Приглашение не найдено" in invalid.text
        assert len(await _members(company_database, company_id)) == 1

    run_async(scenario())


def test_invitation_login_redirect_csrf_and_single_use(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания B")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            raw_token = await _invite(owner, owner_csrf, company_id, viewer_role.id)

        async with _client() as invitee:
            invite_page = await invitee.get(f"/invitations/{raw_token}")
            assert invite_page.status_code == 200
            registered = await _register(
                invitee,
                email="invitee@example.com",
                display_name="Приглашённый",
            )
            assert registered.status_code == 303
            login_page = await invitee.get("/login?registered=1")
            assert login_page.status_code == 200
            assert "После входа вы сможете принять приглашение" in login_page.text
            login_csrf = _csrf_from_html(login_page)
            logged_in = await invitee.post(
                "/login",
                data={
                    "csrf_token": login_csrf,
                    "email": "invitee@example.com",
                    "password": PASSWORD,
                },
            )
            assert logged_in.status_code == 303
            assert logged_in.headers["location"] == "/invitations/accept"
            accept_page = await invitee.get("/invitations/accept")
            assert accept_page.status_code == 200
            assert "Компания B" in accept_page.text
            assert "Наблюдатель" in accept_page.text
            assert 'action="/invitations/accept"' in accept_page.text
            invitee_csrf = _csrf_from_html(accept_page)

            no_csrf = await invitee.post(
                "/invitations/accept",
                data={"token": raw_token},
            )
            assert no_csrf.status_code == 403
            assert len(await _members(company_database, company_id)) == 1

            bad_token = await invitee.post(
                "/invitations/accept",
                data={"csrf_token": invitee_csrf, "token": "wrong-token"},
            )
            assert bad_token.status_code == 404

            accepted = await invitee.post(
                "/invitations/accept",
                data={"csrf_token": invitee_csrf, "token": raw_token},
            )
            assert accepted.status_code == 303
            assert accepted.headers["location"] == f"/companies/{company_id}?joined=1"
            cleared_cookie = _header_cookie(accepted, INVITATION_COOKIE_NAME)
            assert cleared_cookie is not None
            assert "max-age=0" in cleared_cookie.lower()

        invitee_user = (await _users(company_database, "invitee@example.com"))[0]
        assert invitee_user.display_name == "Приглашённый"
        members = await _members(company_database, company_id)
        assert len(members) == 2
        invitee_member = next(member for member in members if member.user_id == invitee_user.id)
        assert invitee_member.role_id == viewer_role.id
        invitation = (await _invitations(company_database, company_id))[0]
        assert invitation.used_at is not None
        assert invitation.accepted_by == invitee_user.id
        assert invitation.revoked_at is None

        async with _client() as other:
            used_page = await other.get(f"/invitations/{raw_token}")
            assert used_page.status_code == 400
            assert "уже использовано" in used_page.text

        async with _client() as invitee:
            await _login(invitee, email="invitee@example.com")
            dashboard = await invitee.get("/dashboard")
            assert dashboard.status_code == 200
            assert "Компания B" in dashboard.text
            assert "Наблюдатель" in dashboard.text
            assert (await invitee.get(f"/companies/{company_id}")).status_code == 200

    run_async(scenario())


def test_invitation_already_member_is_not_consumed(company_database: str, run_async) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            manager_role = await _role_by_key(company_database, company_id, "manager")
            user_b_id, _ = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                viewer_role.id,
                "member-b@example.com",
                "Участник Б",
            )
            raw_second = await _invite(owner, owner_csrf, company_id, manager_role.id)

        async with _client() as member_b:
            await _login(member_b, email="member-b@example.com")
            member_b_csrf = _csrf_from_html(await member_b.get("/dashboard"))
            invite_page = await member_b.get(f"/invitations/{raw_second}")
            assert invite_page.status_code == 200
            assert "Вы уже состоите в этой компании" in invite_page.text
            attempt = await member_b.post(
                "/invitations/accept",
                data={"csrf_token": member_b_csrf, "token": raw_second},
            )
            assert attempt.status_code == 409
            assert "уже состоите" in attempt.text
        invitations = await _invitations(company_database, company_id)
        second = next(
            invitation
            for invitation in invitations
            if invitation.token_hash == hashlib.sha256(raw_second.encode()).hexdigest()
        )
        assert second.used_at is None
        assert second.accepted_by is None
        member = next(
            member
            for member in await _members(company_database, company_id)
            if member.user_id == user_b_id
        )
        assert member.role_id == viewer_role.id

    run_async(scenario())


def test_invitation_expired_revoked_and_invalid_tokens(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            revoked_token = await _invite(owner, owner_csrf, company_id, viewer_role.id)
            expired_token = await _invite(owner, owner_csrf, company_id, viewer_role.id)
            invitations = await _invitations(company_database, company_id)
            revoked_invitation = next(
                invitation
                for invitation in invitations
                if invitation.token_hash == hashlib.sha256(revoked_token.encode()).hexdigest()
            )
            revoked = await owner.post(
                f"/companies/{company_id}/invitations/{revoked_invitation.id}/revoke",
                data={"csrf_token": owner_csrf},
            )
            assert revoked.status_code == 303
            assert revoked.headers["location"] == f"/companies/{company_id}?invitation_revoked=1"
            second_revoke = await owner.post(
                f"/companies/{company_id}/invitations/{revoked_invitation.id}/revoke",
                data={"csrf_token": owner_csrf},
            )
            assert second_revoke.status_code == 400

        async with _client() as guest:
            revoked_page = await guest.get(f"/invitations/{revoked_token}")
            assert revoked_page.status_code == 400
            assert "отозвано" in revoked_page.text
            assert "Компания" not in revoked_page.text or "Не удалось" in revoked_page.text

        expired_invitation = next(
            invitation
            for invitation in await _invitations(company_database, company_id)
            if invitation.token_hash == hashlib.sha256(expired_token.encode()).hexdigest()
        )
        async with _db_session(company_database) as db:
            invitation = await db.get(CompanyInvitation, expired_invitation.id)
            assert invitation is not None
            invitation.expires_at = datetime.now(UTC) - timedelta(minutes=1)
            await db.commit()

        async with _client() as guest:
            expired_page = await guest.get(f"/invitations/{expired_token}")
            assert expired_page.status_code == 400
            assert "истёк" in expired_page.text
            invalid_page = await guest.get("/invitations/unknown-token")
            assert invalid_page.status_code == 404
        assert len(await _members(company_database, company_id)) == 1

    run_async(scenario())


def test_invitation_rechecks_inviter_permissions_and_role_authority(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания контроля")
            admin_role = await _role_by_key(company_database, company_id, "admin")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            employee_role = await _role_by_key(company_database, company_id, "employee")
            _, admin_member_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                admin_role.id,
                "admin@example.com",
                "Администратор",
            )

        async with _client() as admin:
            await _login(admin, email="admin@example.com")
            admin_csrf = _csrf_from_html(await admin.get("/dashboard"))
            viewer_invite_response = await admin.post(
                f"/companies/{company_id}/invitations",
                data={
                    "csrf_token": admin_csrf,
                    "role_id": str(viewer_role.id),
                },
            )
            assert viewer_invite_response.status_code == 303
            viewer_invite = _cookie_value(
                _header_cookie(
                    viewer_invite_response,
                    CREATED_INVITATION_COOKIE_NAME,
                )
            )
            invite_after_role_change = await admin.post(
                f"/companies/{company_id}/invitations",
                data={
                    "csrf_token": admin_csrf,
                    "role_id": str(employee_role.id),
                },
            )
            assert invite_after_role_change.status_code == 303
            employee_token = _cookie_value(
                _header_cookie(
                    invite_after_role_change,
                    CREATED_INVITATION_COOKIE_NAME,
                )
            )

        async with _client() as owner:
            await _login(owner, email=OWNER_EMAIL)
            owner_csrf = _csrf_from_html(await owner.get("/dashboard"))
            edit_viewer = await owner.post(
                f"/companies/{company_id}/roles/{viewer_role.id}",
                data={
                    "csrf_token": owner_csrf,
                    "permissions": sorted(ALL_PERMISSIONS),
                },
            )
            assert edit_viewer.status_code == 303

        async with _client() as candidate:
            candidate_csrf = await _signup_and_login(candidate, email="candidate@example.com")
            failed_role_authority = await _accept_invitation(
                candidate,
                candidate_csrf,
                viewer_invite,
            )
            assert failed_role_authority.status_code == 400
            assert "роль недоступна пригласившему" in failed_role_authority.text
            assert len(await _members(company_database, company_id)) == 2

        async with _client() as owner:
            await _login(owner, email=OWNER_EMAIL)
            owner_csrf = _csrf_from_html(await owner.get("/dashboard"))
            demote_admin = await owner.post(
                f"/companies/{company_id}/members/{admin_member_id}/role",
                data={"csrf_token": owner_csrf, "role_id": str(employee_role.id)},
            )
            assert demote_admin.status_code == 303

        async with _client() as candidate:
            await _login(candidate, email="candidate@example.com")
            candidate_csrf = _csrf_from_html(await candidate.get("/dashboard"))
            failed_inviter = await _accept_invitation(
                candidate,
                candidate_csrf,
                employee_token,
            )
            assert failed_inviter.status_code == 400
            assert "пригласившего" in failed_inviter.text
        assert len(await _members(company_database, company_id)) == 2
        invitations = await _invitations(company_database, company_id)
        failed_hashes = {
            hashlib.sha256(viewer_invite.encode()).hexdigest(),
            hashlib.sha256(employee_token.encode()).hexdigest(),
        }
        failed_invitations = [
            invitation for invitation in invitations if invitation.token_hash in failed_hashes
        ]
        assert len(failed_invitations) == 2
        assert all(invitation.used_at is None for invitation in failed_invitations)

    run_async(scenario())


def test_invitation_concurrent_acceptance_is_atomic(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания гонки")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            raw_token = await _invite(owner, owner_csrf, company_id, viewer_role.id)

        async with _client() as first, _client() as second:
            first_csrf = await _signup_and_login(
                first,
                email="race-one@example.com",
            )
            second_csrf = await _signup_and_login(
                second,
                email="race-two@example.com",
            )
            first_response, second_response = await asyncio.gather(
                first.post(
                    "/invitations/accept",
                    data={"csrf_token": first_csrf, "token": raw_token},
                ),
                second.post(
                    "/invitations/accept",
                    data={"csrf_token": second_csrf, "token": raw_token},
                ),
            )
        statuses = sorted([first_response.status_code, second_response.status_code])
        assert statuses in ([303, 400], [303, 409])
        user_by_email = {user.email: user.id for user in await _users(company_database)}
        members = await _members(company_database, company_id)
        assert len(members) == 2
        added_member = next(member for member in members if member.role_id == viewer_role.id)
        assert added_member.user_id in {
            user_by_email["race-one@example.com"],
            user_by_email["race-two@example.com"],
        }
        invitation = (await _invitations(company_database, company_id))[0]
        assert invitation.used_at is not None
        assert invitation.accepted_by == added_member.user_id

    run_async(scenario())


def test_invitation_tokens_are_redacted_in_access_logs() -> None:
    import logging

    from app.core.logging import InvitationTokenRedactionFilter

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:5000", "GET", "/invitations/secret-token-value", "1.1", 200),
        exc_info=None,
    )
    result = InvitationTokenRedactionFilter().filter(record)
    assert result is True
    rendered = repr(record.args)
    assert "secret-token-value" not in rendered
    assert "/invitations/[redacted]" in rendered

    message_record = logging.LogRecord(
        name="app",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Открыта ссылка /invitations/another-secret-token",
        args=(),
        exc_info=None,
    )
    InvitationTokenRedactionFilter().filter(message_record)
    assert "another-secret-token" not in message_record.msg
    assert "/invitations/[redacted]" in message_record.msg


def test_admin_limits_and_role_management(company_database: str, run_async) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания админов")
            admin_role = await _role_by_key(company_database, company_id, "admin")
            manager_role = await _role_by_key(company_database, company_id, "manager")
            employee_role = await _role_by_key(company_database, company_id, "employee")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            _, admin_b_member_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                admin_role.id,
                "admin-b@example.com",
                "Админ Б",
            )
            _, admin_c_member_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                admin_role.id,
                "admin-c@example.com",
                "Админ Ц",
            )
            _, manager_member_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                manager_role.id,
                "manager@example.com",
                "Менеджер",
            )
            create_equal_custom = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Равный администратору",
                    "permissions": sorted(ALL_PERMISSIONS),
                },
            )
            assert create_equal_custom.status_code == 303
            equal_custom_role = next(
                role
                for role in await _roles(company_database, company_id)
                if role.name == "Равный администратору"
            )
            owner_user = (await _users(company_database, OWNER_EMAIL))[0]
            owner_member = next(
                member
                for member in await _members(company_database, company_id)
                if member.user_id == owner_user.id
            )

        async with _client() as admin_b:
            await _login(admin_b, email="admin-b@example.com")
            admin_csrf = _csrf_from_html(await admin_b.get("/dashboard"))
            create_subset = await admin_b.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": admin_csrf,
                    "name": "Наблюдатель проекта",
                    "permissions": ["company.view", "project.view"],
                },
            )
            assert create_subset.status_code == 303
            create_equal = await admin_b.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": admin_csrf,
                    "name": "Почти администратор",
                    "permissions": sorted(ALL_PERMISSIONS),
                },
            )
            assert create_equal.status_code == 403
            assert "равнозначна" in create_equal.text

            change_equal_admin = await admin_b.post(
                f"/companies/{company_id}/members/{admin_c_member_id}/role",
                data={"csrf_token": admin_csrf, "role_id": str(viewer_role.id)},
            )
            assert change_equal_admin.status_code == 403
            remove_equal_admin = await admin_b.post(
                f"/companies/{company_id}/members/{admin_c_member_id}/remove",
                data={"csrf_token": admin_csrf},
            )
            assert remove_equal_admin.status_code == 403
            change_owner = await admin_b.post(
                f"/companies/{company_id}/members/{owner_member.id}/role",
                data={"csrf_token": admin_csrf, "role_id": str(viewer_role.id)},
            )
            assert change_owner.status_code == 403
            change_self = await admin_b.post(
                f"/companies/{company_id}/members/{admin_b_member_id}/role",
                data={"csrf_token": admin_csrf, "role_id": str(viewer_role.id)},
            )
            assert change_self.status_code == 403

            edit_own_role = await admin_b.post(
                f"/companies/{company_id}/roles/{admin_role.id}",
                data={
                    "csrf_token": admin_csrf,
                    "permissions": ["company.view", "member.view"],
                },
            )
            assert edit_own_role.status_code == 403
            assert "собственную роль" in edit_own_role.text

            delete_system = await admin_b.post(
                f"/companies/{company_id}/roles/{manager_role.id}/delete",
                data={"csrf_token": admin_csrf},
            )
            assert delete_system.status_code == 400

            edit_manager = await admin_b.post(
                f"/companies/{company_id}/roles/{manager_role.id}",
                data={
                    "csrf_token": admin_csrf,
                    "permissions": sorted(
                        set(STANDARD_ROLE_PERMISSIONS["manager"]) | {"company.edit"}
                    ),
                },
            )
            assert edit_manager.status_code == 303
            assert "company.edit" in await _permissions(company_database, manager_role.id)

            edit_manager_equal = await admin_b.post(
                f"/companies/{company_id}/roles/{manager_role.id}",
                data={
                    "csrf_token": admin_csrf,
                    "permissions": sorted(ALL_PERMISSIONS),
                },
            )
            assert edit_manager_equal.status_code == 403
            assert "равнозначна" in edit_manager_equal.text
            assert await _permissions(company_database, manager_role.id) == set(
                STANDARD_ROLE_PERMISSIONS["manager"]
            ) | {"company.edit"}

            edit_equal_custom = await admin_b.post(
                f"/companies/{company_id}/roles/{equal_custom_role.id}",
                data={
                    "csrf_token": admin_csrf,
                    "permissions": ["company.view"],
                },
            )
            assert edit_equal_custom.status_code == 403
            delete_equal_custom = await admin_b.post(
                f"/companies/{company_id}/roles/{equal_custom_role.id}/delete",
                data={"csrf_token": admin_csrf},
            )
            assert delete_equal_custom.status_code == 403
            assert await _permissions(company_database, equal_custom_role.id) == set(
                ALL_PERMISSIONS
            )

            demote_manager = await admin_b.post(
                f"/companies/{company_id}/members/{manager_member_id}/role",
                data={"csrf_token": admin_csrf, "role_id": str(employee_role.id)},
            )
            assert demote_manager.status_code == 303

        members = {member.id: member for member in await _members(company_database, company_id)}
        assert members[manager_member_id].role_id == employee_role.id
        assert members[admin_c_member_id].role_id == admin_role.id

    run_async(scenario())


def test_custom_role_actor_cannot_escalate_or_manage_superior_roles(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания ролей")
            manager_role = await _role_by_key(company_database, company_id, "manager")
            create_manager_role = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Управляющий ролями",
                    "permissions": [
                        "company.view",
                        "member.view",
                        "role.view",
                        "role.create",
                        "role.edit",
                    ],
                },
            )
            assert create_manager_role.status_code == 303
            limited_role = next(
                role
                for role in await _roles(company_database, company_id)
                if role.name == "Управляющий ролями"
            )
            foreign_role = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Чужая роль",
                    "permissions": ["company.view", "company.edit"],
                },
            )
            assert foreign_role.status_code == 303
            beyond_role = next(
                role
                for role in await _roles(company_database, company_id)
                if role.name == "Чужая роль"
            )
            raw_token = await _invite(owner, owner_csrf, company_id, limited_role.id)

            async with _client() as limited_user:
                await _register(limited_user, email="limited@example.com")
                await _login(limited_user, email="limited@example.com")
                dashboard = await limited_user.get("/dashboard")
                limited_csrf = _csrf_from_html(dashboard)
                accept_page = await limited_user.get(f"/invitations/{raw_token}")
                assert accept_page.status_code == 200
                accepted = await limited_user.post(
                    "/invitations/accept",
                    data={"csrf_token": limited_csrf, "token": raw_token},
                )
                assert accepted.status_code == 303

            async with _client() as limited_user:
                await _login(limited_user, email="limited@example.com")
                limited_csrf = _csrf_from_html(await limited_user.get("/dashboard"))
                grant_missing = await limited_user.post(
                    f"/companies/{company_id}/roles",
                    data={
                        "csrf_token": limited_csrf,
                        "name": "С правом редактирования",
                        "permissions": ["company.view", "company.edit"],
                    },
                )
                assert grant_missing.status_code == 403
                assert "которых нет у вас" in grant_missing.text
                equal_own = await limited_user.post(
                    f"/companies/{company_id}/roles",
                    data={
                        "csrf_token": limited_csrf,
                        "name": "Равная моей",
                        "permissions": sorted(
                            {
                                "company.view",
                                "member.view",
                                "role.view",
                                "role.create",
                                "role.edit",
                            }
                        ),
                    },
                )
                assert equal_own.status_code == 403
                assert "равнозначна" in equal_own.text
                allowed = await limited_user.post(
                    f"/companies/{company_id}/roles",
                    data={
                        "csrf_token": limited_csrf,
                        "name": "Младшая роль",
                        "permissions": ["company.view", "role.view"],
                    },
                )
                assert allowed.status_code == 303
                edit_own = await limited_user.post(
                    f"/companies/{company_id}/roles/{limited_role.id}",
                    data={
                        "csrf_token": limited_csrf,
                        "name": "Управляющий ролями",
                        "permissions": ["company.view", "role.view"],
                    },
                )
                assert edit_own.status_code == 403
                edit_superior = await limited_user.post(
                    f"/companies/{company_id}/roles/{manager_role.id}",
                    data={
                        "csrf_token": limited_csrf,
                        "permissions": ["company.view"],
                    },
                )
                assert edit_superior.status_code == 403
                edit_foreign = await limited_user.post(
                    f"/companies/{company_id}/roles/{beyond_role.id}",
                    data={
                        "csrf_token": limited_csrf,
                        "permissions": ["company.view"],
                    },
                )
                assert edit_foreign.status_code == 403
                delete_without_permission = await limited_user.post(
                    f"/companies/{company_id}/roles/{beyond_role.id}/delete",
                    data={"csrf_token": limited_csrf},
                )
                assert delete_without_permission.status_code == 403

    run_async(scenario())


def test_manager_employee_and_viewer_default_permissions(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания уровней")
            manager_role = await _role_by_key(company_database, company_id, "manager")
            employee_role = await _role_by_key(company_database, company_id, "employee")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                manager_role.id,
                "manager-level@example.com",
                "Менеджер",
            )
            await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                employee_role.id,
                "employee-level@example.com",
                "Сотрудник",
            )
            await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                viewer_role.id,
                "viewer-level@example.com",
                "Наблюдатель",
            )

        async with _client() as manager:
            await _login(manager, email="manager-level@example.com")
            manager_csrf = _csrf_from_html(await manager.get("/dashboard"))
            page = await manager.get(f"/companies/{company_id}")
            assert page.status_code == 200
            assert "Участники" in page.text
            assert "Настройки компании" not in page.text
            assert "Приглашения" not in page.text
            assert "Роли и права" not in page.text
            for path, data in (
                (
                    f"/companies/{company_id}/settings",
                    {"csrf_token": manager_csrf, "name": "Нельзя", "description": ""},
                ),
                (
                    f"/companies/{company_id}/roles",
                    {"csrf_token": manager_csrf, "name": "Нельзя"},
                ),
                (
                    f"/companies/{company_id}/invitations",
                    {"csrf_token": manager_csrf, "role_id": str(viewer_role.id)},
                ),
            ):
                denied = await manager.post(path, data=data)
                assert denied.status_code == 403

        async with _client() as employee:
            await _login(employee, email="employee-level@example.com")
            page = await employee.get(f"/companies/{company_id}")
            assert page.status_code == 200
            assert "Участники" not in page.text
            assert "Настройки компании" not in page.text
            assert "Выйти из компании" in page.text

        async with _client() as viewer:
            await _login(viewer, email="viewer-level@example.com")
            page = await viewer.get(f"/companies/{company_id}")
            assert page.status_code == 200
            assert "Настройки компании" not in page.text
            assert "Участники" not in page.text
            settings_csrf = _csrf_from_html(page)
            denied = await viewer.post(
                f"/companies/{company_id}/settings",
                data={"csrf_token": settings_csrf, "name": "Нельзя", "description": ""},
            )
            assert denied.status_code == 403

    run_async(scenario())


def test_company_isolation_and_cross_company_ids(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner_a:
            csrf_a = await _signup_and_login(
                owner_a,
                email="owner-a@example.com",
                display_name="Владелец А",
            )
            company_a = await _create_company(owner_a, csrf_a, "Компания А")
            viewer_a = await _role_by_key(company_database, company_a, "viewer")
            _, member_b_in_a = await _add_invited_member(
                owner_a,
                csrf_a,
                company_database,
                company_a,
                viewer_a.id,
                "member-b-in-a@example.com",
                "Участник Б",
            )
            raw_invite_a = await _invite(owner_a, csrf_a, company_a, viewer_a.id)

        async with _client() as owner_c:
            csrf_c = await _signup_and_login(
                owner_c,
                email="owner-c@example.com",
                display_name="Владелец Ц",
            )
            company_b = await _create_company(owner_c, csrf_c, "Компания Б")
            admin_b = await _role_by_key(company_database, company_b, "admin")
            viewer_b = await _role_by_key(company_database, company_b, "viewer")
            owner_c_user = (await _users(company_database, "owner-c@example.com"))[0]
            owner_c_member = next(
                member
                for member in await _members(company_database, company_b)
                if member.user_id == owner_c_user.id
            )
            invite_b_token = await _invite(
                owner_c,
                csrf_c,
                company_b,
                viewer_b.id,
            )
            invitation_b = (await _invitations(company_database, company_b))[0]

        async with _client() as owner_a:
            await _login(owner_a, email="owner-a@example.com")
            csrf_a = _csrf_from_html(await owner_a.get("/dashboard"))
            forbidden_gets = (
                f"/companies/{company_b}",
                f"/companies/{company_b}/roles/new",
                f"/companies/{company_b}/roles/{admin_b.id}/edit",
            )
            for path in forbidden_gets:
                response = await owner_a.get(path)
                assert response.status_code == 404
                assert "не найдена" in response.text.lower()

            forbidden_posts = (
                (
                    f"/companies/{company_b}/settings",
                    {"csrf_token": csrf_a, "name": "Взлом", "description": ""},
                ),
                (
                    f"/companies/{company_b}/roles",
                    {"csrf_token": csrf_a, "name": "Взлом", "permissions": []},
                ),
                (
                    f"/companies/{company_b}/invitations",
                    {"csrf_token": csrf_a, "role_id": str(viewer_b.id)},
                ),
                (
                    f"/companies/{company_b}/delete",
                    {
                        "csrf_token": csrf_a,
                        "confirm_name": "Компания Б",
                        "password": PASSWORD,
                        "confirm": "1",
                    },
                ),
                (
                    f"/companies/{company_b}/members/{owner_c_member.id}/remove",
                    {"csrf_token": csrf_a},
                ),
                (
                    f"/companies/{company_b}/members/{owner_c_member.id}/role",
                    {"csrf_token": csrf_a, "role_id": str(viewer_b.id)},
                ),
            )
            for path, data in forbidden_posts:
                response = await owner_a.post(path, data=data)
                assert response.status_code == 404

            cross_role_assign = await owner_a.post(
                f"/companies/{company_a}/members/{member_b_in_a}/role",
                data={"csrf_token": csrf_a, "role_id": str(admin_b.id)},
            )
            assert cross_role_assign.status_code == 404
            cross_role_invite = await owner_a.post(
                f"/companies/{company_a}/invitations",
                data={"csrf_token": csrf_a, "role_id": str(admin_b.id)},
            )
            assert cross_role_invite.status_code == 404
            cross_member_role = await owner_a.post(
                f"/companies/{company_a}/members/{member_b_in_a}/role",
                data={"csrf_token": csrf_a, "role_id": str(viewer_b.id)},
            )
            assert cross_member_role.status_code == 404
            cross_revoke = await owner_a.post(
                f"/companies/{company_a}/invitations/{invitation_b.id}/revoke",
                data={"csrf_token": csrf_a},
            )
            assert cross_revoke.status_code == 404
            cross_role_edit = await owner_a.post(
                f"/companies/{company_a}/roles/{admin_b.id}",
                data={
                    "csrf_token": csrf_a,
                    "name": "Взлом",
                    "permissions": ["company.view"],
                },
            )
            assert cross_role_edit.status_code == 404
            cross_role_delete = await owner_a.post(
                f"/companies/{company_a}/roles/{admin_b.id}/delete",
                data={"csrf_token": csrf_a},
            )
            assert cross_role_delete.status_code == 404

            dashboard_a = await owner_a.get("/dashboard")
            assert "Компания А" in dashboard_a.text
            assert "Компания Б" not in dashboard_a.text
            page_a = await owner_a.get(f"/companies/{company_a}")
            assert "Компания Б" not in page_a.text
            assert "owner-c@example.com" not in page_a.text
            assert "c***@example.com" not in page_a.text

        async with _client() as owner_c:
            await _login(owner_c, email="owner-c@example.com")
            denied = await owner_c.get(f"/companies/{company_a}")
            assert denied.status_code == 404
            dashboard_c = await owner_c.get("/dashboard")
            assert "Компания Б" in dashboard_c.text
            assert "Компания А" not in dashboard_c.text

        assert await _company(company_database, company_b) is not None
        company_b_after = await _company(company_database, company_b)
        assert company_b_after is not None and company_b_after.name == "Компания Б"
        member_b = next(
            member
            for member in await _members(company_database, company_a)
            if member.id == member_b_in_a
        )
        assert member_b.role_id == viewer_a.id
        assert raw_invite_a and invite_b_token

    run_async(scenario())


def test_database_role_company_and_owner_membership_constraints(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_a = await _create_company(owner, owner_csrf, "Компания A")
            company_b = await _create_company(owner, owner_csrf, "Компания B")
        async with _client() as other:
            registered = await _register(other, email="direct@example.com")
            assert registered.status_code == 303

        owner_user = (await _users(company_database, OWNER_EMAIL))[0]
        other_user = (await _users(company_database, "direct@example.com"))[0]
        role_a = await _role_by_key(company_database, company_a, "viewer")
        role_b = await _role_by_key(company_database, company_b, "viewer")
        owner_member = next(
            member
            for member in await _members(company_database, company_a)
            if member.user_id == owner_user.id
        )

        async with _db_session(company_database) as db:
            db.add(
                CompanyMember(
                    company_id=company_a,
                    user_id=other_user.id,
                    role_id=role_b.id,
                    joined_at=datetime.now(UTC),
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()

        async with _db_session(company_database) as db:
            db.add(
                CompanyInvitation(
                    company_id=company_a,
                    created_by=owner_user.id,
                    role_id=role_b.id,
                    token_hash="a" * 64,
                    created_at=datetime.now(UTC),
                    expires_at=datetime.now(UTC) + timedelta(hours=24),
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()

        async with _db_session(company_database) as db:
            await db.execute(delete(CompanyMember).where(CompanyMember.id == owner_member.id))
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()
        assert any(
            member.id == owner_member.id for member in await _members(company_database, company_a)
        )

        async with _db_session(company_database) as db:
            db.add(
                CompanyMember(
                    company_id=company_a,
                    user_id=other_user.id,
                    role_id=role_a.id,
                    joined_at=datetime.now(UTC),
                )
            )
            await db.commit()
        async with _db_session(company_database) as db:
            db.add(
                CompanyMember(
                    company_id=company_a,
                    user_id=other_user.id,
                    role_id=role_a.id,
                    joined_at=datetime.now(UTC),
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()
        assert len(await _members(company_database, company_a)) == 2

    run_async(scenario())


def test_all_state_changing_company_routes_require_csrf(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания CSRF")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            owner_user = (await _users(company_database, OWNER_EMAIL))[0]
            owner_member = next(
                member
                for member in await _members(company_database, company_id)
                if member.user_id == owner_user.id
            )
            create_role = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Роль CSRF",
                    "permissions": ["company.view"],
                },
            )
            assert create_role.status_code == 303
            custom_role = next(
                role
                for role in await _roles(company_database, company_id)
                if role.name == "Роль CSRF"
            )
            raw_invite = await _invite(owner, owner_csrf, company_id, viewer_role.id)
            invitation = (await _invitations(company_database, company_id))[0]

            requests = (
                ("/companies", {"name": "Без CSRF", "description": ""}),
                ("/dashboard/profile", {"display_name": "Без CSRF"}),
                (
                    f"/companies/{company_id}/settings",
                    {"name": "Взлом", "description": ""},
                ),
                (
                    f"/companies/{company_id}/roles",
                    {"name": "Взлом", "permissions": ["company.view"]},
                ),
                (
                    f"/companies/{company_id}/roles/{custom_role.id}",
                    {"name": "Взлом", "permissions": ["company.view"]},
                ),
                (
                    f"/companies/{company_id}/roles/{custom_role.id}/delete",
                    {},
                ),
                (
                    f"/companies/{company_id}/invitations",
                    {"role_id": str(viewer_role.id)},
                ),
                (
                    f"/companies/{company_id}/invitations/{invitation.id}/revoke",
                    {},
                ),
                (
                    f"/companies/{company_id}/members/{owner_member.id}/role",
                    {"role_id": str(viewer_role.id)},
                ),
                (
                    f"/companies/{company_id}/members/{owner_member.id}/remove",
                    {},
                ),
                (f"/companies/{company_id}/leave", {}),
                (
                    f"/companies/{company_id}/transfer",
                    {
                        "member_id": str(owner_member.id),
                        "password": PASSWORD,
                        "confirm": "1",
                    },
                ),
                (
                    f"/companies/{company_id}/delete",
                    {
                        "confirm_name": "Компания CSRF",
                        "password": PASSWORD,
                        "confirm": "1",
                    },
                ),
                ("/invitations/accept", {"token": raw_invite}),
            )
            for path, data in requests:
                response = await owner.post(path, data=data)
                assert response.status_code == 403, path

            invalid_csrf = await owner.post(
                f"/companies/{company_id}/settings",
                data={
                    "csrf_token": "invalid-token",
                    "name": "Взлом",
                    "description": "",
                },
            )
            assert invalid_csrf.status_code == 403

        companies = [await _company(company_database, company_id)]
        assert companies[0] is not None
        assert companies[0].name == "Компания CSRF"
        assert (await _company(company_database, companies[0].id)).owner_id == owner_user.id
        assert len(await _roles(company_database, company_id)) == 6
        assert len(await _members(company_database, company_id)) == 1
        assert len(await _invitations(company_database, company_id)) == 1
        assert (await _invitations(company_database, company_id))[0].revoked_at is None
        owner_after = (await _users(company_database, OWNER_EMAIL))[0]
        assert owner_after.display_name is None

    run_async(scenario())


def test_display_name_escaping_and_email_privacy_for_members(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(
                owner,
                email=OWNER_EMAIL,
                display_name=OWNER_NAME,
            )
            company_id = await _create_company(owner, owner_csrf, "Приватная компания")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            script_name = "<script>alert(1)</script>"
            await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                viewer_role.id,
                "member.b@example.com",
                script_name,
            )
            await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                viewer_role.id,
                "secret.customer@example.com",
                "",
            )
            page = await owner.get(f"/companies/{company_id}")
            assert page.status_code == 200
            assert "<script>alert(1)</script>" not in page.text
            assert "secret.customer@example.com" not in page.text
            assert OWNER_EMAIL not in page.text
            assert OWNER_NAME in page.text
            members_page = await owner.get(f"/companies/{company_id}?section=members")
            assert members_page.status_code == 200
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in members_page.text
            assert "<script>alert(1)</script>" not in members_page.text
            assert "member.b@example.com" not in members_page.text
            assert "s***@example.com" in members_page.text
            assert "secret.customer@example.com" not in members_page.text
            assert OWNER_EMAIL not in members_page.text
            assert OWNER_NAME in members_page.text

        async with _client() as owner:
            await _login(owner, email=OWNER_EMAIL)
            dashboard = await owner.get("/dashboard")
            assert OWNER_EMAIL in dashboard.text
            assert OWNER_NAME in dashboard.text

    run_async(scenario())


def test_company_lists_pagination_and_no_n_plus_one_queries(
    company_database: str,
    run_async,
) -> None:
    from sqlalchemy import event

    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Большая компания")
            engine = get_engine()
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

            event.listen(engine.sync_engine, "before_cursor_execute", before_cursor_execute)
            try:
                baseline = await owner.get(f"/companies/{company_id}")
            finally:
                event.remove(
                    engine.sync_engine,
                    "before_cursor_execute",
                    before_cursor_execute,
                )
            assert baseline.status_code == 200
            baseline_queries = len(statements)

        owner_user = (await _users(company_database, OWNER_EMAIL))[0]
        viewer_role = await _role_by_key(company_database, company_id, "viewer")
        async with _db_session(company_database) as db:
            now = datetime.now(UTC)
            for index in range(25):
                user = User(
                    email=f"extra-{index}@example.com",
                    password_hash=owner_user.password_hash,
                    display_name=f"Участник {index}",
                    created_at=now,
                )
                db.add(user)
            await db.flush()
            extra_users = (
                (await db.execute(select(User).where(User.email.like("extra-%@example.com"))))
                .scalars()
                .all()
            )
            for user in extra_users:
                db.add(
                    CompanyMember(
                        company_id=company_id,
                        user_id=user.id,
                        role_id=viewer_role.id,
                        joined_at=now,
                    )
                )
            for index in range(21):
                db.add(
                    CompanyInvitation(
                        company_id=company_id,
                        created_by=owner_user.id,
                        role_id=viewer_role.id,
                        token_hash=hashlib.sha256(f"pagination-token-{index}".encode()).hexdigest(),
                        created_at=now + timedelta(seconds=index),
                        expires_at=now + timedelta(hours=24),
                    )
                )
            await db.commit()

        async with _client() as owner:
            await _login(owner, email=OWNER_EMAIL)
            engine = get_engine()

            async def fetch(path: str):
                request_statements: list[str] = []

                def collect(
                    _conn,
                    _cursor,
                    statement,
                    _parameters,
                    _context,
                    _executemany,
                ) -> None:
                    request_statements.append(statement)

                event.listen(engine.sync_engine, "before_cursor_execute", collect)
                try:
                    response = await owner.get(path)
                finally:
                    event.remove(engine.sync_engine, "before_cursor_execute", collect)
                return response, len(request_statements)

            members_first, members_first_queries = await fetch(
                f"/companies/{company_id}?section=members"
            )
            members_second, members_second_queries = await fetch(
                f"/companies/{company_id}?section=members&members_page=2"
            )
            invitations_first, invitations_first_queries = await fetch(
                f"/companies/{company_id}?section=invitations"
            )
            invitations_second, invitations_second_queries = await fetch(
                f"/companies/{company_id}?section=invitations&invitations_page=2"
            )
            overview, overview_queries = await fetch(f"/companies/{company_id}")
            assert overview.status_code == 200
            assert "Всего: 26" not in overview.text
            assert members_first.status_code == 200
            assert "Всего: 26" in members_first.text
            assert "Страница 1 из 2" in members_first.text
            assert members_second.status_code == 200
            assert "Страница 2 из 2" in members_second.text
            assert invitations_first.status_code == 200
            assert "Страница 1 из 2" in invitations_first.text
            assert invitations_second.status_code == 200
            assert "Страница 2 из 2" in invitations_second.text
            assert overview_queries == baseline_queries
            assert members_first_queries == members_second_queries
            assert invitations_first_queries == invitations_second_queries
            assert members_first_queries <= baseline_queries + 5
            assert invitations_first_queries <= baseline_queries + 5
            assert (
                max(
                    overview_queries,
                    members_first_queries,
                    invitations_first_queries,
                )
                < 20
            )

    run_async(scenario())


def test_concurrent_ownership_transfer_allows_only_one_winner(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания передачи")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            user_b_id, member_b_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                viewer_role.id,
                "transfer-b@example.com",
                "Новый Б",
            )
            user_c_id, member_c_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                viewer_role.id,
                "transfer-c@example.com",
                "Новый Ц",
            )

        async with _client() as first, _client() as second:
            await _login(first, email=OWNER_EMAIL)
            await _login(second, email=OWNER_EMAIL)
            first_csrf = _csrf_from_html(await first.get("/dashboard"))
            second_csrf = _csrf_from_html(await second.get("/dashboard"))
            first_response, second_response = await asyncio.gather(
                first.post(
                    f"/companies/{company_id}/transfer",
                    data={
                        "csrf_token": first_csrf,
                        "member_id": str(member_b_id),
                        "password": PASSWORD,
                        "confirm": "1",
                    },
                ),
                second.post(
                    f"/companies/{company_id}/transfer",
                    data={
                        "csrf_token": second_csrf,
                        "member_id": str(member_c_id),
                        "password": PASSWORD,
                        "confirm": "1",
                    },
                ),
            )
        statuses = sorted([first_response.status_code, second_response.status_code])
        assert statuses == [303, 403]
        company = await _company(company_database, company_id)
        assert company is not None
        assert company.owner_id in {user_b_id, user_c_id}
        owner_role = await _role_by_key(company_database, company_id, "owner")
        admin_role = await _role_by_key(company_database, company_id, "admin")
        owner_user = (await _users(company_database, OWNER_EMAIL))[0]
        members = {
            member.user_id: member for member in await _members(company_database, company_id)
        }
        assert members[company.owner_id].role_id == owner_role.id
        assert members[owner_user.id].role_id == admin_role.id
        assert sum(1 for member in members.values() if member.role_id == owner_role.id) == 1

    run_async(scenario())


def test_full_e03_user_scenario(company_database: str, run_async) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(
                owner,
                email="scenario-a@example.com",
                display_name="Пользователь А",
            )
            company_id = await _create_company(owner, owner_csrf, "Сценарная компания")
            create_starter = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Стажёр",
                    "permissions": ["company.view"],
                },
            )
            assert create_starter.status_code == 303
            create_editor = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Редактор",
                    "permissions": ["company.view", "company.edit"],
                },
            )
            assert create_editor.status_code == 303
            roles = await _roles(company_database, company_id)
            starter_role = next(role for role in roles if role.name == "Стажёр")
            editor_role = next(role for role in roles if role.name == "Редактор")
            raw_token = await _invite(owner, owner_csrf, company_id, starter_role.id)

        async with _client() as member_b:
            await _register(
                member_b,
                email="scenario-b@example.com",
                display_name="Пользователь Б",
            )
            await _login(member_b, email="scenario-b@example.com")
            dashboard_b = await member_b.get("/dashboard")
            member_b_csrf = _csrf_from_html(dashboard_b)
            invite_page = await member_b.get(f"/invitations/{raw_token}")
            assert invite_page.status_code == 200
            accepted = await member_b.post(
                "/invitations/accept",
                data={"csrf_token": member_b_csrf, "token": raw_token},
            )
            assert accepted.status_code == 303
            before_settings = await member_b.post(
                f"/companies/{company_id}/settings",
                data={
                    "csrf_token": member_b_csrf,
                    "name": "Попытка Б",
                    "description": "",
                },
            )
            assert before_settings.status_code == 403

        user_b = (await _users(company_database, "scenario-b@example.com"))[0]
        member_b_row = next(
            member
            for member in await _members(company_database, company_id)
            if member.user_id == user_b.id
        )
        assert member_b_row.role_id == starter_role.id

        async with _client() as owner:
            await _login(owner, email="scenario-a@example.com")
            owner_csrf = _csrf_from_html(await owner.get("/dashboard"))
            changed_role = await owner.post(
                f"/companies/{company_id}/members/{member_b_row.id}/role",
                data={"csrf_token": owner_csrf, "role_id": str(editor_role.id)},
            )
            assert changed_role.status_code == 303

        async with _client() as member_b:
            await _login(member_b, email="scenario-b@example.com")
            member_b_csrf = _csrf_from_html(await member_b.get("/dashboard"))
            after_settings = await member_b.post(
                f"/companies/{company_id}/settings",
                data={
                    "csrf_token": member_b_csrf,
                    "name": "Изменено пользователем Б",
                    "description": "Новые права",
                },
            )
            assert after_settings.status_code == 303

        company = await _company(company_database, company_id)
        assert company is not None
        assert company.name == "Изменено пользователем Б"

        async with _client() as owner:
            await _login(owner, email="scenario-a@example.com")
            owner_csrf = _csrf_from_html(await owner.get("/dashboard"))
            excluded = await owner.post(
                f"/companies/{company_id}/members/{member_b_row.id}/remove",
                data={"csrf_token": owner_csrf},
            )
            assert excluded.status_code == 303

        async with _client() as member_b:
            await _login(member_b, email="scenario-b@example.com")
            denied_page = await member_b.get(f"/companies/{company_id}")
            assert denied_page.status_code in {403, 404}
            dashboard = await member_b.get("/dashboard")
            assert dashboard.status_code == 200
            assert "Сценарная компания" not in dashboard.text
            me = await member_b.get("/api/v1/users/me")
            assert me.status_code == 200
            assert me.json()["email"] == "scenario-b@example.com"
            assert me.json()["display_name"] == "Пользователь Б"

        assert all(
            member.user_id != user_b.id for member in await _members(company_database, company_id)
        )

    run_async(scenario())


def test_role_deletion_handles_invitation_states_and_assigned_members(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания удаления ролей")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")

            async def create_role(name: str) -> CompanyRole:
                response = await owner.post(
                    f"/companies/{company_id}/roles",
                    data={
                        "csrf_token": owner_csrf,
                        "name": name,
                        "permissions": ["company.view"],
                    },
                )
                assert response.status_code == 303
                return next(
                    role for role in await _roles(company_database, company_id) if role.name == name
                )

            async def delete_role(role_id: uuid.UUID) -> httpx.Response:
                return await owner.post(
                    f"/companies/{company_id}/roles/{role_id}/delete",
                    data={"csrf_token": owner_csrf},
                )

            free_role = await create_role("Свободная роль")
            free_delete = await delete_role(free_role.id)
            assert free_delete.status_code == 303
            assert all(
                role.id != free_role.id for role in await _roles(company_database, company_id)
            )

            active_role = await create_role("Роль с активным приглашением")
            raw_active = await _invite(owner, owner_csrf, company_id, active_role.id)
            active_blocked = await delete_role(active_role.id)
            assert active_blocked.status_code == 409
            assert "действующими приглашениями" in active_blocked.text
            assert any(
                role.id == active_role.id for role in await _roles(company_database, company_id)
            )
            active_invitation = next(
                invitation
                for invitation in await _invitations(company_database, company_id)
                if invitation.token_hash == hashlib.sha256(raw_active.encode()).hexdigest()
            )
            revoked = await owner.post(
                f"/companies/{company_id}/invitations/{active_invitation.id}/revoke",
                data={"csrf_token": owner_csrf},
            )
            assert revoked.status_code == 303
            revoked_delete = await delete_role(active_role.id)
            assert revoked_delete.status_code == 303
            assert all(
                role.id != active_role.id for role in await _roles(company_database, company_id)
            )
            assert all(
                invitation.role_id != active_role.id
                for invitation in await _invitations(company_database, company_id)
            )

            expired_role = await create_role("Роль с истёкшим приглашением")
            raw_expired = await _invite(owner, owner_csrf, company_id, expired_role.id)
            expired_invitation = next(
                invitation
                for invitation in await _invitations(company_database, company_id)
                if invitation.token_hash == hashlib.sha256(raw_expired.encode()).hexdigest()
            )
            async with _db_session(company_database) as db:
                row = await db.get(CompanyInvitation, expired_invitation.id)
                assert row is not None
                row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
                await db.commit()
            expired_delete = await delete_role(expired_role.id)
            assert expired_delete.status_code == 303
            assert all(
                role.id != expired_role.id for role in await _roles(company_database, company_id)
            )
            assert all(
                invitation.role_id != expired_role.id
                for invitation in await _invitations(company_database, company_id)
            )

            revoked_role = await create_role("Роль с отозванным приглашением")
            raw_revoked = await _invite(owner, owner_csrf, company_id, revoked_role.id)
            revoked_invitation = next(
                invitation
                for invitation in await _invitations(company_database, company_id)
                if invitation.token_hash == hashlib.sha256(raw_revoked.encode()).hexdigest()
            )
            revoke_response = await owner.post(
                f"/companies/{company_id}/invitations/{revoked_invitation.id}/revoke",
                data={"csrf_token": owner_csrf},
            )
            assert revoke_response.status_code == 303
            revoked_delete = await delete_role(revoked_role.id)
            assert revoked_delete.status_code == 303
            assert all(
                role.id != revoked_role.id for role in await _roles(company_database, company_id)
            )
            assert all(
                invitation.role_id != revoked_role.id
                for invitation in await _invitations(company_database, company_id)
            )

            used_role = await create_role("Роль с использованным приглашением")
            raw_used = await _invite(owner, owner_csrf, company_id, used_role.id)
            async with _client() as used_member:
                used_member_csrf = await _signup_and_login(
                    used_member,
                    email="used-role-member@example.com",
                    display_name="Использованный участник",
                )
                accepted_used = await _accept_invitation(
                    used_member,
                    used_member_csrf,
                    raw_used,
                )
                assert accepted_used.status_code == 303
            used_user = (await _users(company_database, "used-role-member@example.com"))[0]
            used_member_row = next(
                member
                for member in await _members(company_database, company_id)
                if member.user_id == used_user.id
            )
            used_invitation = next(
                invitation
                for invitation in await _invitations(company_database, company_id)
                if invitation.token_hash == hashlib.sha256(raw_used.encode()).hexdigest()
            )
            assert used_invitation.used_at is not None
            change_used = await owner.post(
                f"/companies/{company_id}/members/{used_member_row.id}/role",
                data={"csrf_token": owner_csrf, "role_id": str(viewer_role.id)},
            )
            assert change_used.status_code == 303
            used_delete = await delete_role(used_role.id)
            assert used_delete.status_code == 303
            assert all(
                role.id != used_role.id for role in await _roles(company_database, company_id)
            )
            assert all(
                invitation.role_id != used_role.id
                for invitation in await _invitations(company_database, company_id)
            )
            changed_member = next(
                member
                for member in await _members(company_database, company_id)
                if member.user_id == used_user.id
            )
            assert changed_member.role_id == viewer_role.id

            assigned_role = await create_role("Назначенная роль")
            raw_assigned = await _invite(owner, owner_csrf, company_id, assigned_role.id)
            async with _client() as assigned_member:
                assigned_member_csrf = await _signup_and_login(
                    assigned_member,
                    email="assigned-role-member@example.com",
                    display_name="Назначенный участник",
                )
                accepted_assigned = await _accept_invitation(
                    assigned_member,
                    assigned_member_csrf,
                    raw_assigned,
                )
                assert accepted_assigned.status_code == 303
            assigned_blocked = await delete_role(assigned_role.id)
            assert assigned_blocked.status_code == 409
            assert "назначенную участникам" in assigned_blocked.text
            assert any(
                role.id == assigned_role.id for role in await _roles(company_database, company_id)
            )

    run_async(scenario())


def test_role_deletion_concurrent_with_invitation_creation_is_safe(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания гонки ролей")
            create = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Гоночная роль",
                    "permissions": ["company.view"],
                },
            )
            assert create.status_code == 303
            role = next(
                role
                for role in await _roles(company_database, company_id)
                if role.name == "Гоночная роль"
            )

        async with _client() as first, _client() as second:
            await _login(first, email=OWNER_EMAIL)
            await _login(second, email=OWNER_EMAIL)
            first_csrf = _csrf_from_html(await first.get("/dashboard"))
            second_csrf = _csrf_from_html(await second.get("/dashboard"))
            delete_response, invite_response = await asyncio.gather(
                first.post(
                    f"/companies/{company_id}/roles/{role.id}/delete",
                    data={"csrf_token": first_csrf},
                ),
                second.post(
                    f"/companies/{company_id}/invitations",
                    data={"csrf_token": second_csrf, "role_id": str(role.id)},
                ),
            )
        statuses = sorted([delete_response.status_code, invite_response.status_code])
        assert statuses in ([303, 404], [303, 409])
        role_exists = any(item.id == role.id for item in await _roles(company_database, company_id))
        role_invitations = [
            invitation
            for invitation in await _invitations(company_database, company_id)
            if invitation.role_id == role.id
        ]
        if delete_response.status_code == 303:
            assert role_exists is False
            assert role_invitations == []
        else:
            assert delete_response.status_code == 409
            assert invite_response.status_code == 303
            assert role_exists is True
            assert len(role_invitations) == 1
            assert role_invitations[0].revoked_at is None
            assert role_invitations[0].used_at is None

    run_async(scenario())


def test_delete_company_full_cleanup_preserves_users_sessions_and_other_company(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(
                owner,
                email=OWNER_EMAIL,
                display_name=OWNER_NAME,
            )
            target_id = await _create_company(owner, owner_csrf, "Полная удаляемая")
            other_id = await _create_company(owner, owner_csrf, "Другая компания")
            admin_role = await _role_by_key(company_database, target_id, "admin")
            viewer_role = await _role_by_key(company_database, target_id, "viewer")
            other_viewer = await _role_by_key(company_database, other_id, "viewer")
            create_custom = await owner.post(
                f"/companies/{target_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Пользовательская удаляемая",
                    "permissions": ["company.view"],
                },
            )
            assert create_custom.status_code == 303
            custom_role = next(
                role
                for role in await _roles(company_database, target_id)
                if role.name == "Пользовательская удаляемая"
            )
            _, admin_member_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                target_id,
                admin_role.id,
                "full-admin@example.com",
                "Администратор",
            )
            _, viewer_member_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                target_id,
                viewer_role.id,
                "full-viewer@example.com",
                "Наблюдатель",
            )
            assign_custom = await owner.post(
                f"/companies/{target_id}/members/{viewer_member_id}/role",
                data={"csrf_token": owner_csrf, "role_id": str(custom_role.id)},
            )
            assert assign_custom.status_code == 303

            raw_active = await _invite(owner, owner_csrf, target_id, viewer_role.id)
            raw_revoked = await _invite(owner, owner_csrf, target_id, viewer_role.id)
            revoked_invitation = next(
                invitation
                for invitation in await _invitations(company_database, target_id)
                if invitation.token_hash == hashlib.sha256(raw_revoked.encode()).hexdigest()
            )
            revoke = await owner.post(
                f"/companies/{target_id}/invitations/{revoked_invitation.id}/revoke",
                data={"csrf_token": owner_csrf},
            )
            assert revoke.status_code == 303
            other_invite = await _invite(
                owner,
                owner_csrf,
                other_id,
                other_viewer.id,
            )
            assert other_invite and raw_active

        owner_user = (await _users(company_database, OWNER_EMAIL))[0]
        target_roles = await _roles(company_database, target_id)
        target_role_ids = {role.id for role in target_roles}
        other_roles_before = [
            (role.id, role.name, role.system_key)
            for role in await _roles(company_database, other_id)
        ]
        other_members_before = [
            (member.id, member.user_id, member.role_id)
            for member in await _members(company_database, other_id)
        ]
        other_invitations_before = [
            (
                invitation.id,
                invitation.role_id,
                invitation.used_at,
                invitation.revoked_at,
            )
            for invitation in await _invitations(company_database, other_id)
        ]
        users_before = sorted(user.email for user in await _users(company_database))
        assert len(await _invitations(company_database, target_id)) >= 4

        async with _client() as owner_client:
            await _login(owner_client, email=OWNER_EMAIL)
            owner_client_csrf = _csrf_from_html(await owner_client.get("/dashboard"))
            sessions_before = await _count_sessions(company_database)
            deleted = await owner_client.post(
                f"/companies/{target_id}/delete",
                data={
                    "csrf_token": owner_client_csrf,
                    "confirm_name": "Полная удаляемая",
                    "password": PASSWORD,
                    "confirm": "1",
                },
            )
            assert deleted.status_code == 303
            assert deleted.headers["location"] == "/dashboard?company_deleted=1"
            assert (await owner_client.get("/api/v1/users/me")).status_code == 200

        assert await _company(company_database, target_id) is None
        assert await _roles(company_database, target_id) == []
        assert await _members(company_database, target_id) == []
        assert await _invitations(company_database, target_id) == []
        for role_id in target_role_ids:
            assert await _permissions(company_database, role_id) == set()

        assert sorted(user.email for user in await _users(company_database)) == users_before
        assert await _count_sessions(company_database) == sessions_before
        assert (await _users(company_database, "full-admin@example.com"))[0].id
        assert (await _users(company_database, "full-viewer@example.com"))[0].id
        owner_after = await _company(company_database, other_id)
        assert owner_after is not None and owner_after.owner_id == owner_user.id
        assert [
            (role.id, role.name, role.system_key)
            for role in await _roles(company_database, other_id)
        ] == other_roles_before
        assert [
            (member.id, member.user_id, member.role_id)
            for member in await _members(company_database, other_id)
        ] == other_members_before
        assert [
            (
                invitation.id,
                invitation.role_id,
                invitation.used_at,
                invitation.revoked_at,
            )
            for invitation in await _invitations(company_database, other_id)
        ] == other_invitations_before

    run_async(scenario())


def test_owner_role_is_reserved_and_cannot_grant_owner_powers(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания владельца")
            owner_user = (await _users(company_database, OWNER_EMAIL))[0]
            owner_role = await _role_by_key(company_database, company_id, "owner")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            raw_invite = await _invite(owner, owner_csrf, company_id, viewer_role.id)
            async with _client() as member:
                member_csrf = await _signup_and_login(
                    member,
                    email="reserved-member@example.com",
                    display_name="Обычный участник",
                )
                accepted = await _accept_invitation(member, member_csrf, raw_invite)
                assert accepted.status_code == 303
            member_user = (await _users(company_database, "reserved-member@example.com"))[0]
            member_row = next(
                member
                for member in await _members(company_database, company_id)
                if member.user_id == member_user.id
            )
            invitations_before = len(await _invitations(company_database, company_id))

            assign_owner = await owner.post(
                f"/companies/{company_id}/members/{member_row.id}/role",
                data={"csrf_token": owner_csrf, "role_id": str(owner_role.id)},
            )
            assert assign_owner.status_code == 403
            assert "Роль владельца нельзя назначить" in assign_owner.text

            invite_owner = await owner.post(
                f"/companies/{company_id}/invitations",
                data={"csrf_token": owner_csrf, "role_id": str(owner_role.id)},
            )
            assert invite_owner.status_code == 403
            assert len(await _invitations(company_database, company_id)) == invitations_before

            edit_owner_role = await owner.post(
                f"/companies/{company_id}/roles/{owner_role.id}",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Новый владелец",
                    "permissions": sorted(ALL_PERMISSIONS),
                },
            )
            assert edit_owner_role.status_code == 400
            assert "Роль владельца нельзя изменять" in edit_owner_role.text
            delete_owner_role = await owner.post(
                f"/companies/{company_id}/roles/{owner_role.id}/delete",
                data={"csrf_token": owner_csrf},
            )
            assert delete_owner_role.status_code == 400
            assert "Системные роли нельзя удалять" in delete_owner_role.text
            current_owner_role = await _role_by_key(company_database, company_id, "owner")
            assert current_owner_role.name == "Владелец"
            assert await _permissions(company_database, owner_role.id) == set(ALL_PERMISSIONS)

            duplicate_owner_name = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "владелец",
                    "permissions": ["company.view"],
                },
            )
            assert duplicate_owner_name.status_code == 409
            system_key_attempt = await owner.post(
                f"/companies/{company_id}/roles",
                data={
                    "csrf_token": owner_csrf,
                    "name": "Попытка системной роли",
                    "permissions": ["company.view"],
                    "system_key": "owner",
                },
            )
            assert system_key_attempt.status_code == 400
            assert all(
                role.name != "Попытка системной роли"
                for role in await _roles(company_database, company_id)
            )

            async with _db_session(company_database) as db:
                row = await db.get(CompanyMember, member_row.id)
                assert row is not None
                row.role_id = owner_role.id
                await db.commit()

            async with _client() as corrupt_member:
                await _login(corrupt_member, email="reserved-member@example.com")
                corrupt_csrf = _csrf_from_html(await corrupt_member.get("/dashboard"))
                denied_page = await corrupt_member.get(f"/companies/{company_id}")
                assert denied_page.status_code == 403
                denied_settings = await corrupt_member.post(
                    f"/companies/{company_id}/settings",
                    data={
                        "csrf_token": corrupt_csrf,
                        "name": "Захват",
                        "description": "",
                    },
                )
                assert denied_settings.status_code == 403
                denied_delete = await corrupt_member.post(
                    f"/companies/{company_id}/delete",
                    data={
                        "csrf_token": corrupt_csrf,
                        "confirm_name": "Компания владельца",
                        "password": PASSWORD,
                        "confirm": "1",
                    },
                )
                assert denied_delete.status_code == 403
            company = await _company(company_database, company_id)
            assert company is not None and company.owner_id == owner_user.id

    run_async(scenario())


def test_role_permission_changes_apply_immediately_to_existing_session(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания прав")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            raw_invite = await _invite(owner, owner_csrf, company_id, viewer_role.id)
            async with _client() as member:
                member_csrf = await _signup_and_login(
                    member,
                    email="permission-session@example.com",
                    display_name="Участник прав",
                )
                accepted = await _accept_invitation(member, member_csrf, raw_invite)
                assert accepted.status_code == 303
                member_csrf = _csrf_from_html(await member.get(f"/companies/{company_id}"))
                denied_before = await member.post(
                    f"/companies/{company_id}/settings",
                    data={
                        "csrf_token": member_csrf,
                        "name": "До изменения прав",
                        "description": "",
                    },
                )
                assert denied_before.status_code == 403

                expanded = sorted(set(STANDARD_ROLE_PERMISSIONS["viewer"]) | {"company.edit"})
                granted = await owner.post(
                    f"/companies/{company_id}/roles/{viewer_role.id}",
                    data={"csrf_token": owner_csrf, "permissions": expanded},
                )
                assert granted.status_code == 303
                assert await _permissions(company_database, viewer_role.id) == set(expanded)
                allowed_after = await member.post(
                    f"/companies/{company_id}/settings",
                    data={
                        "csrf_token": member_csrf,
                        "name": "После изменения прав",
                        "description": "Доступно сразу",
                    },
                )
                assert allowed_after.status_code == 303
                company = await _company(company_database, company_id)
                assert company is not None and company.name == "После изменения прав"

                restored = sorted(STANDARD_ROLE_PERMISSIONS["viewer"])
                revoked = await owner.post(
                    f"/companies/{company_id}/roles/{viewer_role.id}",
                    data={"csrf_token": owner_csrf, "permissions": restored},
                )
                assert revoked.status_code == 303
                denied_after = await member.post(
                    f"/companies/{company_id}/settings",
                    data={
                        "csrf_token": member_csrf,
                        "name": "После отзыва прав",
                        "description": "",
                    },
                )
                assert denied_after.status_code == 403
            company = await _company(company_database, company_id)
            assert company is not None and company.name == "После изменения прав"

    run_async(scenario())


def test_invitation_rechecks_excluded_left_and_owner_revoked_inviters(
    company_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as owner:
            owner_csrf = await _signup_and_login(owner, email=OWNER_EMAIL)
            company_id = await _create_company(owner, owner_csrf, "Компания отзыва")
            admin_role = await _role_by_key(company_database, company_id, "admin")
            viewer_role = await _role_by_key(company_database, company_id, "viewer")
            _, inviter_b_member_id = await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                admin_role.id,
                "inviter-b@example.com",
                "Приглашающий Б",
            )
            await _add_invited_member(
                owner,
                owner_csrf,
                company_database,
                company_id,
                admin_role.id,
                "inviter-d@example.com",
                "Приглашающий Д",
            )

        async with _client() as inviter_b:
            await _login(inviter_b, email="inviter-b@example.com")
            inviter_b_csrf = _csrf_from_html(await inviter_b.get("/dashboard"))
            response_b = await inviter_b.post(
                f"/companies/{company_id}/invitations",
                data={"csrf_token": inviter_b_csrf, "role_id": str(viewer_role.id)},
            )
            assert response_b.status_code == 303
            excluded_token = _cookie_value(
                _header_cookie(response_b, CREATED_INVITATION_COOKIE_NAME)
            )

        async with _client() as inviter_d:
            await _login(inviter_d, email="inviter-d@example.com")
            inviter_d_csrf = _csrf_from_html(await inviter_d.get("/dashboard"))
            response_d = await inviter_d.post(
                f"/companies/{company_id}/invitations",
                data={"csrf_token": inviter_d_csrf, "role_id": str(viewer_role.id)},
            )
            assert response_d.status_code == 303
            left_token = _cookie_value(_header_cookie(response_d, CREATED_INVITATION_COOKIE_NAME))
            left_response = await inviter_d.post(
                f"/companies/{company_id}/leave",
                data={"csrf_token": inviter_d_csrf},
            )
            assert left_response.status_code == 303

        async with _client() as owner:
            await _login(owner, email=OWNER_EMAIL)
            owner_csrf = _csrf_from_html(await owner.get("/dashboard"))
            removed = await owner.post(
                f"/companies/{company_id}/members/{inviter_b_member_id}/remove",
                data={"csrf_token": owner_csrf},
            )
            assert removed.status_code == 303
            revoked_token = await _invite(owner, owner_csrf, company_id, viewer_role.id)
            revoked_invitation = next(
                invitation
                for invitation in await _invitations(company_database, company_id)
                if invitation.token_hash == hashlib.sha256(revoked_token.encode()).hexdigest()
            )
            revoked = await owner.post(
                f"/companies/{company_id}/invitations/{revoked_invitation.id}/revoke",
                data={"csrf_token": owner_csrf},
            )
            assert revoked.status_code == 303

        async with _client() as candidate:
            candidate_csrf = await _signup_and_login(
                candidate,
                email="candidate-recheck@example.com",
                display_name="Кандидат",
            )
            for token in (excluded_token, left_token, revoked_token):
                response = await candidate.post(
                    "/invitations/accept",
                    data={"csrf_token": candidate_csrf, "token": token},
                )
                assert response.status_code == 400
                assert "отозвано" in response.text
            assert len(await _members(company_database, company_id)) == 1

        invitations = await _invitations(company_database, company_id)
        revoked_hashes = {
            hashlib.sha256(token.encode()).hexdigest()
            for token in (excluded_token, left_token, revoked_token)
        }
        checked = [
            invitation for invitation in invitations if invitation.token_hash in revoked_hashes
        ]
        assert len(checked) == 3
        assert all(invitation.revoked_at is not None for invitation in checked)
        assert all(invitation.used_at is None for invitation in checked)

    run_async(scenario())
