import asyncio

import httpx

from app.main import app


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
    assert "находится в разработке" in response.text


def test_static_files_available() -> None:
    css_response = get("/static/css/style.css")
    js_response = get("/static/js/main.js")

    assert css_response.status_code == 200
    assert "text/css" in css_response.headers["content-type"]
    assert js_response.status_code == 200
    assert "javascript" in js_response.headers["content-type"]
