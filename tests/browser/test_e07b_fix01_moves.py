import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def _anchors_for_move(
    board: dict,
    *,
    task_id: str,
    target_column_id: str,
    target_index: int,
) -> dict:
    target = next(column for column in board["columns"] if column["id"] == target_column_id)
    remaining = [task["id"] for task in target["tasks"] if task["id"] != task_id]
    index = max(0, min(target_index, len(remaining)))
    return {
        "target_prev_task_id": remaining[index - 1] if index > 0 else None,
        "target_next_task_id": remaining[index] if index < len(remaining) else None,
    }


def _move_via_api(
    client,
    csrf: str,
    project_id: str,
    task_id: str,
    *,
    board: dict,
    target_column_id: str,
    target_index: int,
    expected_task_version: int,
    expected_board_version: int | None = None,
):
    payload = {
        "target_column_id": target_column_id,
        "target_position": target_index,
        "expected_task_version": expected_task_version,
        "expected_board_version": (
            board["version"] if expected_board_version is None else expected_board_version
        ),
        **_anchors_for_move(
            board,
            task_id=task_id,
            target_column_id=target_column_id,
            target_index=target_index,
        ),
    }
    return client.post(
        f"/api/v1/tasks/{task_id}/move",
        headers={"X-CSRF-Token": csrf},
        json=payload,
    )


def test_drag_move_sends_neighbor_anchors(browser, workspace: support.Workspace) -> None:
    context = support.make_context(browser)
    try:
        page = context.new_page()
        support.open_project(page, workspace, workspace.owner_email)
        payloads: list[dict] = []

        def collect(request):
            if request.method == "POST" and request.url.endswith("/move"):
                data = request.post_data_json
                if isinstance(data, dict):
                    payloads.append(data)

        page.on("request", collect)
        with page.expect_response(
            lambda response: (
                response.request.method == "POST"
                and response.url.endswith(f"/api/v1/tasks/{workspace.task_move_id}/move")
            )
        ) as response_info:
            support.drag_task_to_column(
                page, workspace.task_move_id, workspace.progress_id, position=0
            )
        assert response_info.value.status == 200
        assert payloads, "move request payload not captured"
        payload = payloads[-1]
        assert "target_prev_task_id" in payload
        assert "target_next_task_id" in payload
        assert payload["target_prev_task_id"] is None
        assert payload["target_next_task_id"] == workspace.task_progress_id
        assert payload["expected_task_version"] == 1
        assert payload["expected_board_version"] >= 1
        assert page.evaluate(
            """(columnId) => Array.from(document.querySelectorAll(
                `.board-column[data-column-id="${columnId}"] .task-card`
            )).map(card => card.dataset.taskId)""",
            workspace.progress_id,
        ) == [workspace.task_move_id, workspace.task_progress_id]
    finally:
        context.close()


def test_real_move_conflict_shows_friendly_message_and_reloads_board(
    browser, workspace: support.Workspace
) -> None:
    context = support.make_context(browser)
    try:
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        support.open_project(page, workspace, workspace.owner_email)
        support.card_locator(page, workspace.task_move_id).locator(".task-card-title").click()
        detail = page.locator("#task-detail-dialog")
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        detail.locator("[data-task-move-toggle]").click()
        move_form = detail.locator("[data-task-move-form]")
        move_form.wait_for(state="visible")
        move_form.locator("[data-task-move-column]").select_option(workspace.progress_id)

        board_pattern = f"**/api/v1/projects/{workspace.project_id}/board"

        def abort_board(route):
            route.abort()

        page.route(board_pattern, abort_board)
        failed_board_requests: list[str] = []
        page.on(
            "requestfailed",
            lambda request: (
                failed_board_requests.append(request.url)
                if request.method == "GET" and request.url.endswith("/board")
                else None
            ),
        )
        with support.api_session(workspace.base_url, workspace.manager_email) as (
            manager_client,
            manager_csrf,
        ):
            board = manager_client.get(f"/api/v1/projects/{workspace.project_id}/board").json()
            task = manager_client.get(f"/api/v1/tasks/{workspace.task_move_id}").json()
            manager_move = _move_via_api(
                manager_client,
                manager_csrf,
                workspace.project_id,
                workspace.task_move_id,
                board=board,
                target_column_id=workspace.review_id,
                target_index=0,
                expected_task_version=task["version"],
            )
            assert manager_move.status_code == 200, manager_move.text
            page.wait_for_function("() => document.body.dataset.realtimeState === 'connected'")
            page.wait_for_timeout(150)
            for _ in range(100):
                if failed_board_requests:
                    break
                page.wait_for_timeout(50)
            assert failed_board_requests, "realtime board sync should have been blocked"
        page.unroute(board_pattern, abort_board)
        move_form.locator("[data-task-move-position]").fill("0")
        with page.expect_response(
            lambda response: (
                response.request.method == "POST"
                and response.url.endswith(f"/api/v1/tasks/{workspace.task_move_id}/move")
            )
        ) as response_info:
            move_form.locator("[data-task-move-submit]").click()
        assert response_info.value.status == 409
        error_box = detail.locator("[data-task-move-error]")
        error_box.wait_for(state="visible")
        message = error_box.inner_text()
        assert "Задачу уже изменил другой участник. Доска обновлена. Попробуйте ещё раз." in message
        assert "409" not in message and "{" not in message
        assert detail.is_visible()
        page.wait_for_function(
            """([taskId, columnId]) => {
                const cards = document.querySelectorAll(
                    `.task-card[data-task-id="${taskId}"]`
                );
                return cards.length === 1
                    && cards[0].closest('.board-column')?.dataset.columnId === columnId;
            }""",
            arg=[workspace.task_move_id, workspace.review_id],
            timeout=8000,
        )
        assert page.locator(f'.task-card[data-task-id="{workspace.task_move_id}"]').count() == 1
        assert errors == [], errors
    finally:
        context.close()


def test_edit_draft_survives_other_user_move(browser, workspace: support.Workspace) -> None:
    context = support.make_context(browser)
    try:
        page = context.new_page()
        support.open_project(page, workspace, workspace.owner_email)
        support.card_locator(page, workspace.task_edit_id).locator(".task-card-title").click()
        detail = page.locator("#task-detail-dialog")
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        detail.locator("[data-task-edit-start]").click()
        detail.locator("[data-task-edit-form]").wait_for(state="visible")
        draft = "Черновик описания, который нельзя потерять при перемещении."
        detail.locator("[data-task-edit-description]").fill(draft)
        detail.locator("[data-task-edit-description]").focus()

        with support.api_session(workspace.base_url, workspace.manager_email) as (
            manager_client,
            manager_csrf,
        ):
            board = manager_client.get(f"/api/v1/projects/{workspace.project_id}/board").json()
            task = manager_client.get(f"/api/v1/tasks/{workspace.task_edit_id}").json()
            moved = _move_via_api(
                manager_client,
                manager_csrf,
                workspace.project_id,
                workspace.task_edit_id,
                board=board,
                target_column_id=workspace.progress_id,
                target_index=1,
                expected_task_version=task["version"],
            )
            assert moved.status_code == 200, moved.text
        page.wait_for_function(
            """([taskId, columnId]) => document.querySelector(
                `.task-card[data-task-id="${taskId}"]`
            )?.closest('.board-column')?.dataset.columnId === columnId""",
            arg=[workspace.task_edit_id, workspace.progress_id],
            timeout=8000,
        )
        assert detail.is_visible()
        assert detail.locator("[data-task-edit-description]").input_value() == draft
        assert page.locator(f'.task-card[data-task-id="{workspace.task_edit_id}"]').count() == 1
        page.keyboard.press("Escape")
        confirm = page.locator(".confirm-modal")
        if confirm.is_visible():
            confirm.get_by_role("button", name="Продолжить редактирование").click()
            confirm.wait_for(state="hidden")
    finally:
        context.close()


def test_reconnect_after_independent_concurrent_moves_restores_board(
    browser, workspace: support.Workspace
) -> None:
    context = support.make_context(browser)
    try:
        context.add_init_script(
            """{
                const NativeWebSocket = window.WebSocket;
                window.__openedSockets = [];
                window.WebSocket = class extends NativeWebSocket {
                    constructor(...args) {
                        super(...args);
                        window.__openedSockets.push(this);
                    }
                };
            }"""
        )
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        support.open_project(page, workspace, workspace.owner_email)
        with support.api_session(workspace.base_url, workspace.manager_email) as (
            manager_client,
            manager_csrf,
        ):
            initial_board = manager_client.get(
                f"/api/v1/projects/{workspace.project_id}/board"
            ).json()
            active_sockets = page.evaluate(
                "() => window.__openedSockets.filter(s => s.readyState === WebSocket.OPEN).length"
            )
            assert active_sockets == 1, active_sockets
            page.evaluate("() => window.__openedSockets.at(-1).close(4010, 'test disconnect')")
            page.wait_for_function(
                "() => document.body.dataset.realtimeState !== 'connected'",
                timeout=8000,
            )
            task_edit = manager_client.get(f"/api/v1/tasks/{workspace.task_edit_id}").json()
            first = _move_via_api(
                manager_client,
                manager_csrf,
                workspace.project_id,
                workspace.task_edit_id,
                board=initial_board,
                target_column_id=workspace.review_id,
                target_index=0,
                expected_task_version=task_edit["version"],
            )
            assert first.status_code == 200, first.text
            task_move = manager_client.get(f"/api/v1/tasks/{workspace.task_move_id}").json()
            second = _move_via_api(
                manager_client,
                manager_csrf,
                workspace.project_id,
                workspace.task_move_id,
                board=initial_board,
                target_column_id=workspace.progress_id,
                target_index=1,
                expected_task_version=task_move["version"],
                expected_board_version=initial_board["version"],
            )
            assert second.status_code == 200, second.text
            final_server_board = manager_client.get(
                f"/api/v1/projects/{workspace.project_id}/board"
            ).json()
        page.wait_for_function(
            "() => document.body.dataset.realtimeState === 'connected'",
            timeout=15000,
        )
        page.wait_for_function(
            """([editId, moveId, reviewId, progressId]) => {
                const editCard = document.querySelector(`.task-card[data-task-id="${editId}"]`);
                const moveCard = document.querySelector(`.task-card[data-task-id="${moveId}"]`);
                return editCard?.closest('.board-column')?.dataset.columnId === reviewId
                    && moveCard?.closest('.board-column')?.dataset.columnId === progressId
                    && document.querySelectorAll('.task-card').length === 3;
            }""",
            arg=[
                workspace.task_edit_id,
                workspace.task_move_id,
                workspace.review_id,
                workspace.progress_id,
            ],
            timeout=12000,
        )
        for task_id in (
            workspace.task_edit_id,
            workspace.task_move_id,
            workspace.task_progress_id,
        ):
            assert page.locator(f'.task-card[data-task-id="{task_id}"]').count() == 1
        server_tasks = {
            task["id"]: (column["id"], task["position"], task["version"])
            for column in final_server_board["columns"]
            for task in column["tasks"]
        }
        assert server_tasks[workspace.task_edit_id][0] == workspace.review_id
        assert server_tasks[workspace.task_move_id][0] == workspace.progress_id
        assert errors == [], errors
    finally:
        context.close()
