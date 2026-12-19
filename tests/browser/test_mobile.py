import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def _card_top(page) -> float:
    return page.evaluate("() => document.querySelector('.task-card').getBoundingClientRect().top")


def test_mobile_board_filters_modal_sheet_realtime_and_alternative_move(
    browser, workspace: support.Workspace
) -> None:
    context = support.make_context(
        browser,
        viewport={"width": 390, "height": 844},
        mobile=True,
        touch=True,
    )
    try:
        page = context.new_page()
        errors: list[str] = []
        page.on(
            "console",
            lambda message: (
                errors.append(f"console: {message.text}") if message.type == "error" else None
            ),
        )
        page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))
        support.open_project(page, workspace, workspace.owner_email)
        assert not errors, errors
        support.assert_no_horizontal_overflow(page)
        card_top = _card_top(page)
        assert 220 <= card_top <= 300, card_top
        board_metrics = page.evaluate(
            """() => {
                const scroll = document.querySelector('[data-board-scroll]');
                return {scrollWidth: scroll.scrollWidth, clientWidth: scroll.clientWidth};
            }"""
        )
        assert board_metrics["scrollWidth"] > board_metrics["clientWidth"]
        assert page.locator(".filter-toggle").is_visible()
        assert page.locator(".project-bar-actions [data-open-create-task]").is_visible()

        # Mobile filter bottom sheet with active counter and reset.
        page.locator(".filter-toggle").click()
        controls = page.locator("[data-filter-controls]")
        controls.wait_for(state="visible")
        page.locator("[data-filter-priority]").select_option("high")
        page.wait_for_function(
            "() => document.querySelector('[data-active-filters-count]')?.textContent === '1'"
        )
        assert page.locator("[data-filter-status]").is_visible()
        assert page.locator(".task-card:not(.is-filtered)").count() == 1
        page.locator(".filter-sheet-done").click()
        controls.wait_for(state="hidden")
        page.locator(".filter-toggle").click()
        controls.wait_for(state="visible")
        page.locator("[data-filter-reset]").click()
        page.wait_for_function(
            "() => document.querySelectorAll('.task-card:not(.is-filtered)').length === 3"
        )
        assert page.locator("[data-active-filters-count]").is_hidden()
        page.locator(".filter-sheet-done").click()
        controls.wait_for(state="hidden")

        # Open task as a mobile bottom sheet and edit description.
        support.card_locator(page, workspace.task_edit_id).locator(".task-card-title").click()
        detail = page.locator("#task-detail-dialog")
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        box = detail.locator(".task-modal-card").bounding_box()
        assert box is not None
        assert box["x"] >= -1 and box["x"] + box["width"] <= 390, box
        assert box["y"] >= -1 and box["y"] + box["height"] <= 844, box
        assert page.evaluate("getComputedStyle(document.body).overflow") == "hidden"
        detail.locator("[data-task-edit-start]").click()
        detail.locator("[data-task-edit-form]").wait_for(state="visible")
        detail.locator("[data-task-edit-description]").fill("Мобильное описание задачи.")
        with page.expect_response(
            lambda response: (
                response.request.method == "PATCH"
                and response.url.endswith(f"/api/v1/tasks/{workspace.task_edit_id}")
            )
        ) as response_info:
            detail.locator("[data-task-edit-submit]").click()
        assert response_info.value.status == 200
        detail.locator("[data-task-edit-form]").wait_for(state="hidden")
        assert (
            detail.locator("[data-task-description-text]").inner_text()
            == "Мобильное описание задачи."
        )
        page.keyboard.press("Escape")
        detail.wait_for(state="hidden")

        # Realtime update while mobile modal is open does not destroy unrelated modal.
        support.card_locator(page, workspace.task_edit_id).locator(".task-card-title").click()
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        modal_title = detail.locator("[data-task-detail-title]").inner_text()
        with support.api_session(workspace.base_url, workspace.manager_email) as (client, csrf):
            task = client.get(f"/api/v1/tasks/{workspace.task_move_id}").json()
            response = client.patch(
                f"/api/v1/tasks/{workspace.task_move_id}",
                headers={"X-CSRF-Token": csrf},
                json={
                    "title": "Мобильное realtime обновление",
                    "expected_task_version": task["version"],
                },
            )
            assert response.status_code == 200, response.text
        support.wait_card_title(page, workspace.task_move_id, "Мобильное realtime обновление")
        assert detail.is_visible()
        assert detail.locator("[data-task-detail-title]").inner_text() == modal_title

        # Alternative move through the modal without drag.
        detail.locator("[data-task-move-toggle]").click()
        move_form = detail.locator("[data-task-move-form]")
        move_form.wait_for(state="visible")
        move_form.locator("[data-task-move-column]").select_option(workspace.done_id)
        move_form.locator("[data-task-move-position]").fill("0")
        with page.expect_response(
            lambda response: (
                response.request.method == "POST"
                and response.url.endswith(f"/api/v1/tasks/{workspace.task_edit_id}/move")
            )
        ) as response_info:
            move_form.locator("[data-task-move-submit]").click()
        assert response_info.value.status == 200
        detail.locator("[data-task-move-form]").wait_for(state="hidden")
        assert "Завершена" in detail.locator(".property-row", has_text="Состояние").inner_text()
        page.keyboard.press("Escape")
        detail.wait_for(state="hidden")
        page.wait_for_function(
            """([taskId, columnId]) => {
                const card = document.querySelector(`.task-card[data-task-id="${taskId}"]`);
                return card && card.closest('.board-column')?.dataset.columnId === columnId;
            }""",
            arg=[workspace.task_edit_id, workspace.done_id],
        )

        # 360x800 viewport, touch tap filters, no horizontal page overflow.
        page.set_viewport_size({"width": 360, "height": 800})
        page.goto(f"{workspace.base_url}/projects/{workspace.project_id}", wait_until="networkidle")
        page.wait_for_function(
            "() => document.body.dataset.realtimeState === 'connected'", timeout=8000
        )
        support.assert_no_horizontal_overflow(page)
        small_top = _card_top(page)
        assert 220 <= small_top <= 310, small_top
        filter_button = page.locator(".filter-toggle")
        filter_box = filter_button.bounding_box()
        assert filter_box is not None and filter_box["height"] >= 44
        page.touchscreen.tap(
            filter_box["x"] + filter_box["width"] / 2,
            filter_box["y"] + filter_box["height"] / 2,
        )
        page.locator("[data-filter-controls]").wait_for(state="visible")
        done_button = page.locator(".filter-sheet-done")
        done_box = done_button.bounding_box()
        assert done_box is not None
        page.touchscreen.tap(
            done_box["x"] + done_box["width"] / 2, done_box["y"] + done_box["height"] / 2
        )
        page.locator("[data-filter-controls]").wait_for(state="hidden")
        assert not errors, errors
    finally:
        context.close()
