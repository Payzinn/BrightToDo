import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from typing import TypeVar

import pytest

from tests.db_guard import load_test_database_url

T = TypeVar("T")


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


@pytest.fixture(autouse=True)
def _cleanup_global_state() -> Iterator[None]:
    from app.db.session import dispose_engine
    from app.modules.auth.service import login_rate_limiter

    login_rate_limiter.reset_all()
    try:
        yield
    finally:
        login_rate_limiter.reset_all()
        if sys.platform == "win32":
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(dispose_engine())
        else:
            asyncio.run(dispose_engine())
