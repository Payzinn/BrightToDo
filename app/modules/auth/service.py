import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import (
    get_login_ip_rate_limit_attempts,
    get_login_ip_rate_limit_window_seconds,
    get_login_rate_limit_max_attempts,
    get_login_rate_limit_window_seconds,
    get_session_ttl_seconds,
)
from app.core.security import (
    generate_session_token,
    hash_password,
    hash_session_token,
    password_needs_rehash,
    verify_password,
)
from app.modules.auth.models import UserSession
from app.modules.auth.rate_limit import LoginRateLimiter
from app.modules.realtime.notifications import publish_access_changed
from app.modules.users.models import User, normalize_email

DUMMY_PASSWORD_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$uvLge/ytXAiPMkVOgc7fUA$"
    "gfXadn2GYAkcMwsrIS6SkmDBtc3d9orbNoFZ7V9RWOk"
)
EMAIL_UNIQUE_CONSTRAINT = "uq_users_email"
POSTGRES_UNIQUE_VIOLATION = "23505"
MAX_SESSION_TOKEN_LENGTH = 256

login_rate_limiter = LoginRateLimiter()
login_ip_rate_limiter = LoginRateLimiter()
registration_rate_limiter = LoginRateLimiter()


class EmailAlreadyRegisteredError(Exception):
    pass


class LoginRateLimitedError(Exception):
    def __init__(self, retry_after_seconds: int = 1) -> None:
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__("Слишком много попыток входа. Попробуйте позже.")


def is_email_unique_violation(error: IntegrityError) -> bool:
    orig = error.orig
    diagnostic = getattr(orig, "diag", None)
    constraint_name = getattr(diagnostic, "constraint_name", None)
    sqlstate = getattr(orig, "sqlstate", None)
    return sqlstate == POSTGRES_UNIQUE_VIOLATION and constraint_name == EMAIL_UNIQUE_CONSTRAINT


async def register_user(
    db: AsyncSession,
    *,
    email: str,
    password: str,
    display_name: str | None = None,
) -> User:
    normalized_email = normalize_email(email)
    password_hash = await asyncio.to_thread(hash_password, password)
    user = User(
        email=normalized_email,
        password_hash=password_hash,
        display_name=display_name,
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError as error:
        await db.rollback()
        if is_email_unique_violation(error):
            raise EmailAlreadyRegisteredError from error
        raise
    return user


async def _verify_credentials(
    db: AsyncSession,
    normalized_email: str,
    password: str,
) -> User | None:
    result = await db.execute(select(User).where(User.email == normalized_email))
    user = result.scalar_one_or_none()
    if user is None:
        await asyncio.to_thread(verify_password, password, DUMMY_PASSWORD_HASH)
        return None
    password_matches = await asyncio.to_thread(verify_password, password, user.password_hash)
    if not password_matches:
        return None
    if password_needs_rehash(user.password_hash):
        user.password_hash = await asyncio.to_thread(hash_password, password)
    return user


async def login_user(
    db: AsyncSession,
    *,
    email: str,
    password: str,
    client_ip: str,
) -> tuple[User, str] | None:
    normalized_email = normalize_email(email)
    rate_limit_key = (client_ip, normalized_email)
    ip_rate_limit_key = (client_ip,)
    max_attempts = get_login_rate_limit_max_attempts()
    window_seconds = get_login_rate_limit_window_seconds()
    ip_max_attempts = get_login_ip_rate_limit_attempts()
    ip_window_seconds = get_login_ip_rate_limit_window_seconds()
    pair_allowed = login_rate_limiter.is_allowed(
        rate_limit_key,
        max_attempts=max_attempts,
        window_seconds=window_seconds,
    )
    ip_allowed = login_ip_rate_limiter.is_allowed(
        ip_rate_limit_key,
        max_attempts=ip_max_attempts,
        window_seconds=ip_window_seconds,
    )
    if not pair_allowed or not ip_allowed:
        retry_after = 0
        if not pair_allowed:
            retry_after = max(
                retry_after,
                login_rate_limiter.retry_after_seconds(
                    rate_limit_key,
                    max_attempts=max_attempts,
                    window_seconds=window_seconds,
                ),
            )
        if not ip_allowed:
            retry_after = max(
                retry_after,
                login_ip_rate_limiter.retry_after_seconds(
                    ip_rate_limit_key,
                    max_attempts=ip_max_attempts,
                    window_seconds=ip_window_seconds,
                ),
            )
        raise LoginRateLimitedError(retry_after)

    user = await _verify_credentials(db, normalized_email, password)
    if user is None:
        login_rate_limiter.record_failure(rate_limit_key, window_seconds=window_seconds)
        login_ip_rate_limiter.record_failure(ip_rate_limit_key, window_seconds=ip_window_seconds)
        return None

    now = datetime.now(UTC)
    token = generate_session_token()
    db.add(
        UserSession(
            user_id=user.id,
            token_hash=hash_session_token(token),
            created_at=now,
            expires_at=now + timedelta(seconds=get_session_ttl_seconds()),
        )
    )
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    login_rate_limiter.reset(rate_limit_key)
    return user, token


async def get_user_by_session_hash(db: AsyncSession, token_hash: str) -> User | None:
    result = await db.execute(
        select(User)
        .join(UserSession, UserSession.user_id == User.id)
        .where(
            UserSession.token_hash == token_hash,
            UserSession.expires_at > datetime.now(UTC),
        )
    )
    return result.scalar_one_or_none()


async def get_user_by_session_token(db: AsyncSession, raw_token: str) -> User | None:
    if not raw_token or len(raw_token) > MAX_SESSION_TOKEN_LENGTH:
        return None
    return await get_user_by_session_hash(db, hash_session_token(raw_token))


async def logout_user(db: AsyncSession, raw_token: str | None) -> None:
    if not raw_token or len(raw_token) > MAX_SESSION_TOKEN_LENGTH:
        return
    token_hash = hash_session_token(raw_token)
    session = (
        await db.execute(select(UserSession).where(UserSession.token_hash == token_hash))
    ).scalar_one_or_none()
    if session is None:
        return
    await db.execute(delete(UserSession).where(UserSession.token_hash == token_hash))
    await publish_access_changed(db, user_id=session.user_id)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def delete_expired_sessions(db: AsyncSession) -> int:
    result = await db.execute(
        delete(UserSession).where(UserSession.expires_at <= datetime.now(UTC))
    )
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return int(result.rowcount or 0)
