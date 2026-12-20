from concurrent.futures import ThreadPoolExecutor

import pytest

from app.core.config import (
    get_invitation_rate_limit_attempts,
    get_invitation_rate_limit_window_seconds,
    get_login_ip_rate_limit_attempts,
    get_login_ip_rate_limit_window_seconds,
    get_login_rate_limit_max_attempts,
    get_login_rate_limit_window_seconds,
    get_max_active_invitations_per_company,
    get_max_active_tasks_per_board,
    get_max_json_body_bytes,
    get_max_owned_companies,
    get_max_projects_per_company,
    get_register_rate_limit_attempts,
    get_register_rate_limit_window_seconds,
    get_registration_mode,
    get_ws_max_connections_per_ip,
    get_ws_max_connections_per_user,
    get_ws_max_connections_total,
    validate_runtime_config,
)
from app.modules.auth.rate_limit import LoginRateLimiter

HARDENING_ENV_VARS = (
    "REGISTRATION_MODE",
    "LOGIN_RATE_LIMIT_MAX_ATTEMPTS",
    "LOGIN_RATE_LIMIT_WINDOW_SECONDS",
    "LOGIN_IP_RATE_LIMIT_ATTEMPTS",
    "LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS",
    "REGISTER_RATE_LIMIT_ATTEMPTS",
    "REGISTER_RATE_LIMIT_WINDOW_SECONDS",
    "INVITATION_RATE_LIMIT_ATTEMPTS",
    "INVITATION_RATE_LIMIT_WINDOW_SECONDS",
    "MAX_OWNED_COMPANIES",
    "MAX_PROJECTS_PER_COMPANY",
    "MAX_ACTIVE_TASKS_PER_BOARD",
    "MAX_ACTIVE_INVITATIONS_PER_COMPANY",
    "WS_MAX_CONNECTIONS_PER_USER",
    "WS_MAX_CONNECTIONS_PER_IP",
    "WS_MAX_CONNECTIONS_TOTAL",
    "MAX_JSON_BODY_BYTES",
)


def _set_valid_base(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in HARDENING_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:pass@127.0.0.1:5432/test")
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")


def test_configuration_defaults_match_hardening_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_valid_base(monkeypatch)
    assert get_registration_mode() == "open"
    assert get_register_rate_limit_attempts() == 5
    assert get_register_rate_limit_window_seconds() == 1800
    assert get_login_rate_limit_max_attempts() == 5
    assert get_login_rate_limit_window_seconds() == 900
    assert get_login_ip_rate_limit_attempts() == 30
    assert get_login_ip_rate_limit_window_seconds() == 900
    assert get_invitation_rate_limit_attempts() == 20
    assert get_invitation_rate_limit_window_seconds() == 600
    assert get_max_owned_companies() == 10
    assert get_max_projects_per_company() == 100
    assert get_max_active_tasks_per_board() == 3000
    assert get_max_active_invitations_per_company() == 100
    assert get_ws_max_connections_per_user() == 10
    assert get_ws_max_connections_per_ip() == 100
    assert get_ws_max_connections_total() == 500
    assert get_max_json_body_bytes() == 262144
    validate_runtime_config()


@pytest.mark.parametrize(
    ("name", "value", "expected_fragment"),
    [
        ("REGISTRATION_MODE", "closed", "REGISTRATION_MODE"),
        ("REGISTER_RATE_LIMIT_ATTEMPTS", "0", "REGISTER_RATE_LIMIT_ATTEMPTS"),
        ("REGISTER_RATE_LIMIT_ATTEMPTS", "-5", "REGISTER_RATE_LIMIT_ATTEMPTS"),
        ("REGISTER_RATE_LIMIT_ATTEMPTS", "abc", "REGISTER_RATE_LIMIT_ATTEMPTS"),
        ("REGISTER_RATE_LIMIT_ATTEMPTS", "5.5", "REGISTER_RATE_LIMIT_ATTEMPTS"),
        ("REGISTER_RATE_LIMIT_WINDOW_SECONDS", "3000000", "REGISTER_RATE_LIMIT_WINDOW_SECONDS"),
        ("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "0", "LOGIN_RATE_LIMIT_WINDOW_SECONDS"),
        ("LOGIN_IP_RATE_LIMIT_ATTEMPTS", "100001", "LOGIN_IP_RATE_LIMIT_ATTEMPTS"),
        ("LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS", "-1", "LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS"),
        ("INVITATION_RATE_LIMIT_ATTEMPTS", "nope", "INVITATION_RATE_LIMIT_ATTEMPTS"),
        ("INVITATION_RATE_LIMIT_WINDOW_SECONDS", "0", "INVITATION_RATE_LIMIT_WINDOW_SECONDS"),
        ("MAX_OWNED_COMPANIES", "0", "MAX_OWNED_COMPANIES"),
        ("MAX_OWNED_COMPANIES", "1000001", "MAX_OWNED_COMPANIES"),
        ("MAX_PROJECTS_PER_COMPANY", "1000001", "MAX_PROJECTS_PER_COMPANY"),
        ("MAX_ACTIVE_TASKS_PER_BOARD", "-10", "MAX_ACTIVE_TASKS_PER_BOARD"),
        ("MAX_ACTIVE_INVITATIONS_PER_COMPANY", "x", "MAX_ACTIVE_INVITATIONS_PER_COMPANY"),
        ("WS_MAX_CONNECTIONS_PER_USER", "0", "WS_MAX_CONNECTIONS_PER_USER"),
        ("WS_MAX_CONNECTIONS_TOTAL", "100001", "WS_MAX_CONNECTIONS_TOTAL"),
        ("MAX_JSON_BODY_BYTES", "0", "MAX_JSON_BODY_BYTES"),
        ("MAX_JSON_BODY_BYTES", "16777217", "MAX_JSON_BODY_BYTES"),
        ("MAX_JSON_BODY_BYTES", "256kb", "MAX_JSON_BODY_BYTES"),
    ],
)
def test_configuration_rejects_invalid_and_excessive_values(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
    expected_fragment: str,
) -> None:
    _set_valid_base(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError) as exc_info:
        validate_runtime_config()
    message = str(exc_info.value)
    assert expected_fragment in message
    assert "postgresql+psycopg" not in message


def test_configuration_rejects_inconsistent_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_base(monkeypatch)
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "40")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_ATTEMPTS", "30")
    with pytest.raises(RuntimeError, match="LOGIN_IP_RATE_LIMIT_ATTEMPTS"):
        validate_runtime_config()

    _set_valid_base(monkeypatch)
    monkeypatch.setenv("WS_MAX_CONNECTIONS_PER_USER", "20")
    monkeypatch.setenv("WS_MAX_CONNECTIONS_PER_IP", "10")
    monkeypatch.setenv("WS_MAX_CONNECTIONS_TOTAL", "100")
    with pytest.raises(RuntimeError, match="WebSocket"):
        validate_runtime_config()

    _set_valid_base(monkeypatch)
    monkeypatch.setenv("WS_MAX_CONNECTIONS_PER_USER", "10")
    monkeypatch.setenv("WS_MAX_CONNECTIONS_PER_IP", "200")
    monkeypatch.setenv("WS_MAX_CONNECTIONS_TOTAL", "100")
    with pytest.raises(RuntimeError, match="WebSocket"):
        validate_runtime_config()


def test_limiter_retry_after_window_memory_bounds_and_thread_safety() -> None:
    now = [0.0]
    limiter = LoginRateLimiter(
        max_attempts=2,
        window_seconds=60,
        max_entries=3,
        clock=lambda: now[0],
    )
    key = ("203.0.113.10",)
    assert limiter.retry_after_seconds(key) == 0
    limiter.record_attempt(key)
    assert limiter.retry_after_seconds(key) == 0
    limiter.record_attempt(key)
    assert limiter.is_allowed(key) is False
    assert limiter.retry_after_seconds(key) == 60
    now[0] = 10.0
    assert limiter.retry_after_seconds(key) == 50
    now[0] = 60.0
    assert limiter.is_allowed(key) is True
    assert limiter.retry_after_seconds(key) == 0

    for index in range(10):
        limiter.record_attempt((f"198.51.100.{index}",))
    assert len(limiter._attempts) <= 3

    threaded = LoginRateLimiter(max_attempts=50, window_seconds=60, max_entries=10)
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(lambda _: threaded.record_attempt(("shared",)), range(200)))
    assert threaded.is_allowed(("shared",)) is False
    assert threaded.retry_after_seconds(("shared",)) > 0
    threaded.reset(("shared",))
    assert threaded.is_allowed(("shared",)) is True
    threaded.reset_all()
    assert len(threaded._attempts) == 0
