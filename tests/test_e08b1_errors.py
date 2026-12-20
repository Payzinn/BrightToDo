import re

import httpx

from app.main import app


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    )


def test_unknown_html_route_returns_branded_404_and_api_stays_json(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as client:
            html = await client.get("/definitely-missing-page")
            assert html.status_code == 404
            assert html.headers["content-type"].startswith("text/html")
            assert html.headers.get("cache-control") == "no-store"
            assert "Страница не найдена" in html.text
            assert "Возможно, ссылка устарела или страница была удалена" in html.text
            assert 'href="/login"' in html.text
            assert "Войти" in html.text
            assert "В личный кабинет" not in html.text
            assert "Not Found" not in html.text

            api = await client.get("/api/v1/definitely-missing-endpoint")
            assert api.status_code == 404
            assert api.headers["content-type"].startswith("application/json")
            assert api.json() == {"detail": "Not Found"}

            static = await client.get("/static/css/definitely-missing.css")
            assert static.status_code == 404
            assert not static.headers["content-type"].startswith("text/html")
            assert "Страница не найдена" not in static.text

    run_async(scenario())


def test_registration_validation_errors_are_linked_to_fields(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as client:
            page = await client.get("/register")
            assert page.status_code == 200
            csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
            assert csrf is not None
            response = await client.post(
                "/register",
                data={
                    "csrf_token": csrf.group(1),
                    "email": "user@localhost",
                    "display_name": "Анна Проверка",
                    "password": "short",
                    "password_confirmation": "short",
                },
            )
            assert response.status_code == 400
            assert 'id="email-error"' in response.text
            assert 'aria-describedby="email-error"' in response.text
            assert 'id="password-error"' in response.text
            assert 'aria-describedby="password-hint password-error"' in response.text
            assert "Введите корректный адрес электронной почты" in response.text
            assert "не менее 15 символов" in response.text
            assert "short" not in response.text

    run_async(scenario())


def test_missing_invitation_error_page_offers_login_without_leaking_details(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _client() as client:
            response = await client.get("/invitations/unknown-invitation-token")
            assert response.status_code == 404
            assert response.headers["content-type"].startswith("text/html")
            assert "Страница не найдена" in response.text
            assert "Приглашение не найдено" in response.text
            assert 'href="/login"' in response.text
            assert "В личный кабинет" not in response.text
            assert "unknown-invitation-token" not in response.text

    run_async(scenario())
