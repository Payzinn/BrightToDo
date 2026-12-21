import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def _member_id(database_url: str, company_id: str, email: str) -> str:
    with psycopg.connect(support.psycopg_dsn(database_url)) as conn:
        row = conn.execute(
            """
            SELECT cm.id
            FROM company_members cm
            JOIN users u ON u.id = cm.user_id
            WHERE cm.company_id = %s AND u.email = %s
            """,
            (uuid.UUID(company_id), email),
        ).fetchone()
    assert row is not None
    return str(row[0])


def _create_company_http(client, csrf: str, name: str) -> str:
    page = client.get("/companies/new")
    assert page.status_code == 200
    form_csrf = support.csrf_from_html(page.text)
    response = client.post(
        "/companies",
        data={"csrf_token": form_csrf, "name": name, "description": ""},
    )
    assert response.status_code == 303, response.text
    return response.headers["location"].rsplit("/", 1)[1]


def _create_dashboard_account(
    base_url: str,
    database_url: str,
    *,
    email_prefix: str = "dashboard",
    display_name: str = "Пользователь Дашборда",
    company_name: str = "Компания дашборда",
    projects: list[tuple[str, str]] | None = None,
) -> dict:
    email = f"{email_prefix}-{uuid.uuid4().hex[:8]}@example.com".lower()
    support.register_user(base_url, email, display_name)
    with support.api_session(base_url, email) as (client, csrf):
        company_id = _create_company_http(client, csrf, company_name)
        member_id = _member_id(database_url, company_id, email)
        created_projects = []
        for project_name, visibility in projects or [("Проект дашборда", "open")]:
            response = client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers={"X-CSRF-Token": csrf},
                json={
                    "name": project_name,
                    "visibility": visibility,
                    "description": "",
                },
            )
            assert response.status_code == 201, response.text
            project_id = response.json()["id"]
            board = client.get(f"/api/v1/projects/{project_id}/board").json()
            columns = {column["name"]: column["id"] for column in board["columns"]}
            created_projects.append(
                {
                    "id": project_id,
                    "name": project_name,
                    "columns": columns,
                }
            )
    return {
        "email": email,
        "display_name": display_name,
        "company_id": company_id,
        "member_id": member_id,
        "projects": created_projects,
    }


def _new_task(
    client,
    csrf: str,
    project_id: str,
    title: str,
    *,
    column_id: str,
    member_id: str | None = None,
    due_date: date | None = None,
    priority: str = "normal",
):
    payload = {
        "title": title,
        "column_id": column_id,
        "priority": priority,
    }
    if member_id is not None:
        payload["assignee_member_id"] = member_id
    if due_date is not None:
        payload["due_date"] = due_date.isoformat()
    response = client.post(
        f"/api/v1/projects/{project_id}/tasks",
        headers={"X-CSRF-Token": csrf},
        json=payload,
    )
    assert response.status_code == 201, response.text
    return response.json()


def _watch_errors(page) -> list[str]:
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
    return errors


def test_dashboard_counters_filters_pagination_and_profile_dialog(
    browser,
    workspace: support.Workspace,
    browser_database_url: str,
) -> None:
    today = datetime.now(UTC).date()
    account = _create_dashboard_account(
        workspace.base_url,
        browser_database_url,
        email_prefix="overview",
        display_name="Алексей Дашборд",
        company_name="Компания обзора",
        projects=[("Проект обзора", "open")],
    )
    project = account["projects"][0]
    with support.api_session(workspace.base_url, account["email"]) as (client, csrf):
        for index in range(1, 13):
            _new_task(
                client,
                csrf,
                project["id"],
                f"Сегодня задача {index:02d}",
                column_id=project["columns"]["Нужно сделать"],
                member_id=account["member_id"],
                due_date=today,
            )
        _new_task(
            client,
            csrf,
            project["id"],
            "Просроченная задача",
            column_id=project["columns"]["Нужно сделать"],
            member_id=account["member_id"],
            due_date=today - timedelta(days=1),
            priority="high",
        )
        _new_task(
            client,
            csrf,
            project["id"],
            "Будущая задача",
            column_id=project["columns"]["Нужно сделать"],
            member_id=account["member_id"],
            due_date=today + timedelta(days=1),
        )
        _new_task(
            client,
            csrf,
            project["id"],
            "Без срока задача",
            column_id=project["columns"]["Нужно сделать"],
            member_id=account["member_id"],
        )
        _new_task(
            client,
            csrf,
            project["id"],
            "Завершённая задача",
            column_id=project["columns"]["Готово"],
            member_id=account["member_id"],
        )

    context = support.make_context(browser, viewport={"width": 1440, "height": 900})
    try:
        page = context.new_page()
        errors = _watch_errors(page)
        requests: list[str] = []
        page.on("request", lambda request: requests.append(request.url))
        support.login_browser(page, workspace.base_url, account["email"])
        page.wait_for_url(re.compile(r".*/dashboard$"))
        page.wait_for_load_state("networkidle")

        assert page.locator("h1").inner_text() == "Здравствуйте, Алексей Дашборд!"
        assert page.locator(".dashboard-profile").count() == 0
        assert page.locator(".dashboard-date time").get_attribute("datetime") == today.isoformat()
        assert page.locator(".dashboard-stat").count() == 4
        assert page.locator(".dashboard-stat-active .dashboard-stat-value").inner_text() == "15"
        assert page.locator(".dashboard-stat-today .dashboard-stat-value").inner_text() == "12"
        assert page.locator(".dashboard-stat-overdue .dashboard-stat-value").inner_text() == "1"
        assert page.locator(".dashboard-stat-week .dashboard-stat-value").inner_text() == "1"
        assert page.locator(".dashboard-filter").count() == 5
        assert page.locator(".dashboard-task-row").count() == 10
        assert "Страница 1 из 2" in page.locator(".dashboard-pagination").inner_text()
        assert page.locator(".dashboard-task-row .dashboard-task-title-cell").count() == 10
        assert page.locator(".dashboard-company").count() == 1
        assert "Компания обзора" in page.locator(".dashboard-company").inner_text()
        assert page.locator(".dashboard-recent-empty").is_visible()
        external = [
            url
            for url in requests
            if not url.startswith(workspace.base_url) and not url.startswith("data:")
        ]
        assert not external, external

        page.locator(".dashboard-stat-today").click()
        page.wait_for_url(re.compile(r".*/dashboard\?filter=today$"))
        page.wait_for_load_state("networkidle")
        assert page.locator(".dashboard-filter.is-active").inner_text() == "На сегодня"
        assert page.locator(".dashboard-task-row").count() == 10
        next_link = page.locator(".dashboard-pagination a[rel='next']")
        assert "filter=today" in next_link.get_attribute("href")
        next_link.click()
        page.wait_for_url(re.compile(r".*/dashboard\?filter=today&page=2#tasks$"))
        page.wait_for_load_state("networkidle")
        assert page.locator(".dashboard-task-row").count() == 2
        assert "Страница 2 из 2" in page.locator(".dashboard-pagination").inner_text()
        previous = page.locator(".dashboard-pagination a[rel='prev']")
        assert "filter=today" in previous.get_attribute("href")
        previous.click()
        page.wait_for_url(re.compile(r".*/dashboard\?filter=today&page=1#tasks$"))
        page.wait_for_load_state("networkidle")

        page.locator(".dashboard-filter", has_text="Просроченные").click()
        page.wait_for_url(re.compile(r".*/dashboard\?filter=overdue$"))
        page.wait_for_load_state("networkidle")
        assert page.locator(".dashboard-task-row").count() == 1
        overdue_row = page.locator(".dashboard-task-row").inner_text()
        assert "Просроченная задача" in overdue_row
        assert "Высокий" in overdue_row
        assert "Просрочено" in overdue_row

        page.locator(".dashboard-filter", has_text="Предстоящие").click()
        page.wait_for_url(re.compile(r".*/dashboard\?filter=upcoming$"))
        page.wait_for_load_state("networkidle")
        assert page.locator(".dashboard-task-row").count() == 1
        assert "Будущая задача" in page.locator(".dashboard-tasks-table").inner_text()

        page.locator(".dashboard-filter", has_text="Завершённые").click()
        page.wait_for_url(re.compile(r".*/dashboard\?filter=completed$"))
        page.wait_for_load_state("networkidle")
        completed_text = page.locator(".dashboard-tasks-table").inner_text()
        assert "Завершённая задача" in completed_text
        assert "UTC" in completed_text

        page.locator(".dashboard-week-link").click()
        page.wait_for_url(re.compile(r".*/dashboard\?filter=week$"))
        page.wait_for_load_state("networkidle")
        assert page.locator(".dashboard-task-row").count() == 1
        assert page.locator(".dashboard-week-link").get_attribute("aria-current") == "page"
        assert page.locator(".dashboard-stat-week").get_attribute("aria-current") == "true"

        # Profile is edited from the account menu in a compact modal.
        page.locator("[data-user-menu-trigger]").click()
        page.locator("[data-profile-edit-link]").click()
        page.wait_for_url(re.compile(r".*/dashboard\?profile=1#profile$"))
        page.wait_for_load_state("networkidle")
        dialog = page.locator("#profile")
        dialog.wait_for(state="visible")
        page.wait_for_function("() => document.querySelector('#profile')?.open === true")
        assert account["email"] in dialog.inner_text()
        assert "Алексей Дашборд" in dialog.inner_text()
        assert dialog.locator(".profile-avatar").inner_text() == "А"
        page.wait_for_function("() => document.activeElement?.id === 'display_name'")
        for _ in range(6):
            page.keyboard.press("Tab")
            assert page.evaluate(
                "() => document.querySelector('#profile')?.contains(document.activeElement)"
            )
        dialog.locator("#display_name").fill("Новое Имя Браузера")
        dialog.locator("button[type='submit']").click()
        page.wait_for_url(re.compile(r".*/dashboard\?profile_updated=1$"))
        page.wait_for_load_state("networkidle")
        assert page.locator("h1").inner_text() == "Здравствуйте, Новое Имя Браузера!"
        assert "Имя профиля обновлено." in page.locator(".alert-success").inner_text()
        assert "Новое Имя Браузера" in page.locator("[data-user-menu-trigger]").inner_text()

        page.locator("[data-user-menu-trigger]").click()
        page.locator("[data-profile-edit-link]").click()
        page.wait_for_url(re.compile(r".*/dashboard\?profile=1#profile$"))
        page.wait_for_load_state("networkidle")
        dialog = page.locator("#profile")
        page.wait_for_function("() => document.querySelector('#profile')?.open === true")
        assert dialog.locator("#display_name").input_value() == "Новое Имя Браузера"
        dialog.locator("[data-profile-cancel]").first.click()
        page.wait_for_function("() => !document.querySelector('#profile')?.open")
        assert page.url.endswith("/dashboard")
        assert not errors, errors
    finally:
        context.close()


def test_dashboard_recent_projects_local_storage_cap_and_access_loss(
    browser,
    workspace: support.Workspace,
) -> None:
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
        private_response = client.post(
            f"/api/v1/companies/{workspace.company_id}/projects",
            headers={"X-CSRF-Token": csrf},
            json={"name": "Закрытый проект менеджера", "visibility": "private"},
        )
        assert private_response.status_code == 201, private_response.text
        private_project_id = private_response.json()["id"]
        extra_projects = []
        for index in range(1, 7):
            response = client.post(
                f"/api/v1/companies/{workspace.company_id}/projects",
                headers={"X-CSRF-Token": csrf},
                json={"name": f"Проект истории {index}", "visibility": "open"},
            )
            assert response.status_code == 201, response.text
            extra_projects.append(response.json())

    context = support.make_context(browser, viewport={"width": 1366, "height": 768})
    try:
        page = context.new_page()
        errors = _watch_errors(page)
        support.login_browser(page, workspace.base_url, workspace.manager_email)
        page.wait_for_url(re.compile(r".*/dashboard$"))
        page.wait_for_load_state("networkidle")
        assert page.locator("[data-recent-projects-empty]").is_visible()
        assert page.locator("[data-recent-projects-list] li").count() == 0

        catalog_text = page.evaluate(
            "() => document.querySelector('template[data-project-catalog]').content.textContent"
        )
        assert workspace.project_name in catalog_text
        assert "Закрытый проект менеджера" not in catalog_text
        blocked = page.goto(
            f"{workspace.base_url}/projects/{private_project_id}",
            wait_until="networkidle",
        )
        assert blocked is not None and blocked.status == 404
        page.goto(f"{workspace.base_url}/dashboard", wait_until="networkidle")
        assert page.locator("[data-recent-projects-list] li").count() == 0

        page.goto(
            f"{workspace.base_url}/projects/{workspace.project_id}",
            wait_until="networkidle",
        )
        page.goto(f"{workspace.base_url}/dashboard", wait_until="networkidle")
        recent_links = page.locator("[data-recent-projects-list] a")
        assert recent_links.count() == 1
        assert recent_links.first.inner_text() == workspace.project_name
        assert page.locator("[data-recent-projects-empty]").is_hidden()

        with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
            added = client.post(
                f"/api/v1/projects/{private_project_id}/members",
                headers={"X-CSRF-Token": csrf},
                json={"company_member_id": workspace.manager_member_id},
            )
            assert added.status_code == 201, added.text
        page.goto(f"{workspace.base_url}/dashboard", wait_until="networkidle")
        catalog_text = page.evaluate(
            "() => document.querySelector('template[data-project-catalog]').content.textContent"
        )
        assert "Закрытый проект менеджера" in catalog_text
        page.goto(
            f"{workspace.base_url}/projects/{private_project_id}",
            wait_until="networkidle",
        )
        page.goto(f"{workspace.base_url}/dashboard", wait_until="networkidle")
        recent_links = page.locator("[data-recent-projects-list] a")
        assert recent_links.count() == 2
        assert recent_links.nth(0).inner_text() == "Закрытый проект менеджера"
        assert recent_links.nth(1).inner_text() == workspace.project_name

        stored_raw = page.evaluate(
            """() => Object.fromEntries(
                Object.entries(window.localStorage).filter(([key]) =>
                    key.startsWith("brighttodo.recentProjects.v1.")
                )
            )"""
        )
        assert len(stored_raw) == 1
        key, value = next(iter(stored_raw.items()))
        assert workspace.manager_email not in key
        assert workspace.manager_email not in value
        assert workspace.project_name not in value
        assert "Закрытый проект менеджера" not in value
        assert json.loads(value) == [private_project_id, workspace.project_id]

        with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
            removed = client.delete(
                f"/api/v1/projects/{private_project_id}/members/{workspace.manager_member_id}",
                headers={"X-CSRF-Token": csrf},
            )
            assert removed.status_code == 204, removed.text
        page.goto(f"{workspace.base_url}/dashboard", wait_until="networkidle")
        recent_links = page.locator("[data-recent-projects-list] a")
        assert recent_links.count() == 1
        assert recent_links.first.inner_text() == workspace.project_name
        catalog_text = page.evaluate(
            "() => document.querySelector('template[data-project-catalog]').content.textContent"
        )
        assert "Закрытый проект менеджера" not in catalog_text
        stored_value = page.evaluate(
            """() => window.localStorage.getItem(
                Object.keys(window.localStorage).find((key) =>
                    key.startsWith("brighttodo.recentProjects.v1.")
                )
            )"""
        )
        assert json.loads(stored_value) == [workspace.project_id]

        # Visit six projects: only the latest five are kept and shown.
        for project in extra_projects:
            page.goto(
                f"{workspace.base_url}/projects/{project['id']}",
                wait_until="networkidle",
            )
        page.goto(f"{workspace.base_url}/dashboard", wait_until="networkidle")
        recent_links = page.locator("[data-recent-projects-list] a")
        assert recent_links.count() == 5
        titles = recent_links.all_inner_texts()
        assert titles == [f"Проект истории {index}" for index in range(6, 1, -1)]
        assert workspace.project_name not in titles
        stored_ids = json.loads(
            page.evaluate(
                """() => window.localStorage.getItem(
                    Object.keys(window.localStorage).find((key) =>
                        key.startsWith("brighttodo.recentProjects.v1.")
                    )
                )"""
            )
        )
        assert stored_ids == [project["id"] for project in extra_projects[-5:]][::-1]
        assert not errors, errors
    finally:
        context.close()


def test_dashboard_quick_task_links_existing_form_and_no_js_fallback(
    browser,
    workspace: support.Workspace,
    browser_database_url: str,
) -> None:
    account = _create_dashboard_account(
        workspace.base_url,
        browser_database_url,
        email_prefix="quick",
        display_name="Мария Быстрая",
        company_name="Компания быстрых задач",
        projects=[("Быстрый проект", "open")],
    )
    project = account["projects"][0]
    context = support.make_context(browser, viewport={"width": 1366, "height": 768})
    try:
        page = context.new_page()
        errors = _watch_errors(page)
        support.login_browser(page, workspace.base_url, account["email"])
        page.wait_for_url(re.compile(r".*/dashboard$"))
        direct = page.locator("a.dashboard-new-task")
        assert direct.count() == 1
        assert direct.get_attribute("href") == f"/projects/{project['id']}?create_task=1"
        direct.click()
        page.wait_for_url(re.compile(rf".*/projects/{project['id']}$"))
        page.wait_for_load_state("networkidle")
        dialog = page.locator("#task-create-dialog")
        dialog.wait_for(state="visible")
        assert page.locator("#task-create-dialog").count() == 1
        page.wait_for_function("() => document.activeElement?.id === 'modal-task-title'")
        dialog.locator("[data-task-create-title]").fill("Задача из быстрого перехода")
        with page.expect_response(
            lambda response: (
                response.request.method == "POST"
                and response.url.endswith(f"/api/v1/projects/{project['id']}/tasks")
            )
        ) as response_info:
            dialog.locator("[data-task-create-submit]").click()
        assert response_info.value.status == 201
        dialog.wait_for(state="hidden")
        support.wait_toast(page, "Задача создана")
        assert page.locator(".task-card-title", has_text="Задача из быстрого перехода").count() == 1

        # A second project turns the action into a compact project picker.
        with support.api_session(workspace.base_url, account["email"]) as (client, csrf):
            second = client.post(
                f"/api/v1/companies/{account['company_id']}/projects",
                headers={"X-CSRF-Token": csrf},
                json={"name": "Второй быстрый проект", "visibility": "open"},
            )
            assert second.status_code == 201, second.text
            second_id = second.json()["id"]
        page.goto(f"{workspace.base_url}/dashboard", wait_until="networkidle")
        picker = page.locator(".dashboard-create-menu")
        assert picker.count() == 1
        picker.locator("summary").click()
        assert picker.locator(".dashboard-create-panel").is_visible()
        links = picker.locator(".dashboard-create-link")
        assert links.count() == 2
        hrefs = links.evaluate_all("(nodes) => nodes.map(node => node.getAttribute('href'))")
        assert set(hrefs) == {
            f"/projects/{project['id']}?create_task=1",
            f"/projects/{second_id}?create_task=1",
        }
        page.keyboard.press("Escape")
        assert picker.evaluate("node => !node.open")
        picker.locator("summary").click()
        assert picker.locator(".dashboard-create-panel").is_visible()
        page.locator(
            f".dashboard-create-menu a[href='/projects/{second_id}?create_task=1']"
        ).click()
        page.wait_for_url(re.compile(rf".*/projects/{second_id}$"))
        page.wait_for_load_state("networkidle")
        dialog = page.locator("#task-create-dialog")
        dialog.wait_for(state="visible")
        page.keyboard.press("Escape")
        dialog.wait_for(state="hidden")
        assert not errors, errors
    finally:
        context.close()

    no_js_context = support.make_context(
        browser,
        viewport={"width": 1366, "height": 768},
        java_script_enabled=False,
    )
    try:
        page = no_js_context.new_page()
        support.login_browser(page, workspace.base_url, account["email"])
        page.wait_for_url(re.compile(r".*/dashboard$"))
        assert "Быстрый проект" in page.locator(".dashboard-recent").inner_text()
        page.locator("[data-user-menu-trigger]").click()
        page.locator("[data-profile-edit-link]").click()
        page.wait_for_url(re.compile(r".*/dashboard\?profile=1#profile$"))
        profile = page.locator("#profile")
        profile.wait_for(state="visible")
        assert profile.evaluate("dialog => dialog.open")
        assert profile.locator("#display_name").input_value() == "Мария Быстрая"
        profile.locator("#display_name").fill("Мария Без JS")
        profile.locator("button[type='submit']").click()
        page.wait_for_url(re.compile(r".*/dashboard\?profile_updated=1$"))
        assert "Мария Без JS" in page.locator("h1").inner_text()
        assert "Имя профиля обновлено." in page.locator(".alert-success").inner_text()

        page.locator(".dashboard-create-menu summary").click()
        link = page.locator(".dashboard-create-link").first
        project_href = link.get_attribute("href")
        assert project_href is not None and project_href.endswith("?create_task=1")
        link.click()
        page.wait_for_url(re.compile(rf".*{re.escape(project_href)}$"))
        page.locator("#create-task").wait_for(state="visible")
        page.locator("#task_title").fill("Задача без JavaScript")
        page.locator("#create-task button[type='submit']").click()
        page.wait_for_url(re.compile(r".*/tasks/[0-9a-f-]+$"))
        assert "Задача без JavaScript" in page.locator("h1").inner_text()
    finally:
        no_js_context.close()


def test_dashboard_mobile_layout_long_text_and_profile_sheet(
    browser,
    workspace: support.Workspace,
    browser_database_url: str,
) -> None:
    today = datetime.now(UTC).date()
    long_company_name = (
        "Очень длинная компания для проверки переносов названия без переполнения "
        "на узком экране 360 пикселей"
    )
    long_project_name = (
        "Очень длинный проект для проверки переносов и доступности "
        "в списке задач на мобильном экране"
    )
    long_task_title = (
        "Очень длинная задача для проверки вертикального списка строк и переносов "
        "длинного заголовка без горизонтальной прокрутки"
    )
    account = _create_dashboard_account(
        workspace.base_url,
        browser_database_url,
        email_prefix="mobile",
        display_name="Очень Длинное Имя Пользователя",
        company_name=long_company_name[:100],
        projects=[(long_project_name[:100], "open")],
    )
    with support.api_session(workspace.base_url, account["email"]) as (client, csrf):
        project = account["projects"][0]
        _new_task(
            client,
            csrf,
            project["id"],
            long_task_title[:150],
            column_id=project["columns"]["Нужно сделать"],
            member_id=account["member_id"],
            due_date=today,
            priority="urgent",
        )
        for index in range(2, 8):
            _create_company_http(
                client,
                csrf,
                f"Дополнительная компания номер {index} с длинным названием",
            )

    for width, height in ((390, 844), (360, 800)):
        context = support.make_context(
            browser,
            viewport={"width": width, "height": height},
            mobile=True,
            touch=True,
        )
        try:
            page = context.new_page()
            errors = _watch_errors(page)
            support.login_browser(page, workspace.base_url, account["email"])
            page.wait_for_url(re.compile(r".*/dashboard$"))
            page.wait_for_load_state("networkidle")
            support.assert_no_horizontal_overflow(page)

            assert page.locator(".dashboard-stat").count() == 4
            boxes = [
                page.locator(".dashboard-stat").nth(index).bounding_box() for index in range(4)
            ]
            assert all(box is not None for box in boxes)
            assert abs(boxes[0]["y"] - boxes[1]["y"]) <= 2
            assert abs(boxes[2]["y"] - boxes[3]["y"]) <= 2
            assert boxes[2]["y"] > boxes[0]["y"] + boxes[0]["height"]
            assert abs(boxes[0]["x"] - boxes[2]["x"]) <= 2
            for box in boxes:
                assert box["x"] >= 0
                assert box["x"] + box["width"] <= width + 1

            filters = page.locator(".dashboard-filter")
            assert filters.count() == 5
            for index in range(5):
                box = filters.nth(index).bounding_box()
                assert box is not None and box["height"] >= 44
            assert page.locator(".dashboard-new-task").first.bounding_box()["height"] >= 44

            rows = page.locator(".dashboard-task-row")
            assert rows.count() == 1
            row_text = rows.first.inner_text()
            assert long_task_title[:150] in row_text
            labels = rows.first.locator("td").evaluate_all(
                "(cells) => cells.map(cell => getComputedStyle(cell, '::before').content)"
            )
            assert labels == ['"Задача"', '"Проект"', '"Приоритет"', '"Срок"']
            assert rows.first.evaluate("row => getComputedStyle(row).flexDirection === 'column'")
            assert page.locator(".dashboard-task-link").count() == 1
            assert page.evaluate(
                """() => {
                    const table = document.querySelector('.dashboard-tasks-table');
                    const thead = table.querySelector('thead');
                    return getComputedStyle(table).display === 'block'
                        && getComputedStyle(thead).position === 'absolute';
                }"""
            )

            tasks_box = page.locator(".dashboard-tasks").bounding_box()
            recent_box = page.locator(".dashboard-recent").bounding_box()
            companies_box = page.locator(".dashboard-companies").bounding_box()
            assert tasks_box is not None and recent_box is not None and companies_box is not None
            assert tasks_box["y"] < recent_box["y"] < companies_box["y"]
            assert "Ещё компаний: 2" in page.locator(".dashboard-companies").inner_text()

            companies_section = page.locator(".dashboard-companies")
            more = companies_section.locator(".dashboard-more-companies")
            assert more.count() == 1
            more.locator("summary").click()
            assert more.locator(".dashboard-company").count() == 2
            support.assert_no_horizontal_overflow(page)

            filters.nth(1).click()
            page.wait_for_url(re.compile(r".*/dashboard\?filter=today$"))
            page.wait_for_load_state("networkidle")
            assert page.locator(".dashboard-filter.is-active").inner_text() == "На сегодня"
            assert page.locator(".dashboard-filter.is-active").get_attribute("aria-current") == (
                "page"
            )
            assert page.locator(".dashboard-task-row").count() == 1
            assert "Сегодня" in page.locator(".dashboard-task-row").inner_text()

            page.goto(
                f"{workspace.base_url}/dashboard?profile=1#profile",
                wait_until="networkidle",
            )
            dialog = page.locator("#profile")
            dialog.wait_for(state="visible")
            dialog_box = dialog.bounding_box()
            assert dialog_box is not None
            assert dialog_box["x"] >= -1
            assert dialog_box["x"] + dialog_box["width"] <= width + 1
            card_box = dialog.locator(".profile-card").bounding_box()
            assert card_box is not None
            assert card_box["x"] >= -1
            assert card_box["x"] + card_box["width"] <= width + 1
            assert card_box["y"] + card_box["height"] <= height + 1
            assert dialog.locator("#display_name").evaluate(
                "input => parseFloat(getComputedStyle(input).fontSize) >= 16"
            )
            assert dialog.locator("button[type='submit']").bounding_box()["height"] >= 44
            page.keyboard.press("Escape")
            page.wait_for_function("() => !document.querySelector('#profile')?.open")
            support.assert_no_horizontal_overflow(page)
            assert not errors, errors
        finally:
            context.close()


def test_dashboard_local_storage_unavailable_does_not_break_page(
    browser,
    workspace: support.Workspace,
) -> None:
    context = support.make_context(browser, viewport={"width": 1366, "height": 768})
    context.add_init_script(
        """
        (() => {
            const fail = () => {
                throw new DOMException("Storage blocked", "SecurityError");
            };
            Storage.prototype.getItem = fail;
            Storage.prototype.setItem = fail;
            Storage.prototype.removeItem = fail;
        })();
        """
    )
    try:
        page = context.new_page()
        errors = _watch_errors(page)
        support.login_browser(page, workspace.base_url, workspace.owner_email)
        page.wait_for_url(re.compile(r".*/dashboard$"))
        page.wait_for_load_state("networkidle")
        assert page.locator("[data-recent-projects-empty]").is_visible()
        assert page.locator("[data-recent-projects-list]").is_hidden()
        assert page.locator(".dashboard-task-row").count() >= 1
        page.goto(
            f"{workspace.base_url}/companies/{workspace.company_id}", wait_until="networkidle"
        )
        support.assert_no_horizontal_overflow(page)
        assert not errors, errors
    finally:
        context.close()
