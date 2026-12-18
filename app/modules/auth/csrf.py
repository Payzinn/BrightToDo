from fastapi import Request, Response

from app.core.config import (
    get_csrf_cookie_name,
    get_csrf_secret,
    get_session_cookie_secure,
    get_session_ttl_seconds,
)
from app.core.security import (
    constant_time_equals,
    generate_csrf_token,
    sign_csrf_token,
    verify_signed_csrf_token,
)

MAX_CSRF_VALUE_LENGTH = 256


def get_valid_csrf_value(request: Request) -> str | None:
    value = request.cookies.get(get_csrf_cookie_name())
    if not value or len(value) > MAX_CSRF_VALUE_LENGTH:
        return None
    if verify_signed_csrf_token(value, get_csrf_secret()) is None:
        return None
    return value


def create_csrf_value() -> str:
    return sign_csrf_token(generate_csrf_token(), get_csrf_secret())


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
    return verify_signed_csrf_token(cookie_value, get_csrf_secret()) is not None
