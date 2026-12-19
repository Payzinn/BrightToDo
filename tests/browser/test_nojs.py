import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def test_no_javascript_project_task_forms_and_permissions(
    browser, workspace: support.Workspace
) -> None:
    context = support.make_context(browser, java_script_enabled=False)
    viewer_context = support.make_context(browser, java_script_enabled=False)
    try:
        page = context.new_page()
        support.login_browser(page, workspace.base_url, workspace.owner_email)
        assert workspace.company_name in page.locator("main").inner_text()
        page.goto(f"{workspace.base_url}/projects/{workspace.project_id}", wait_until="load")
        assert page.locator(".task-card").count() == 3
        assert page.locator("#create-task").is_visible()
        assert page.locator(f'form[action="/projects/{workspace.project_id}/edit"]').is_visible()
        archive_button = page.locator(
            f'form[action="/projects/{workspace.project_id}/edit"] '
            f'button[formaction="/projects/{workspace.project_id}/archive"]'
        )
        assert archive_button.is_visible()
        assert page.locator(f'form[action="/projects/{workspace.project_id}/delete"]').is_visible()

        page.fill("#task_title", "Задача без JavaScript")
        page.fill("#task_description", "Создана обычной HTML-формой.")
        page.select_option("#task_column", workspace.review_id)
        page.select_option("#task_priority", "high")
        page.fill("#task_due_date", "2026-12-29")
        page.click(f'form[action="/projects/{workspace.project_id}/tasks"] button[type="submit"]')
        page.wait_for_url("**/tasks/**")
        task_url = page.url.split("?")[0]
        task_id = task_url.rsplit("/", 1)[1]
        assert "Задача без JavaScript" in page.locator("main").inner_text()
        assert "Создана обычной HTML-формой." in page.locator("main").inner_text()
        assert "Колонка: На проверке" in page.locator("main").inner_text()
        assert "Не завершена" in page.locator("main").inner_text()
        assert "Создание задачи" in page.locator("main").inner_text()
        assert page.locator(f'form[action="/tasks/{task_id}/edit"]').count() == 1
        assert page.locator(f'form[action="/tasks/{task_id}/move"]').count() == 1
        assert page.locator(f'form[action="/tasks/{task_id}/archive"]').count() == 1
        assert page.locator(f'form[action="/tasks/{task_id}/delete"]').count() == 1

        # Edit form on the separate page.
        page.locator(".task-form-panel > summary", has_text="Редактировать задачу").click()
        page.fill("#task_title", "Задача без JavaScript изменена")
        page.fill("#task_description", "Описание изменено без JS.")
        page.click(f'form[action="/tasks/{task_id}/edit"] button[type="submit"]')
        page.wait_for_url("**/tasks/**")
        assert "Задача без JavaScript изменена" in page.locator("main").inner_text()
        assert "Описание изменено без JS." in page.locator("main").inner_text()

        # Alternative move through the regular HTML form.
        page.locator(".task-form-panel > summary", has_text="Переместить").click()
        page.select_option("#target_column_id", workspace.done_id)
        page.fill("#target_position", "0")
        page.click(f'form[action="/tasks/{task_id}/move"] button[type="submit"]')
        page.wait_for_url("**/tasks/**")
        main_text = page.locator("main").inner_text()
        assert "Колонка: Готово" in main_text
        assert "Завершена" in main_text
        assert "Дата завершения" in main_text

        # Viewer no-JS page exposes no mutation forms.
        viewer_page = viewer_context.new_page()
        support.login_browser(viewer_page, workspace.base_url, workspace.viewer_email)
        viewer_page.goto(f"{workspace.base_url}/projects/{workspace.project_id}", wait_until="load")
        assert viewer_page.locator(".task-card").count() == 4
        assert viewer_page.locator("#create-task").count() == 0
        assert viewer_page.locator("[data-project-admin-source]").count() == 0
        assert viewer_page.locator("form[action$='/delete']").count() == 0
        viewer_page.locator(
            f'.task-card[data-task-id="{workspace.task_edit_id}"] .task-card-title'
        ).click()
        viewer_page.wait_for_url("**/tasks/**")
        assert viewer_page.locator(".task-form-panel").count() == 0
        assert "Не завершена" in viewer_page.locator("main").inner_text()
    finally:
        context.close()
        viewer_context.close()
