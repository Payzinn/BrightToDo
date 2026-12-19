import uuid

from tests import project_support as support


def test_optimistic_concurrency_missing_versions_api_and_forms(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Версии обязательны")
            project = await support._create_project(client, csrf, company_id, "Проект версий")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            board_id = uuid.UUID(board["id"])
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            created = await support._create_task(
                client,
                csrf,
                project_id,
                "Исходная задача",
                column_id=str(todo_id),
            )
            assert created.status_code == 201
            task_id = uuid.UUID(created.json()["id"])
            board = await support._get_board(client, project_id)
            assert board["version"] == 2
            task_events_before = len(await support._events(project_database, task_id))

            api_missing = [
                await client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers=support._headers(csrf),
                    json={"title": "Без версии"},
                ),
                await client.post(
                    f"/api/v1/tasks/{task_id}/assign",
                    headers=support._headers(csrf),
                    json={"assignee_member_id": None},
                ),
                await client.post(
                    f"/api/v1/tasks/{task_id}/archive",
                    headers=support._headers(csrf),
                ),
                await client.post(
                    f"/api/v1/tasks/{task_id}/restore",
                    headers=support._headers(csrf),
                ),
                await client.delete(
                    f"/api/v1/tasks/{task_id}",
                    headers=support._headers(csrf),
                ),
                await client.post(
                    f"/api/v1/tasks/{task_id}/move",
                    headers=support._headers(csrf),
                    json={
                        "target_column_id": str(progress_id),
                        "target_position": 0,
                        "expected_task_version": 1,
                    },
                ),
                await client.post(
                    f"/api/v1/boards/{board_id}/columns",
                    headers=support._headers(csrf),
                    json={"name": "Без версии"},
                ),
                await client.patch(
                    f"/api/v1/columns/{todo_id}",
                    headers=support._headers(csrf),
                    json={"name": "Без версии"},
                ),
                await client.post(
                    f"/api/v1/columns/{todo_id}/move",
                    headers=support._headers(csrf),
                    json={"position": 0},
                ),
                await client.delete(
                    f"/api/v1/columns/{progress_id}",
                    headers=support._headers(csrf),
                ),
            ]
            assert [response.status_code for response in api_missing] == [422] * len(api_missing)

            html_missing = [
                await client.post(
                    f"/tasks/{task_id}/edit",
                    data={
                        "csrf_token": csrf,
                        "title": "Без версии",
                        "description": "",
                        "priority": "normal",
                        "due_date": "",
                    },
                ),
                await client.post(
                    f"/tasks/{task_id}/assign",
                    data={"csrf_token": csrf, "assignee_member_id": ""},
                ),
                await client.post(
                    f"/tasks/{task_id}/move",
                    data={
                        "csrf_token": csrf,
                        "target_column_id": str(progress_id),
                        "target_position": "0",
                    },
                ),
                await client.post(
                    f"/tasks/{task_id}/archive",
                    data={"csrf_token": csrf},
                ),
                await client.post(
                    f"/tasks/{task_id}/restore",
                    data={"csrf_token": csrf},
                ),
                await client.post(
                    f"/tasks/{task_id}/delete",
                    data={"csrf_token": csrf, "confirm": "1"},
                ),
            ]
            assert [response.status_code for response in html_missing] == [400] * len(html_missing)

            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.title == "Исходная задача"
            assert task_row.version == 1
            assert task_row.position == 0
            assert task_row.column_id == todo_id
            assert task_row.assignee_member_id is None
            assert task_row.archived_at is None
            assert len(await support._events(project_database, task_id)) == task_events_before
            board_after = await support._get_board(client, project_id)
            assert board_after["version"] == 2
            assert [column["name"] for column in board_after["columns"]] == [
                "Нужно сделать",
                "В работе",
                "На проверке",
                "Готово",
            ]
            assert [column["position"] for column in board_after["columns"]] == [0, 1, 2, 3]
            assert len(board_after["columns"]) == 4

    run_async(scenario())


def test_stale_versions_conflicts_keep_state_and_report_details(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner-stale@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Версии конфликтов")
            project = await support._create_project(client, csrf, company_id, "Проект конфликтов")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            board_id = uuid.UUID(board["id"])
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            created = await support._create_task(
                client,
                csrf,
                project_id,
                "Задача без изменений",
                column_id=str(todo_id),
            )
            assert created.status_code == 201
            task_id = uuid.UUID(created.json()["id"])
            events_before = len(await support._events(project_database, task_id))
            board_before = await support._get_board(client, project_id)
            assert board_before["version"] == 2

            stale_patch = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=support._headers(csrf),
                json={"title": "Нельзя", "expected_task_version": 999},
            )
            assert stale_patch.status_code == 409
            assert stale_patch.json()["task_version"] == 1
            assert stale_patch.json()["board_version"] == 2
            assert stale_patch.json()["column_id"] == str(todo_id)
            assert stale_patch.json()["position"] == 0

            stale_assign = await client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=support._headers(csrf),
                json={"assignee_member_id": None, "expected_task_version": 999},
            )
            assert stale_assign.status_code == 409
            assert stale_assign.json()["task_version"] == 1
            assert stale_assign.json()["board_version"] == 2

            stale_archive = await client.post(
                f"/api/v1/tasks/{task_id}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 999},
            )
            assert stale_archive.status_code == 409
            assert stale_archive.json()["task_version"] == 1

            stale_restore = await client.post(
                f"/api/v1/tasks/{task_id}/restore",
                headers=support._headers(csrf),
                json={"expected_task_version": 999},
            )
            assert stale_restore.status_code == 409
            assert stale_restore.json()["task_version"] == 1

            stale_delete = await support._delete_json(
                client,
                f"/api/v1/tasks/{task_id}",
                csrf,
                {"confirm": True, "expected_task_version": 999},
            )
            assert stale_delete.status_code == 409
            assert stale_delete.json()["task_version"] == 1

            stale_board_move = await support._move_task(
                client,
                csrf,
                task_id,
                column_id=progress_id,
                position=0,
                task_version=1,
                board_version=999,
            )
            assert stale_board_move.status_code == 409
            assert stale_board_move.json()["board_version"] == 2
            assert stale_board_move.json()["task_version"] == 1

            stale_task_move = await support._move_task(
                client,
                csrf,
                task_id,
                column_id=progress_id,
                position=0,
                task_version=999,
                board_version=2,
            )
            assert stale_task_move.status_code == 409
            assert stale_task_move.json()["task_version"] == 1
            assert stale_task_move.json()["board_version"] == 2

            stale_column_create = await client.post(
                f"/api/v1/boards/{board_id}/columns",
                headers=support._headers(csrf),
                json={"name": "Нельзя", "expected_board_version": 1},
            )
            assert stale_column_create.status_code == 409
            assert stale_column_create.json()["board_version"] == 2

            stale_column_update = await client.patch(
                f"/api/v1/columns/{todo_id}",
                headers=support._headers(csrf),
                json={"name": "Нельзя", "expected_board_version": 1},
            )
            assert stale_column_update.status_code == 409
            assert stale_column_update.json()["board_version"] == 2
            assert stale_column_update.json()["column_id"] == str(todo_id)
            assert stale_column_update.json()["position"] == 0

            stale_column_move = await client.post(
                f"/api/v1/columns/{todo_id}/move",
                headers=support._headers(csrf),
                json={"position": 1, "expected_board_version": 1},
            )
            assert stale_column_move.status_code == 409
            assert stale_column_move.json()["board_version"] == 2
            assert stale_column_move.json()["column_id"] == str(todo_id)

            stale_column_delete = await client.delete(
                f"/api/v1/columns/{progress_id}?expected_board_version=1",
                headers=support._headers(csrf),
            )
            assert stale_column_delete.status_code == 409
            assert stale_column_delete.json()["board_version"] == 2
            assert stale_column_delete.json()["column_id"] == str(progress_id)
            assert stale_column_delete.json()["position"] == 1

            stale_html_edit = await client.post(
                f"/tasks/{task_id}/edit",
                data={
                    "csrf_token": csrf,
                    "title": "Нельзя",
                    "description": "",
                    "priority": "normal",
                    "due_date": "",
                    "expected_task_version": "999",
                },
            )
            assert stale_html_edit.status_code == 409
            stale_html_move = await client.post(
                f"/tasks/{task_id}/move",
                data={
                    "csrf_token": csrf,
                    "target_column_id": str(progress_id),
                    "target_position": "0",
                    "expected_task_version": "999",
                    "expected_board_version": str(board_before["version"]),
                },
            )
            assert stale_html_move.status_code == 409
            stale_html_delete = await client.post(
                f"/tasks/{task_id}/delete",
                data={
                    "csrf_token": csrf,
                    "confirm": "1",
                    "expected_task_version": "999",
                },
            )
            assert stale_html_delete.status_code == 409

            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.title == "Задача без изменений"
            assert task_row.version == 1
            assert task_row.position == 0
            assert task_row.column_id == todo_id
            assert task_row.assignee_member_id is None
            assert task_row.archived_at is None
            assert len(await support._events(project_database, task_id)) == events_before
            board_after = await support._get_board(client, project_id)
            assert board_after["version"] == 2
            assert [column["name"] for column in board_after["columns"]] == [
                "Нужно сделать",
                "В работе",
                "На проверке",
                "Готово",
            ]
            assert [column["position"] for column in board_after["columns"]] == [0, 1, 2, 3]

    run_async(scenario())
