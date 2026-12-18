import asyncio
import os

import httpx
import pytest

from app.main import app


@pytest.fixture(autouse=True)
def _database_url_for_public_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    if "DATABASE_URL" not in os.environ:
        monkeypatch.setenv(
            "DATABASE_URL",
            "postgresql+psycopg://healthcheck:healthcheck@127.0.0.1:1/healthcheck",
        )


async def _get(path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


def get(path: str) -> httpx.Response:
    return asyncio.run(_get(path))


def test_health_returns_200() -> None:
    response = get("/health")

    assert response.status_code == 200


def test_health_returns_expected_json() -> None:
    response = get("/health")

    assert response.json() == {"status": "ok"}


def test_index_returns_200() -> None:
    response = get("/")

    assert response.status_code == 200


def test_index_contains_brighttodo() -> None:
    response = get("/")

    assert "BrightToDo" in response.text
    assert 'href="/register"' in response.text
    assert 'href="/login"' in response.text


def test_static_files_available() -> None:
    css_response = get("/static/css/style.css")
    js_response = get("/static/js/main.js")

    assert css_response.status_code == 200
    assert "text/css" in css_response.headers["content-type"]
    assert js_response.status_code == 200
    assert "javascript" in js_response.headers["content-type"]
