import os
import re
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
DEFAULT_REGISTRATION_MODE = "open"
REGISTRATION_MODES = frozenset({"open", "invite_only"})
DEFAULT_LOGIN_RATE_LIMIT_MAX_ATTEMPTS = 5
DEFAULT_LOGIN_RATE_LIMIT_WINDOW_SECONDS = 15 * 60
DEFAULT_LOGIN_IP_RATE_LIMIT_ATTEMPTS = 30
DEFAULT_LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS = 15 * 60
DEFAULT_REGISTER_RATE_LIMIT_ATTEMPTS = 5
DEFAULT_REGISTER_RATE_LIMIT_WINDOW_SECONDS = 30 * 60
DEFAULT_INVITATION_RATE_LIMIT_ATTEMPTS = 20
DEFAULT_INVITATION_RATE_LIMIT_WINDOW_SECONDS = 10 * 60
DEFAULT_MAX_OWNED_COMPANIES = 10
DEFAULT_MAX_PROJECTS_PER_COMPANY = 100
DEFAULT_MAX_ACTIVE_TASKS_PER_BOARD = 3000
DEFAULT_MAX_ACTIVE_INVITATIONS_PER_COMPANY = 100
DEFAULT_WS_MAX_CONNECTIONS_PER_USER = 10
DEFAULT_WS_MAX_CONNECTIONS_PER_IP = 100
DEFAULT_WS_MAX_CONNECTIONS_TOTAL = 500
DEFAULT_MAX_JSON_BODY_BYTES = 256 * 1024
MAX_RATE_LIMIT_ATTEMPTS = 10_000
MAX_RATE_LIMIT_WINDOW_SECONDS = 30 * 24 * 60 * 60
MAX_QUOTA_VALUE = 1_000_000
MAX_WS_CONNECTIONS_VALUE = 100_000
MAX_JSON_BODY_BYTES_LIMIT = 16 * 1024 * 1024
DEFAULT_REALTIME_REVALIDATE_SECONDS = 15
MIN_CSRF_SECRET_BYTES = 32
_INTEGER_PATTERN = re.compile(r"[+-]?[0-9]+")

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


def _get_bounded_int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default
    cleaned = raw_value.strip()
    if not _INTEGER_PATTERN.fullmatch(cleaned):
        raise RuntimeError(f"Переменная окружения {name} должна быть целым числом")
    value = int(cleaned)
    if value < minimum or value > maximum:
        raise RuntimeError(
            f"Переменная окружения {name} должна быть в диапазоне от {minimum} до {maximum}"
        )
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


def get_registration_mode() -> str:
    raw_value = os.getenv("REGISTRATION_MODE")
    if raw_value is None or not raw_value.strip():
        return DEFAULT_REGISTRATION_MODE
    value = raw_value.strip().lower()
    if value not in REGISTRATION_MODES:
        raise RuntimeError(
            "Переменная окружения REGISTRATION_MODE должна быть open или invite_only"
        )
    return value


def get_login_rate_limit_max_attempts() -> int:
    return _get_bounded_int_env(
        "LOGIN_RATE_LIMIT_MAX_ATTEMPTS",
        DEFAULT_LOGIN_RATE_LIMIT_MAX_ATTEMPTS,
        minimum=1,
        maximum=MAX_RATE_LIMIT_ATTEMPTS,
    )


def get_login_rate_limit_window_seconds() -> int:
    return _get_bounded_int_env(
        "LOGIN_RATE_LIMIT_WINDOW_SECONDS",
        DEFAULT_LOGIN_RATE_LIMIT_WINDOW_SECONDS,
        minimum=1,
        maximum=MAX_RATE_LIMIT_WINDOW_SECONDS,
    )


def get_login_ip_rate_limit_attempts() -> int:
    return _get_bounded_int_env(
        "LOGIN_IP_RATE_LIMIT_ATTEMPTS",
        DEFAULT_LOGIN_IP_RATE_LIMIT_ATTEMPTS,
        minimum=1,
        maximum=MAX_RATE_LIMIT_ATTEMPTS,
    )


def get_login_ip_rate_limit_window_seconds() -> int:
    return _get_bounded_int_env(
        "LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS",
        DEFAULT_LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS,
        minimum=1,
        maximum=MAX_RATE_LIMIT_WINDOW_SECONDS,
    )


def get_register_rate_limit_attempts() -> int:
    return _get_bounded_int_env(
        "REGISTER_RATE_LIMIT_ATTEMPTS",
        DEFAULT_REGISTER_RATE_LIMIT_ATTEMPTS,
        minimum=1,
        maximum=MAX_RATE_LIMIT_ATTEMPTS,
    )


def get_register_rate_limit_window_seconds() -> int:
    return _get_bounded_int_env(
        "REGISTER_RATE_LIMIT_WINDOW_SECONDS",
        DEFAULT_REGISTER_RATE_LIMIT_WINDOW_SECONDS,
        minimum=1,
        maximum=MAX_RATE_LIMIT_WINDOW_SECONDS,
    )


def get_invitation_rate_limit_attempts() -> int:
    return _get_bounded_int_env(
        "INVITATION_RATE_LIMIT_ATTEMPTS",
        DEFAULT_INVITATION_RATE_LIMIT_ATTEMPTS,
        minimum=1,
        maximum=MAX_RATE_LIMIT_ATTEMPTS,
    )


def get_invitation_rate_limit_window_seconds() -> int:
    return _get_bounded_int_env(
        "INVITATION_RATE_LIMIT_WINDOW_SECONDS",
        DEFAULT_INVITATION_RATE_LIMIT_WINDOW_SECONDS,
        minimum=1,
        maximum=MAX_RATE_LIMIT_WINDOW_SECONDS,
    )


def get_max_owned_companies() -> int:
    return _get_bounded_int_env(
        "MAX_OWNED_COMPANIES",
        DEFAULT_MAX_OWNED_COMPANIES,
        minimum=1,
        maximum=MAX_QUOTA_VALUE,
    )


def get_max_projects_per_company() -> int:
    return _get_bounded_int_env(
        "MAX_PROJECTS_PER_COMPANY",
        DEFAULT_MAX_PROJECTS_PER_COMPANY,
        minimum=1,
        maximum=MAX_QUOTA_VALUE,
    )


def get_max_active_tasks_per_board() -> int:
    return _get_bounded_int_env(
        "MAX_ACTIVE_TASKS_PER_BOARD",
        DEFAULT_MAX_ACTIVE_TASKS_PER_BOARD,
        minimum=1,
        maximum=MAX_QUOTA_VALUE,
    )


def get_max_active_invitations_per_company() -> int:
    return _get_bounded_int_env(
        "MAX_ACTIVE_INVITATIONS_PER_COMPANY",
        DEFAULT_MAX_ACTIVE_INVITATIONS_PER_COMPANY,
        minimum=1,
        maximum=MAX_QUOTA_VALUE,
    )


def get_ws_max_connections_per_user() -> int:
    return _get_bounded_int_env(
        "WS_MAX_CONNECTIONS_PER_USER",
        DEFAULT_WS_MAX_CONNECTIONS_PER_USER,
        minimum=1,
        maximum=MAX_WS_CONNECTIONS_VALUE,
    )


def get_ws_max_connections_per_ip() -> int:
    return _get_bounded_int_env(
        "WS_MAX_CONNECTIONS_PER_IP",
        DEFAULT_WS_MAX_CONNECTIONS_PER_IP,
        minimum=1,
        maximum=MAX_WS_CONNECTIONS_VALUE,
    )


def get_ws_max_connections_total() -> int:
    return _get_bounded_int_env(
        "WS_MAX_CONNECTIONS_TOTAL",
        DEFAULT_WS_MAX_CONNECTIONS_TOTAL,
        minimum=1,
        maximum=MAX_WS_CONNECTIONS_VALUE,
    )


def get_max_json_body_bytes() -> int:
    return _get_bounded_int_env(
        "MAX_JSON_BODY_BYTES",
        DEFAULT_MAX_JSON_BODY_BYTES,
        minimum=1,
        maximum=MAX_JSON_BODY_BYTES_LIMIT,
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
    get_registration_mode()
    login_max_attempts = get_login_rate_limit_max_attempts()
    get_login_rate_limit_window_seconds()
    login_ip_attempts = get_login_ip_rate_limit_attempts()
    if login_ip_attempts < login_max_attempts:
        raise RuntimeError(
            "LOGIN_IP_RATE_LIMIT_ATTEMPTS не может быть меньше LOGIN_RATE_LIMIT_MAX_ATTEMPTS"
        )
    get_login_ip_rate_limit_window_seconds()
    get_register_rate_limit_attempts()
    get_register_rate_limit_window_seconds()
    get_invitation_rate_limit_attempts()
    get_invitation_rate_limit_window_seconds()
    get_max_owned_companies()
    get_max_projects_per_company()
    get_max_active_tasks_per_board()
    get_max_active_invitations_per_company()
    ws_per_user = get_ws_max_connections_per_user()
    ws_per_ip = get_ws_max_connections_per_ip()
    ws_total = get_ws_max_connections_total()
    if ws_per_user > ws_per_ip or ws_per_ip > ws_total:
        raise RuntimeError(
            "Лимиты WebSocket должны быть согласованы: "
            "WS_MAX_CONNECTIONS_PER_USER <= WS_MAX_CONNECTIONS_PER_IP <= WS_MAX_CONNECTIONS_TOTAL"
        )
    get_max_json_body_bytes()
    get_realtime_revalidate_seconds()
    get_session_ttl_seconds()
    get_session_cookie_secure()
    if get_app_env() == "production":
        get_csrf_secret()
        get_allowed_origins()
