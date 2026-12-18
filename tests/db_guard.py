import os
from collections.abc import Mapping

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import create_async_engine

TEST_DATABASE_URL_ENV = "TEST_DATABASE_URL"
DATABASE_URL_ENV = "DATABASE_URL"
RESET_PERMISSION_ENV = "TEST_DATABASE_ALLOW_RESET"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_POSTGRES_PORT = 5432


def _environment(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _is_test_database_name(name: str) -> bool:
    return name.endswith("_test") and name != "_test"


def _normalized_host(host: str | None) -> str:
    value = (host or "").strip().lower()
    if value in LOCAL_HOSTS:
        return "localhost"
    return value


def _connection_target(url: URL) -> tuple[str, str, int, str]:
    return (
        url.get_backend_name(),
        _normalized_host(url.host),
        url.port or DEFAULT_POSTGRES_PORT,
        url.database or "",
    )


def validate_test_database_url(raw_url: str | None, working_url: str | None = None) -> URL:
    if not raw_url or not raw_url.strip():
        raise RuntimeError(
            "TEST_DATABASE_URL не задан. Укажите явную строку подключения к отдельной "
            "локальной тестовой базе PostgreSQL (имя базы должно оканчиваться на _test)."
        )
    try:
        parsed = make_url(raw_url.strip())
    except ArgumentError as exc:
        raise RuntimeError("TEST_DATABASE_URL имеет некорректный формат URL.") from exc

    if parsed.drivername != "postgresql+psycopg":
        raise RuntimeError("TEST_DATABASE_URL должен использовать драйвер postgresql+psycopg.")
    if parsed.host is None or parsed.host.strip().lower() not in LOCAL_HOSTS:
        raise RuntimeError(
            "TEST_DATABASE_URL должен указывать только на локальную PostgreSQL "
            "(host 127.0.0.1, localhost или ::1)."
        )
    if not parsed.username or not parsed.username.strip():
        raise RuntimeError("В TEST_DATABASE_URL должен быть указан пользователь PostgreSQL.")
    if not _is_test_database_name(parsed.database or ""):
        raise RuntimeError(
            "Имя тестовой базы в TEST_DATABASE_URL должно оканчиваться на _test "
            "и быть отдельным (например, brighttodo_test)."
        )

    if working_url and working_url.strip():
        try:
            working = make_url(working_url.strip())
        except ArgumentError as exc:
            raise RuntimeError("DATABASE_URL имеет некорректный формат URL.") from exc
        if _connection_target(working) == _connection_target(parsed):
            raise RuntimeError(
                "TEST_DATABASE_URL указывает на ту же базу данных, что и DATABASE_URL; "
                "использовать рабочую базу в тестах запрещено."
            )
    return parsed


def load_test_database_url(env: Mapping[str, str] | None = None) -> URL:
    values = _environment(env)
    return validate_test_database_url(
        values.get(TEST_DATABASE_URL_ENV),
        values.get(DATABASE_URL_ENV),
    )


def require_reset_permission(env: Mapping[str, str] | None = None) -> None:
    if _environment(env).get(RESET_PERMISSION_ENV) != "1":
        raise RuntimeError(
            "Разрушительная очистка тестовой базы запрещена. "
            f"Для явного разрешения установите {RESET_PERMISSION_ENV}=1."
        )


def validate_reset_target(
    expected_database: str,
    actual_database: str,
    env: Mapping[str, str] | None = None,
) -> None:
    require_reset_permission(env)
    if not _is_test_database_name(expected_database):
        raise RuntimeError(
            f"Ожидаемая база '{expected_database}' не является выделенной тестовой базой "
            "с именем на _test; очистка отменена."
        )
    if not _is_test_database_name(actual_database):
        raise RuntimeError(
            f"Фактическая подключённая база '{actual_database}' не является выделенной "
            "тестовой базой с именем на _test; очистка отменена."
        )
    if actual_database != expected_database:
        raise RuntimeError(
            f"Фактическая подключённая база '{actual_database}' не совпадает с ожидаемой "
            f"'{expected_database}'; очистка отменена."
        )


async def reset_test_database_schema(
    database_url: str,
    env: Mapping[str, str] | None = None,
) -> None:
    parsed = validate_test_database_url(database_url)
    expected_database = parsed.database or ""
    validate_reset_target(expected_database, expected_database, env=env)

    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            actual_database = (
                await connection.execute(text("SELECT current_database()"))
            ).scalar_one()
            validate_reset_target(expected_database, str(actual_database), env=env)
            await connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()
