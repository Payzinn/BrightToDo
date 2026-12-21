import re
import uuid
from contextlib import contextmanager
from urllib.parse import urlsplit

import pytest

from tests.browser import support
from tests.server_support import LiveServer

pytestmark = pytest.mark.browser


@contextmanager
def _page_with_error_check(browser):
    context = support.make_context(browser)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))
    page.on(
        "console",
        lambda message: (
            errors.append(f"console: {message.text}")
            if message.type == "error" and not message.text.startswith("Failed to load resource:")
            else None
        ),
    )
    try:
        yield page
    finally:
        context.close()
    assert not errors, errors


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"


def _submit(page, selector: str, expected_path: str):
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and urlsplit(response.url).path == expected_path
        )
    ) as response_info:
        page.click(selector)
    return response_info.value


def _create_owner_invitation(base_url: str, owner_email: str, company_name: str):
    support.register_user(base_url, owner_email, "Владелец приглашения")
    client, _csrf = support.api_login(base_url, owner_email)
    try:
        company_page = client.get("/companies/new")
        assert company_page.status_code == 200
        company_resp = client.post(
            "/companies",
            data={
                "csrf_token": support.csrf_from_html(company_page.text),
                "name": company_name,
                "description": "Компания для приглашения.",
            },
        )
        assert company_resp.status_code == 303, company_resp.text
        company_id = company_resp.headers["location"].rsplit("/", 1)[1]
        invitations_page = client.get(f"/companies/{company_id}?section=invitations")
        assert invitations_page.status_code == 200
        roles_match = re.search(
            r'<select id="invite_role" name="role_id" required>(.*?)</select>',
            invitations_page.text,
            re.DOTALL,
        )
        assert roles_match is not None
        options = re.findall(
            r'<option value="([^"]+)"[^>]*>\s*([^<]+?)\s*</option>',
            roles_match.group(1),
        )
        role_id = next(oid for oid, label in options if "Наблюдатель" in label)
        created = client.post(
            f"/companies/{company_id}/invitations",
            data={
                "csrf_token": support.csrf_from_html(invitations_page.text),
                "role_id": role_id,
            },
        )
        assert created.status_code == 303, created.text
        token = client.cookies.get("brighttodo_created_invitation")
        assert token
        return company_id, token
    finally:
        client.close()


def _seed_project(
    base_url: str,
    email: str,
    *,
    company_name: str = "Компания браузера",
    project_name: str = "Проект браузера",
    tasks: list[dict] | None = None,
):
    support.register_user(base_url, email, "Владелец браузера")
    client, csrf = support.api_login(base_url, email)
    try:
        company_page = client.get("/companies/new")
        assert company_page.status_code == 200
        company_resp = client.post(
            "/companies",
            data={
                "csrf_token": support.csrf_from_html(company_page.text),
                "name": company_name,
                "description": "",
            },
        )
        assert company_resp.status_code == 303, company_resp.text
        company_id = company_resp.headers["location"].rsplit("/", 1)[1]
        project_resp = client.post(
            f"/api/v1/companies/{company_id}/projects",
            headers={"X-CSRF-Token": csrf},
            json={"name": project_name, "description": "", "visibility": "open"},
        )
        assert project_resp.status_code == 201, project_resp.text
        project_id = project_resp.json()["id"]
        board = client.get(f"/api/v1/projects/{project_id}/board").json()
        columns = {column["name"]: column["id"] for column in board["columns"]}
        created_tasks = []
        for item in tasks or []:
            column_name = item.get("column", "Нужно сделать")
            payload = {key: value for key, value in item.items() if key not in {"title", "column"}}
            payload["title"] = item["title"]
            payload["column_id"] = columns[column_name]
            response = client.post(
                f"/api/v1/projects/{project_id}/tasks",
                headers={"X-CSRF-Token": csrf},
                json=payload,
            )
            assert response.status_code == 201, response.text
            created_tasks.append(response.json())
        return {
            "company_id": company_id,
            "project_id": project_id,
            "columns": columns,
            "tasks": created_tasks,
            "email": email,
        }
    finally:
        client.close()


def _open_project(page, base_url: str, email: str, project_id: str) -> None:
    support.login_browser(page, base_url, email)
    page.goto(f"{base_url}/projects/{project_id}", wait_until="networkidle")
    page.wait_for_selector(".board-column")
    page.wait_for_function(
        "() => document.body.dataset.realtimeState === 'connected'", timeout=10000
    )


def test_open_registration_validation_preserves_fields_and_login(
    browser, browser_database_url: str
) -> None:
    server = LiveServer(browser_database_url, revalidate_seconds=1)
    server.start()
    try:
        email = _unique("browser-open")
        password = support.PASSWORD
        mismatched = "Другой пароль 12345"
        with _page_with_error_check(browser) as page:
            page.goto(f"{server.base_url}/register", wait_until="networkidle")
            page.fill("#email", email)
            page.fill("#display_name", "Анна Регистрация")
            page.fill("#password", password)
            page.fill("#password_confirmation", mismatched)
            response = _submit(page, 'form[action="/register"] button[type="submit"]', "/register")
            assert response.status == 400
            assert "Пароли не совпадают" in page.locator(".alert-error").inner_text()
            assert page.locator("#email").input_value() == email
            assert page.locator("#display_name").input_value() == "Анна Регистрация"
            assert page.locator("#password").input_value() == ""
            assert page.locator("#password_confirmation").input_value() == ""
            assert password not in page.content()
            assert mismatched not in page.content()

            page.fill("#password", password)
            page.fill("#password_confirmation", password)
            response = _submit(page, 'form[action="/register"] button[type="submit"]', "/register")
            assert response.status == 303
            page.wait_for_url("**/login?registered=1")
            assert "Регистрация завершена" in page.content()
            page.fill("#email", email)
            page.fill("#password", password)
            response = _submit(page, 'form[action="/login"] button[type="submit"]', "/login")
            assert response.status == 303
            page.wait_for_url("**/dashboard")
            assert email in page.content()
            assert password not in page.content()
    finally:
        server.stop()


def test_invite_only_closed_registration_page_shows_clear_message(
    browser, browser_database_url: str
) -> None:
    server = LiveServer(
        browser_database_url,
        revalidate_seconds=1,
        extra_env={"REGISTRATION_MODE": "invite_only"},
    )
    server.start()
    try:
        with _page_with_error_check(browser) as page:
            page.goto(f"{server.base_url}/register", wait_until="networkidle")
            assert "Регистрация по приглашению" in page.content()
            assert "Регистрация новых пользователей сейчас закрыта" in page.content()
            assert "откройте ссылку из приглашения" in page.content()
            assert page.locator('form[action="/register"]').count() == 0
            assert page.locator('a[href="/login"]').first.is_visible()
            assert "REGISTRATION_MODE" not in page.content()
    finally:
        server.stop()


def test_invitation_link_registers_and_joins_company_in_invite_only(
    browser, browser_database_url: str
) -> None:
    owner_email = _unique("browser-invite-owner")
    company_name = f"Компания приглашения {uuid.uuid4().hex[:6]}"
    seed_server = LiveServer(browser_database_url, revalidate_seconds=1)
    seed_server.start()
    try:
        _company_id, token = _create_owner_invitation(
            seed_server.base_url, owner_email, company_name
        )
    finally:
        seed_server.stop()

    server = LiveServer(
        browser_database_url,
        revalidate_seconds=1,
        extra_env={"REGISTRATION_MODE": "invite_only"},
    )
    server.start()
    try:
        invitee_email = _unique("browser-invitee")
        with _page_with_error_check(browser) as page:
            page.goto(f"{server.base_url}/invitations/{token}", wait_until="networkidle")
            assert company_name in page.content()
            assert token not in page.evaluate("() => document.body.innerText")
            page.locator('a[href="/register"]').click()
            page.wait_for_url("**/register")
            assert "Регистрация по приглашению" in page.content()
            assert company_name in page.content()
            page.fill("#email", invitee_email)
            page.fill("#display_name", "Приглашённый Браузер")
            page.fill("#password", support.PASSWORD)
            page.fill("#password_confirmation", support.PASSWORD)
            response = _submit(page, 'form[action="/register"] button[type="submit"]', "/register")
            assert response.status == 303
            page.wait_for_url("**/login?registered=1&invited=1")
            assert "Вы вступили в компанию" in page.content()
            page.fill("#email", invitee_email)
            page.fill("#password", support.PASSWORD)
            response = _submit(page, 'form[action="/login"] button[type="submit"]', "/login")
            assert response.status == 303
            page.wait_for_url("**/dashboard")
            assert company_name in page.content()
    finally:
        server.stop()


def test_login_error_and_success_flow_without_javascript_errors(
    browser, browser_database_url: str
) -> None:
    server = LiveServer(browser_database_url, revalidate_seconds=1)
    server.start()
    try:
        email = _unique("browser-login")
        support.register_user(server.base_url, email, "Пользователь входа")
        with _page_with_error_check(browser) as page:
            page.goto(f"{server.base_url}/login", wait_until="networkidle")
            page.fill("#email", email)
            page.fill("#password", "Неверный пароль 12345")
            response = _submit(page, 'form[action="/login"] button[type="submit"]', "/login")
            assert response.status == 401
            assert "Неверная почта или пароль" in page.content()
            assert "Неверный пароль 12345" not in page.content()
            page.fill("#email", email)
            page.fill("#password", support.PASSWORD)
            response = _submit(page, 'form[action="/login"] button[type="submit"]', "/login")
            assert response.status == 303
            page.wait_for_url("**/dashboard")
            assert email in page.content()
    finally:
        server.stop()


def test_registration_rate_limit_message_and_form_state(browser, browser_database_url: str) -> None:
    server = LiveServer(
        browser_database_url,
        revalidate_seconds=1,
        extra_env={
            "REGISTER_RATE_LIMIT_ATTEMPTS": "1",
            "REGISTER_RATE_LIMIT_WINDOW_SECONDS": "1800",
        },
    )
    server.start()
    try:
        email = _unique("browser-limit")
        with _page_with_error_check(browser) as page:
            page.goto(f"{server.base_url}/register", wait_until="networkidle")
            page.fill("#email", email)
            page.fill("#display_name", "Черновик лимита")
            page.fill("#password", support.PASSWORD)
            page.fill("#password_confirmation", "Другой пароль 12345")
            response = _submit(page, 'form[action="/register"] button[type="submit"]', "/register")
            assert response.status == 400

            page.fill("#email", email)
            page.fill("#display_name", "Черновик лимита")
            page.fill("#password", support.PASSWORD)
            page.fill("#password_confirmation", support.PASSWORD)
            response = _submit(page, 'form[action="/register"] button[type="submit"]', "/register")
            assert response.status == 429
            assert response.headers.get("retry-after", "").isdigit()
            assert "Слишком много попыток регистрации" in page.content()
            assert "REGISTER_RATE_LIMIT" not in page.content()
            assert page.locator("#email").input_value() == email
            assert page.locator("#display_name").input_value() == "Черновик лимита"
            assert page.locator("#password").input_value() == ""
            assert page.locator("#password_confirmation").input_value() == ""
    finally:
        server.stop()


def test_company_and_project_quota_messages_in_browser(browser, browser_database_url: str) -> None:
    server = LiveServer(
        browser_database_url,
        revalidate_seconds=1,
        extra_env={
            "MAX_OWNED_COMPANIES": "1",
            "MAX_PROJECTS_PER_COMPANY": "1",
        },
    )
    server.start()
    try:
        email = _unique("browser-quota")
        support.register_user(server.base_url, email, "Квотный владелец")
        with _page_with_error_check(browser) as page:
            support.login_browser(page, server.base_url, email)
            company_name = f"Квота Компания {uuid.uuid4().hex[:5]}"
            page.goto(f"{server.base_url}/companies/new", wait_until="networkidle")
            page.fill("#name", company_name)
            page.fill("#description", "Первая компания")
            response = _submit(
                page, 'form[action="/companies"] button[type="submit"]', "/companies"
            )
            assert response.status == 303
            location = response.headers.get("location")
            assert location and location.startswith("/companies/")
            company_id = location.rsplit("/", 1)[1]
            page.wait_for_url(f"**/companies/{company_id}")

            page.goto(
                f"{server.base_url}/companies/{company_id}/projects/new",
                wait_until="networkidle",
            )
            page.fill("#name", "Первый проект")
            response = _submit(
                page,
                f'form[action="/companies/{company_id}/projects"] button[type="submit"]',
                f"/companies/{company_id}/projects",
            )
            assert response.status == 303
            location = response.headers.get("location")
            assert location and location.startswith("/projects/")
            page.wait_for_url(f"**{location}")

            page.goto(
                f"{server.base_url}/companies/{company_id}/projects/new",
                wait_until="networkidle",
            )
            page.fill("#name", "Второй проект сверх лимита")
            response = _submit(
                page,
                f'form[action="/companies/{company_id}/projects"] button[type="submit"]',
                f"/companies/{company_id}/projects",
            )
            assert response.status == 409
            page.locator(".alert-error").wait_for(state="visible")
            assert "1 активный проект" in page.content()
            assert "максимальное количество" in page.content()
            assert "MAX_PROJECTS_PER_COMPANY" not in page.content()

            page.goto(f"{server.base_url}/companies/new", wait_until="networkidle")
            page.fill("#name", "Вторая компания сверх лимита")
            response = _submit(
                page, 'form[action="/companies"] button[type="submit"]', "/companies"
            )
            assert response.status == 409
            page.locator(".alert-error").wait_for(state="visible")
            assert "1 собственная компания" in page.content()
            assert "максимальное количество" in page.content()
            assert "MAX_OWNED_COMPANIES" not in page.content()
    finally:
        server.stop()


def test_task_quota_limit_blocks_create_in_browser(browser, browser_database_url: str) -> None:
    server = LiveServer(
        browser_database_url,
        revalidate_seconds=1,
        extra_env={"MAX_ACTIVE_TASKS_PER_BOARD": "1"},
    )
    server.start()
    try:
        email = _unique("browser-task-limit")
        project = _seed_project(
            server.base_url,
            email,
            tasks=[{"title": "Единственная задача"}],
        )
        with _page_with_error_check(browser) as page:
            _open_project(page, server.base_url, email, project["project_id"])
            page.locator(".project-bar-actions [data-open-create-task]").click()
            dialog = page.locator("#task-create-dialog")
            dialog.wait_for(state="visible")
            dialog.locator("[data-task-create-title]").fill("Задача сверх лимита")
            dialog.locator("[data-task-create-description]").fill("Не должна создаться")
            with page.expect_response(
                lambda response: (
                    response.request.method == "POST"
                    and response.url.endswith(f"/api/v1/projects/{project['project_id']}/tasks")
                )
            ) as response_info:
                dialog.locator("[data-task-create-submit]").click()
            assert response_info.value.status == 409
            error_box = dialog.locator("[data-task-create-error]")
            error_box.wait_for(state="visible")
            text = error_box.inner_text()
            assert "1 активная задача" in text
            assert "максимальное количество" in text
            assert "MAX_ACTIVE_TASKS_PER_BOARD" not in text
            assert dialog.locator("[data-task-create-submit]").is_disabled()
            assert page.locator(".task-card").count() == 1
    finally:
        server.stop()


def test_task_create_rejection_preserves_draft_values(browser, browser_database_url: str) -> None:
    server = LiveServer(
        browser_database_url,
        revalidate_seconds=1,
        extra_env={"MAX_ACTIVE_TASKS_PER_BOARD": "1"},
    )
    server.start()
    try:
        email = _unique("browser-task-draft")
        project = _seed_project(
            server.base_url,
            email,
            tasks=[{"title": "Занимает лимит"}],
        )
        with _page_with_error_check(browser) as page:
            _open_project(page, server.base_url, email, project["project_id"])
            page.locator(".project-bar-actions [data-open-create-task]").click()
            dialog = page.locator("#task-create-dialog")
            dialog.wait_for(state="visible")
            title = "Черновик при отказе квоты"
            description = "Описание и приоритет должны сохраниться."
            dialog.locator("[data-task-create-title]").fill(title)
            dialog.locator("[data-task-create-description]").fill(description)
            dialog.locator("[data-task-create-priority]").select_option("high")
            with page.expect_response(
                lambda response: (
                    response.request.method == "POST"
                    and response.url.endswith(f"/api/v1/projects/{project['project_id']}/tasks")
                )
            ) as response_info:
                dialog.locator("[data-task-create-submit]").click()
            assert response_info.value.status == 409
            dialog.locator("[data-task-create-error]").wait_for(state="visible")
            assert dialog.is_visible()
            assert dialog.locator("[data-task-create-title]").input_value() == title
            assert dialog.locator("[data-task-create-description]").input_value() == description
            assert dialog.locator("[data-task-create-priority]").input_value() == "high"
            assert dialog.locator("[data-task-create-submit]").is_disabled()
            assert page.locator(".task-card", has_text=title).count() == 0

            # Освобождение лимита другим действием возвращает возможность повтора.
            with support.api_session(server.base_url, email) as (client, csrf):
                existing_id = project["tasks"][0]["id"]
                archived = client.post(
                    f"/api/v1/tasks/{existing_id}/archive",
                    headers={"X-CSRF-Token": csrf},
                    json={"expected_task_version": 1},
                )
                assert archived.status_code == 200, archived.text
            page.wait_for_function("""() => document.querySelectorAll('.task-card').length === 0""")
            dialog.locator("[data-task-create-submit]").wait_for(state="visible")
            page.wait_for_function(
                """() => !document.querySelector('[data-task-create-submit]').disabled"""
            )
            with page.expect_response(
                lambda response: (
                    response.request.method == "POST"
                    and response.url.endswith(f"/api/v1/projects/{project['project_id']}/tasks")
                )
            ) as response_info:
                dialog.locator("[data-task-create-submit]").click()
            assert response_info.value.status == 201
            dialog.wait_for(state="hidden")
            support.wait_card_title(page, response_info.value.json()["id"], title)
            assert page.locator(".task-card", has_text=title).count() == 1
    finally:
        server.stop()


def test_move_existing_task_works_on_full_board_in_browser(
    browser, browser_database_url: str
) -> None:
    server = LiveServer(
        browser_database_url,
        revalidate_seconds=1,
        extra_env={"MAX_ACTIVE_TASKS_PER_BOARD": "2"},
    )
    server.start()
    try:
        email = _unique("browser-task-move")
        project = _seed_project(
            server.base_url,
            email,
            tasks=[
                {"title": "Перемещаемая задача"},
                {"title": "Вторая задача", "column": "В работе"},
            ],
        )
        task_id = project["tasks"][0]["id"]
        progress_id = project["columns"]["В работе"]
        with _page_with_error_check(browser) as page:
            _open_project(page, server.base_url, email, project["project_id"])
            assert page.locator(".task-card").count() == 2
            with page.expect_response(
                lambda response: (
                    response.request.method == "POST"
                    and response.url.endswith(f"/api/v1/tasks/{task_id}/move")
                )
            ) as response_info:
                support.drag_task_to_column(page, task_id, progress_id, position=0)
            assert response_info.value.status == 200
            page.wait_for_function(
                """([taskId, columnId]) => {
                    const card = document.querySelector(`.task-card[data-task-id="${taskId}"]`);
                    return card && card.closest('.board-column')?.dataset.columnId === columnId;
                }""",
                arg=[task_id, progress_id],
            )
            assert page.locator(".task-card").count() == 2
    finally:
        server.stop()


def test_realtime_reconnects_after_websocket_limit_slot_release(
    browser, browser_database_url: str
) -> None:
    server = LiveServer(
        browser_database_url,
        revalidate_seconds=1,
        extra_env={
            "WS_MAX_CONNECTIONS_PER_USER": "1",
            "WS_MAX_CONNECTIONS_PER_IP": "100",
            "WS_MAX_CONNECTIONS_TOTAL": "100",
        },
    )
    server.start()
    try:
        email = _unique("browser-ws-limit")
        project = _seed_project(
            server.base_url,
            email,
            tasks=[{"title": "Задача до освобождения слота"}],
        )
        task_id = project["tasks"][0]["id"]
        project_id = project["project_id"]
        first_context = support.make_context(browser)
        second_context = support.make_context(browser)
        first_page = first_context.new_page()
        second_page = second_context.new_page()
        errors: list[str] = []
        for page, label in ((first_page, "first"), (second_page, "second")):
            page.on(
                "pageerror",
                lambda error, label=label: errors.append(f"{label} pageerror: {error}"),
            )
            page.on(
                "console",
                lambda message, label=label: (
                    errors.append(f"{label} console: {message.text}")
                    if message.type == "error"
                    and not message.text.startswith("Failed to load resource:")
                    else None
                ),
            )
        try:
            _open_project(first_page, server.base_url, email, project_id)
            support.login_browser(second_page, server.base_url, email)
            second_page.goto(f"{server.base_url}/projects/{project_id}", wait_until="networkidle")
            second_page.wait_for_selector(".board-column")
            second_page.wait_for_timeout(700)
            assert support.card_locator(second_page, task_id).is_visible()
            assert second_page.evaluate("() => document.body.dataset.realtimeState") != "connected"

            first_page.close()
            first_context.close()
            second_page.wait_for_function(
                "() => document.body.dataset.realtimeState === 'connected'",
                timeout=12000,
            )
            with support.api_session(server.base_url, email) as (client, csrf):
                task = client.get(f"/api/v1/tasks/{task_id}").json()
                updated = client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers={"X-CSRF-Token": csrf},
                    json={
                        "title": "Задача после освобождения слота",
                        "expected_task_version": task["version"],
                    },
                )
                assert updated.status_code == 200, updated.text
            support.wait_card_title(second_page, task_id, "Задача после освобождения слота")
        finally:
            second_context.close()
            try:
                first_context.close()
            except Exception:
                pass
        assert not errors, errors
    finally:
        server.stop()
