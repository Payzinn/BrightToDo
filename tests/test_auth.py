import asyncio
import hashlib
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from alembic.config import Config
from argon2 import PasswordHasher, Type
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from alembic import command
from app.core.config import get_csrf_secret, get_session_cookie_secure
from app.core.security import hash_session_token, verify_password
from app.db.session import get_engine
from app.main import app
from app.modules.auth.models import UserSession
from app.modules.auth.rate_limit import LoginRateLimiter
from app.modules.auth.service import (
    EmailAlreadyRegisteredError,
    delete_expired_sessions,
    is_email_unique_violation,
    register_user,
)
from app.modules.users.models import User
from tests.db_guard import reset_test_database_schema

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
TEST_CSRF_SECRET = "test-csrf-secret-for-tests-only-32-chars"
SESSION_COOKIE_NAME = "brighttodo_session"
CSRF_COOKIE_NAME = "brighttodo_csrf"
SESSION_TTL_SECONDS = 604800
VALID_PASSWORD = "Надёжный пароль 12345"
VALID_EMAIL = "user@example.com"
LOGIN_ERROR = "Неверная почта или пароль"


@pytest.fixture
def auth_database(
    test_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> str:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("CSRF_SECRET", TEST_CSRF_SECRET)
    monkeypatch.setenv("SESSION_TTL_SECONDS", str(SESSION_TTL_SECONDS))
    monkeypatch.setenv("SESSION_COOKIE_NAME", SESSION_COOKIE_NAME)
    monkeypatch.setenv("CSRF_COOKIE_NAME", CSRF_COOKIE_NAME)
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "900")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS", "900")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_WINDOW_SECONDS", "1800")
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


async def _csrf_token(client: httpx.AsyncClient, path: str) -> str:
    response = await client.get(path)
    assert response.status_code == 200
    return _csrf_from_html(response)


def _cookie_header(response: httpx.Response, name: str) -> str | None:
    prefix = f"{name}="
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(prefix):
            return header
    return None


def _cookie_value(header: str) -> str:
    return header.split(";", 1)[0].split("=", 1)[1]


def _session_token(response: httpx.Response) -> str:
    header = _cookie_header(response, SESSION_COOKIE_NAME)
    assert header is not None
    token = _cookie_value(header)
    assert token
    return token


async def _register(
    client: httpx.AsyncClient,
    *,
    email: str,
    password: str,
    password_confirmation: str | None = None,
    csrf_token: str | None = None,
) -> httpx.Response:
    if csrf_token is None:
        csrf_token = await _csrf_token(client, "/register")
    return await client.post(
        "/register",
        data={
            "csrf_token": csrf_token,
            "email": email,
            "password": password,
            "password_confirmation": password
            if password_confirmation is None
            else password_confirmation,
        },
    )


async def _login(
    client: httpx.AsyncClient,
    *,
    email: str,
    password: str,
    csrf_token: str | None = None,
) -> httpx.Response:
    if csrf_token is None:
        csrf_token = await _csrf_token(client, "/login")
    return await client.post(
        "/login",
        data={"csrf_token": csrf_token, "email": email, "password": password},
    )


async def _logout(client: httpx.AsyncClient, csrf_token: str) -> httpx.Response:
    return await client.post("/logout", data={"csrf_token": csrf_token})


async def _create_user(
    database_url: str,
    email: str = VALID_EMAIL,
    password: str = VALID_PASSWORD,
) -> User:
    async with _db_session(database_url) as db:
        return await register_user(db, email=email, password=password)


async def _users(database_url: str, email: str | None = None) -> list[User]:
    async with _db_session(database_url) as db:
        statement = select(User)
        if email is not None:
            statement = statement.where(User.email == email)
        result = await db.execute(statement)
        return list(result.scalars().all())


async def _sessions(database_url: str, user_id: uuid.UUID | None = None) -> list[UserSession]:
    async with _db_session(database_url) as db:
        statement = select(UserSession)
        if user_id is not None:
            statement = statement.where(UserSession.user_id == user_id)
        result = await db.execute(statement)
        return list(result.scalars().all())


async def _insert_session(
    database_url: str,
    *,
    user_id: uuid.UUID,
    raw_token: str,
    created_at: datetime,
    expires_at: datetime,
) -> None:
    async with _db_session(database_url) as db:
        db.add(
            UserSession(
                user_id=user_id,
                token_hash=hash_session_token(raw_token),
                created_at=created_at,
                expires_at=expires_at,
            )
        )
        await db.commit()


async def _count(database_url: str, model: type[User] | type[UserSession]) -> int:
    async with _db_session(database_url) as db:
        result = await db.execute(select(func.count()).select_from(model))
        return int(result.scalar_one())


def test_registration_success_stores_argon2id_hash(
    auth_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as client:
            response = await _register(
                client,
                email="  New.User@Example.COM  ",
                password=VALID_PASSWORD,
            )

            assert response.status_code == 303
            assert response.headers["location"] == "/login?registered=1"
            assert _cookie_header(response, SESSION_COOKIE_NAME) is None
            assert VALID_PASSWORD not in response.text

            login_page = await client.get("/login?registered=1")
            assert login_page.status_code == 200
            assert "Регистрация завершена" in login_page.text

        users = await _users(auth_database)
        assert len(users) == 1
        user = users[0]
        assert user.email == "new.user@example.com"
        assert user.password_hash != VALID_PASSWORD
        assert user.password_hash.startswith("$argon2id$")
        assert VALID_PASSWORD not in user.password_hash
        assert verify_password(VALID_PASSWORD, user.password_hash) is True
        assert verify_password("wrong-password", user.password_hash) is False
        assert await _sessions(auth_database) == []

    run_async(scenario())


def test_registration_rejects_invalid_email(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        async with _client() as client:
            csrf_token = await _csrf_token(client, "/register")
            for email in ("not-an-email", "user@localhost", "", "user@@example.com"):
                response = await _register(
                    client,
                    email=email,
                    password=VALID_PASSWORD,
                    csrf_token=csrf_token,
                )
                assert response.status_code == 400
                assert "Введите корректный адрес электронной почты" in response.text
                assert VALID_PASSWORD not in response.text
        assert await _count(auth_database, User) == 0

    run_async(scenario())


def test_registration_rejects_duplicate_email_variants(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        async with _client() as client:
            first = await _register(client, email="duplicate@example.com", password=VALID_PASSWORD)
            assert first.status_code == 303
            csrf_token = await _csrf_token(client, "/register")
            for variant in (
                "duplicate@example.com",
                "  DUPLICATE@Example.COM  ",
                "Duplicate@Example.COM",
                "\tduplicate@EXAMPLE.com\n",
            ):
                response = await _register(
                    client,
                    email=variant,
                    password=VALID_PASSWORD,
                    csrf_token=csrf_token,
                )
                assert response.status_code == 409
                assert "уже зарегистрирован" in response.text
                assert VALID_PASSWORD not in response.text
        users = await _users(auth_database)
        assert len(users) == 1
        assert users[0].email == "duplicate@example.com"

    run_async(scenario())


def test_registration_password_validation(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        async with _client() as client:
            csrf_token = await _csrf_token(client, "/register")
            mismatch_password = "ValidPassword12345"
            mismatch = await _register(
                client,
                email="mismatch@example.com",
                password=mismatch_password,
                password_confirmation="DifferentPassword12345",
                csrf_token=csrf_token,
            )
            assert mismatch.status_code == 400
            assert "Пароли не совпадают" in mismatch.text
            assert mismatch_password not in mismatch.text

            short_password = "short-password"
            short = await _register(
                client,
                email="short@example.com",
                password=short_password,
                csrf_token=csrf_token,
            )
            assert short.status_code == 400
            assert "не менее 15" in short.text
            assert short_password not in short.text

            long_password = "x" * 129
            long = await _register(
                client,
                email="long@example.com",
                password=long_password,
                csrf_token=csrf_token,
            )
            assert long.status_code == 400
            assert "не более 128" in long.text
            assert long_password not in long.text
        assert await _count(auth_database, User) == 0

    run_async(scenario())


def test_registration_password_length_boundaries(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        async with _client() as client:
            csrf_token = await _csrf_token(client, "/register")
            for index, password in enumerate(("a" * 15, "b" * 128)):
                response = await _register(
                    client,
                    email=f"boundary{index}@example.com",
                    password=password,
                    csrf_token=csrf_token,
                )
                assert response.status_code == 303
                csrf_token = await _csrf_token(client, "/register")
        users = await _users(auth_database)
        assert len(users) == 2
        assert all(
            verify_password(password, user.password_hash)
            for user, password in zip(
                sorted(users, key=lambda item: item.email),
                ("a" * 15, "b" * 128),
                strict=True,
            )
        )

    run_async(scenario())


def test_registration_allows_unicode_and_spaces_in_password(
    auth_database: str,
    run_async,
) -> None:
    password = "  Пароль с пробелами и Юникодом 123  "

    async def scenario() -> None:
        async with _client() as client:
            csrf_token = await _csrf_token(client, "/register")
            registered = await _register(
                client,
                email="unicode@example.com",
                password=password,
                csrf_token=csrf_token,
            )
            assert registered.status_code == 303

            users = await _users(auth_database)
            assert len(users) == 1
            assert verify_password(password, users[0].password_hash) is True
            assert verify_password(password.strip(), users[0].password_hash) is False
            assert verify_password(password.lower(), users[0].password_hash) is False

            login_csrf = await _csrf_token(client, "/login")
            wrong = await _login(
                client,
                email="unicode@example.com",
                password=password.strip(),
                csrf_token=login_csrf,
            )
            assert wrong.status_code == 401
            assert LOGIN_ERROR in wrong.text

            success = await _login(
                client,
                email="unicode@example.com",
                password=password,
                csrf_token=login_csrf,
            )
            assert success.status_code == 303
            assert success.headers["location"] == "/dashboard"
        assert len(await _sessions(auth_database)) == 1

    run_async(scenario())


def test_login_success_creates_server_session_and_cookie(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database, email="Login.User@Example.com")
        async with _client() as client:
            response = await _login(
                client,
                email="  LOGIN.USER@EXAMPLE.COM  ",
                password=VALID_PASSWORD,
            )

            assert response.status_code == 303
            assert response.headers["location"] == "/dashboard"
            cookie_header = _cookie_header(response, SESSION_COOKIE_NAME)
            assert cookie_header is not None
            lowered = cookie_header.lower()
            assert "httponly" in lowered
            assert "samesite=lax" in lowered
            assert "path=/" in lowered
            assert f"max-age={SESSION_TTL_SECONDS}" in lowered
            assert "secure" not in lowered
            raw_token = _session_token(response)

            sessions = await _sessions(auth_database, user.id)
            assert len(sessions) == 1
            stored = sessions[0]
            assert isinstance(stored.id, uuid.UUID)
            assert stored.user_id == user.id
            assert stored.token_hash == hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            assert stored.token_hash != raw_token
            assert raw_token not in stored.token_hash
            assert len(stored.token_hash) == 64
            assert stored.created_at.tzinfo is not None
            assert stored.expires_at.tzinfo is not None
            assert stored.expires_at - stored.created_at == timedelta(seconds=SESSION_TTL_SECONDS)

            me = await client.get("/api/v1/users/me")
            assert me.status_code == 200
            assert me.headers["cache-control"] == "no-store"
            payload = me.json()
            assert set(payload) == {"id", "email", "display_name", "created_at"}
            assert payload["id"] == str(user.id)
            assert payload["email"] == "login.user@example.com"
            assert "password_hash" not in me.text
            assert raw_token not in me.text

            dashboard = await client.get("/dashboard")
            assert dashboard.status_code == 200
            assert dashboard.headers["cache-control"] == "no-store"
            assert "BrightToDo" in dashboard.text
            assert "login.user@example.com" in dashboard.text
            assert "Выйти" in dashboard.text
            assert "password_hash" not in dashboard.text
            assert VALID_PASSWORD not in dashboard.text
            assert raw_token not in dashboard.text

    run_async(scenario())


def test_login_cookie_max_age_and_expiry_follow_config(
    auth_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        monkeypatch.setenv("SESSION_TTL_SECONDS", "3600")
        async with _client() as client:
            response = await _login(client, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert response.status_code == 303
            cookie_header = _cookie_header(response, SESSION_COOKIE_NAME)
            assert cookie_header is not None
            assert "max-age=3600" in cookie_header.lower()
        sessions = await _sessions(auth_database, user.id)
        assert len(sessions) == 1
        assert sessions[0].expires_at - sessions[0].created_at == timedelta(seconds=3600)

    run_async(scenario())


def test_login_wrong_password_and_unknown_user_same_message(
    auth_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        await _create_user(auth_database, email="exists@example.com")
        async with _client() as client:
            csrf_token = await _csrf_token(client, "/login")
            wrong_password = await _login(
                client,
                email="exists@example.com",
                password="WrongPassword12345",
                csrf_token=csrf_token,
            )
            unknown_user = await _login(
                client,
                email="missing@example.com",
                password="WrongPassword12345",
                csrf_token=csrf_token,
            )
            assert wrong_password.status_code == 401
            assert unknown_user.status_code == 401
            assert LOGIN_ERROR in wrong_password.text
            assert LOGIN_ERROR in unknown_user.text
            assert "WrongPassword12345" not in wrong_password.text
            assert "WrongPassword12345" not in unknown_user.text
        assert await _count(auth_database, UserSession) == 0

    run_async(scenario())


def test_login_creates_new_session_and_does_not_reuse_old_token(
    auth_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        async with _client() as client:
            first = await _login(client, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert first.status_code == 303
            first_token = _session_token(first)
            dashboard = await client.get("/dashboard")
            assert dashboard.status_code == 200
            csrf_token = _csrf_from_html(dashboard)

            second = await _login(
                client,
                email=VALID_EMAIL,
                password=VALID_PASSWORD,
                csrf_token=csrf_token,
            )
            assert second.status_code == 303
            second_token = _session_token(second)
            assert second_token != first_token
        sessions = await _sessions(auth_database, user.id)
        assert len(sessions) == 2
        assert {session.token_hash for session in sessions} == {
            hash_session_token(first_token),
            hash_session_token(second_token),
        }

    run_async(scenario())


def test_expired_and_invalid_session_tokens_rejected(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        now = datetime.now(UTC)
        expired_token = "expired-session-token-value"
        await _insert_session(
            auth_database,
            user_id=user.id,
            raw_token=expired_token,
            created_at=now - timedelta(days=2),
            expires_at=now - timedelta(seconds=1),
        )
        async with _client() as client:
            for token in (expired_token, "invalid-token-value", "x" * 300):
                headers = {"Cookie": f"{SESSION_COOKIE_NAME}={token}"}
                me = await client.get("/api/v1/users/me", headers=headers)
                assert me.status_code == 401
                dashboard = await client.get("/dashboard", headers=headers)
                assert dashboard.status_code == 303
                assert dashboard.headers["location"] == "/login"

    run_async(scenario())


def test_logout_deletes_current_session_and_cookie(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        async with _client() as client:
            login_response = await _login(client, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert login_response.status_code == 303
            raw_token = _session_token(login_response)

            dashboard = await client.get("/dashboard")
            csrf_token = _csrf_from_html(dashboard)
            logout_response = await _logout(client, csrf_token)

            assert logout_response.status_code == 303
            assert logout_response.headers["location"] == "/login"
            session_header = _cookie_header(logout_response, SESSION_COOKIE_NAME)
            assert session_header is not None
            assert "max-age=0" in session_header.lower()

            assert await _sessions(auth_database, user.id) == []
            assert (await client.get("/api/v1/users/me")).status_code == 401
            dashboard_after = await client.get("/dashboard")
            assert dashboard_after.status_code == 303
            assert dashboard_after.headers["location"] == "/login"

            old_token_headers = {"Cookie": f"{SESSION_COOKIE_NAME}={raw_token}"}
            assert (
                await client.get("/api/v1/users/me", headers=old_token_headers)
            ).status_code == 401
            old_dashboard = await client.get("/dashboard", headers=old_token_headers)
            assert old_dashboard.status_code == 303
            assert old_dashboard.headers["location"] == "/login"

    run_async(scenario())


def test_get_logout_does_not_end_session(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        async with _client() as client:
            login_response = await _login(client, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert login_response.status_code == 303
            response = await client.get("/logout")
            assert response.status_code == 405
            assert len(await _sessions(auth_database, user.id)) == 1
            assert (await client.get("/api/v1/users/me")).status_code == 200
            assert (await client.get("/dashboard")).status_code == 200

    run_async(scenario())


def test_two_sessions_are_independent_and_logout_removes_only_current(
    auth_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        async with _client() as first_client, _client() as second_client:
            first_login = await _login(
                first_client,
                email=VALID_EMAIL,
                password=VALID_PASSWORD,
            )
            second_login = await _login(
                second_client,
                email=VALID_EMAIL,
                password=VALID_PASSWORD,
            )
            assert first_login.status_code == 303
            assert second_login.status_code == 303
            first_token = _session_token(first_login)
            second_token = _session_token(second_login)
            assert first_token != second_token
            assert len(await _sessions(auth_database, user.id)) == 2

            dashboard = await first_client.get("/dashboard")
            logout_response = await _logout(first_client, _csrf_from_html(dashboard))
            assert logout_response.status_code == 303

            remaining = await _sessions(auth_database, user.id)
            assert len(remaining) == 1
            assert remaining[0].token_hash == hash_session_token(second_token)
            assert (await first_client.get("/api/v1/users/me")).status_code == 401
            assert (await second_client.get("/api/v1/users/me")).status_code == 200
            assert (await second_client.get("/dashboard")).status_code == 200

    run_async(scenario())


def test_deleting_user_cascades_sessions(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        async with _client() as client:
            login_response = await _login(client, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert login_response.status_code == 303
            assert len(await _sessions(auth_database, user.id)) == 1

            async with _db_session(auth_database) as db:
                await db.execute(delete(User).where(User.id == user.id))
                await db.commit()

            assert await _sessions(auth_database, user.id) == []
            assert (await client.get("/api/v1/users/me")).status_code == 401
            dashboard = await client.get("/dashboard")
            assert dashboard.status_code == 303
            assert dashboard.headers["location"] == "/login"

    run_async(scenario())


def test_register_and_login_reject_missing_or_invalid_csrf(
    auth_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as client:
            no_csrf_register = await client.post(
                "/register",
                data={
                    "email": "new@example.com",
                    "password": VALID_PASSWORD,
                    "password_confirmation": VALID_PASSWORD,
                },
            )
            assert no_csrf_register.status_code == 403
            no_csrf_login = await client.post(
                "/login",
                data={"email": VALID_EMAIL, "password": VALID_PASSWORD},
            )
            assert no_csrf_login.status_code == 403

            csrf_token = await _csrf_token(client, "/register")
            invalid_register = await _register(
                client,
                email="new@example.com",
                password=VALID_PASSWORD,
                csrf_token="invalid-token",
            )
            assert invalid_register.status_code == 403
            assert "CSRF" in invalid_register.text
            assert VALID_PASSWORD not in invalid_register.text

            fresh_token = await _csrf_token(client, "/register")
            assert fresh_token != csrf_token
            tampered_cookie = f"{fresh_token[:-4]}AAAA"
            tampered_register = await client.post(
                "/register",
                data={
                    "csrf_token": tampered_cookie,
                    "email": "new@example.com",
                    "password": VALID_PASSWORD,
                    "password_confirmation": VALID_PASSWORD,
                },
                headers={"Cookie": f"{CSRF_COOKIE_NAME}={tampered_cookie}"},
            )
            assert tampered_register.status_code == 403
        assert await _count(auth_database, User) == 0

    run_async(scenario())


def test_logout_requires_valid_csrf(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        async with _client() as client:
            login_response = await _login(client, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert login_response.status_code == 303
            dashboard = await client.get("/dashboard")
            csrf_token = _csrf_from_html(dashboard)

            missing = await client.post("/logout", data={})
            assert missing.status_code == 403
            invalid = await _logout(client, "invalid-token")
            assert invalid.status_code == 403
            assert len(await _sessions(auth_database, user.id)) == 1
            assert (await client.get("/api/v1/users/me")).status_code == 200

            valid = await _logout(client, csrf_token)
            assert valid.status_code == 303

    run_async(scenario())


def test_login_rate_limit_blocks_further_attempts(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        await _create_user(auth_database)
        async with _client() as client:
            csrf_token = await _csrf_token(client, "/login")
            for _ in range(5):
                response = await _login(
                    client,
                    email=VALID_EMAIL,
                    password="WrongPassword12345",
                    csrf_token=csrf_token,
                )
                assert response.status_code == 401
                assert LOGIN_ERROR in response.text

            blocked = await _login(
                client,
                email=VALID_EMAIL,
                password=VALID_PASSWORD,
                csrf_token=csrf_token,
            )
            assert blocked.status_code == 429
            assert "Слишком много попыток входа" in blocked.text
        assert await _count(auth_database, UserSession) == 0

    run_async(scenario())


def test_login_rate_limiter_window_and_memory_bounds() -> None:
    now = [0.0]
    limiter = LoginRateLimiter(
        max_attempts=2,
        window_seconds=60,
        max_entries=2,
        clock=lambda: now[0],
    )
    first_key = ("127.0.0.1", "first@example.com")
    second_key = ("127.0.0.1", "second@example.com")
    third_key = ("127.0.0.1", "third@example.com")

    assert limiter.is_allowed(first_key) is True
    limiter.record_failure(first_key)
    limiter.record_failure(first_key)
    assert limiter.is_allowed(first_key) is False

    now[0] = 61.0
    assert limiter.is_allowed(first_key) is True
    limiter.record_failure(first_key)
    limiter.record_failure(first_key)
    limiter.record_failure(second_key)
    limiter.record_failure(third_key)
    assert limiter.is_allowed(first_key) is True
    assert limiter.is_allowed(second_key) is True
    limiter.record_failure(third_key)
    assert limiter.is_allowed(third_key) is False
    limiter.reset(third_key)
    assert limiter.is_allowed(third_key) is True


def test_production_cookie_is_secure_even_if_setting_disabled(
    auth_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    async def scenario() -> None:
        await _create_user(auth_database)
        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
        assert get_session_cookie_secure() is True
        async with _client("https://test") as client:
            login_page = await client.get("/login")
            assert login_page.status_code == 200
            csrf_cookie = _cookie_header(login_page, CSRF_COOKIE_NAME)
            assert csrf_cookie is not None
            assert "secure" in csrf_cookie.lower()
            csrf_token = _csrf_from_html(login_page)

            response = await _login(
                client,
                email=VALID_EMAIL,
                password=VALID_PASSWORD,
                csrf_token=csrf_token,
            )
            assert response.status_code == 303
            session_cookie = _cookie_header(response, SESSION_COOKIE_NAME)
            assert session_cookie is not None
            assert "secure" in session_cookie.lower()
            assert "httponly" in session_cookie.lower()
            assert "samesite=lax" in session_cookie.lower()

    run_async(scenario())


def test_production_requires_csrf_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("CSRF_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="CSRF_SECRET"):
        get_csrf_secret()

    monkeypatch.setenv("CSRF_SECRET", "too-short")
    with pytest.raises(RuntimeError, match="32"):
        get_csrf_secret()


def test_html_redirects_and_guest_api_unauthorized(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        async with _client() as guest:
            dashboard = await guest.get("/dashboard")
            assert dashboard.status_code == 303
            assert dashboard.headers["location"] == "/login"
            index = await guest.get("/")
            assert index.status_code == 200
            assert "BrightToDo" in index.text
            assert 'href="/register"' in index.text
            assert 'href="/login"' in index.text
            me = await guest.get("/api/v1/users/me")
            assert me.status_code == 401
            assert "password_hash" not in me.text

        await _create_user(auth_database)
        async with _client() as client:
            login_response = await _login(client, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert login_response.status_code == 303
            for path in ("/login", "/register"):
                response = await client.get(path)
                assert response.status_code == 303
                assert response.headers["location"] == "/dashboard"
            index = await client.get("/")
            assert index.status_code == 200
            assert 'href="/dashboard"' in index.text
            assert (await client.get("/dashboard")).status_code == 200

    run_async(scenario())


def test_dashboard_executes_single_database_query(auth_database: str, run_async) -> None:
    from sqlalchemy import event

    async def scenario() -> None:
        await _create_user(auth_database)
        async with _client() as client:
            login_response = await _login(client, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert login_response.status_code == 303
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
                response = await client.get("/dashboard")
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", before_cursor_execute)
            assert response.status_code == 200
            assert len(statements) == 2
            combined = " ".join(statements).lower()
            assert "user_sessions" in combined
            assert "companies" in combined

    run_async(scenario())


def test_rehash_outdated_password_hash_on_login(auth_database: str, run_async) -> None:
    old_hasher = PasswordHasher(
        time_cost=1,
        memory_cost=8192,
        parallelism=1,
        hash_len=32,
        salt_len=16,
        type=Type.ID,
    )
    old_hash = old_hasher.hash(VALID_PASSWORD)

    async def scenario() -> None:
        async with _db_session(auth_database) as db:
            user = User(email=VALID_EMAIL, password_hash=old_hash)
            db.add(user)
            await db.commit()
            user_id = user.id

        async with _client() as client:
            response = await _login(client, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert response.status_code == 303

        async with _db_session(auth_database) as db:
            updated = await db.get(User, user_id)
            assert updated is not None
            assert updated.password_hash != old_hash
            assert updated.password_hash.startswith("$argon2id$")
            assert verify_password(VALID_PASSWORD, updated.password_hash) is True

    run_async(scenario())


def test_delete_expired_sessions_removes_only_expired(auth_database: str, run_async) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        now = datetime.now(UTC)
        await _insert_session(
            auth_database,
            user_id=user.id,
            raw_token="expired-token",
            created_at=now - timedelta(days=8),
            expires_at=now - timedelta(seconds=1),
        )
        await _insert_session(
            auth_database,
            user_id=user.id,
            raw_token="active-token",
            created_at=now,
            expires_at=now + timedelta(days=1),
        )
        async with _db_session(auth_database) as db:
            deleted = await delete_expired_sessions(db)
        assert deleted == 1
        sessions = await _sessions(auth_database, user.id)
        assert len(sessions) == 1
        assert sessions[0].token_hash == hash_session_token("active-token")

    run_async(scenario())


def test_concurrent_registration_of_same_email_creates_one_user(
    auth_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async def attempt() -> str:
            async with _db_session(auth_database) as db:
                try:
                    await register_user(
                        db,
                        email="race@example.com",
                        password=VALID_PASSWORD,
                    )
                    return "created"
                except EmailAlreadyRegisteredError:
                    return "exists"

        results = await asyncio.gather(attempt(), attempt(), attempt())
        assert results.count("created") == 1
        assert results.count("exists") == 2
        users = await _users(auth_database, email="race@example.com")
        assert len(users) == 1
        assert verify_password(VALID_PASSWORD, users[0].password_hash) is True

    run_async(scenario())


def test_is_email_unique_violation_checks_constraint() -> None:
    email_violation = IntegrityError(
        "INSERT",
        {},
        SimpleNamespace(
            sqlstate="23505",
            diag=SimpleNamespace(constraint_name="uq_users_email"),
        ),
    )
    other_constraint = IntegrityError(
        "INSERT",
        {},
        SimpleNamespace(
            sqlstate="23505",
            diag=SimpleNamespace(constraint_name="other_constraint"),
        ),
    )
    not_unique = IntegrityError(
        "INSERT",
        {},
        SimpleNamespace(
            sqlstate="23502",
            diag=SimpleNamespace(constraint_name="uq_users_email"),
        ),
    )
    assert is_email_unique_violation(email_violation) is True
    assert is_email_unique_violation(other_constraint) is False
    assert is_email_unique_violation(not_unique) is False


def test_csrf_token_is_bound_to_server_session_and_rotates(
    auth_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        user = await _create_user(auth_database)
        async with _client() as first, _client() as second:
            first_login = await _login(first, email=VALID_EMAIL, password=VALID_PASSWORD)
            second_login = await _login(second, email=VALID_EMAIL, password=VALID_PASSWORD)
            assert first_login.status_code == 303
            assert second_login.status_code == 303
            first_token = _session_token(first_login)
            second_token = _session_token(second_login)
            assert first_token != second_token
            first_dashboard = await first.get("/dashboard")
            second_dashboard = await second.get("/dashboard")
            assert first_dashboard.status_code == 200
            assert second_dashboard.status_code == 200
            first_csrf = _csrf_from_html(first_dashboard)
            second_csrf = _csrf_from_html(second_dashboard)
            assert first_csrf != second_csrf

            wrong_cookie = await second.post(
                "/logout",
                data={"csrf_token": first_csrf},
            )
            assert wrong_cookie.status_code == 403

            async with _client() as forged:
                mixed_headers = {
                    "Cookie": (
                        f"{SESSION_COOKIE_NAME}={second_token}; {CSRF_COOKIE_NAME}={first_csrf}"
                    )
                }
                mixed = await forged.post(
                    "/logout",
                    data={"csrf_token": first_csrf},
                    headers=mixed_headers,
                )
                assert mixed.status_code == 403
            assert len(await _sessions(auth_database, user.id)) == 2

            valid_logout = await second.post(
                "/logout",
                data={"csrf_token": second_csrf},
            )
            assert valid_logout.status_code == 303
            assert len(await _sessions(auth_database, user.id)) == 1

        async with _client() as client:
            login_page = await client.get("/login")
            guest_csrf = _csrf_from_html(login_page)
            login_response = await _login(
                client,
                email=VALID_EMAIL,
                password=VALID_PASSWORD,
                csrf_token=guest_csrf,
            )
            assert login_response.status_code == 303
            dashboard = await client.get("/dashboard")
            assert dashboard.status_code == 200
            bound_csrf = _csrf_from_html(dashboard)
            assert bound_csrf != guest_csrf
            logout_response = await _logout(client, bound_csrf)
            assert logout_response.status_code == 303
            logout_page = await client.get("/login")
            assert logout_page.status_code == 200
            new_guest_csrf = _csrf_from_html(logout_page)
            assert new_guest_csrf != bound_csrf

    run_async(scenario())


def test_full_user_scenario(auth_database: str, run_async) -> None:
    email = "full.scenario@example.com"
    password = "Полный сценарий 12345"

    async def scenario() -> None:
        async with _client() as client:
            registration = await _register(client, email=email, password=password)
            assert registration.status_code == 303
            assert registration.headers["location"] == "/login?registered=1"

            login_page = await client.get("/login?registered=1")
            assert login_page.status_code == 200
            assert "Регистрация завершена" in login_page.text
            csrf_token = _csrf_from_html(login_page)

            login_response = await _login(
                client,
                email=email,
                password=password,
                csrf_token=csrf_token,
            )
            assert login_response.status_code == 303
            assert login_response.headers["location"] == "/dashboard"
            raw_token = _session_token(login_response)

            dashboard = await client.get("/dashboard")
            assert dashboard.status_code == 200
            assert email in dashboard.text
            logout_csrf = _csrf_from_html(dashboard)

            me = await client.get("/api/v1/users/me")
            assert me.status_code == 200
            assert me.json()["email"] == email
            assert set(me.json()) == {"id", "email", "display_name", "created_at"}

            logout_response = await _logout(client, logout_csrf)
            assert logout_response.status_code == 303
            assert logout_response.headers["location"] == "/login"

            protected = await client.get("/dashboard")
            assert protected.status_code == 303
            assert protected.headers["location"] == "/login"
            assert (await client.get("/api/v1/users/me")).status_code == 401

            old_token_headers = {"Cookie": f"{SESSION_COOKIE_NAME}={raw_token}"}
            assert (
                await client.get("/api/v1/users/me", headers=old_token_headers)
            ).status_code == 401

            users = await _users(auth_database, email=email)
            assert len(users) == 1
            assert verify_password(password, users[0].password_hash) is True
            assert await _sessions(auth_database, users[0].id) == []

    run_async(scenario())
