import time

import psycopg
import pytest

from tests.browser import support

pytestmark = pytest.mark.browser


def test_multiuser_realtime_operations_node_identity_and_isolation(
    browser, workspace: support.Workspace
) -> None:
    owner_context = support.make_context(browser)
    manager_context = support.make_context(browser)
    try:
        owner_page = owner_context.new_page()
        manager_page = manager_context.new_page()
        errors: list[str] = []
        for page, label in ((owner_page, "owner"), (manager_page, "manager")):
            page.on(
                "console",
                lambda message, label=label: (
                    errors.append(f"{label} console: {message.text}")
                    if message.type == "error"
                    else None
                ),
            )
            page.on(
                "pageerror",
                lambda error, label=label: errors.append(f"{label} pageerror: {error}"),
            )
        support.open_project(owner_page, workspace, workspace.owner_email)
        support.open_project(manager_page, workspace, workspace.manager_email)
        manager_page.evaluate(
            """([taskId, columnId]) => {
                window.__unchangedCard = document.querySelector(
                    `.task-card[data-task-id="${taskId}"]`
                );
                window.__unchangedColumn = document.querySelector(
                    `.board-column[data-column-id="${columnId}"]`
                );
            }""",
            [workspace.task_edit_id, workspace.todo_id],
        )

        # Create task in owner tab; manager tab receives card without reload.
        owner_page.locator(".project-bar-actions [data-open-create-task]").click()
        create_dialog = owner_page.locator("#task-create-dialog")
        create_dialog.wait_for(state="visible")
        create_dialog.locator("[data-task-create-title]").fill("Realtime задача")
        create_dialog.locator("[data-task-create-description]").fill("Описание realtime")
        create_dialog.locator("[data-task-create-priority]").select_option("high")
        with owner_page.expect_response(
            lambda response: (
                response.request.method == "POST"
                and response.url.endswith(f"/api/v1/projects/{workspace.project_id}/tasks")
            )
        ) as response_info:
            create_dialog.locator("[data-task-create-submit]").click()
        assert response_info.value.status == 201
        created = response_info.value.json()
        create_dialog.wait_for(state="hidden")
        created_card = support.card_locator(manager_page, created["id"])
        created_card.wait_for(state="visible")
        assert created_card.locator(".task-card-title").inner_text() == "Realtime задача"
        manager_page.evaluate(
            """(taskId) => {
                window.__createdCard = document.querySelector(
                    `.task-card[data-task-id="${taskId}"]`
                );
            }""",
            created["id"],
        )

        # Update another task; unchanged node and new task node keep identity.
        with support.api_session(workspace.base_url, workspace.manager_email) as (client, csrf):
            task = client.get(f"/api/v1/tasks/{workspace.task_edit_id}").json()
            response = client.patch(
                f"/api/v1/tasks/{workspace.task_edit_id}",
                headers={"X-CSRF-Token": csrf},
                json={
                    "title": "Обновлено менеджером",
                    "priority": "urgent",
                    "due_date": "2026-12-25",
                    "expected_task_version": task["version"],
                },
            )
            assert response.status_code == 200, response.text
        support.wait_card_title(owner_page, workspace.task_edit_id, "Обновлено менеджером")
        edited_card = support.card_locator(owner_page, workspace.task_edit_id)
        assert edited_card.get_attribute("data-priority") == "urgent"
        assert "25.12.2026" in edited_card.locator("[data-task-due-label]").inner_text()
        assert manager_page.evaluate(
            """(taskId) => {
                const card = document.querySelector(`.task-card[data-task-id="${taskId}"]`);
                return card === window.__unchangedCard
                    && document.querySelector(
                        `.board-column[data-column-id="${card.closest('.board-column').dataset.columnId}"]`
                    ) === window.__unchangedColumn;
            }""",
            workspace.task_edit_id,
        )

        # Assign in owner modal; manager sees assignee and new drag permissions.
        owner_page.locator(f'.task-card[data-task-id="{created["id"]}"] .task-card-title').click()
        detail = owner_page.locator("#task-detail-dialog")
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        detail.locator("[data-task-assign-toggle]").click()
        assign_form = detail.locator("[data-task-assign-form]")
        assign_form.wait_for(state="visible")
        option_value = assign_form.locator("option", has_text="Анна Соколова").get_attribute(
            "value"
        )
        assign_form.locator("[data-task-assign-select]").select_option(option_value)
        with owner_page.expect_response(
            lambda response: (
                response.request.method == "POST"
                and response.url.endswith(f"/api/v1/tasks/{created['id']}/assign")
            )
        ) as response_info:
            assign_form.locator("[data-task-assign-submit]").click()
        assert response_info.value.status == 200
        detail.locator("[data-task-assign-form]").wait_for(state="hidden")
        manager_page.wait_for_function(
            """(taskId) => document.querySelector(
                `.task-card[data-task-id="${taskId}"] .assignee-name`
            )?.textContent === 'Анна Соколова'""",
            arg=created["id"],
        )

        # Move via owner form; manager sees card in new column with same node.
        detail.locator("[data-task-move-toggle]").click()
        move_form = detail.locator("[data-task-move-form]")
        move_form.wait_for(state="visible")
        move_form.locator("[data-task-move-column]").select_option(workspace.progress_id)
        move_form.locator("[data-task-move-position]").fill("0")
        with owner_page.expect_response(
            lambda response: (
                response.request.method == "POST"
                and response.url.endswith(f"/api/v1/tasks/{created['id']}/move")
            )
        ) as response_info:
            move_form.locator("[data-task-move-submit]").click()
        assert response_info.value.status == 200
        detail.locator("[data-task-move-form]").wait_for(state="hidden")
        manager_page.wait_for_function(
            """([taskId, columnId]) => {
                const card = document.querySelector(`.task-card[data-task-id="${taskId}"]`);
                return card && card.closest('.board-column')?.dataset.columnId === columnId;
            }""",
            arg=[created["id"], workspace.progress_id],
        )
        assert manager_page.evaluate(
            """(taskId) => document.querySelector(
                `.task-card[data-task-id="${taskId}"]`
            ) === window.__createdCard""",
            created["id"],
        )
        owner_page.keyboard.press("Escape")
        detail.wait_for(state="hidden")

        # Archive from card menu; manager loses card. Restore from archive; card returns.
        support.card_locator(owner_page, created["id"]).locator("[data-card-menu-toggle]").click()
        with owner_page.expect_response(
            lambda response: (
                response.request.method == "POST"
                and response.url.endswith(f"/api/v1/tasks/{created['id']}/archive")
            )
        ) as response_info:
            owner_page.locator(
                "[data-shared-card-menu] [data-shared-task-action='archive']"
            ).click()
            confirm = owner_page.locator(".confirm-modal")
            confirm.wait_for(state="visible")
            confirm.get_by_role("button", name="В архив").click()
        assert response_info.value.status == 200
        support.card_locator(manager_page, created["id"]).wait_for(state="detached")

        owner_page.locator(".project-bar-actions > [data-open-archive]").click()
        archive_dialog = owner_page.locator("#archive-dialog")
        archive_dialog.wait_for(state="visible")
        archive_item = archive_dialog.locator(".archive-item", has_text="Realtime задача")
        archive_item.wait_for(state="visible")
        archive_item.get_by_role("button", name="Восстановить").click()
        support.wait_toast(owner_page, "Задача восстановлена")
        support.card_locator(manager_page, created["id"]).wait_for(state="visible")
        archive_dialog.locator("[data-archive-close]").click()
        archive_dialog.wait_for(state="hidden")

        # Column rename propagates while preserving column DOM node.
        column = owner_page.locator(f'.board-column[data-column-id="{workspace.progress_id}"]')
        column.locator(".column-menu > summary").click()
        column.locator("[data-column-rename]").click()
        rename_dialog = owner_page.locator("#column-rename-dialog")
        rename_dialog.wait_for(state="visible")
        rename_dialog.locator("[data-column-rename-name]").fill("В работе быстро")
        rename_dialog.locator("[data-column-rename-submit]").click()
        rename_dialog.wait_for(state="hidden")
        manager_page.wait_for_function(
            """(columnId) => document.querySelector(
                `.board-column[data-column-id="${columnId}"] [data-column-name]`
            )?.textContent === 'В работе быстро'""",
            arg=workspace.progress_id,
        )
        assert manager_page.evaluate(
            """(columnId) => document.querySelector(
                `.board-column[data-column-id="${columnId}"]`
            ) === window.__unchangedColumn""",
            workspace.todo_id,
        )

        # A different board does not affect this open board.
        with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
            other_project = client.post(
                f"/api/v1/companies/{workspace.company_id}/projects",
                headers={"X-CSRF-Token": csrf},
                json={
                    "name": "Другой проект realtime",
                    "description": "",
                    "visibility": "open",
                },
            )
            assert other_project.status_code == 201, other_project.text
            other_id = other_project.json()["id"]
            other_board = client.get(f"/api/v1/projects/{other_id}/board").json()
            other_task = client.post(
                f"/api/v1/projects/{other_id}/tasks",
                headers={"X-CSRF-Token": csrf},
                json={
                    "title": "Задача другой доски",
                    "column_id": other_board["columns"][0]["id"],
                },
            )
            assert other_task.status_code == 201
        manager_page.wait_for_timeout(400)
        assert manager_page.locator(".task-card", has_text="Задача другой доски").count() == 0
        assert manager_page.locator(".task-card").count() == 4

        # Two tabs of the same user stay in sync.
        second_owner_page = owner_context.new_page()
        support.open_project(second_owner_page, workspace)
        assert second_owner_page.locator(".task-card").count() == 4
        with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
            task = client.get(f"/api/v1/tasks/{workspace.task_move_id}").json()
            update = client.patch(
                f"/api/v1/tasks/{workspace.task_move_id}",
                headers={"X-CSRF-Token": csrf},
                json={"title": "Синхронизация вкладок", "expected_task_version": task["version"]},
            )
            assert update.status_code == 200, update.text
        support.wait_card_title(second_owner_page, workspace.task_move_id, "Синхронизация вкладок")
        support.wait_card_title(owner_page, workspace.task_move_id, "Синхронизация вкладок")
        assert errors == [], errors
        second_owner_page.close()
    finally:
        owner_context.close()
        manager_context.close()


def test_filter_scroll_context_and_unrelated_modal_survive_realtime(
    browser, workspace: support.Workspace
) -> None:
    owner_context = support.make_context(browser)
    manager_context = support.make_context(browser)
    try:
        owner_page = owner_context.new_page()
        manager_page = manager_context.new_page()
        support.open_project(owner_page, workspace, workspace.owner_email)
        support.open_project(manager_page, workspace, workspace.manager_email)
        support.assert_no_horizontal_overflow(manager_page)

        manager_page.evaluate(
            """() => {
                const el = document.querySelector('[data-board-scroll]');
                el.scrollLeft = 120;
            }"""
        )
        manager_page.fill("[data-filter-search]", "Вторая")
        manager_page.wait_for_function(
            "() => document.querySelectorAll('.task-card:not(.is-filtered)').length === 1"
        )
        manager_page.wait_for_timeout(150)
        scroll_before = manager_page.evaluate(
            "() => document.querySelector('[data-board-scroll]').scrollLeft"
        )
        manager_page.evaluate(
            """(taskId) => {
                window.__filteredTaskNode = document.querySelector(
                    `.task-card[data-task-id="${taskId}"]`
                );
            }""",
            workspace.task_move_id,
        )

        with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
            task = client.get(f"/api/v1/tasks/{workspace.task_progress_id}").json()
            update = client.patch(
                f"/api/v1/tasks/{workspace.task_progress_id}",
                headers={"X-CSRF-Token": csrf},
                json={
                    "title": "Скрытая обновлённая",
                    "priority": "high",
                    "expected_task_version": task["version"],
                },
            )
            assert update.status_code == 200, update.text
            created = client.post(
                f"/api/v1/projects/{workspace.project_id}/tasks",
                headers={"X-CSRF-Token": csrf},
                json={
                    "title": "Новая скрытая задача",
                    "description": "Не подходит под фильтр",
                    "column_id": workspace.progress_id,
                },
            )
            assert created.status_code == 201, created.text
            new_task = created.json()

        manager_page.wait_for_function(
            """() => Array.from(document.querySelectorAll('.task-card-title')).some(
                el => el.textContent === 'Скрытая обновлённая'
            )"""
        )
        support.card_locator(manager_page, new_task["id"]).wait_for(state="attached")
        assert manager_page.locator("[data-filter-search]").input_value() == "Вторая"
        assert manager_page.locator(".task-card:not(.is-filtered)").count() == 1
        assert manager_page.evaluate(
            """(taskId) => document.querySelector(
                `.task-card[data-task-id="${taskId}"]`
            ) === window.__filteredTaskNode""",
            workspace.task_move_id,
        )
        assert "is-filtered" in support.card_locator(
            manager_page, workspace.task_progress_id
        ).get_attribute("class")
        assert "is-filtered" in support.card_locator(manager_page, new_task["id"]).get_attribute(
            "class"
        )
        scroll_after = manager_page.evaluate(
            "() => document.querySelector('[data-board-scroll]').scrollLeft"
        )
        assert abs(scroll_after - scroll_before) <= 2, (scroll_before, scroll_after)
        todo_count = manager_page.locator(
            f'.board-column[data-column-id="{workspace.todo_id}"] [data-column-count]'
        ).inner_text()
        assert todo_count == "1 из 2", todo_count
        manager_page.locator("[data-filter-reset]").click()
        manager_page.wait_for_function(
            "() => document.querySelectorAll('.task-card:not(.is-filtered)').length === 4"
        )

        # Unrelated realtime update does not close an open task window.
        support.card_locator(manager_page, workspace.task_edit_id).locator(
            ".task-card-title"
        ).click()
        detail = manager_page.locator("#task-detail-dialog")
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        detail_title = detail.locator("[data-task-detail-title]").inner_text()
        with support.api_session(workspace.base_url, workspace.owner_email) as (client, csrf):
            task = client.get(f"/api/v1/tasks/{workspace.task_progress_id}").json()
            update = client.patch(
                f"/api/v1/tasks/{workspace.task_progress_id}",
                headers={"X-CSRF-Token": csrf},
                json={"title": "Ещё одно изменение", "expected_task_version": task["version"]},
            )
            assert update.status_code == 200, update.text
        manager_page.wait_for_function(
            """() => Array.from(document.querySelectorAll('.task-card-title')).some(
                el => el.textContent === 'Ещё одно изменение'
            )"""
        )
        assert detail.is_visible()
        assert detail.locator("[data-task-detail-title]").inner_text() == detail_title
        manager_page.keyboard.press("Escape")
        detail.wait_for(state="hidden")
    finally:
        owner_context.close()
        manager_context.close()


def test_rapid_realtime_events_are_coalesced_without_losing_updates(
    browser, workspace: support.Workspace
) -> None:
    manager_context = support.make_context(browser)
    try:
        manager_page = manager_context.new_page()
        support.open_project(manager_page, workspace, workspace.manager_email)
        board_gets: list[str] = []
        manager_page.on(
            "request",
            lambda request: (
                board_gets.append(request.url)
                if request.method == "GET" and request.url.endswith("/board")
                else None
            ),
        )

        def delay_board(route):
            time.sleep(0.25)
            route.continue_()

        route_pattern = f"**/api/v1/projects/{workspace.project_id}/board"
        manager_page.route(route_pattern, delay_board)
        try:
            with support.api_session(workspace.base_url, workspace.owner_email) as (
                client,
                csrf,
            ):
                updates = [
                    (workspace.task_edit_id, "Быстрое обновление 1"),
                    (workspace.task_move_id, "Быстрое обновление 2"),
                    (workspace.task_progress_id, "Быстрое обновление 3"),
                ]
                for task_id, title in updates:
                    task = client.get(f"/api/v1/tasks/{task_id}").json()
                    response = client.patch(
                        f"/api/v1/tasks/{task_id}",
                        headers={"X-CSRF-Token": csrf},
                        json={"title": title, "expected_task_version": task["version"]},
                    )
                    assert response.status_code == 200, response.text
            for _task_id, title in updates:
                manager_page.wait_for_function(
                    """(title) => Array.from(document.querySelectorAll('.task-card-title')).some(
                        el => el.textContent === title
                    )""",
                    arg=title,
                    timeout=10000,
                )
            manager_page.wait_for_timeout(500)
            assert 1 <= len(board_gets) <= 2, board_gets
        finally:
            manager_page.unroute(route_pattern, delay_board)
    finally:
        manager_context.close()


def test_uncertain_create_result_is_not_retried_and_reconciles(
    browser, workspace: support.Workspace
) -> None:
    context = support.make_context(browser)
    try:
        page = context.new_page()
        support.open_project(page, workspace, workspace.owner_email)
        create_posts: list[str] = []
        page.on(
            "request",
            lambda request: (
                create_posts.append(request.url)
                if request.method == "POST"
                and request.url.endswith(f"/api/v1/projects/{workspace.project_id}/tasks")
                else None
            ),
        )
        delivered_statuses: list[int] = []
        route_pattern = f"**/api/v1/projects/{workspace.project_id}/tasks"

        def lose_response(route):
            if route.request.method != "POST":
                route.continue_()
                return
            response = route.fetch()
            delivered_statuses.append(response.status)
            route.abort()

        page.route(route_pattern, lose_response)
        try:
            page.locator(".project-bar-actions [data-open-create-task]").click()
            dialog = page.locator("#task-create-dialog")
            dialog.wait_for(state="visible")
            title = "Неопределённый результат"
            dialog.locator("[data-task-create-title]").fill(title)
            dialog.locator("[data-task-create-description]").fill(
                "Ответ потерян после фиксации на сервере."
            )
            dialog.locator("[data-task-create-priority]").select_option("high")
            dialog.locator("[data-task-create-submit]").click()
            error_box = dialog.locator("[data-task-create-error]")
            error_box.wait_for(state="visible", timeout=8000)
            assert "Не удалось подтвердить результат операции" in error_box.inner_text()
            assert dialog.locator("[data-task-create-title]").input_value() == title
            assert not dialog.locator("[data-task-create-submit]").is_disabled()
            assert delivered_statuses == [201], delivered_statuses
            page.wait_for_function(
                """(title) => Array.from(document.querySelectorAll('.task-card-title')).some(
                    el => el.textContent === title
                )""",
                arg=title,
                timeout=8000,
            )
            page.wait_for_timeout(600)
            assert len(create_posts) == 1, create_posts
            with support.api_session(workspace.base_url, workspace.owner_email) as (
                client,
                _csrf,
            ):
                board = client.get(f"/api/v1/projects/{workspace.project_id}/board").json()
                matching = [
                    task
                    for column in board["columns"]
                    for task in column["tasks"]
                    if task["title"] == title
                ]
            assert len(matching) == 1, matching
            page.keyboard.press("Escape")
            confirm = page.locator(".confirm-modal")
            confirm.wait_for(state="visible")
            confirm.get_by_role("button", name="Закрыть без сохранения").click()
            dialog.wait_for(state="hidden")
            card = support.card_locator(page, matching[0]["id"])
            card.wait_for(state="visible")
            assert page.locator(".task-card-title", has_text=title).count() == 1
        finally:
            page.unroute(route_pattern, lose_response)
    finally:
        context.close()


def test_partial_own_response_after_intermediate_change_requests_full_snapshot(
    browser, workspace: support.Workspace, browser_database_url: str
) -> None:
    context = support.make_context(browser)
    try:
        page = context.new_page()
        support.open_project(page, workspace, workspace.owner_email)
        board_gets: list[str] = []
        page.on(
            "request",
            lambda request: (
                board_gets.append(request.url)
                if request.method == "GET" and request.url.endswith("/board")
                else None
            ),
        )
        with psycopg.connect(support.psycopg_dsn(browser_database_url)) as conn:
            board_version = conn.execute(
                "SELECT version FROM boards WHERE id = %s", (workspace.board_id,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE tasks SET title = %s, version = version + 1, updated_at = now() "
                "WHERE id = %s",
                ("Промежуточное чужое изменение", workspace.task_move_id),
            )
            conn.execute(
                "UPDATE boards SET version = %s, updated_at = now() WHERE id = %s",
                (board_version + 1, workspace.board_id),
            )
            conn.commit()

        card = support.card_locator(page, workspace.task_edit_id)
        card.locator(".task-card-title").click()
        detail = page.locator("#task-detail-dialog")
        detail.wait_for(state="visible")
        detail.locator("[data-task-detail-content]").wait_for(state="visible")
        detail.locator("[data-task-edit-start]").click()
        detail.locator("[data-task-edit-form]").wait_for(state="visible")
        detail.locator("[data-task-edit-title]").fill("Своё изменение после промежуточного")
        board_gets.clear()
        with page.expect_response(
            lambda response: (
                response.request.method == "PATCH"
                and response.url.endswith(f"/api/v1/tasks/{workspace.task_edit_id}")
            )
        ) as response_info:
            detail.locator("[data-task-edit-submit]").click()
        assert response_info.value.status == 200
        detail.locator("[data-task-edit-form]").wait_for(state="hidden")
        support.wait_card_title(page, workspace.task_edit_id, "Своё изменение после промежуточного")
        support.wait_card_title(page, workspace.task_move_id, "Промежуточное чужое изменение")
        page.wait_for_function(
            """() => Array.from(document.querySelectorAll('.task-card-title')).some(
                el => el.textContent === 'Промежуточное чужое изменение'
            )"""
        )
        assert len(board_gets) >= 1, board_gets
        page.keyboard.press("Escape")
        detail.wait_for(state="hidden")
    finally:
        context.close()


def test_reconnect_after_server_restart_restores_missed_change(
    browser,
    workspace: support.Workspace,
    live_server,
    browser_database_url: str,
) -> None:
    context = support.make_context(browser)
    server_restarted = False
    try:
        page = context.new_page()
        support.open_project(page, workspace, workspace.owner_email)
        live_server.stop()
        page.wait_for_function(
            """() => document.body.dataset.realtimeState === 'disconnected'
                || document.body.dataset.realtimeState === 'connecting'""",
            timeout=8000,
        )
        status = page.locator("[data-sync-status]")
        status.wait_for(state="visible", timeout=8000)
        assert "Связь с сервером потеряна" in status.inner_text()

        # Simulate a committed change that happened while notifications were missed.
        with psycopg.connect(support.psycopg_dsn(browser_database_url)) as conn:
            version = conn.execute(
                "SELECT version FROM boards WHERE id = %s", (workspace.board_id,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE tasks SET title = %s, version = version + 1, "
                "updated_at = now() WHERE id = %s",
                ("Пропущенное изменение", workspace.task_move_id),
            )
            conn.execute(
                "UPDATE boards SET version = %s, updated_at = now() WHERE id = %s",
                (version + 1, workspace.board_id),
            )
            conn.commit()

        live_server.start()
        server_restarted = True
        page.wait_for_function(
            "() => document.body.dataset.realtimeState === 'connected'", timeout=15000
        )
        support.wait_card_title(
            page, workspace.task_move_id, "Пропущенное изменение", timeout=12000
        )
        page.wait_for_function(
            """() => {
                const status = document.querySelector('[data-sync-status]');
                return status && (status.hidden || status.textContent.includes('Данные обновлены'));
            }""",
            timeout=8000,
        )
    finally:
        if not server_restarted:
            live_server.start()
        context.close()


def test_role_change_access_revocation_and_logout_in_other_tab(
    browser, workspace: support.Workspace
) -> None:
    employee_context = support.make_context(browser)
    manager_context = support.make_context(browser)
    try:
        employee_page = employee_context.new_page()
        support.open_project(employee_page, workspace, workspace.employee_email)
        assert employee_page.locator(".task-card [data-drag-handle]").count() == 1
        assert employee_page.locator(".project-bar-actions [data-open-create-task]").count() == 0

        with support.api_session(workspace.base_url, workspace.owner_email) as (client, _csrf):
            page = client.get(f"/companies/{workspace.company_id}?section=members")
            assert page.status_code == 200
            csrf = support.csrf_from_html(page.text)
            changed = client.post(
                f"/companies/{workspace.company_id}/members/{workspace.employee_member_id}/role",
                data={"csrf_token": csrf, "role_id": workspace.viewer_role_id},
            )
            assert changed.status_code == 303, changed.text
        employee_page.wait_for_function(
            "() => document.querySelectorAll('.task-card [data-drag-handle]').length === 0",
            timeout=8000,
        )
        first_card = employee_page.locator(".task-card").first
        first_card.locator("[data-card-menu-toggle]").click()
        menu = employee_page.locator("[data-shared-card-menu]")
        menu.wait_for(state="visible")
        assert menu.locator(".menu-item:visible").all_inner_texts() == ["Открыть"]
        employee_page.keyboard.press("Escape")
        menu.wait_for(state="hidden")

        with support.api_session(workspace.base_url, workspace.owner_email) as (client, _csrf):
            member_page = client.get(f"/companies/{workspace.company_id}?section=members")
            csrf = support.csrf_from_html(member_page.text)
            removed = client.post(
                f"/companies/{workspace.company_id}/members/{workspace.employee_member_id}/remove",
                data={"csrf_token": csrf},
            )
            assert removed.status_code == 303, removed.text
        employee_page.wait_for_selector(".board-access-lost", timeout=8000)
        assert "Доступ к проекту закрыт" in employee_page.locator(".board-access-lost").inner_text()
        assert employee_page.locator(".task-card").count() == 0
        assert (
            employee_page.locator("[data-project-title]").inner_text() == "Доступ к проекту закрыт"
        )
        employee_page.wait_for_timeout(1200)
        assert employee_page.locator(".board-access-lost").count() == 1
        assert employee_page.evaluate("() => document.body.dataset.realtimeState") == "stopped"

        # Logout in a second tab of the same browser context revokes the shared session.
        manager_page = manager_context.new_page()
        support.open_project(manager_page, workspace, workspace.manager_email)
        second_tab = manager_context.new_page()
        support.open_project(second_tab, workspace)
        second_tab.locator("[data-user-menu-trigger]").click()
        second_tab.locator(".sidebar-logout").wait_for(state="visible")
        second_tab.locator(".sidebar-logout").click()
        second_tab.wait_for_url("**/login")
        manager_page.wait_for_url("**/login", timeout=8000)
    finally:
        employee_context.close()
        manager_context.close()
