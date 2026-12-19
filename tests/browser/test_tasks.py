import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def _get_task(client, task_id: str) -> dict:
    response = client.get(f"/api/v1/tasks/{task_id}")
    assert response.status_code == 200, response.text
    return response.json()


def test_edit_save_cancel_dirty_guard_and_create_delete(
    desktop_page, workspace: support.Workspace
) -> None:
    page = desktop_page
    card = support.card_locator(page, workspace.task_edit_id)
    card.locator(".task-card-title").click()
    detail = page.locator("#task-detail-dialog")
    detail.wait_for(state="visible")
    detail.locator("[data-task-detail-content]").wait_for(state="visible")

    # Edit mode is explicit; cancel with dirty guard.
    detail.locator("[data-task-edit-start]").click()
    detail.locator("[data-task-edit-form]").wait_for(state="visible")
    detail.locator("[data-task-edit-title]").fill("Черновик названия")
    detail.locator("[data-task-edit-cancel]").click()
    confirm = page.locator(".confirm-modal")
    confirm.wait_for(state="visible")
    confirm.get_by_role("button", name="Продолжить редактирование").click()
    confirm.wait_for(state="hidden")
    assert detail.locator("[data-task-edit-title]").input_value() == "Черновик названия"
    page.keyboard.press("Escape")
    confirm.wait_for(state="visible")
    confirm.get_by_role("button", name="Закрыть без сохранения").click()
    detail.wait_for(state="hidden")
    assert (
        support.card_locator(page, workspace.task_edit_id).locator(".task-card-title").inner_text()
        == "Задача для редактирования"
    )
    assert page.evaluate(
        """(taskId) => document.activeElement?.closest('.task-card')?.dataset.taskId === taskId""",
        workspace.task_edit_id,
    )

    # Edit and save title, priority and due date.
    support.card_locator(page, workspace.task_edit_id).locator(".task-card-title").click()
    detail.wait_for(state="visible")
    detail.locator("[data-task-detail-content]").wait_for(state="visible")
    detail.locator("[data-task-edit-start]").click()
    detail.locator("[data-task-edit-title]").fill("Задача после редактирования")
    detail.locator("[data-task-edit-description]").fill("Обновлённое описание задачи.")
    detail.locator("[data-task-edit-priority]").select_option("urgent")
    detail.locator("[data-task-edit-due]").fill("2026-12-31")
    with page.expect_response(
        lambda response: (
            response.request.method == "PATCH"
            and response.url.endswith(f"/api/v1/tasks/{workspace.task_edit_id}")
        )
    ) as response_info:
        detail.locator("[data-task-edit-submit]").click()
    assert response_info.value.status == 200
    support.wait_toast(page, "Изменения сохранены")
    detail.locator("[data-task-edit-form]").wait_for(state="hidden")
    assert detail.locator("[data-task-detail-title]").inner_text() == "Задача после редактирования"
    assert (
        detail.locator("[data-task-description-text]").inner_text()
        == "Обновлённое описание задачи."
    )
    assert detail.locator("[data-task-property-priority]").inner_text() == "Срочный"
    assert detail.locator("[data-task-property-due]").inner_text() == "31.12.2026"
    assert (
        support.card_locator(page, workspace.task_edit_id).locator(".task-card-title").inner_text()
        == "Задача после редактирования"
    )
    page.keyboard.press("Escape")
    detail.wait_for(state="hidden")

    # Create task from a specific column and validate the empty title.
    requests: list[tuple[str, str]] = []
    page.on("request", lambda request: requests.append((request.method, request.url)))
    requests.clear()
    page.locator(f'.board-column[data-column-id="{workspace.review_id}"] .empty-add-task').click()
    create_dialog = page.locator("#task-create-dialog")
    create_dialog.wait_for(state="visible")
    assert create_dialog.locator("[data-task-create-column]").input_value() == workspace.review_id
    create_dialog.locator("[data-task-create-submit]").click()
    page.wait_for_timeout(150)
    assert create_dialog.is_visible(), "required title validation must keep form open"
    assert not [
        url
        for method, url in requests
        if method == "POST" and url.endswith(f"/api/v1/projects/{workspace.project_id}/tasks")
    ]
    create_dialog.locator("[data-task-create-title]").fill("Новая задача из колонки")
    create_dialog.locator("[data-task-create-priority]").select_option("high")
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/projects/{workspace.project_id}/tasks")
        )
    ) as response_info:
        create_dialog.locator("[data-task-create-submit]").click()
    assert response_info.value.status == 201
    created = response_info.value.json()
    create_dialog.wait_for(state="hidden")
    support.wait_toast(page, "Задача создана")
    created_card = support.card_locator(page, created["id"])
    created_card.wait_for(state="visible")
    assert (
        created_card.evaluate("card => card.closest('.board-column').dataset.columnId")
        == workspace.review_id
    )

    # Delete created task with confirmation.
    created_card.locator(".task-card-title").click()
    detail.wait_for(state="visible")
    detail.locator("[data-task-detail-content]").wait_for(state="visible")
    detail.locator("[data-task-delete]").click()
    confirm = page.locator(".confirm-modal")
    confirm.wait_for(state="visible")
    with page.expect_response(
        lambda response: (
            response.request.method == "DELETE"
            and response.url.endswith(f"/api/v1/tasks/{created['id']}")
        )
    ) as response_info:
        confirm.get_by_role("button", name="Удалить задачу").click()
    assert response_info.value.status == 204
    detail.wait_for(state="hidden")
    support.wait_toast(page, "Задача удалена")
    created_card.wait_for(state="detached")


def test_edit_conflict_preserves_draft_and_apply_or_reset(
    desktop_page, workspace: support.Workspace
) -> None:
    page = desktop_page
    card = support.card_locator(page, workspace.task_edit_id)
    card.locator(".task-card-title").click()
    detail = page.locator("#task-detail-dialog")
    detail.wait_for(state="visible")
    detail.locator("[data-task-detail-content]").wait_for(state="visible")
    detail.locator("[data-task-edit-start]").click()
    detail.locator("[data-task-edit-form]").wait_for(state="visible")
    detail.locator("[data-task-edit-description]").fill("Черновик владельца")

    with support.api_session(workspace.base_url, workspace.manager_email) as (client, csrf):
        task = _get_task(client, workspace.task_edit_id)
        changed = client.patch(
            f"/api/v1/tasks/{workspace.task_edit_id}",
            headers={"X-CSRF-Token": csrf},
            json={
                "title": "Название от менеджера",
                "description": "Описание от менеджера",
                "expected_task_version": task["version"],
            },
        )
        assert changed.status_code == 200, changed.text

    conflict_box = detail.locator("[data-task-edit-conflict]")
    conflict_box.wait_for(state="visible")
    assert "Задача изменена другим пользователем" in conflict_box.inner_text()
    assert detail.locator("[data-task-edit-description]").input_value() == "Черновик владельца"
    assert detail.locator("[data-task-edit-submit]").is_disabled()
    assert detail.locator("[data-task-property-priority]").is_visible()

    detail.locator("[data-task-conflict-view]").click()
    server_data = detail.locator("[data-task-conflict-server]")
    server_data.wait_for(state="visible")
    assert "Название от менеджера" in server_data.inner_text()
    assert "Описание от менеджера" in server_data.inner_text()

    detail.locator("[data-task-conflict-apply]").click()
    confirm = page.locator(".confirm-modal")
    confirm.wait_for(state="visible")
    with page.expect_response(
        lambda response: (
            response.request.method == "PATCH"
            and response.url.endswith(f"/api/v1/tasks/{workspace.task_edit_id}")
        )
    ) as response_info:
        confirm.get_by_role("button", name="Применить мои изменения").click()
    assert response_info.value.status == 200
    detail.locator("[data-task-edit-form]").wait_for(state="hidden")
    page.wait_for_function(
        """() => document.querySelector(
            '#task-detail-dialog [data-task-detail-title]'
        )?.textContent === 'Название от менеджера'"""
    )
    assert detail.locator("[data-task-description-text]").inner_text() == "Черновик владельца"
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, _csrf):
        updated = _get_task(client, workspace.task_edit_id)
    assert updated["title"] == "Название от менеджера"
    assert updated["description"] == "Черновик владельца"

    # Second conflict: reset loads server data and discards the draft.
    detail.locator("[data-task-edit-start]").click()
    detail.locator("[data-task-edit-form]").wait_for(state="visible")
    detail.locator("[data-task-edit-description]").fill("Второй черновик")
    with support.api_session(workspace.base_url, workspace.manager_email) as (client, csrf):
        task = _get_task(client, workspace.task_edit_id)
        changed = client.patch(
            f"/api/v1/tasks/{workspace.task_edit_id}",
            headers={"X-CSRF-Token": csrf},
            json={
                "title": "Название от менеджера 2",
                "expected_task_version": task["version"],
            },
        )
        assert changed.status_code == 200, changed.text
    conflict_box.wait_for(state="visible")
    assert detail.locator("[data-task-edit-description]").input_value() == "Второй черновик"
    detail.locator("[data-task-conflict-reset]").click()
    confirm.wait_for(state="visible")
    confirm.get_by_role("button", name="Загрузить актуальную версию").click()
    conflict_box.wait_for(state="hidden")
    detail.locator("[data-task-edit-form]").wait_for(state="hidden")
    assert detail.locator("[data-task-detail-title]").inner_text() == "Название от менеджера 2"
    assert detail.locator("[data-task-description-text]").inner_text() == "Черновик владельца"
    page.keyboard.press("Escape")
    detail.wait_for(state="hidden")


def test_open_task_deleted_or_archived_by_other_user(
    desktop_page, workspace: support.Workspace
) -> None:
    page = desktop_page
    card = support.card_locator(page, workspace.task_move_id)
    card.locator(".task-card-title").click()
    detail = page.locator("#task-detail-dialog")
    detail.wait_for(state="visible")
    detail.locator("[data-task-detail-content]").wait_for(state="visible")
    detail.locator("[data-task-edit-start]").click()
    detail.locator("[data-task-edit-form]").wait_for(state="visible")
    detail.locator("[data-task-edit-description]").fill("Черновик перед удалением")
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
        task = _get_task(client, workspace.task_move_id)
        deleted = client.request(
            "DELETE",
            f"/api/v1/tasks/{workspace.task_move_id}",
            headers={"X-CSRF-Token": csrf},
            json={"confirm": True, "expected_task_version": task["version"]},
        )
        assert deleted.status_code == 204, deleted.text
    realtime_alert = detail.locator("[data-task-detail-realtime-alert]")
    realtime_alert.wait_for(state="visible")
    assert "удалена другим пользователем" in realtime_alert.inner_text()
    assert (
        detail.locator("[data-task-edit-description]").input_value() == "Черновик перед удалением"
    )
    assert detail.locator("[data-task-edit-submit]").is_disabled()
    page.keyboard.press("Escape")
    confirm = page.locator(".confirm-modal")
    confirm.wait_for(state="visible")
    confirm.get_by_role("button", name="Закрыть без сохранения").click()
    detail.wait_for(state="hidden")

    # Archive another open task while editing.
    progress_card = support.card_locator(page, workspace.task_progress_id)
    progress_card.locator(".task-card-title").click()
    detail.wait_for(state="visible")
    detail.locator("[data-task-detail-content]").wait_for(state="visible")
    detail.locator("[data-task-edit-start]").click()
    detail.locator("[data-task-edit-form]").wait_for(state="visible")
    detail.locator("[data-task-edit-description]").fill("Черновик перед архивом")
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
        task = _get_task(client, workspace.task_progress_id)
        archived = client.post(
            f"/api/v1/tasks/{workspace.task_progress_id}/archive",
            headers={"X-CSRF-Token": csrf},
            json={"expected_task_version": task["version"]},
        )
        assert archived.status_code == 200, archived.text
    realtime_alert.wait_for(state="visible")
    assert "перемещена в архив другим пользователем" in realtime_alert.inner_text()
    assert detail.locator("[data-task-edit-description]").input_value() == "Черновик перед архивом"
    assert detail.locator("[data-task-edit-submit]").is_disabled()
    assert detail.locator("[data-task-restore]").is_visible()
    detail.locator("[data-task-edit-cancel]").click()
    confirm.wait_for(state="visible")
    confirm.get_by_role("button", name="Отменить изменения").click()
    confirm.wait_for(state="hidden")
    page.keyboard.press("Escape")
    detail.wait_for(state="hidden")
