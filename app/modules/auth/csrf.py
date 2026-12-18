from fastapi import Request, Response

from app.core.config import (
    get_csrf_cookie_name,
    get_csrf_secret,
    get_session_cookie_name,
    get_session_cookie_secure,
    get_session_ttl_seconds,
)
from app.core.security import (
    MAX_SESSION_TOKEN_LENGTH,
    constant_time_equals,
    generate_csrf_token,
    hash_session_token,
    sign_csrf_token,
    verify_signed_csrf_token,
)

MAX_CSRF_VALUE_LENGTH = 256
GUEST_CSRF_SCOPE = "guest"


def _session_csrf_scope(raw_session_token: str) -> str:
    return f"session:{hash_session_token(raw_session_token)}"


def get_request_csrf_scope(request: Request) -> str:
    raw_token = request.cookies.get(get_session_cookie_name())
    if raw_token and len(raw_token) <= MAX_SESSION_TOKEN_LENGTH:
        return _session_csrf_scope(raw_token)
    return GUEST_CSRF_SCOPE


def get_valid_csrf_value(request: Request) -> str | None:
    value = request.cookies.get(get_csrf_cookie_name())
    if not value or len(value) > MAX_CSRF_VALUE_LENGTH:
        return None
    scope = get_request_csrf_scope(request)
    if verify_signed_csrf_token(value, get_csrf_secret(), scope=scope) is None:
        return None
    return value


def create_csrf_value(scope: str = GUEST_CSRF_SCOPE) -> str:
    return sign_csrf_token(generate_csrf_token(), get_csrf_secret(), scope=scope)


def create_session_csrf_value(raw_session_token: str) -> str:
    return create_csrf_value(_session_csrf_scope(raw_session_token))


def set_csrf_cookie(response: Response, value: str) -> None:
    response.set_cookie(
        key=get_csrf_cookie_name(),
        value=value,
        max_age=get_session_ttl_seconds(),
        path="/",
        httponly=True,
        samesite="lax",
        secure=get_session_cookie_secure(),
    )


def is_valid_csrf_submission(request: Request, form_value: object) -> bool:
    if not isinstance(form_value, str) or len(form_value) > MAX_CSRF_VALUE_LENGTH:
        return False
    cookie_value = request.cookies.get(get_csrf_cookie_name())
    if not cookie_value or len(cookie_value) > MAX_CSRF_VALUE_LENGTH:
        return False
    if not constant_time_equals(cookie_value, form_value):
        return False
    scope = get_request_csrf_scope(request)
    return verify_signed_csrf_token(cookie_value, get_csrf_secret(), scope=scope) is not None
