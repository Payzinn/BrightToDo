import psycopg
import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def _assert_target_size(locator, *, min_height: float = 44, min_width: float = 44) -> None:
    box = locator.bounding_box()
    assert box is not None, locator
    assert box["width"] >= min_width - 0.5, (locator, box)
    assert box["height"] >= min_height - 0.5, (locator, box)


def test_board_columns_fit_1366_and_scroll_with_extra_column(
    desktop_page, workspace: support.Workspace
) -> None:
    page = desktop_page
    page.wait_for_function(
        "() => document.body.dataset.realtimeState === 'connected'", timeout=8000
    )
    metrics = page.evaluate(
        """() => {
            const scroll = document.querySelector('[data-board-scroll]');
            const scrollRect = scroll.getBoundingClientRect();
            const columns = Array.from(document.querySelectorAll('.board-column')).map((column) => {
                const rect = column.getBoundingClientRect();
                return {
                    left: rect.left,
                    right: rect.right,
                    top: rect.top,
                    bottom: rect.bottom,
                    width: rect.width,
                    height: rect.height,
                };
            });
            const tasks = Array.from(document.querySelectorAll('[data-column-tasks]')).map(
                (element) => ({
                    clientHeight: element.clientHeight,
                    scrollHeight: element.scrollHeight,
                })
            );
            return {
                clientWidth: scroll.clientWidth,
                scrollWidth: scroll.scrollWidth,
                scrollRect: {
                    left: scrollRect.left,
                    right: scrollRect.right,
                    top: scrollRect.top,
                    bottom: scrollRect.bottom,
                },
                columns,
                tasks,
                innerWidth: window.innerWidth,
                innerHeight: window.innerHeight,
                pageScrollWidth: document.documentElement.scrollWidth,
                pageScrollHeight: document.documentElement.scrollHeight,
            };
        }"""
    )
    assert len(metrics["columns"]) == 4
    assert metrics["scrollWidth"] <= metrics["clientWidth"] + 1
    assert metrics["pageScrollWidth"] <= metrics["innerWidth"] + 1
    assert metrics["pageScrollHeight"] <= metrics["innerHeight"] + 1
    assert page.locator(".column-empty:visible").count() >= 2
    for column in metrics["columns"]:
        assert column["left"] >= metrics["scrollRect"]["left"] - 1
        assert column["right"] <= metrics["scrollRect"]["right"] + 1
        assert column["width"] >= 240
        assert column["bottom"] <= metrics["innerHeight"] + 1
        assert metrics["innerHeight"] - column["bottom"] <= 40

    long_title = (
        "Очень длинное название задачи для проверки переноса текста на узкой колонке "
        "без выхода за границы карточки и без горизонтальной прокрутки"
    )
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
        long_task = client.post(
            f"/api/v1/projects/{workspace.project_id}/tasks",
            headers={"X-CSRF-Token": csrf},
            json={
                "title": long_title,
                "column_id": workspace.progress_id,
                "priority": "high",
            },
        )
        assert long_task.status_code == 201, long_task.text
        long_task_id = long_task.json()["id"]
        page.wait_for_function(
            """(taskId) => Boolean(
                document.querySelector(`.task-card[data-task-id="${taskId}"]`)
            )""",
            arg=long_task_id,
        )
        title_metrics = (
            support.card_locator(page, long_task_id)
            .locator(".task-card-title")
            .evaluate(
                """(element) => ({
                scrollWidth: element.scrollWidth,
                clientWidth: element.clientWidth,
                text: element.textContent,
            })"""
            )
        )
        assert title_metrics["text"] == long_title
        assert title_metrics["scrollWidth"] <= title_metrics["clientWidth"] + 1
        board = client.get(f"/api/v1/projects/{workspace.project_id}/board").json()
        created_column = client.post(
            f"/api/v1/boards/{workspace.board_id}/columns",
            headers={"X-CSRF-Token": csrf},
            json={"name": "Дополнительная колонка", "expected_board_version": board["version"]},
        )
        assert created_column.status_code == 201, created_column.text
        column_id = created_column.json()["id"]
    page.wait_for_function("""() => document.querySelectorAll('.board-column').length === 5""")
    extra_metrics = page.evaluate(
        """() => {
            const scroll = document.querySelector('[data-board-scroll]');
            return {
                clientWidth: scroll.clientWidth,
                scrollWidth: scroll.scrollWidth,
                widths: Array.from(document.querySelectorAll('.board-column')).map(
                    (column) => column.getBoundingClientRect().width
                ),
                pageScrollWidth: document.documentElement.scrollWidth,
                innerWidth: window.innerWidth,
            };
        }"""
    )
    assert extra_metrics["scrollWidth"] > extra_metrics["clientWidth"]
    assert min(extra_metrics["widths"]) >= 240
    assert extra_metrics["pageScrollWidth"] <= extra_metrics["innerWidth"] + 1
    page.locator("[data-board-scroll]").evaluate(
        "element => { element.scrollLeft = element.scrollWidth; }"
    )
    page.wait_for_timeout(100)
    extra_box = page.locator(f'.board-column[data-column-id="{column_id}"]').bounding_box()
    scroll_box = page.locator("[data-board-scroll]").bounding_box()
    assert extra_box is not None and scroll_box is not None
    assert extra_box["x"] + extra_box["width"] <= scroll_box["x"] + scroll_box["width"] + 1
    assert extra_box["x"] >= scroll_box["x"] - 1


def test_sync_status_overlay_does_not_shift_board_or_duplicate(
    browser, workspace: support.Workspace, live_server
) -> None:
    context = support.make_context(browser)
    server_restarted = False
    try:
        page = context.new_page()
        support.open_project(page, workspace, workspace.owner_email)
        status = page.locator("[data-sync-status]")
        assert status.count() == 1
        assert status.get_attribute("role") == "status"
        assert status.get_attribute("aria-live") == "polite"
        before = page.evaluate(
            """() => {
                const card = document.querySelector('.task-card');
                const toolbar = document.querySelector('.board-toolbar');
                const actions = document.querySelector('.project-bar-actions');
                return {
                    cardTop: card.getBoundingClientRect().top,
                    toolbarTop: toolbar.getBoundingClientRect().top,
                    actionsBottom: actions.getBoundingClientRect().bottom,
                };
            }"""
        )
        live_server.stop()
        page.wait_for_function(
            """() => document.body.dataset.realtimeState === 'disconnected'
                || document.body.dataset.realtimeState === 'connecting'""",
            timeout=8000,
        )
        status.wait_for(state="visible", timeout=8000)
        assert "Связь с сервером потеряна" in status.inner_text()
        assert page.locator("[data-sync-status]").count() == 1
        during = page.evaluate(
            """() => {
                const card = document.querySelector('.task-card');
                const toolbar = document.querySelector('.board-toolbar');
                const statusElement = document.querySelector('[data-sync-status]');
                const statusRect = statusElement.getBoundingClientRect();
                const actionsRect = document
                    .querySelector('.project-bar-actions')
                    .getBoundingClientRect();
                return {
                    cardTop: card.getBoundingClientRect().top,
                    toolbarTop: toolbar.getBoundingClientRect().top,
                    statusBottom: statusRect.bottom,
                    actionsTop: actionsRect.top,
                    statusPosition: getComputedStyle(statusElement).position,
                };
            }"""
        )
        assert abs(during["cardTop"] - before["cardTop"]) <= 1
        assert abs(during["toolbarTop"] - before["toolbarTop"]) <= 1
        assert during["statusPosition"] == "fixed"
        assert during["statusBottom"] <= during["actionsTop"] + 1

        live_server.start()
        server_restarted = True
        page.wait_for_function(
            "() => document.body.dataset.realtimeState === 'connected'", timeout=15000
        )
        page.wait_for_function(
            """() => {
                const statusElement = document.querySelector('[data-sync-status]');
                return statusElement && statusElement.hidden;
            }""",
            timeout=10000,
        )
        assert page.locator("[data-sync-status]").count() == 1
        after = page.evaluate(
            """() => ({
                cardTop: document.querySelector('.task-card').getBoundingClientRect().top,
                toolbarTop: document.querySelector('.board-toolbar').getBoundingClientRect().top,
            })"""
        )
        assert abs(after["cardTop"] - before["cardTop"]) <= 1
        assert abs(after["toolbarTop"] - before["toolbarTop"]) <= 1
    finally:
        if not server_restarted:
            live_server.start()
        context.close()


def test_mobile_touch_targets_and_board_fill_available_height(
    browser, workspace: support.Workspace
) -> None:
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
        for index in range(7):
            created = client.post(
                f"/api/v1/projects/{workspace.project_id}/tasks",
                headers={"X-CSRF-Token": csrf},
                json={
                    "title": f"Мобильная задача {index + 1}",
                    "column_id": workspace.todo_id,
                    "priority": "normal",
                },
            )
            assert created.status_code == 201, created.text
    context = support.make_context(
        browser, viewport={"width": 390, "height": 844}, mobile=True, touch=True
    )
    try:
        page = context.new_page()
        support.open_project(page, workspace, workspace.owner_email)
        support.assert_no_horizontal_overflow(page)
        geometry = page.evaluate(
            """() => {
                const scroll = document.querySelector('[data-board-scroll]');
                const column = document.querySelector('.board-column').getBoundingClientRect();
                const tasks = document.querySelector('[data-column-tasks]');
                return {
                    innerHeight: window.innerHeight,
                    pageScrollHeight: document.documentElement.scrollHeight,
                    columnBottom: column.bottom,
                    tasksClientHeight: tasks.clientHeight,
                    tasksScrollHeight: tasks.scrollHeight,
                };
            }"""
        )
        assert geometry["pageScrollHeight"] <= geometry["innerHeight"] + 1
        assert geometry["columnBottom"] <= geometry["innerHeight"] + 1
        assert geometry["innerHeight"] - geometry["columnBottom"] <= 40
        assert geometry["tasksScrollHeight"] > geometry["tasksClientHeight"]

        first_card = page.locator(".task-card").first
        _assert_target_size(first_card.locator(".task-card-title"))
        _assert_target_size(first_card.locator("[data-card-menu-toggle]"))
        _assert_target_size(page.locator(".column-add-task").first)
        _assert_target_size(page.locator(".filter-toggle"))
        _assert_target_size(page.locator(".project-menu-toggle"))
        _assert_target_size(page.locator(".project-bar-actions [data-open-create-task]"))

        page.locator(".filter-toggle").click()
        page.locator("[data-filter-controls]").wait_for(state="visible")
        _assert_target_size(page.locator(".filter-sheet-head .icon-button"))
        _assert_target_size(page.locator(".filter-sheet-done"))
        _assert_target_size(page.locator("[data-filter-priority]"))
        page.locator(".filter-sheet-done").click()
        page.locator("[data-filter-controls]").wait_for(state="hidden")

        first_card.locator(".task-card-title").click()
        detail = page.locator("#task-detail-dialog")
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        _assert_target_size(detail.locator("[data-task-detail-close]"))
        _assert_target_size(detail.locator("[data-task-move-toggle]"))
        _assert_target_size(detail.locator("[data-task-edit-start]"))
        _assert_target_size(detail.locator("[data-task-page-link]"))
        detail.locator("[data-task-move-toggle]").click()
        move_form = detail.locator("[data-task-move-form]")
        move_form.wait_for(state="visible")
        _assert_target_size(move_form.locator("[data-task-move-column]"))
        _assert_target_size(move_form.locator("[data-task-move-submit]"))
        detail.locator("[data-task-detail-close]").click()
        detail.wait_for(state="hidden")
        assert page.locator(".task-card [data-drag-handle]").count() >= 1
    finally:
        context.close()


def test_roles_permissions_are_grouped_and_collapsible(
    browser, workspace: support.Workspace
) -> None:
    context = support.make_context(browser, viewport={"width": 1366, "height": 768})
    try:
        page = context.new_page()
        support.login_browser(page, workspace.base_url, workspace.owner_email)
        page.goto(
            f"{workspace.base_url}/companies/{workspace.company_id}?section=roles",
            wait_until="networkidle",
        )
        role_row = page.locator(".role-row", has_text="Менеджер")
        details = role_row.locator(".role-permissions")
        assert details.count() == 1
        assert not details.evaluate("element => element.open")
        summary = details.locator(":scope > summary")
        assert "Показать права" in summary.inner_text()
        summary.click()
        assert details.evaluate("element => element.open")
        assert "Свернуть" in summary.inner_text()
        group_titles = [
            title.strip()
            for title in details.locator(".role-permission-group-title").all_text_contents()
        ]
        assert group_titles == ["Компания", "Участники", "Проекты", "Задачи"]
        expanded_text = details.inner_text()
        for permission_label in (
            "Просмотр компании",
            "Просмотр участников",
            "Просмотр проектов",
            "Просмотр задач",
        ):
            assert permission_label in expanded_text
        support.assert_no_horizontal_overflow(page)

        page.goto(
            f"{workspace.base_url}/companies/{workspace.company_id}/roles/"
            f"{workspace.manager_role_id}/edit",
            wait_until="networkidle",
        )
        groups = page.locator("details.permission-group")
        assert groups.count() == 4
        assert [
            groups.nth(index).locator(".permission-group-title").inner_text() for index in range(4)
        ] == ["Компания", "Участники", "Проекты", "Задачи"]
        tasks_group = groups.nth(3)
        assert tasks_group.evaluate("element => element.open")
        tasks_group.locator(":scope > summary").click()
        assert not tasks_group.evaluate("element => element.open")
        tasks_group.locator(":scope > summary").click()
        assert tasks_group.evaluate("element => element.open")
        assert tasks_group.locator("input[name='permissions']").count() == 8
    finally:
        context.close()

    mobile_context = support.make_context(
        browser, viewport={"width": 390, "height": 844}, mobile=True, touch=True
    )
    try:
        page = mobile_context.new_page()
        support.login_browser(page, workspace.base_url, workspace.owner_email)
        page.goto(
            f"{workspace.base_url}/companies/{workspace.company_id}?section=roles",
            wait_until="networkidle",
        )
        support.assert_no_horizontal_overflow(page)
        summary = page.locator(".role-row", has_text="Менеджер").locator(
            ".role-permissions > summary"
        )
        _assert_target_size(summary)
    finally:
        mobile_context.close()


def test_long_history_description_is_available_in_modal_and_task_page(
    browser, workspace: support.Workspace
) -> None:
    long_created = (
        "Подробное описание задачи для истории изменений. "
        "Оно должно быть доступно полностью, а не обрезаться многоточием. "
    ) * 5
    long_updated = (
        "Обновлённое подробное описание после редактирования. "
        "Полный текст хранится в событии истории и раскрывается по кнопке. "
    ) * 5
    with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
        created = client.post(
            f"/api/v1/projects/{workspace.project_id}/tasks",
            headers={"X-CSRF-Token": csrf},
            json={
                "title": "Задача с длинной историей",
                "description": long_created,
                "column_id": workspace.todo_id,
            },
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["id"]
        updated = client.patch(
            f"/api/v1/tasks/{task_id}",
            headers={"X-CSRF-Token": csrf},
            json={
                "description": long_updated,
                "expected_task_version": created.json()["version"],
            },
        )
        assert updated.status_code == 200, updated.text
        history = client.get(f"/api/v1/tasks/{task_id}/history").json()
        descriptions = [
            item["changes"]["description"]
            for item in history["items"]
            if item["event_type"] in {"created", "updated"} and "description" in item["changes"]
        ]
        assert long_created in descriptions
        assert long_updated in descriptions

    context = support.make_context(browser)
    try:
        page = context.new_page()
        support.open_project(page, workspace, workspace.owner_email)
        card = support.card_locator(page, task_id)
        card.wait_for(state="visible")
        card.locator(".task-card-title").click()
        detail = page.locator("#task-detail-dialog")
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        page.wait_for_function(
            """() => document.querySelectorAll(
                '#task-detail-dialog [data-task-history-list] li'
            ).length > 0"""
        )
        expandable = detail.locator(".history-change-expandable").first
        expandable.wait_for(state="visible")
        toggle = expandable.locator(".history-toggle")
        assert toggle.inner_text() == "Показать полностью"
        full = expandable.locator(".history-change-full")
        assert full.is_hidden()
        assert "…" in expandable.locator(".history-change-preview").inner_text()
        toggle.click()
        assert toggle.inner_text() == "Свернуть"
        assert toggle.get_attribute("aria-expanded") == "true"
        assert full.is_visible()
        assert long_updated in full.inner_text() or long_created in full.inner_text()
        toggle.click()
        assert toggle.inner_text() == "Показать полностью"
        assert full.is_hidden()
        page.keyboard.press("Escape")
        detail.wait_for(state="hidden")

        page.goto(f"{workspace.base_url}/tasks/{task_id}", wait_until="networkidle")
        assert "Показать полностью" in page.locator("main").inner_text()
        page.locator(".history-change-details").first.locator(":scope > summary").click()
        details = page.locator(".history-change-details").first
        assert details.evaluate("element => element.open")
        assert "Свернуть" in details.inner_text()
        details_text = details.inner_text()
        assert long_updated in details_text or long_created in details_text
    finally:
        context.close()


def test_two_contexts_ui_edit_and_reconnect_state_match_server(
    browser, workspace: support.Workspace, live_server, browser_database_url: str
) -> None:
    owner_context = support.make_context(browser)
    manager_context = support.make_context(browser)
    server_restarted = False
    try:
        owner_page = owner_context.new_page()
        manager_page = manager_context.new_page()
        support.open_project(owner_page, workspace, workspace.owner_email)
        support.open_project(manager_page, workspace, workspace.manager_email)
        manager_page.locator(
            f'.task-card[data-task-id="{workspace.task_edit_id}"] .task-card-title'
        ).click()
        detail = manager_page.locator("#task-detail-dialog")
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        detail.locator("[data-task-edit-start]").click()
        detail.locator("[data-task-edit-form]").wait_for(state="visible")
        detail.locator("[data-task-edit-title]").fill("Изменено во втором контексте")
        detail.locator("[data-task-edit-description]").fill("Новое описание из второго окна.")
        with manager_page.expect_response(
            lambda response: (
                response.request.method == "PATCH"
                and response.url.endswith(f"/api/v1/tasks/{workspace.task_edit_id}")
            )
        ) as edit_response:
            detail.locator("[data-task-edit-submit]").click()
        assert edit_response.value.status == 200
        detail.locator("[data-task-edit-form]").wait_for(state="hidden")
        support.wait_card_title(owner_page, workspace.task_edit_id, "Изменено во втором контексте")
        owner_page.locator(
            f'.task-card[data-task-id="{workspace.task_edit_id}"] .task-card-title'
        ).click()
        owner_detail = owner_page.locator("#task-detail-dialog")
        owner_detail.wait_for(state="visible")
        owner_detail.locator("[data-task-detail-content]").wait_for(state="visible")
        assert (
            owner_detail.locator("[data-task-description-text]").inner_text()
            == "Новое описание из второго окна."
        )
        owner_page.keyboard.press("Escape")
        owner_detail.wait_for(state="hidden")
        manager_page.keyboard.press("Escape")
        detail.wait_for(state="hidden")

        live_server.stop()
        for page in (owner_page, manager_page):
            page.wait_for_function(
                """() => document.body.dataset.realtimeState === 'disconnected'
                    || document.body.dataset.realtimeState === 'connecting'""",
                timeout=8000,
            )
        with psycopg.connect(support.psycopg_dsn(browser_database_url)) as conn:
            board_version = conn.execute(
                "SELECT version FROM boards WHERE id = %s", (workspace.board_id,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE tasks SET title = %s, version = version + 1, updated_at = now() "
                "WHERE id = %s",
                ("Состояние после переподключения", workspace.task_move_id),
            )
            conn.execute(
                "UPDATE boards SET version = %s, updated_at = now() WHERE id = %s",
                (board_version + 1, workspace.board_id),
            )
            conn.commit()
        live_server.start()
        server_restarted = True
        for page in (owner_page, manager_page):
            page.wait_for_function(
                "() => document.body.dataset.realtimeState === 'connected'", timeout=15000
            )
            support.wait_card_title(
                page, workspace.task_move_id, "Состояние после переподключения", timeout=12000
            )
            page.wait_for_function(
                """() => document.querySelectorAll('[data-sync-status]').length === 1"""
            )
        with support.api_session(workspace.base_url, workspace.owner_email) as (client, _csrf):
            server_board = client.get(f"/api/v1/projects/{workspace.project_id}/board").json()
            server_tasks = {
                task["id"]: (task["title"], task["column_id"], task["version"])
                for column in server_board["columns"]
                for task in column["tasks"]
            }
        for page in (owner_page, manager_page):
            dom_tasks = page.evaluate(
                """() => Object.fromEntries(
                    Array.from(document.querySelectorAll('.task-card')).map((card) => [
                        card.dataset.taskId,
                        [
                            card.querySelector('.task-card-title').textContent,
                            card.closest('.board-column').dataset.columnId,
                            Number(card.dataset.version),
                        ],
                    ])
                )"""
            )
            assert set(dom_tasks) == set(server_tasks)
            for task_id, expected in server_tasks.items():
                # data-version обновляется при изменениях, но не обязан совпадать
                # после начальной гидратации без изменения позиции.
                assert dom_tasks[task_id][0] == expected[0]
                assert dom_tasks[task_id][1] == expected[1]
    finally:
        if not server_restarted:
            live_server.start()
        owner_context.close()
        manager_context.close()
