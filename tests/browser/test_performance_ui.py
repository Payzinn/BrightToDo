import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def test_realtime_move_updates_only_necessary_dom_nodes(
    browser, workspace: support.Workspace
) -> None:
    with support.api_session(workspace.base_url, workspace.manager_email) as (client, csrf):
        for index in range(40):
            created = client.post(
                f"/api/v1/projects/{workspace.project_id}/tasks",
                headers={"X-CSRF-Token": csrf},
                json={
                    "title": f"DOM mutation {index}",
                    "column_id": workspace.todo_id,
                },
            )
            assert created.status_code == 201, created.text
        board = client.get(f"/api/v1/projects/{workspace.project_id}/board").json()
        task = client.get(f"/api/v1/tasks/{workspace.task_edit_id}").json()

        context = support.make_context(browser)
        try:
            page = context.new_page()
            support.open_project(page, workspace, workspace.owner_email)
            page.wait_for_function(
                "() => document.body.dataset.realtimeState === 'connected'",
                timeout=15000,
            )
            page.evaluate(
                """([taskId, otherTodoId, otherProgressId]) => {
                    window.__otherTodoCard = document.querySelector(
                        `.task-card[data-task-id="${otherTodoId}"]`
                    );
                    window.__otherProgressCard = document.querySelector(
                        `.task-card[data-task-id="${otherProgressId}"]`
                    );
                    window.__mutationCount = 0;
                    const workspace = document.querySelector(
                        '[data-project-workspace]'
                    );
                    window.__domObserver = new MutationObserver((records) => {
                        window.__mutationCount += records.length;
                    });
                    window.__domObserver.observe(workspace, {
                        subtree: true,
                        childList: true,
                        attributes: true,
                        characterData: true,
                    });
                }""",
                [
                    workspace.task_edit_id,
                    workspace.task_move_id,
                    workspace.task_progress_id,
                ],
            )
            response = client.post(
                f"/api/v1/tasks/{workspace.task_edit_id}/move",
                headers={"X-CSRF-Token": csrf},
                json={
                    "target_column_id": workspace.progress_id,
                    "target_position": 0,
                    "expected_task_version": task["version"],
                    "expected_board_version": board["version"],
                },
            )
            assert response.status_code == 200, response.text
            page.wait_for_function(
                """([taskId, columnId]) => document.querySelector(
                    `.task-card[data-task-id="${taskId}"]`
                )?.closest('.board-column')?.dataset.columnId === columnId""",
                arg=[workspace.task_edit_id, workspace.progress_id],
                timeout=10000,
            )
            page.wait_for_timeout(250)
            probe = page.evaluate(
                """({taskId, otherTodoId, otherProgressId, progressId}) => {
                    window.__domObserver.disconnect();
                    const moved = document.querySelector(
                        `.task-card[data-task-id="${taskId}"]`
                    );
                    const progressCards = Array.from(document.querySelectorAll(
                        `.board-column[data-column-id="${progressId}"] .task-card`
                    ));
                    return {
                        mutations: window.__mutationCount,
                        otherTodoNodeKept: document.querySelector(
                            `.task-card[data-task-id="${otherTodoId}"]`
                        ) === window.__otherTodoCard,
                        otherProgressNodeKept: document.querySelector(
                            `.task-card[data-task-id="${otherProgressId}"]`
                        ) === window.__otherProgressCard,
                        movedFirstInProgress: progressCards[0] === moved,
                        duplicateCount: document.querySelectorAll(
                            `.task-card[data-task-id="${taskId}"]`
                        ).length,
                    };
                }""",
                {
                    "taskId": workspace.task_edit_id,
                    "otherTodoId": workspace.task_move_id,
                    "otherProgressId": workspace.task_progress_id,
                    "progressId": workspace.progress_id,
                },
            )
            assert probe["duplicateCount"] == 1
            assert probe["movedFirstInProgress"] is True
            assert probe["otherTodoNodeKept"] is True
            assert probe["otherProgressNodeKept"] is True
            assert probe["mutations"] <= 30, probe
        finally:
            context.close()


def test_burst_of_ten_realtime_updates_keeps_filter_focus_and_single_reload(
    browser, workspace: support.Workspace
) -> None:
    context = support.make_context(browser)
    try:
        page = context.new_page()
        support.open_project(page, workspace, workspace.owner_email)
        page.wait_for_function(
            "() => document.body.dataset.realtimeState === 'connected'",
            timeout=15000,
        )
        board_gets: list[str] = []
        page.on(
            "request",
            lambda request: (
                board_gets.append(request.url)
                if request.method == "GET" and request.url.endswith("/board")
                else None
            ),
        )
        page.wait_for_timeout(300)
        page.fill("[data-filter-search]", "Обновление")
        page.focus("[data-filter-search]")
        page.evaluate(
            """() => {
                const scroll = document.querySelector('[data-board-scroll]');
                scroll.scrollLeft = 120;
            }"""
        )
        scroll_before = page.evaluate(
            "() => document.querySelector('[data-board-scroll]').scrollLeft"
        )
        board_gets.clear()

        task_ids = [
            workspace.task_edit_id,
            workspace.task_move_id,
            workspace.task_progress_id,
        ]
        with support.api_session(workspace.base_url, workspace.manager_email) as (
            client,
            csrf,
        ):
            versions = {
                task_id: client.get(f"/api/v1/tasks/{task_id}").json()["version"]
                for task_id in task_ids
            }
            for index in range(10):
                task_id = task_ids[index % len(task_ids)]
                response = client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers={"X-CSRF-Token": csrf},
                    json={
                        "title": f"Обновление {index}",
                        "expected_task_version": versions[task_id],
                    },
                )
                assert response.status_code == 200, response.text
                versions[task_id] = response.json()["version"]

        page.wait_for_function(
            """() => {
                const titles = new Set(
                    Array.from(
                        document.querySelectorAll(
                            '.task-card:not(.is-filtered) .task-card-title'
                        )
                    ).map(el => el.textContent)
                );
                return titles.has('Обновление 9')
                    && titles.has('Обновление 8')
                    && titles.has('Обновление 7');
            }""",
            timeout=10000,
        )
        page.wait_for_timeout(400)
        assert 1 <= len(board_gets) <= 3, board_gets
        assert page.locator("[data-filter-search]").input_value() == "Обновление"
        assert page.evaluate(
            """() => document.activeElement === document.querySelector(
                '[data-filter-search]'
            )"""
        )
        scroll_after = page.evaluate(
            "() => document.querySelector('[data-board-scroll]').scrollLeft"
        )
        assert abs(scroll_after - scroll_before) <= 2, (scroll_before, scroll_after)
        assert page.evaluate(
            """(taskIds) => taskIds.every(taskId =>
                document.querySelectorAll(`.task-card[data-task-id="${taskId}"]`).length === 1
            )""",
            task_ids,
        )
    finally:
        context.close()
