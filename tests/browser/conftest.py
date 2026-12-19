import os
import subprocess
import sys

import psycopg
import pytest
from playwright.sync_api import sync_playwright
from sqlalchemy.engine import make_url

from tests.browser import support
from tests.server_support import PROJECT_ROOT, LiveServer


@pytest.fixture(scope="session")
def browser_database_url(test_database_url: str) -> str:
    from tests.db_guard import require_reset_permission, validate_reset_target

    parsed = make_url(test_database_url)
    expected_database = parsed.database or ""
    require_reset_permission(os.environ)
    validate_reset_target(expected_database, expected_database, env=os.environ)
    with psycopg.connect(support.psycopg_dsn(test_database_url), autocommit=True) as conn:
        actual_database = conn.execute("SELECT current_database()").fetchone()[0]
        validate_reset_target(expected_database, actual_database, env=os.environ)
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
    env = os.environ.copy()
    env["DATABASE_URL"] = test_database_url
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=PROJECT_ROOT,
        env=env,
        check=True,
    )
    return test_database_url


@pytest.fixture(scope="session")
def live_server(browser_database_url: str) -> LiveServer:
    server = LiveServer(browser_database_url, revalidate_seconds=2)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        browser_instance = playwright.chromium.launch(headless=True)
        try:
            yield browser_instance
        finally:
            browser_instance.close()


@pytest.fixture
def browser_context(browser):
    context = browser.new_context(viewport={"width": 1366, "height": 768}, locale="ru-RU")
    try:
        yield context
    finally:
        context.close()


@pytest.fixture
def workspace(live_server: LiveServer, browser_database_url: str) -> support.Workspace:
    return support.bootstrap_workspace(live_server.base_url, browser_database_url)


@pytest.fixture
def desktop_page(browser_context, workspace: support.Workspace):
    page = browser_context.new_page()
    support.open_project(page, workspace, workspace.owner_email)
    try:
        yield page
    finally:
        page.close()
