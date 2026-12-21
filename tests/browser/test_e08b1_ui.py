import uuid

import pytest

from tests.browser import support

pytestmark = pytest.mark.browser

MISSING_ROUTE = "/definitely-missing-page"
VIEWPORTS = [
    (1920, 1080),
    (1440, 900),
    (1366, 768),
    (1280, 720),
    (1024, 768),
    (768, 1024),
    (390, 844),
    (360, 800),
]


def _submit(page, selector: str, path: str):
    with page.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith(path)
    ) as response_info:
        page.click(selector)
    return response_info.value


def test_auth_forms_password_toggle_validation_and_error_association(
    browser, workspace: support.Workspace
) -> None:
    context = support.make_context(browser, viewport={"width": 1366, "height": 768})
    try:
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))
        page.on(
            "console",
            lambda message: (
                errors.append(f"console: {message.text}")
                if message.type == "error"
                and not message.text.startswith("Failed to load resource:")
                else None
            ),
        )

        # Login error is generic, associated with fields, and does not restore the password.
        page.goto(f"{workspace.base_url}/login", wait_until="networkidle")
        assert page.locator("h1").inner_text() == "Вход в BrightToDo"
        assert page.locator(".auth-visual").is_visible()
        assert not page.evaluate(
            "() => document.documentElement.scrollWidth > window.innerWidth + 1"
        )
        page.fill("#email", workspace.owner_email)
        page.fill("#password", "Неверный пароль 12345")
        response = _submit(page, 'form[action="/login"] button[type="submit"]', "/login")
        assert response.status == 401
        error_alert = page.locator("#login-error")
        assert error_alert.get_attribute("role") == "alert"
        assert "Неверная почта или пароль" in error_alert.inner_text()
        assert page.locator("#email").input_value() == workspace.owner_email
        assert page.locator("#password").input_value() == ""
        for selector in ("#email", "#password"):
            field = page.locator(selector)
            assert field.get_attribute("aria-invalid") == "true"
            assert field.get_attribute("aria-describedby") == "login-error"
        assert "Неверный пароль 12345" not in page.content()

        # Password visibility is toggled by keyboard and keeps the entered value.
        page.fill("#password", "Проверка видимости 12345")
        toggle = page.locator('[data-password-toggle][aria-controls="password"]')
        assert page.locator("#password").get_attribute("type") == "password"
        toggle.focus()
        page.keyboard.press("Enter")
        assert page.locator("#password").get_attribute("type") == "text"
        assert toggle.get_attribute("aria-pressed") == "true"
        assert toggle.get_attribute("aria-label") == "Скрыть пароль"
        assert page.locator("#password").input_value() == "Проверка видимости 12345"
        page.keyboard.press("Enter")
        assert page.locator("#password").get_attribute("type") == "password"
        assert toggle.get_attribute("aria-pressed") == "false"
        assert toggle.get_attribute("aria-label") == "Показать пароль"

        # Open registration validation maps errors to the specific fields.
        page.goto(f"{workspace.base_url}/register", wait_until="networkidle")
        assert page.locator("h1").inner_text() == "Создать аккаунт"
        assert page.locator(".auth-visual").is_visible()
        password_toggles = page.locator("[data-password-toggle]")
        assert password_toggles.count() == 2
        first_toggle = page.locator('[data-password-toggle][aria-controls="password"]')
        second_toggle = page.locator(
            '[data-password-toggle][aria-controls="password_confirmation"]'
        )
        page.fill("#password", "Секретный пароль 12345")
        page.fill("#password_confirmation", "Секретный пароль 12345")
        first_toggle.click()
        assert page.locator("#password").get_attribute("type") == "text"
        assert page.locator("#password_confirmation").get_attribute("type") == "password"
        second_toggle.click()
        assert page.locator("#password_confirmation").get_attribute("type") == "text"
        first_toggle.click()
        second_toggle.click()
        assert page.locator("#password").get_attribute("type") == "password"
        assert page.locator("#password_confirmation").get_attribute("type") == "password"

        email = f"validation-{uuid.uuid4().hex[:8]}@example.com"
        page.fill("#email", email)
        page.fill("#display_name", "Анна Проверка")
        page.fill("#password", support.PASSWORD)
        page.fill("#password_confirmation", "Другой пароль 12345")
        response = _submit(page, 'form[action="/register"] button[type="submit"]', "/register")
        assert response.status == 400
        summary = page.locator(".alert-error[role='alert']").first
        assert "Пароли не совпадают" in summary.inner_text()
        confirmation = page.locator("#password_confirmation")
        assert confirmation.get_attribute("aria-invalid") == "true"
        assert confirmation.get_attribute("aria-describedby") == "password-confirmation-error"
        assert "Пароли не совпадают" in page.locator("#password-confirmation-error").inner_text()
        assert page.locator("#email").input_value() == email
        assert page.locator("#display_name").input_value() == "Анна Проверка"
        assert page.locator("#password").input_value() == ""
        assert page.locator("#password_confirmation").input_value() == ""
        assert support.PASSWORD not in page.content()
        assert "Другой пароль 12345" not in page.content()

        # Server-side validation errors stay next to their fields; browser-native
        # constraints still block values such as short passwords before submit.
        page.fill("#email", "user@localhost")
        page.fill("#display_name", "Анна Проверка")
        page.fill("#password", support.PASSWORD)
        page.fill("#password_confirmation", support.PASSWORD)
        assert page.locator("#email").evaluate("el => el.checkValidity()")
        response = _submit(page, 'form[action="/register"] button[type="submit"]', "/register")
        assert response.status == 400
        assert page.locator("#email").get_attribute("aria-invalid") == "true"
        assert page.locator("#email").get_attribute("aria-describedby") == "email-error"
        assert "адрес электронной почты" in page.locator("#email-error").inner_text()
        summary = page.locator(".alert-error[role='alert']").first
        assert "адрес электронной почты" in summary.inner_text()
        assert page.locator("#display_name").input_value() == "Анна Проверка"
        assert page.locator("#password").input_value() == ""
        assert page.locator("#password_confirmation").input_value() == ""
        assert not errors, errors
    finally:
        context.close()


def test_sidebar_collapse_company_switcher_profile_and_logout(
    browser, workspace: support.Workspace
) -> None:
    context = support.make_context(browser, viewport={"width": 1440, "height": 900})
    try:
        page = context.new_page()
        support.login_browser(page, workspace.base_url, workspace.owner_email)
        page.goto(
            f"{workspace.base_url}/companies/{workspace.company_id}", wait_until="networkidle"
        )
        shell = page.locator("[data-app-shell]")
        sidebar = page.locator("#app-sidebar")
        assert not shell.evaluate("s => s.classList.contains('sidebar-collapsed')")
        expanded_box = sidebar.bounding_box()
        assert expanded_box is not None and 235 <= expanded_box["width"] <= 245

        # Compact sidebar preserves accessible names and persists its state.
        page.locator("[data-sidebar-collapse]").click()
        page.wait_for_function(
            "() => document.querySelector('[data-app-shell]')"
            ".classList.contains('sidebar-collapsed')"
        )
        page.wait_for_timeout(250)
        collapsed_box = sidebar.bounding_box()
        assert collapsed_box is not None and 68 <= collapsed_box["width"] <= 76
        frame_box = page.locator(".app-frame").bounding_box()
        assert frame_box is not None and abs(frame_box["x"] - collapsed_box["width"]) <= 1
        assert page.locator("[data-sidebar-collapse]").get_attribute("aria-expanded") == "false"
        assert page.locator(".nav-project-link").first.get_attribute("aria-label")
        assert page.locator(".nav-project-link .nav-project-initial").first.is_visible()
        assert not page.locator(".nav-project-link .nav-label").first.is_visible()
        page.reload(wait_until="networkidle")
        assert shell.evaluate("s => s.classList.contains('sidebar-collapsed')")
        trigger = page.locator("[data-user-menu-trigger]")
        trigger.click()
        collapsed_menu = page.locator(".user-menu-panel")
        collapsed_menu.wait_for(state="visible")
        collapsed_box = collapsed_menu.bounding_box()
        assert collapsed_box is not None and collapsed_box["x"] >= 72
        assert collapsed_box["x"] + collapsed_box["width"] <= 1440
        assert collapsed_menu.locator(".sidebar-logout").is_visible()
        page.keyboard.press("Escape")
        assert page.locator(".user-menu").evaluate("d => !d.open")
        page.locator("[data-sidebar-collapse]").click()
        page.wait_for_function(
            "() => !document.querySelector('[data-app-shell]')"
            ".classList.contains('sidebar-collapsed')"
        )

        # Company switcher opens with keyboard, marks current company, and closes on Escape.
        page.locator(".company-switch > summary").focus()
        page.keyboard.press("Enter")
        page.wait_for_function("() => document.querySelector('.company-switch')?.open === true")
        menu = page.locator(".company-switch-menu")
        menu.wait_for(state="visible")
        assert page.locator(".company-option").count() >= 1
        menu_box = menu.bounding_box()
        assert (
            menu_box is not None
            and menu_box["x"] >= 0
            and menu_box["x"] + menu_box["width"] <= 1440
        )
        page.keyboard.press("Escape")
        assert page.locator(".company-switch").evaluate("d => !d.open")
        assert page.evaluate(
            "() => document.activeElement === document.querySelector('.company-switch > summary')"
        )

        page.locator(".company-switch > summary").click()
        current_option = page.locator(".company-option[aria-current='true']")
        assert current_option.count() == 1
        assert "текущая" in current_option.inner_text()
        assert current_option.locator(".company-option-name").inner_text() == workspace.company_name

        # User menu: links, focus return on Escape, profile editor via hash.
        trigger = page.locator("[data-user-menu-trigger]")
        trigger.click()
        user_menu = page.locator(".user-menu-panel")
        user_menu.wait_for(state="visible")
        assert user_menu.locator(".user-menu-item").all_inner_texts() == [
            "Личный кабинет",
            "Редактировать профиль",
            "Выйти",
        ]
        menu_box = user_menu.bounding_box()
        assert menu_box is not None and menu_box["x"] >= 0 and menu_box["y"] >= 0
        assert menu_box["x"] + menu_box["width"] <= 1440
        assert menu_box["y"] + menu_box["height"] <= 900
        page.keyboard.press("Escape")
        assert page.locator(".user-menu").evaluate("d => !d.open")
        assert page.evaluate(
            "() => document.activeElement === document.querySelector('[data-user-menu-trigger]')"
        )

        trigger.click()
        page.locator("[data-profile-edit-link]").click()
        page.wait_for_url("**/dashboard?profile=1#profile")
        page.wait_for_load_state("networkidle")
        editor = page.locator("#profile")
        page.wait_for_function("() => document.querySelector('#profile')?.open === true")
        assert editor.evaluate("d => d.open && d instanceof HTMLDialogElement")
        page.wait_for_function("() => document.activeElement?.id === 'display_name'")
        assert page.evaluate(
            "() => document.activeElement === document.querySelector('#profile #display_name')"
        )
        assert page.locator("#profile").get_attribute("aria-labelledby") == "profile-title"
        assert workspace.owner_email in editor.inner_text()
        assert editor.locator("button[type='submit']").inner_text() == "Сохранить"
        assert editor.locator("[data-profile-cancel]").count() == 2
        page.keyboard.press("Escape")
        page.wait_for_function("() => !document.querySelector('#profile')?.open")
        assert page.url.endswith("/dashboard")
        assert page.locator(".logout-form").get_attribute("method").lower() == "post"
        assert page.locator(".logout-form").get_attribute("action") == "/logout"
        assert page.locator(".logout-form input[name='csrf_token']").count() == 1

        trigger = page.locator("[data-user-menu-trigger]")
        trigger.click()
        page.locator(".sidebar-logout").click()
        page.wait_for_url("**/login")
        assert page.locator("h1").inner_text() == "Вход в BrightToDo"
        page.goto(f"{workspace.base_url}/dashboard", wait_until="networkidle")
        assert page.url.endswith("/login")
    finally:
        context.close()


def test_mobile_navigation_focus_scroll_long_names_and_viewports(
    browser, workspace: support.Workspace
) -> None:
    long_project_name = (
        "Очень длинное название проекта для проверки переносов и доступности в боковой навигации"
    )
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
        created = client.post(
            f"/api/v1/companies/{workspace.company_id}/projects",
            headers={"X-CSRF-Token": csrf},
            json={"name": long_project_name, "description": "", "visibility": "open"},
        )
        assert created.status_code == 201, created.text

    context = support.make_context(
        browser,
        viewport={"width": 390, "height": 844},
        mobile=True,
        touch=True,
    )
    try:
        page = context.new_page()
        support.login_browser(page, workspace.base_url, workspace.owner_email)
        page.goto(
            f"{workspace.base_url}/companies/{workspace.company_id}?section=roles",
            wait_until="networkidle",
        )
        long_link = page.locator(f".nav-project-link[title='{long_project_name}']")
        assert long_link.count() == 1
        assert long_link.get_attribute("aria-label") == long_project_name
        page.evaluate("() => window.scrollTo(0, 260)")
        scroll_before = page.evaluate("() => window.scrollY")
        assert scroll_before > 0

        toggle = page.locator("[data-sidebar-toggle]")
        close_button = page.locator("[data-sidebar-close]")
        sidebar = page.locator("#app-sidebar")
        toggle.click()
        page.locator(".app-shell.sidebar-open").wait_for(state="visible")
        page.wait_for_timeout(250)
        assert page.evaluate("() => document.body.classList.contains('drawer-open')")
        assert page.evaluate("() => getComputedStyle(document.body).overflow") == "hidden"
        sidebar_box = sidebar.bounding_box()
        assert sidebar_box is not None and sidebar_box["x"] >= -1
        assert sidebar_box["width"] <= 390 and sidebar_box["x"] + sidebar_box["width"] <= 391
        assert close_button.is_visible()
        close_box = close_button.bounding_box()
        assert close_box is not None and close_box["width"] >= 44 and close_box["height"] >= 44
        assert page.locator("[data-user-menu-trigger]").is_visible()
        assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
        scroll_width = page.locator(".sidebar-scroll").evaluate(
            "el => el.scrollWidth <= el.clientWidth + 1"
        )
        assert scroll_width

        # Escape returns focus to the toggle and keeps the page scroll position.
        page.keyboard.press("Escape")
        page.wait_for_function(
            "() => !document.querySelector('[data-app-shell]').classList.contains('sidebar-open')"
        )
        assert toggle.get_attribute("aria-expanded") == "false"
        assert page.evaluate(
            "() => document.activeElement === document.querySelector('[data-sidebar-toggle]')"
        )
        assert not page.evaluate("() => document.body.classList.contains('drawer-open')")
        assert abs(page.evaluate("() => window.scrollY") - scroll_before) <= 2

        # Close button and backdrop close the drawer.
        toggle.focus()
        page.keyboard.press("Enter")
        page.wait_for_function(
            "() => document.querySelector('[data-app-shell]').classList.contains('sidebar-open')"
        )
        page.wait_for_timeout(120)
        assert page.evaluate(
            "() => document.activeElement === document.querySelector('[data-sidebar-close]')"
        )
        close_button.click()
        page.wait_for_function(
            "() => !document.querySelector('[data-app-shell]').classList.contains('sidebar-open')"
        )
        assert page.evaluate(
            "() => document.activeElement === document.querySelector('[data-sidebar-toggle]')"
        )

        toggle.click()
        page.wait_for_function(
            "() => document.querySelector('[data-app-shell]').classList.contains('sidebar-open')"
        )
        page.wait_for_timeout(250)
        page.mouse.click(370, 420)
        page.wait_for_function(
            "() => !document.querySelector('[data-app-shell]').classList.contains('sidebar-open')"
        )

        # Nested user menu closes on first Escape, drawer on second.
        toggle.click()
        page.wait_for_function(
            "() => document.querySelector('[data-app-shell]').classList.contains('sidebar-open')"
        )
        page.wait_for_timeout(200)
        user_trigger = page.locator("[data-user-menu-trigger]")
        user_trigger.click()
        user_menu = page.locator(".user-menu-panel")
        user_menu.wait_for(state="visible")
        menu_box = user_menu.bounding_box()
        assert menu_box is not None
        assert menu_box["x"] >= 0 and menu_box["y"] >= 0
        assert menu_box["x"] + menu_box["width"] <= 390
        assert menu_box["y"] + menu_box["height"] <= 844
        assert page.locator(".sidebar-logout").is_visible()
        page.keyboard.press("Escape")
        assert page.locator(".user-menu").evaluate("d => !d.open")
        assert page.locator(".app-shell.sidebar-open").count() == 1
        assert page.evaluate(
            "() => document.activeElement === document.querySelector('[data-user-menu-trigger]')"
        )
        page.keyboard.press("Escape")
        page.wait_for_function(
            "() => !document.querySelector('[data-app-shell]').classList.contains('sidebar-open')"
        )
        assert page.evaluate(
            "() => document.activeElement === document.querySelector('[data-sidebar-toggle]')"
        )

        # 360 side panel, user menu and long text fit without horizontal overflow.
        page.set_viewport_size({"width": 360, "height": 800})
        page.goto(
            f"{workspace.base_url}/companies/{workspace.company_id}?section=roles",
            wait_until="networkidle",
        )
        support.assert_no_horizontal_overflow(page)
        toggle.click()
        page.wait_for_function(
            "() => document.querySelector('[data-app-shell]').classList.contains('sidebar-open')"
        )
        page.wait_for_timeout(220)
        sidebar_box = sidebar.bounding_box()
        assert sidebar_box is not None and sidebar_box["width"] <= 360
        assert sidebar_box["x"] + sidebar_box["width"] <= 360
        assert not page.evaluate(
            "() => document.documentElement.scrollWidth > window.innerWidth + 1"
        )
        assert page.locator(f".nav-project-link[title='{long_project_name}']").is_visible()
        user_trigger.click()
        user_menu.wait_for(state="visible")
        menu_box = user_menu.bounding_box()
        assert menu_box is not None and menu_box["x"] >= 0
        assert menu_box["x"] + menu_box["width"] <= 360
        assert close_button.is_visible()
    finally:
        context.close()


def test_dashboard_without_companies_offers_company_creation(
    browser, workspace: support.Workspace
) -> None:
    email = f"empty-{uuid.uuid4().hex[:8]}@example.com"
    support.register_user(workspace.base_url, email, "Новый пользователь")
    context = support.make_context(browser, viewport={"width": 1366, "height": 768})
    try:
        page = context.new_page()
        support.login_browser(page, workspace.base_url, email)
        create_link = page.locator("[data-company-switcher-lazy] a.company-switch-trigger")
        create_link.wait_for(state="visible")
        assert create_link.get_attribute("href") == "/companies/new"
        assert "Создать компанию" in create_link.inner_text()
        assert page.locator("[data-company-switcher-lazy] details").count() == 0
        assert page.locator(".company-card").count() == 0
        assert "Компаний пока нет" in page.locator("main").inner_text()
        create_link.click()
        page.wait_for_url("**/companies/new")
    finally:
        context.close()


def test_html_404_and_api_404_contracts(browser, workspace: support.Workspace) -> None:
    anonymous = support.make_context(browser, viewport={"width": 1366, "height": 768})
    authenticated = support.make_context(browser, viewport={"width": 1366, "height": 768})
    try:
        page = anonymous.new_page()
        response = page.goto(f"{workspace.base_url}{MISSING_ROUTE}", wait_until="networkidle")
        assert response is not None and response.status == 404
        assert response.headers["content-type"].startswith("text/html")
        assert page.locator("h1").inner_text() == "Страница не найдена"
        assert "Возможно, ссылка устарела" in page.locator("#error-message").inner_text()
        assert page.locator("a[href='/login']").count() >= 1
        assert page.locator("a[href='/dashboard']").count() == 0
        assert "В личный кабинет" not in page.locator("body").inner_text()
        support.assert_no_horizontal_overflow(page)
        api_response = anonymous.request.get(f"{workspace.base_url}/api/v1/does-not-exist")
        assert api_response.status == 404
        assert api_response.headers["content-type"].startswith("application/json")
        assert api_response.json() == {"detail": "Not Found"}
        static_response = anonymous.request.get(
            f"{workspace.base_url}/static/css/does-not-exist.css"
        )
        assert static_response.status == 404
        assert not static_response.headers["content-type"].startswith("text/html")

        page = authenticated.new_page()
        support.login_browser(page, workspace.base_url, workspace.owner_email)
        response = page.goto(f"{workspace.base_url}{MISSING_ROUTE}", wait_until="networkidle")
        assert response is not None and response.status == 404
        assert page.locator("h1").inner_text() == "Страница не найдена"
        assert page.locator("a[href='/dashboard']").count() >= 1
        assert "В личный кабинет" in page.locator("body").inner_text()
        assert page.locator("a[href='/login']").count() == 0

        missing_id = uuid.uuid4()
        response = page.goto(
            f"{workspace.base_url}/companies/{missing_id}", wait_until="networkidle"
        )
        assert response is not None and response.status == 404
        assert response.headers["content-type"].startswith("text/html")
        assert "не найдена" in page.locator("#error-message").inner_text()
        assert page.locator("a[href='/dashboard']").count() >= 1
    finally:
        anonymous.close()
        authenticated.close()


def test_key_views_have_no_horizontal_overflow_at_required_viewports(
    browser, workspace: support.Workspace
) -> None:
    login_context = support.make_context(browser, viewport={"width": 1366, "height": 768})
    try:
        login_page = login_context.new_page()
        support.login_browser(login_page, workspace.base_url, workspace.owner_email)
        cookies = login_context.cookies()
    finally:
        login_context.close()

    for width, height in VIEWPORTS:
        viewport = {"width": width, "height": height}
        mobile = width <= 768
        anon_context = support.make_context(browser, viewport=viewport, mobile=mobile, touch=mobile)
        try:
            page = anon_context.new_page()
            for path in ("/login", "/register"):
                page.goto(f"{workspace.base_url}{path}", wait_until="load")
                support.assert_no_horizontal_overflow(page)
        finally:
            anon_context.close()

        auth_context = support.make_context(browser, viewport=viewport, mobile=mobile, touch=mobile)
        auth_context.add_cookies(cookies)
        try:
            page = auth_context.new_page()
            page.goto(f"{workspace.base_url}/dashboard", wait_until="load")
            support.assert_no_horizontal_overflow(page)
            page.goto(
                f"{workspace.base_url}/companies/{workspace.company_id}?section=members",
                wait_until="load",
            )
            support.assert_no_horizontal_overflow(page)
            page.goto(f"{workspace.base_url}/projects/{workspace.project_id}", wait_until="load")
            page.wait_for_selector(".board-column")
            support.assert_no_horizontal_overflow(page)
            page.goto(f"{workspace.base_url}{MISSING_ROUTE}", wait_until="load")
            support.assert_no_horizontal_overflow(page)
        finally:
            auth_context.close()
