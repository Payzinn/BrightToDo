import pytest

from tests.db_guard import (
    RESET_PERMISSION_ENV,
    load_test_database_url,
    validate_reset_target,
    validate_test_database_url,
)


def test_missing_test_database_url_reports_reason() -> None:
    with pytest.raises(RuntimeError, match="TEST_DATABASE_URL не задан"):
        load_test_database_url({})


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("sqlite:///test.db", r"postgresql\+psycopg"),
        (
            "postgresql+asyncpg://user:pass@127.0.0.1:5432/brighttodo_test",
            r"postgresql\+psycopg",
        ),
        (
            "postgresql+psycopg://user:pass@db.example.com:5432/brighttodo_test",
            "локальную PostgreSQL",
        ),
        (
            "postgresql+psycopg://user:pass@127.0.0.1:5432/brighttodo",
            "оканчиваться на _test",
        ),
        (
            "postgresql+psycopg://user:pass@127.0.0.1:5432/_test",
            "оканчиваться на _test",
        ),
        (
            "postgresql+psycopg://:pass@127.0.0.1:5432/brighttodo_test",
            "пользователь PostgreSQL",
        ),
    ],
)
def test_invalid_test_database_url_rejected(url: str, message: str) -> None:
    with pytest.raises(RuntimeError, match=message):
        validate_test_database_url(url)


def test_same_database_compared_by_parsed_parameters() -> None:
    test_url = (
        "postgresql+psycopg://test_user:test_pass@localhost/brighttodo_test?connect_timeout=5"
    )
    working_url = "postgresql+psycopg://app_user:other_pass@127.0.0.1:5432/brighttodo_test"

    with pytest.raises(RuntimeError, match="ту же базу данных"):
        validate_test_database_url(test_url, working_url)


def test_different_test_database_allowed() -> None:
    parsed = validate_test_database_url(
        "postgresql+psycopg://user:pass@localhost:5432/brighttodo_test",
        "postgresql+psycopg://user:pass@127.0.0.1:5432/brighttodo",
    )

    assert parsed.database == "brighttodo_test"


def test_reset_requires_explicit_permission() -> None:
    with pytest.raises(RuntimeError, match="Разрушительная очистка тестовой базы запрещена"):
        validate_reset_target("brighttodo_test", "brighttodo_test", env={})
    with pytest.raises(RuntimeError, match="Разрушительная очистка тестовой базы запрещена"):
        validate_reset_target(
            "brighttodo_test",
            "brighttodo_test",
            env={RESET_PERMISSION_ENV: "true"},
        )


def test_reset_rejects_non_test_and_mismatched_databases() -> None:
    env = {RESET_PERMISSION_ENV: "1"}

    with pytest.raises(RuntimeError, match="Ожидаемая база"):
        validate_reset_target("brighttodo", "brighttodo_test", env=env)
    with pytest.raises(RuntimeError, match="Фактическая подключённая база"):
        validate_reset_target("brighttodo_test", "brighttodo", env=env)
    with pytest.raises(RuntimeError, match="не совпадает"):
        validate_reset_target("brighttodo_test", "other_test", env=env)


def test_reset_target_allowed() -> None:
    assert (
        validate_reset_target(
            "brighttodo_test",
            "brighttodo_test",
            env={RESET_PERMISSION_ENV: "1"},
        )
        is None
    )
