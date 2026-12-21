import json

import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def _move_requests(requests: list[tuple[str, str]]) -> list[str]:
    return [url for method, url in requests if method == "POST" and url.endswith("/move")]


def test_mouse_drag_cross_column_reorder_noop_and_escape(
    desktop_page, workspace: support.Workspace
) -> None:
    page = desktop_page
    requests: list[tuple[str, str]] = []
    page.on("request", lambda request: requests.append((request.method, request.url)))
    page.wait_for_timeout(150)
    requests.clear()

    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/tasks/{workspace.task_move_id}/move")
        )
    ) as response_info:
        support.drag_task_to_column(page, workspace.task_move_id, workspace.progress_id, position=0)
    assert response_info.value.status == 200
    support.card_locator(page, workspace.task_move_id).wait_for(state="visible")
    page.wait_for_function(
        """([taskId, columnId]) => {
            const card = document.querySelector(`.task-card[data-task-id="${taskId}"]`);
            return card && card.closest('.board-column')?.dataset.columnId === columnId;
        }""",
        arg=[workspace.task_move_id, workspace.progress_id],
    )
    page.wait_for_timeout(300)
    assert len(_move_requests(requests)) == 1, requests
    assert not [url for method, url in requests if method == "GET" and url.endswith("/board")], (
        "own successful move should not trigger an extra board GET"
    )
    progress_order = page.evaluate(
        """(columnId) => Array.from(document.querySelectorAll(
            `.board-column[data-column-id="${columnId}"] .task-card`
        )).map(card => card.dataset.taskId)""",
        workspace.progress_id,
    )
    assert progress_order == [workspace.task_move_id, workspace.task_progress_id], progress_order

    # Reorder within the same column using real mouse drag.
    requests.clear()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/tasks/{workspace.task_progress_id}/move")
        )
    ) as response_info:
        support.drag_task_before(page, workspace.task_progress_id, workspace.task_move_id)
    assert response_info.value.status == 200
    page.wait_for_function(
        """([columnId, taskId]) => {
            const cards = Array.from(document.querySelectorAll(
                `.board-column[data-column-id="${columnId}"] .task-card`
            ));
            return cards[0]?.dataset.taskId === taskId;
        }""",
        arg=[workspace.progress_id, workspace.task_progress_id],
    )
    page.wait_for_timeout(300)
    assert len(_move_requests(requests)) == 1, requests

    # No-op drop onto the same slot sends no request.
    requests.clear()
    support.drag_task_before(page, workspace.task_progress_id, workspace.task_progress_id)
    page.wait_for_timeout(300)
    assert _move_requests(requests) == []

    # Escape cancels an active drag without a request.
    card = support.card_locator(page, workspace.task_progress_id)
    grip = card.locator("[data-drag-handle]").bounding_box()
    target_column = page.locator(
        f'.board-column[data-column-id="{workspace.todo_id}"]'
    ).bounding_box()
    assert grip is not None and target_column is not None
    start_x = grip["x"] + grip["width"] / 2
    start_y = grip["y"] + grip["height"] / 2
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    page.mouse.move(start_x + 20, start_y + 10, steps=3)
    page.mouse.move(
        target_column["x"] + target_column["width"] / 2,
        target_column["y"] + 80,
        steps=8,
    )
    page.wait_for_selector(".drag-ghost")
    page.keyboard.press("Escape")
    page.wait_for_timeout(150)
    assert page.locator(".drag-ghost").count() == 0
    page.mouse.up()
    page.wait_for_timeout(250)
    assert _move_requests(requests) == []
    assert (
        support.card_locator(page, workspace.task_progress_id).evaluate(
            "card => card.closest('.board-column').dataset.columnId"
        )
        == workspace.progress_id
    )


def test_drag_blocked_by_filters_and_409_does_not_retry(
    desktop_page, workspace: support.Workspace
) -> None:
    page = desktop_page
    requests: list[tuple[str, str]] = []
    page.on("request", lambda request: requests.append((request.method, request.url)))
    page.fill("[data-filter-search]", "Вторая")
    page.wait_for_function(
        "() => document.querySelectorAll('.task-card:not(.is-filtered)').length === 1"
    )
    requests.clear()
    assert page.locator(".task-card [data-drag-handle]").count() == 0
    assert page.locator('.task-card[data-can-drag="true"]').count() == 0
    card = support.card_locator(page, workspace.task_move_id)
    assert card.get_attribute("data-can-drag") == "false"
    cursor = card.evaluate("element => getComputedStyle(element).cursor")
    assert cursor not in {"grab", "grabbing"}, cursor
    column_handles = page.locator("[data-column-drag-handle]")
    for index in range(column_handles.count()):
        handle = column_handles.nth(index)
        assert handle.is_hidden()
        assert handle.is_disabled()
        assert handle.get_attribute("data-can-drag") == "false"
    title_box = card.locator(".task-card-title").bounding_box()
    target_column = page.locator(
        f'.board-column[data-column-id="{workspace.progress_id}"]'
    ).bounding_box()
    assert title_box is not None and target_column is not None
    start_x = title_box["x"] + title_box["width"] / 2
    start_y = title_box["y"] + title_box["height"] / 2
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    page.mouse.move(start_x + 20, start_y + 8, steps=3)
    page.mouse.move(
        target_column["x"] + target_column["width"] / 2,
        target_column["y"] + 80,
        steps=8,
    )
    page.wait_for_timeout(150)
    assert page.locator(".drag-ghost").count() == 0
    page.mouse.up()
    page.wait_for_timeout(200)
    if page.locator("#task-detail-dialog").is_visible():
        page.keyboard.press("Escape")
        page.locator("#task-detail-dialog").wait_for(state="hidden")
    assert _move_requests(requests) == []
    page.locator("[data-filter-reset]").click()
    page.wait_for_function(
        "() => document.querySelectorAll('.task-card:not(.is-filtered)').length === 3"
    )
    assert page.locator('.task-card[data-can-drag="true"]').count() == 3
    assert page.locator(".task-card [data-drag-handle]").count() == 3
    assert card.get_attribute("data-can-drag") == "true"
    assert card.locator("[data-drag-handle]").count() == 1
    assert page.locator("[data-column-drag-handle]:visible").count() == 4

    # Deterministic HTTP 409 from move: one POST, reload, no automatic retry.
    move_hits: list[str] = []

    def conflict_route(route):
        move_hits.append(route.request.url)
        route.fulfill(
            status=409,
            content_type="application/json",
            body=json.dumps({"detail": "Версия доски устарела"}),
        )

    move_url_pattern = f"**/api/v1/tasks/{workspace.task_edit_id}/move"
    page.route(move_url_pattern, conflict_route)
    requests.clear()
    try:
        support.drag_task_to_column(page, workspace.task_edit_id, workspace.progress_id)
        page.wait_for_timeout(700)
    finally:
        page.unroute(move_url_pattern, conflict_route)
    support.wait_toast(
        page, "Задачу уже изменил другой участник. Доска обновлена. Попробуйте ещё раз."
    )
    assert len(move_hits) == 1, move_hits
    assert len(_move_requests(requests)) == 1, requests
    assert any(method == "GET" and url.endswith("/board") for method, url in requests), (
        "409 should reload actual board"
    )
    assert (
        support.card_locator(page, workspace.task_edit_id).evaluate(
            "card => card.closest('.board-column').dataset.columnId"
        )
        == workspace.todo_id
    )


def test_column_drag_and_keyboard_reorder(desktop_page, workspace: support.Workspace) -> None:
    page = desktop_page
    requests: list[tuple[str, str]] = []
    page.on("request", lambda request: requests.append((request.method, request.url)))
    handle = page.locator(
        f'.board-column[data-column-id="{workspace.progress_id}"] [data-column-drag-handle]'
    )
    handle_box = handle.bounding_box()
    first_column = page.locator(".board-column").first
    first_box = first_column.bounding_box()
    assert handle_box is not None and first_box is not None
    page.mouse.move(
        handle_box["x"] + handle_box["width"] / 2,
        handle_box["y"] + handle_box["height"] / 2,
    )
    page.mouse.down()
    page.mouse.move(
        handle_box["x"] + handle_box["width"] / 2 + 14,
        handle_box["y"] + handle_box["height"] / 2 + 4,
        steps=3,
    )
    page.mouse.move(first_box["x"] + 30, first_box["y"] + 24, steps=8)
    page.wait_for_selector(".column-drag-ghost")
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/columns/{workspace.progress_id}/move")
        )
    ) as response_info:
        page.mouse.up()
    assert response_info.value.status == 200
    page.wait_for_function(
        """(columnId) => document.querySelector('.board-column')?.dataset.columnId === columnId""",
        arg=workspace.progress_id,
    )
    assert (
        len(
            [
                url
                for method, url in requests
                if method == "POST"
                and url.endswith(f"/api/v1/columns/{workspace.progress_id}/move")
            ]
        )
        == 1
    )

    requests.clear()
    handle = page.locator(
        f'.board-column[data-column-id="{workspace.progress_id}"] [data-column-drag-handle]'
    )
    handle.focus()
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith(f"/api/v1/columns/{workspace.progress_id}/move")
        )
    ) as response_info:
        page.keyboard.press("ArrowRight")
    assert response_info.value.status == 200
    page.wait_for_function(
        """([columnId, expectedIndex]) => {
            const columns = Array.from(document.querySelectorAll('.board-column'));
            return columns.findIndex(c => c.dataset.columnId === columnId) === expectedIndex;
        }""",
        arg=[workspace.progress_id, 1],
    )


def test_permissions_control_drag_handles_and_card_actions(
    browser, workspace: support.Workspace
) -> None:
    employee_context = support.make_context(browser)
    viewer_context = support.make_context(browser)
    try:
        employee_page = employee_context.new_page()
        support.open_project(employee_page, workspace, workspace.employee_email)
        assert employee_page.locator(".task-card [data-drag-handle]").count() == 1
        assigned = support.card_locator(employee_page, workspace.task_edit_id)
        foreign = support.card_locator(employee_page, workspace.task_move_id)
        assert assigned.locator("[data-drag-handle]").count() == 1
        assert foreign.locator("[data-drag-handle]").count() == 0
        assert employee_page.locator(".project-bar-actions [data-open-create-task]").count() == 0
        assert employee_page.locator("[data-open-column-create]").count() == 0

        foreign.locator("[data-card-menu-toggle]").click()
        menu = employee_page.locator("[data-shared-card-menu]")
        menu.wait_for(state="visible")
        assert menu.locator(".menu-item:visible").all_inner_texts() == ["Открыть"]
        employee_page.keyboard.press("Escape")
        menu.wait_for(state="hidden")

        assigned.locator("[data-card-menu-toggle]").click()
        menu.wait_for(state="visible")
        assert menu.locator(".menu-item:visible").all_inner_texts() == [
            "Открыть",
            "Переместить…",
        ]
        employee_page.keyboard.press("Escape")
        menu.wait_for(state="hidden")

        requests: list[tuple[str, str]] = []
        employee_page.on("request", lambda request: requests.append((request.method, request.url)))
        # Foreign task cannot be dragged even from its title area.
        title_box = foreign.locator(".task-card-title").bounding_box()
        target_box = employee_page.locator(
            f'.board-column[data-column-id="{workspace.progress_id}"]'
        ).bounding_box()
        assert title_box is not None and target_box is not None
        employee_page.mouse.move(title_box["x"] + title_box["width"] / 2, title_box["y"] + 8)
        employee_page.mouse.down()
        employee_page.mouse.move(
            title_box["x"] + title_box["width"] / 2 + 20, title_box["y"] + 20, steps=3
        )
        employee_page.mouse.move(
            target_box["x"] + target_box["width"] / 2,
            target_box["y"] + 80,
            steps=8,
        )
        employee_page.mouse.up()
        employee_page.wait_for_timeout(300)
        assert _move_requests(requests) == []
        assert (
            foreign.evaluate("card => card.closest('.board-column').dataset.columnId")
            == workspace.todo_id
        )

        with employee_page.expect_response(
            lambda response: (
                response.request.method == "POST"
                and response.url.endswith(f"/api/v1/tasks/{workspace.task_edit_id}/move")
            )
        ) as response_info:
            support.drag_task_to_column(
                employee_page, workspace.task_edit_id, workspace.progress_id, position=0
            )
        assert response_info.value.status == 200
        employee_page.wait_for_function(
            """([taskId, columnId]) => {
                const card = document.querySelector(`.task-card[data-task-id="${taskId}"]`);
                return card && card.closest('.board-column')?.dataset.columnId === columnId;
            }""",
            arg=[workspace.task_edit_id, workspace.progress_id],
        )

        viewer_page = viewer_context.new_page()
        support.open_project(viewer_page, workspace, workspace.viewer_email)
        assert viewer_page.locator(".task-card [data-drag-handle]").count() == 0
        assert viewer_page.locator(".project-bar-actions [data-open-create-task]").count() == 0
        assert viewer_page.locator("[data-open-column-create]").count() == 0
        first_card = viewer_page.locator(".task-card").first
        first_card.locator("[data-card-menu-toggle]").click()
        menu = viewer_page.locator("[data-shared-card-menu]")
        menu.wait_for(state="visible")
        assert menu.locator(".menu-item:visible").all_inner_texts() == ["Открыть"]
        viewer_page.keyboard.press("Escape")
        menu.wait_for(state="hidden")
    finally:
        employee_context.close()
        viewer_context.close()
