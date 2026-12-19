import os
import secrets
from urllib.parse import urlsplit

APP_NAME = "BrightToDo"
APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
APP_DEBUG = (
    os.getenv("APP_DEBUG", "false").strip().lower() in {"1", "true", "yes", "on"}
    and APP_ENV != "production"
)

DEFAULT_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
DEFAULT_SESSION_COOKIE_NAME = "brighttodo_session"
DEFAULT_CSRF_COOKIE_NAME = "brighttodo_csrf"
DEFAULT_LOGIN_RATE_LIMIT_MAX_ATTEMPTS = 5
DEFAULT_LOGIN_RATE_LIMIT_WINDOW_SECONDS = 15 * 60
DEFAULT_REALTIME_REVALIDATE_SECONDS = 15
MIN_CSRF_SECRET_BYTES = 32

_ephemeral_csrf_secret: bytes | None = None


def get_app_env() -> str:
    return os.getenv("APP_ENV", "development").strip().lower()


def get_database_url() -> str:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("Не задана переменная окружения DATABASE_URL")
    return database_url


def _get_positive_int_env(name: str, default: int) -> int:
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default
    try:
        value = int(raw_value)
    except ValueError:
        raise RuntimeError(f"Переменная окружения {name} должна быть целым числом") from None
    if value <= 0:
        raise RuntimeError(f"Переменная окружения {name} должна быть больше нуля")
    return value


def get_session_ttl_seconds() -> int:
    return _get_positive_int_env("SESSION_TTL_SECONDS", DEFAULT_SESSION_TTL_SECONDS)


def get_session_cookie_name() -> str:
    return os.getenv("SESSION_COOKIE_NAME", "").strip() or DEFAULT_SESSION_COOKIE_NAME


def get_csrf_cookie_name() -> str:
    return os.getenv("CSRF_COOKIE_NAME", "").strip() or DEFAULT_CSRF_COOKIE_NAME


def get_session_cookie_secure() -> bool:
    env = get_app_env()
    if env == "production":
        return True
    raw_value = os.getenv("SESSION_COOKIE_SECURE")
    if raw_value is None or not raw_value.strip():
        return True
    value = raw_value.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return env not in {"development", "testing"}
    raise RuntimeError("Переменная окружения SESSION_COOKIE_SECURE должна быть true или false")


def get_csrf_secret() -> bytes:
    global _ephemeral_csrf_secret
    raw_value = os.getenv("CSRF_SECRET")
    if raw_value:
        secret = raw_value.encode("utf-8")
        if len(secret) < MIN_CSRF_SECRET_BYTES:
            raise RuntimeError("CSRF_SECRET должен содержать не менее 32 байт")
        return secret
    if get_app_env() == "production":
        raise RuntimeError("Не задана переменная окружения CSRF_SECRET")
    if _ephemeral_csrf_secret is None:
        _ephemeral_csrf_secret = secrets.token_bytes(MIN_CSRF_SECRET_BYTES)
    return _ephemeral_csrf_secret


def get_login_rate_limit_max_attempts() -> int:
    return _get_positive_int_env(
        "LOGIN_RATE_LIMIT_MAX_ATTEMPTS", DEFAULT_LOGIN_RATE_LIMIT_MAX_ATTEMPTS
    )


def get_login_rate_limit_window_seconds() -> int:
    return _get_positive_int_env(
        "LOGIN_RATE_LIMIT_WINDOW_SECONDS", DEFAULT_LOGIN_RATE_LIMIT_WINDOW_SECONDS
    )


def get_realtime_revalidate_seconds() -> int:
    return _get_positive_int_env("REALTIME_REVALIDATE_SECONDS", DEFAULT_REALTIME_REVALIDATE_SECONDS)


def get_allowed_origins() -> tuple[str, ...]:
    raw_value = os.getenv("ALLOWED_ORIGINS", "")
    origins: list[str] = []
    for part in raw_value.split(","):
        value = part.strip().rstrip("/")
        if not value:
            continue
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path:
            raise RuntimeError(
                "Каждый Origin в ALLOWED_ORIGINS должен иметь вид http(s)://host[:port]"
            )
        origins.append(f"{parsed.scheme}://{parsed.netloc}".lower())
    if not origins and get_app_env() == "production":
        raise RuntimeError("В production необходимо явно задать ALLOWED_ORIGINS")
    return tuple(dict.fromkeys(origins))


def validate_runtime_config() -> None:
    get_database_url()
    if get_app_env() == "production":
        get_csrf_secret()
        get_allowed_origins()
