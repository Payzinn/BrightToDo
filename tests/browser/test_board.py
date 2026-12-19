import re

import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def test_board_compact_layout_menus_filters_and_incremental_dom(
    desktop_page, workspace: support.Workspace
) -> None:
    page = desktop_page
    assert page.locator(".task-card").count() == 3
    support.assert_no_horizontal_overflow(page)
    metrics = page.evaluate(
        """() => ({
            columnTop: document.querySelector('.board-column').getBoundingClientRect().top,
            cardHeight: document.querySelector('.task-card').getBoundingClientRect().height,
            cardMenus: document.querySelectorAll('.task-card details').length,
        })"""
    )
    assert 160 <= metrics["columnTop"] <= 210, metrics
    assert 95 <= metrics["cardHeight"] <= 120, metrics
    assert metrics["cardMenus"] == 0
    workspace_text = page.locator("[data-project-workspace]").inner_text()
    for forbidden in ("Позиция:", "Версия:", "ПРОЕКТ ·", "Доска задач"):
        assert forbidden not in workspace_text, forbidden

    card = support.card_locator(page, workspace.task_edit_id)
    trigger = card.locator("[data-card-menu-toggle]")
    trigger.click()
    menu = page.locator("[data-shared-card-menu]")
    menu.wait_for(state="visible")
    assert menu.locator(".menu-item:visible").all_inner_texts() == [
        "Открыть",
        "Редактировать",
        "Переместить…",
        "Назначить исполнителя",
        "В архив",
    ]
    menu_box = menu.bounding_box()
    assert menu_box is not None
    assert menu_box["x"] >= 0 and menu_box["x"] + menu_box["width"] <= 1366, menu_box
    assert trigger.get_attribute("aria-expanded") == "true"
    page.keyboard.press("Escape")
    menu.wait_for(state="hidden")
    assert trigger.evaluate("element => document.activeElement === element")
    assert trigger.get_attribute("aria-expanded") == "false"

    # Uncompleted task state wording.
    card.locator(".task-card-title").click()
    detail = page.locator("#task-detail-dialog")
    detail.wait_for(state="visible")
    detail.locator("[data-task-detail-content]").wait_for(state="visible")
    page.wait_for_function(
        """() => {
            return document.querySelectorAll(
                '#task-detail-dialog [data-task-history-list] li'
            ).length > 0;
        }"""
    )
    modal_text = detail.inner_text()
    assert "Позиция:" not in modal_text
    assert "Версия:" not in modal_text
    state_row = detail.locator(".property-row", has_text="Состояние")
    assert "Не завершена" in state_row.inner_text()
    assert detail.locator("[data-task-property-completed-row]").is_hidden()
    page.keyboard.press("Escape")
    detail.wait_for(state="hidden")

    # Completed task displays completed state and completion date.
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
        created = client.post(
            f"/api/v1/projects/{workspace.project_id}/tasks",
            headers={"X-CSRF-Token": csrf},
            json={
                "title": "Готовая задача",
                "column_id": workspace.done_id,
                "priority": "high",
            },
        )
        assert created.status_code == 201, created.text
        done_task = created.json()
    done_card = support.card_locator(page, done_task["id"])
    done_card.wait_for(state="visible")
    done_card.locator(".task-card-title").click()
    detail.wait_for(state="visible")
    detail.locator("[data-task-detail-content]").wait_for(state="visible")
    assert "Завершена" in detail.locator(".property-row", has_text="Состояние").inner_text()
    completed_row = detail.locator("[data-task-property-completed-row]")
    assert completed_row.is_visible()
    assert re.search(
        r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2} UTC",
        detail.locator("[data-task-property-completed]").inner_text(),
    )
    page.keyboard.press("Escape")
    detail.wait_for(state="hidden")

    # Keep filter, DOM identity of unrelated nodes, and hide newly changed non-matching task.
    page.evaluate(
        """(taskId) => {
            window.__stableCard = document.querySelector(`.task-card[data-task-id="${taskId}"]`);
            window.__stableColumn = window.__stableCard.closest('.board-column');
        }""",
        workspace.task_edit_id,
    )
    page.fill("[data-filter-search]", "Вторая")
    page.wait_for_function(
        "() => document.querySelectorAll('.task-card:not(.is-filtered)').length === 1"
    )
    assert page.locator("[data-filter-reset]").is_visible()
    with support.api_session(workspace.base_url, workspace.manager_email) as (client, csrf):
        current = client.get(f"/api/v1/tasks/{workspace.task_progress_id}").json()
        updated = client.patch(
            f"/api/v1/tasks/{workspace.task_progress_id}",
            headers={"X-CSRF-Token": csrf},
            json={
                "title": "Задача в работе обновлена",
                "expected_task_version": current["version"],
            },
        )
        assert updated.status_code == 200, updated.text
    support.wait_card_title(page, workspace.task_progress_id, "Задача в работе обновлена")
    assert page.locator("[data-filter-search]").input_value() == "Вторая"
    assert page.locator(".task-card:not(.is-filtered)").count() == 1
    assert "is-filtered" in support.card_locator(page, workspace.task_progress_id).get_attribute(
        "class"
    )
    assert page.evaluate(
        """(taskId) => {
            const card = document.querySelector(`.task-card[data-task-id="${taskId}"]`);
            return card === window.__stableCard
                && card.closest('.board-column') === window.__stableColumn;
        }""",
        workspace.task_edit_id,
    )
    page.locator("[data-filter-reset]").click()
    page.wait_for_function(
        "() => document.querySelectorAll('.task-card:not(.is-filtered)').length === 4"
    )
    assert page.locator("[data-filter-reset]").is_hidden()


def test_column_menu_create_rename_toggle_and_delete(
    desktop_page, workspace: support.Workspace
) -> None:
    page = desktop_page
    create_dialog = page.locator("#column-create-dialog")
    page.locator("[data-open-column-create]").first.click()
    create_dialog.wait_for(state="visible")
    create_dialog.locator("[data-column-create-name]").fill("Резерв")
    create_dialog.locator("[data-column-create-submit]").click()
    create_dialog.wait_for(state="hidden")
    support.wait_toast(page, "Колонка создана")
    column = page.locator(".board-column", has_text="Резерв")
    column.wait_for(state="visible")

    column.locator(".column-menu > summary").click()
    column.locator("[data-column-rename]").click()
    rename_dialog = page.locator("#column-rename-dialog")
    rename_dialog.wait_for(state="visible")
    rename_dialog.locator("[data-column-rename-name]").fill("Архивный резерв")
    rename_dialog.locator("[data-column-rename-submit]").click()
    rename_dialog.wait_for(state="hidden")
    support.wait_toast(page, "Колонка переименована")
    column = page.locator(".board-column", has_text="Архивный резерв")
    column.wait_for(state="visible")

    column.locator(".column-menu > summary").click()
    column.locator("[data-column-toggle-completed]").click()
    page.wait_for_function(
        """() => Array.from(document.querySelectorAll('.board-column')).some(
            c => c.querySelector('[data-column-name]')?.textContent === 'Архивный резерв'
                && c.classList.contains('is-completed-column')
        )"""
    )
    support.wait_toast(page, "отмечена как завершающая")

    column = page.locator(".board-column", has_text="Архивный резерв")
    column.locator(".column-menu > summary").click()
    column.locator("[data-column-delete]").click()
    confirm = page.locator(".confirm-modal")
    confirm.wait_for(state="visible")
    confirm.get_by_role("button", name="Удалить колонку").click()
    support.wait_toast(page, "Колонка удалена")
    page.wait_for_function(
        """() => !Array.from(document.querySelectorAll('.board-column [data-column-name]'))
            .some(el => el.textContent === 'Архивный резерв')"""
    )


def test_empty_board_and_archive_restore_from_card_menu(
    desktop_page, workspace: support.Workspace
) -> None:
    page = desktop_page
    card = support.card_locator(page, workspace.task_move_id)
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/tasks/{workspace.task_move_id}/archive")
        )
    ) as response_info:
        card.locator("[data-card-menu-toggle]").click()
        page.locator("[data-shared-card-menu] [data-shared-task-action='archive']").click()
        confirm = page.locator(".confirm-modal")
        confirm.wait_for(state="visible")
        confirm.get_by_role("button", name="В архив").click()
        assert response_info.value.status == 200
    support.wait_toast(page, "Задача отправлена в архив")
    card.wait_for(state="detached")

    page.locator(".project-bar-actions > [data-open-archive]").click()
    archive_dialog = page.locator("#archive-dialog")
    archive_dialog.wait_for(state="visible")
    archive_item = archive_dialog.locator(".archive-item", has_text="Вторая задача")
    archive_item.wait_for(state="visible")
    archive_item.get_by_role("button", name="Восстановить").click()
    support.wait_toast(page, "Задача восстановлена")
    page.wait_for_function(
        """(taskId) => Boolean(document.querySelector(`.task-card[data-task-id="${taskId}"]`))""",
        arg=workspace.task_move_id,
    )
    archive_dialog.locator("[data-archive-close]").click()
    archive_dialog.wait_for(state="hidden")

    # Empty project: each column offers creating the first task.
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
        created = client.post(
            f"/api/v1/companies/{workspace.company_id}/projects",
            headers={"X-CSRF-Token": csrf},
            json={
                "name": f"Пустой проект {workspace.suffix}",
                "description": "Пустая доска",
                "visibility": "open",
            },
        )
        assert created.status_code == 201, created.text
        empty_project_id = created.json()["id"]
    page.goto(f"{workspace.base_url}/projects/{empty_project_id}", wait_until="networkidle")
    page.wait_for_function(
        "() => document.body.dataset.realtimeState === 'connected'", timeout=8000
    )
    assert page.locator(".column-empty:visible").count() == 4
    first_column = page.locator(".board-column").first
    first_column.locator(".column-empty .empty-add-task").click()
    create_dialog = page.locator("#task-create-dialog")
    create_dialog.wait_for(state="visible")
    first_column_id = first_column.get_attribute("data-column-id")
    assert first_column_id is not None
    assert create_dialog.locator("[data-task-create-column]").input_value() == first_column_id
    create_dialog.locator("[data-task-create-title]").fill("Первая задача")
    create_dialog.locator("[data-task-create-submit]").click()
    create_dialog.wait_for(state="hidden")
    support.wait_toast(page, "Задача создана")
    page.wait_for_function(
        """(columnId) => {
            const column = document.querySelector(
                `.board-column[data-column-id="${columnId}"]`
            );
            return column
                && column.querySelectorAll('.task-card').length === 1
                && column.querySelector('[data-column-empty]').hidden;
        }""",
        arg=first_column_id,
    )
