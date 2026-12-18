import os

import pytest

from tests.db_guard import load_test_database_url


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
