import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from typing import TypeVar

import pytest

from tests.db_guard import load_test_database_url

T = TypeVar("T")


def pytest_ignore_collect(collection_path, config) -> bool:
    if collection_path.name != "browser" or collection_path.parent.name != "tests":
        return False
    return "browser" not in (config.getoption("markexpr") or "")


@pytest.fixture(scope="session")
def test_database_url() -> str:
    error_message: str | None = None
    try:
        parsed = load_test_database_url(os.environ)
    except RuntimeError as exc:
        error_message = str(exc)

    if error_message is not None:
        pytest.fail(error_message, pytrace=False)

    return parsed.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def run_async() -> Callable[[Awaitable[T]], T]:
    def _run(coro: Awaitable[T]) -> T:
        async def _wrapped() -> T:
            from app.db.session import dispose_engine

            try:
                return await coro
            finally:
                await dispose_engine()

        if sys.platform == "win32":
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                return runner.run(_wrapped())
        return asyncio.run(_wrapped())

    return _run


@pytest.fixture
def project_database(
    test_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async: Callable[[Awaitable[T]], T],
) -> str:
    from alembic.config import Config

    from alembic import command
    from tests.db_guard import reset_test_database_schema
    from tests.project_support import ALEMBIC_INI, CSRF_SECRET

    monkeypatch.setenv("DATABASE_URL", test_database_url)
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("CSRF_SECRET", CSRF_SECRET)
    monkeypatch.setenv("SESSION_COOKIE_NAME", "brighttodo_session")
    monkeypatch.setenv("CSRF_COOKIE_NAME", "brighttodo_csrf")
    monkeypatch.setenv("SESSION_TTL_SECONDS", "604800")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "20")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "900")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS", "900")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_WINDOW_SECONDS", "1800")
    monkeypatch.setenv("INVITATION_RATE_LIMIT_ATTEMPTS", "1000")
    monkeypatch.setenv("INVITATION_RATE_LIMIT_WINDOW_SECONDS", "600")
    run_async(reset_test_database_schema(test_database_url))
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    return test_database_url


@pytest.fixture(autouse=True)
def _cleanup_global_state() -> Iterator[None]:
    from app.db.session import dispose_engine
    from app.modules.auth.service import (
        login_ip_rate_limiter,
        login_rate_limiter,
        registration_rate_limiter,
    )
    from app.modules.companies.service import invitation_rate_limiter

    limiters = (
        login_rate_limiter,
        login_ip_rate_limiter,
        registration_rate_limiter,
        invitation_rate_limiter,
    )
    for limiter in limiters:
        limiter.reset_all()
    try:
        yield
    finally:
        for limiter in limiters:
            limiter.reset_all()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        else:
            running_loop = True
        if running_loop is None:
            if sys.platform == "win32":
                with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                    runner.run(dispose_engine())
            else:
                asyncio.run(dispose_engine())
