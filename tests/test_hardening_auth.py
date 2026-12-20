import asyncio
import hashlib
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app.main import app
from app.modules.auth.models import UserSession
from app.modules.companies.invitations import INVITATION_COOKIE_NAME
from app.modules.companies.models import CompanyInvitation, CompanyMember
from app.modules.users.models import User
from tests import project_support as support

LOGIN_ERROR = "Неверная почта или пароль"
RATE_LIMIT_ERROR = "Слишком много попыток входа"
REGISTER_RATE_LIMIT_ERROR = "Слишком много попыток регистрации"
INVITATION_COOKIE = INVITATION_COOKIE_NAME


def _client(ip: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(ip, 12345)),
        base_url="http://test",
    )


def _csrf(response: httpx.Response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match is not None, response.text
    return match.group(1)


def _cookie_header(response: httpx.Response, name: str) -> str | None:
    prefix = f"{name}="
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(prefix):
            return header
    return None


def _cookie_value(header: str) -> str:
    return header.split(";", 1)[0].split("=", 1)[1]


async def _login_page_csrf(client: httpx.AsyncClient) -> str:
    page = await client.get("/login")
    assert page.status_code == 200
    return _csrf(page)


async def _login(
    client: httpx.AsyncClient,
    *,
    email: str,
    password: str,
    csrf: str | None = None,
) -> httpx.Response:
    if csrf is None:
        csrf = await _login_page_csrf(client)
    return await client.post(
        "/login",
        data={"csrf_token": csrf, "email": email, "password": password},
    )


async def _register(
    client: httpx.AsyncClient,
    *,
    email: str,
    password: str = support.PASSWORD,
    csrf: str | None = None,
    extra: dict[str, str] | None = None,
) -> httpx.Response:
    if csrf is None:
        page = await client.get("/register")
        assert page.status_code == 200
        csrf = _csrf(page)
    data = {
        "csrf_token": csrf,
        "email": email,
        "display_name": "",
        "password": password,
        "password_confirmation": password,
    }
    if extra:
        data.update(extra)
    return await client.post("/register", data=data)


async def _create_invitation(
    owner_client: httpx.AsyncClient,
    owner_csrf: str,
    company_id,
    role_id,
) -> str:
    response = await owner_client.post(
        f"/companies/{company_id}/invitations",
        data={"csrf_token": owner_csrf, "role_id": str(role_id)},
    )
    assert response.status_code == 303, response.text
    header = _cookie_header(response, "brighttodo_created_invitation")
    assert header is not None
    return _cookie_value(header)


async def _invitation_row(database_url: str, token: str) -> CompanyInvitation:
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    async with support._db_session(database_url) as db:
        invitation = (
            await db.execute(
                select(CompanyInvitation).where(CompanyInvitation.token_hash == token_hash)
            )
        ).scalar_one()
        return invitation


async def _user_by_email(database_url: str, email: str) -> User | None:
    async with support._db_session(database_url) as db:
        return (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()


async def _count_rows(database_url: str, model) -> int:
    async with support._db_session(database_url) as db:
        return int((await db.execute(select(func.count()).select_from(model))).scalar_one())


async def _membership_role(database_url: str, company_id, user_id):
    async with support._db_session(database_url) as db:
        from app.modules.companies.models import CompanyRole

        member = (
            await db.execute(
                select(CompanyMember).where(
                    CompanyMember.company_id == company_id,
                    CompanyMember.user_id == user_id,
                )
            )
        ).scalar_one()
        role = await db.get(CompanyRole, member.role_id)
        return member, role


def test_login_pair_limit_retry_after_identical_errors_and_other_ip_not_blocked(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "900")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS", "900")

    async def scenario() -> None:
        await support._create_user(project_database, "pair@example.com")
        ip = "203.0.113.10"
        async with _client(ip) as client:
            csrf = await _login_page_csrf(client)
            wrong_password = await _login(
                client,
                email="pair@example.com",
                password="WrongPassword12345",
                csrf=csrf,
            )
            assert wrong_password.status_code == 401
            assert LOGIN_ERROR in wrong_password.text
            unknown_email = await _login(
                client,
                email="unknown@example.com",
                password="WrongPassword12345",
                csrf=csrf,
            )
            assert unknown_email.status_code == 401
            assert LOGIN_ERROR in unknown_email.text
            assert "не найден" not in unknown_email.text.lower()
            assert unknown_email.text.count(LOGIN_ERROR) == wrong_password.text.count(LOGIN_ERROR)

            blocked_after_first = await _login(
                client,
                email="pair@example.com",
                password="WrongPassword12345",
                csrf=csrf,
            )
            assert blocked_after_first.status_code == 401
            blocked = await _login(
                client,
                email="pair@example.com",
                password=support.PASSWORD,
                csrf=csrf,
            )
            assert blocked.status_code == 429
            assert RATE_LIMIT_ERROR in blocked.text
            retry_after = int(blocked.headers["Retry-After"])
            assert 1 <= retry_after <= 900
        assert await _count_rows(project_database, UserSession) == 0

        # Другой IP не блокируется из-за пары IP+email, аккаунт не заблокирован глобально.
        async with _client("203.0.113.11") as other_ip:
            response = await _login(
                other_ip,
                email="pair@example.com",
                password=support.PASSWORD,
            )
            assert response.status_code == 303
            assert response.headers["location"] == "/dashboard"

    run_async(scenario())


def test_login_success_resets_pair_but_not_ip_limit(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "900")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS", "900")

    async def scenario() -> None:
        await support._create_user(project_database, "reset@example.com")
        ip = "203.0.113.20"
        for _ in range(4):
            async with _client(ip) as client:
                response = await _login(
                    client,
                    email="reset@example.com",
                    password="WrongPassword12345",
                )
                assert response.status_code == 401
        async with _client(ip) as client:
            success = await _login(
                client,
                email="reset@example.com",
                password=support.PASSWORD,
            )
            assert success.status_code == 303
        # Пара сброшена успешным входом: ещё 4 ошибки подряд не дают 429.
        for _ in range(4):
            async with _client(ip) as client:
                response = await _login(
                    client,
                    email="reset@example.com",
                    password="WrongPassword12345",
                )
                assert response.status_code == 401

    run_async(scenario())


def test_login_success_does_not_reset_common_ip_limit(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "900")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_ATTEMPTS", "6")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS", "900")

    async def scenario() -> None:
        await support._create_user(project_database, "reset@example.com")
        await support._create_user(project_database, "other@example.com")
        ip = "203.0.113.22"
        for _ in range(4):
            async with _client(ip) as client:
                response = await _login(
                    client,
                    email="reset@example.com",
                    password="WrongPassword12345",
                )
                assert response.status_code == 401
        async with _client(ip) as client:
            assert (
                await _login(
                    client,
                    email="reset@example.com",
                    password=support.PASSWORD,
                )
            ).status_code == 303
        # Успешный вход сбросил только пару, общий IP-счётчик остался равен 4.
        for _ in range(2):
            async with _client(ip) as client:
                assert (
                    await _login(
                        client,
                        email="other@example.com",
                        password="WrongPassword12345",
                    )
                ).status_code == 401
        async with _client(ip) as client:
            blocked = await _login(
                client,
                email="other@example.com",
                password=support.PASSWORD,
            )
            assert blocked.status_code == 429
            assert RATE_LIMIT_ERROR in blocked.text
            assert int(blocked.headers["Retry-After"]) >= 1

        async with _client("203.0.113.23") as other_ip:
            assert (
                await _login(
                    other_ip,
                    email="other@example.com",
                    password=support.PASSWORD,
                )
            ).status_code == 303

    run_async(scenario())


def test_registration_rate_limit_blocks_before_hashing_with_retry_after(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("REGISTER_RATE_LIMIT_ATTEMPTS", "2")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_WINDOW_SECONDS", "1800")
    import app.modules.auth.service as auth_service

    original_hash = auth_service.hash_password
    hashed_passwords: list[str] = []

    def tracked_hash(password: str) -> str:
        hashed_passwords.append(password)
        return original_hash(password)

    monkeypatch.setattr(auth_service, "hash_password", tracked_hash)

    async def scenario() -> None:
        async with _client("203.0.113.30") as client:
            csrf = await _login_page_csrf(client)
            invalid = await _register(client, email="not-an-email", csrf=csrf)
            assert invalid.status_code == 400
            created = await _register(client, email="first@example.com", csrf=csrf)
            assert created.status_code == 303
            assert hashed_passwords == [support.PASSWORD]
            csrf = await _login_page_csrf(client)
            blocked = await _register(client, email="second@example.com", csrf=csrf)
            assert blocked.status_code == 429
            assert REGISTER_RATE_LIMIT_ERROR in blocked.text
            assert "REGISTER_RATE_LIMIT" not in blocked.text
            assert hashed_passwords == [support.PASSWORD]
            retry_after = int(blocked.headers["Retry-After"])
            assert 1 <= retry_after <= 1800
            assert await _user_by_email(project_database, "second@example.com") is None

        async with _client("203.0.113.31") as other_ip:
            response = await _register(other_ip, email="second@example.com")
            assert response.status_code == 303

    run_async(scenario())


def test_invite_only_closed_registration_and_existing_login_preserved(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("REGISTRATION_MODE", "invite_only")

    async def scenario() -> None:
        await support._create_user(project_database, "existing@example.com")
        async with _client() as client:
            page = await client.get("/register")
            assert page.status_code == 200
            assert "Регистрация новых пользователей сейчас закрыта" in page.text
            assert 'action="/register"' not in page.text
            csrf = await _login_page_csrf(client)
            direct = await _register(client, email="new@example.com", csrf=csrf)
            assert direct.status_code == 403
            assert "Регистрация новых пользователей сейчас закрыта" in direct.text
            assert await _user_by_email(project_database, "new@example.com") is None

            login = await _login(
                client,
                email="existing@example.com",
                password=support.PASSWORD,
            )
            assert login.status_code == 303
            assert login.headers["location"] == "/dashboard"

    run_async(scenario())


def test_invite_only_registration_joins_by_invitation_atomically_with_invited_role(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("REGISTRATION_MODE", "invite_only")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner-invite@example.com")
        async with _client() as owner_client:
            owner_csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(
                owner_client, owner_csrf, "Компания приглашения"
            )
            viewer_role = await support._role_by_key(project_database, company_id, "viewer")
            owner_role = await support._role_by_key(project_database, company_id, "owner")
            token = await _create_invitation(owner_client, owner_csrf, company_id, viewer_role.id)

        async with _client() as guest:
            invitation_page = await guest.get(f"/invitations/{token}")
            assert invitation_page.status_code == 200
            assert "Зарегистрироваться" in invitation_page.text
            register_page = await guest.get("/register")
            assert register_page.status_code == 200
            assert "Регистрация по приглашению" in register_page.text
            assert "Компания приглашения" in register_page.text
            csrf = _csrf(register_page)
            assert 'name="invitation_token"' in register_page.text
            response = await _register_invited(
                guest,
                csrf=csrf,
                role_id=owner_role.id,
                password=support.PASSWORD,
            )
            assert response.status_code == 303, response.text
            assert response.headers["location"] == "/login?registered=1&invited=1"
            cleared = _cookie_header(response, INVITATION_COOKIE)
            assert cleared is not None
            assert "Max-Age=0" in cleared or "max-age=0" in cleared
            login_page = await guest.get("/login?registered=1&invited=1")
            assert login_page.status_code == 200
            assert "Вы вступили в компанию" in login_page.text

            existing = await _user_by_email(project_database, "invited@example.com")
            assert existing is not None
            assert existing.password_hash.startswith("$argon2id$")
            assert support.PASSWORD not in existing.password_hash
            assert support.PASSWORD not in response.text
            _member, member_role = await _membership_role(project_database, company_id, existing.id)
            assert member_role.system_key == "viewer"
            invitation = await _invitation_row(project_database, token)
            assert invitation.used_at is not None
            assert invitation.accepted_by == existing.id
            assert invitation.token_hash == hashlib.sha256(token.encode()).hexdigest()
            assert invitation.token_hash != token
            # В новой сессии вход ведёт в личный кабинет, а не к повторному принятию.
            async with _client() as logged_in:
                login = await _login(
                    logged_in,
                    email="invited@example.com",
                    password=support.PASSWORD,
                )
                assert login.status_code == 303
                assert login.headers["location"] == "/dashboard"
                dashboard = await logged_in.get("/dashboard")
                assert dashboard.status_code == 200
                assert "Компания приглашения" in dashboard.text

    run_async(scenario())


async def _register_invited(
    client: httpx.AsyncClient,
    *,
    csrf: str,
    role_id,
    password: str,
) -> httpx.Response:
    # Поля роли из формы не должны влиять на роль участника.
    return await _register(
        client,
        email="invited@example.com",
        password=password,
        csrf=csrf,
        extra={
            "display_name": "Приглашённый",
            "invitation_token": "",
            "role_id": str(role_id),
            "role": "owner",
            "company_name": "Подмена",
        },
    )


async def _complete_invited_registration(invitation_token: str, email: str) -> int:
    async with _client() as client:
        client.cookies.set(INVITATION_COOKIE, invitation_token)
        csrf = await _login_page_csrf(client)
        response = await _register(
            client,
            email=email,
            csrf=csrf,
            extra={"invitation_token": invitation_token},
        )
        return response.status_code


@pytest.mark.parametrize("mode", ["revoked", "expired", "used", "invalid"])
def test_invite_only_invalid_invitation_states_do_not_create_users(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
    mode: str,
) -> None:
    monkeypatch.setenv("REGISTRATION_MODE", "invite_only")

    async def scenario() -> None:
        owner = await support._create_user(project_database, f"owner-{mode}@example.com")
        async with _client() as owner_client:
            owner_csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, owner_csrf)
            viewer_role = await support._role_by_key(project_database, company_id, "viewer")
            token = await _create_invitation(owner_client, owner_csrf, company_id, viewer_role.id)
            if mode == "revoked":
                invitation = await _invitation_row(project_database, token)
                revoke = await owner_client.post(
                    f"/companies/{company_id}/invitations/{invitation.id}/revoke",
                    data={"csrf_token": owner_csrf},
                )
                assert revoke.status_code == 303

        if mode == "expired":
            invitation = await _invitation_row(project_database, token)
            async with support._db_session(project_database) as db:
                row = await db.get(CompanyInvitation, invitation.id)
                assert row is not None
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                await db.commit()
        elif mode == "used":
            first = await _complete_invited_registration(token, "first-used@example.com")
            assert first == 303

        attempt_token = "bad-token" if mode == "invalid" else token
        async with _client("203.0.113.40") as guest:
            guest.cookies.set(INVITATION_COOKIE, attempt_token)
            csrf = await _login_page_csrf(guest)
            response = await _register(
                guest,
                email=f"attempt-{mode}@example.com",
                csrf=csrf,
                extra={"invitation_token": attempt_token},
            )
            assert response.status_code in {400, 404}
            assert response.status_code not in {200, 201, 303}
            assert "Регистрация" in response.text
            assert await _user_by_email(project_database, f"attempt-{mode}@example.com") is None
        if mode != "used":
            invitation = await _invitation_row(project_database, token)
            assert invitation.used_at is None

    run_async(scenario())


def test_invite_only_existing_email_and_invalid_inviter_leave_invitation_unused(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("REGISTRATION_MODE", "invite_only")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner-rollback@example.com")
        existing = await support._create_user(project_database, "exists@example.com")
        async with _client() as owner_client:
            owner_csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, owner_csrf)
            viewer_role = await support._role_by_key(project_database, company_id, "viewer")
            token_existing = await _create_invitation(
                owner_client, owner_csrf, company_id, viewer_role.id
            )
            token_inviter = await _create_invitation(
                owner_client, owner_csrf, company_id, viewer_role.id
            )

        async with _client() as guest:
            guest.cookies.set(INVITATION_COOKIE, token_existing)
            csrf = await _login_page_csrf(guest)
            conflict = await _register(
                guest,
                email=existing.email,
                csrf=csrf,
                extra={"invitation_token": token_existing},
            )
            assert conflict.status_code == 409
            assert "уже зарегистрирован" in conflict.text
            assert support.PASSWORD not in conflict.text
        invitation_existing = await _invitation_row(project_database, token_existing)
        assert invitation_existing.used_at is None
        assert invitation_existing.accepted_by is None
        assert await _count_rows(project_database, User) == 2

        invitation_inviter = await _invitation_row(project_database, token_inviter)
        async with support._db_session(project_database) as db:
            row = await db.get(CompanyInvitation, invitation_inviter.id)
            assert row is not None
            row.created_by = existing.id  # пользователь не состоит в компании
            await db.commit()
        async with _client() as guest:
            guest.cookies.set(INVITATION_COOKIE, token_inviter)
            csrf = await _login_page_csrf(guest)
            failed = await _register(
                guest,
                email="new-after-rollback@example.com",
                csrf=csrf,
                extra={"invitation_token": token_inviter},
            )
            assert failed.status_code == 400
            assert "пригласивший не состоит" in failed.text
        assert await _user_by_email(project_database, "new-after-rollback@example.com") is None
        invitation_inviter_after = await _invitation_row(project_database, token_inviter)
        assert invitation_inviter_after.used_at is None
        assert invitation_inviter_after.accepted_by is None
        assert await _count_rows(project_database, User) == 2

    run_async(scenario())


def test_invite_only_concurrent_registration_with_same_invitation_has_single_winner(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("REGISTRATION_MODE", "invite_only")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner-race@example.com")
        async with _client() as owner_client:
            owner_csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, owner_csrf)
            viewer_role = await support._role_by_key(project_database, company_id, "viewer")
            token = await _create_invitation(owner_client, owner_csrf, company_id, viewer_role.id)

        async def attempt(ip: str, email: str) -> httpx.Response:
            async with _client(ip) as client:
                client.cookies.set(INVITATION_COOKIE, token)
                csrf = await _login_page_csrf(client)
                return await _register(
                    client,
                    email=email,
                    csrf=csrf,
                    extra={"invitation_token": token},
                )

        responses = await asyncio.gather(
            attempt("203.0.113.50", "winner-a@example.com"),
            attempt("203.0.113.51", "winner-b@example.com"),
        )
        statuses = sorted(response.status_code for response in responses)
        assert statuses[0] == 303, [response.text for response in responses]
        assert statuses[1] in {400, 409}
        published_users = [
            await _user_by_email(project_database, "winner-a@example.com"),
            await _user_by_email(project_database, "winner-b@example.com"),
        ]
        created_users = [user for user in published_users if user is not None]
        assert len(created_users) == 1
        assert await _count_rows(project_database, User) == 2
        memberships = await _count_rows(project_database, CompanyMember)
        assert memberships == 2
        invitation = await _invitation_row(project_database, token)
        assert invitation.used_at is not None
        assert invitation.accepted_by == created_users[0].id

    run_async(scenario())
