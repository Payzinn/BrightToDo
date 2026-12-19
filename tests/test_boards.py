import uuid

from tests import project_support as support


def test_columns_lifecycle_and_completion_sync(project_database: str, run_async) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf)
            project = await support._create_project(client, csrf, company_id, "Колонки")
            project_id = uuid.UUID(project["id"])
            board_data = await support._get_board(client, project_id)
            board_id = uuid.UUID(board_data["id"])
            todo_id = uuid.UUID(board_data["columns"][0]["id"])
            done_id = uuid.UUID(board_data["columns"][3]["id"])
            task_response = await support._create_task(
                client,
                csrf,
                project_id,
                "Задача в колонке",
                column_id=str(todo_id),
            )
            assert task_response.status_code == 201
            task_id = uuid.UUID(task_response.json()["id"])

            created = await client.post(
                f"/api/v1/boards/{board_id}/columns",
                headers=support._headers(csrf),
                json={
                    "name": "  Ожидание  ",
                    "is_completed": False,
                    "expected_board_version": 2,
                },
            )
            assert created.status_code == 201
            new_column = created.json()
            assert new_column["name"] == "Ожидание"
            assert new_column["position"] == 4
            assert new_column["board_version"] == 3
            new_column_id = uuid.UUID(new_column["id"])

            renamed = await client.patch(
                f"/api/v1/columns/{new_column_id}",
                headers=support._headers(csrf),
                json={"name": "Пауза", "expected_board_version": 3},
            )
            assert renamed.status_code == 200
            assert renamed.json()["name"] == "Пауза"
            assert renamed.json()["board_version"] == 4

            moved_column = await client.post(
                f"/api/v1/columns/{new_column_id}/move",
                headers=support._headers(csrf),
                json={"position": 0, "expected_board_version": 4},
            )
            assert moved_column.status_code == 200
            assert moved_column.json()["position"] == 0
            assert moved_column.json()["board_version"] == 5
            board_after_move = await support._get_board(client, project_id)
            assert [column["name"] for column in board_after_move["columns"]] == [
                "Пауза",
                "Нужно сделать",
                "В работе",
                "На проверке",
                "Готово",
            ]
            assert [column["position"] for column in board_after_move["columns"]] == [
                0,
                1,
                2,
                3,
                4,
            ]

            nonempty_delete = await client.delete(
                f"/api/v1/columns/{todo_id}?expected_board_version=5",
                headers=support._headers(csrf),
            )
            assert nonempty_delete.status_code == 409
            empty_delete = await client.delete(
                f"/api/v1/columns/{new_column_id}?expected_board_version=5",
                headers=support._headers(csrf),
            )
            assert empty_delete.status_code == 204
            board_after_delete = await support._get_board(client, project_id)
            assert [column["position"] for column in board_after_delete["columns"]] == [
                0,
                1,
                2,
                3,
            ]

            # Синхронизация completed_at при изменении признака завершения.
            set_completed = await client.patch(
                f"/api/v1/columns/{todo_id}",
                headers=support._headers(csrf),
                json={"is_completed": True, "expected_board_version": 6},
            )
            assert set_completed.status_code == 200
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None and task_row.completed_at is not None
            completed_at_value = task_row.completed_at
            set_reopened = await client.patch(
                f"/api/v1/columns/{todo_id}",
                headers=support._headers(csrf),
                json={"is_completed": False, "expected_board_version": 7},
            )
            assert set_reopened.status_code == 200
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None and task_row.completed_at is None
            events = await support._events(project_database, task_id)
            assert any(event.event_type == "completed" for event in events)
            assert any(event.event_type == "reopened" for event in events)
            assert completed_at_value is not None
            assert done_id

    run_async(scenario())
