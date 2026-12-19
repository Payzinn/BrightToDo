import uuid

from tests import project_support as support


def test_task_lifecycle_assign_history_and_validation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf)
            employee, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
                "Сотрудник",
            )
            viewer, viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "viewer@example.com",
                "viewer",
                "Наблюдатель",
            )
            project = await support._create_project(client, csrf, company_id, "Задачи")
            project_id = uuid.UUID(project["id"])
            board_data = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board_data["columns"][0]["id"])
            done_id = uuid.UUID(board_data["columns"][3]["id"])

            created = await support._create_task(
                client,
                csrf,
                project_id,
                "  Подготовить отчёт  ",
                description="Текст задачи",
                column_id=str(todo_id),
                priority="high",
                due_date="2026-12-31",
            )
            assert created.status_code == 201
            created_payload = created.json()
            task_id = uuid.UUID(created_payload["id"])
            assert created_payload["title"] == "Подготовить отчёт"
            assert created_payload["creator_id"] == str(owner.id)
            assert created_payload["position"] == 0
            assert created_payload["version"] == 1
            assert created_payload["priority"] == "high"
            assert created_payload["due_date"] == "2026-12-31"
            assert created_payload["completed_at"] is None
            assert created_payload["board_version"] == 2

            # Запрещённые поля отклоняются.
            spoof = await client.post(
                f"/api/v1/projects/{project_id}/tasks",
                headers=support._headers(csrf),
                json={
                    "title": "Подмена",
                    "column_id": str(todo_id),
                    "creator_id": str(viewer.id),
                    "version": 100,
                },
            )
            assert spoof.status_code == 422
            empty_title = await support._create_task(
                client,
                csrf,
                project_id,
                "   ",
                column_id=str(todo_id),
            )
            assert empty_title.status_code == 422
            long_description = await support._create_task(
                client,
                csrf,
                project_id,
                "Длинное описание",
                description="О" * 10001,
                column_id=str(todo_id),
            )
            assert long_description.status_code == 422

            fetched = await client.get(f"/api/v1/tasks/{task_id}")
            assert fetched.status_code == 200
            assert fetched.json()["description"] == "Текст задачи"
            assert fetched.json()["board_version"] == 2

            updated = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=support._headers(csrf),
                json={
                    "title": "Новое название",
                    "description": None,
                    "priority": "urgent",
                    "due_date": None,
                    "expected_task_version": 1,
                },
            )
            assert updated.status_code == 200
            assert updated.json()["title"] == "Новое название"
            assert updated.json()["description"] is None
            assert updated.json()["priority"] == "urgent"
            assert updated.json()["due_date"] is None
            assert updated.json()["version"] == 2
            assert updated.json()["board_version"] == 3

            stale = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=support._headers(csrf),
                json={"title": "Устаревшее", "expected_task_version": 1},
            )
            assert stale.status_code == 409
            assert stale.json()["task_version"] == 2
            assert stale.json()["board_version"] == 3
            no_op = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=support._headers(csrf),
                json={
                    "title": "Новое название",
                    "expected_task_version": 2,
                },
            )
            assert no_op.status_code == 200
            assert no_op.json()["version"] == 2
            assert no_op.json()["board_version"] == 3
            forbidden_patch = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 2,
                },
            )
            assert forbidden_patch.status_code == 422

            assigned = await client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 2,
                },
            )
            assert assigned.status_code == 200
            assert assigned.json()["assignee_member_id"] == str(employee_member.id)
            assert assigned.json()["version"] == 3
            assert assigned.json()["board_version"] == 4

            unassigned = await client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=support._headers(csrf),
                json={"assignee_member_id": None, "expected_task_version": 3},
            )
            assert unassigned.status_code == 200
            assert unassigned.json()["assignee_member_id"] is None
            assert unassigned.json()["version"] == 4

            # Назначение участника другой компании и без права task.view запрещено.
            other_company = await support._create_company(client, csrf, "Другая")
            other_user, other_member = await support._add_company_member(
                project_database,
                other_company,
                "other@example.com",
                "viewer",
            )
            foreign_assign = await client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(other_member.id),
                    "expected_task_version": 4,
                },
            )
            assert foreign_assign.status_code == 404
            assert other_user
            no_task_view_role = await support._create_custom_company_role(
                project_database,
                company_id,
                "Без просмотра задач",
                ["company.view", "project.view"],
            )
            _, no_view_member = await support._add_company_member_with_role(
                project_database,
                company_id,
                "noview@example.com",
                no_task_view_role,
            )
            invalid_assignee = await client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(no_view_member.id),
                    "expected_task_version": 4,
                },
            )
            assert invalid_assignee.status_code == 400
            assert viewer_member.id

            archived = await client.post(
                f"/api/v1/tasks/{task_id}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 4},
            )
            assert archived.status_code == 200
            assert archived.json()["archived_at"] is not None
            assert archived.json()["version"] == 5
            board_after_archive = await support._get_board(client, project_id)
            assert board_after_archive["columns"][0]["tasks"] == []
            restored = await client.post(
                f"/api/v1/tasks/{task_id}/restore",
                headers=support._headers(csrf),
                json={"expected_task_version": 5},
            )
            assert restored.status_code == 200
            assert restored.json()["archived_at"] is None
            assert restored.json()["position"] == 0
            assert restored.json()["version"] == 6

            history = await client.get(f"/api/v1/tasks/{task_id}/history")
            assert history.status_code == 200
            event_types = [item["event_type"] for item in history.json()["items"]]
            assert "created" in event_types
            assert "updated" in event_types
            assert "assignee_changed" in event_types
            assert "archived" in event_types
            assert "restored" in event_types
            updated_event = next(
                item for item in history.json()["items"] if item["event_type"] == "updated"
            )
            assert set(updated_event["changes"]) == {
                "title",
                "description",
                "priority",
                "due_date",
            }
            page = await client.get(f"/api/v1/tasks/{task_id}/history?limit=2&offset=0")
            assert page.status_code == 200
            assert len(page.json()["items"]) == 2
            assert page.json()["total"] >= 5

            no_confirm = await client.delete(
                f"/api/v1/tasks/{task_id}?expected_task_version=6",
                headers=support._headers(csrf),
            )
            assert no_confirm.status_code == 400
            deleted = await support._delete_json(
                client,
                f"/api/v1/tasks/{task_id}",
                csrf,
                {"confirm": True, "expected_task_version": 6},
            )
            assert deleted.status_code == 204
            assert (await client.get(f"/api/v1/tasks/{task_id}")).status_code == 404
            assert await support._events(project_database, task_id) == []
            assert done_id

        # Проверяем, что в завершённой колонке при создании ставится completed_at.
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            completed_task = await support._create_task(
                client,
                csrf,
                project_id,
                "Сразу завершена",
                column_id=str(done_id),
            )
            assert completed_task.status_code == 201
            assert completed_task.json()["completed_at"] is not None

    run_async(scenario())


def test_task_move_positions_completion_and_conflicts(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf)
            project = await support._create_project(client, csrf, company_id, "Перемещение")
            project_id = uuid.UUID(project["id"])
            board_data = await support._get_board(client, project_id)
            board_id = uuid.UUID(board_data["id"])
            columns = board_data["columns"]
            todo_id = uuid.UUID(columns[0]["id"])
            progress_id = uuid.UUID(columns[1]["id"])
            review_id = uuid.UUID(columns[2]["id"])
            done_id = uuid.UUID(columns[3]["id"])
            create_a = await support._create_task(
                client, csrf, project_id, "A", column_id=str(todo_id)
            )
            create_b = await support._create_task(
                client, csrf, project_id, "B", column_id=str(todo_id)
            )
            create_c = await support._create_task(
                client, csrf, project_id, "C", column_id=str(todo_id)
            )
            assert create_a.status_code == create_b.status_code == create_c.status_code == 201
            a = create_a.json()
            b = create_b.json()
            create_c.json()
            task_a_id = uuid.UUID(a["id"])
            board = await support._get_board(client, project_id)
            initial_board_version = board["version"]

            # A -> конец колонки "В работе" (в пустую колонку).
            move_a = await support._move_task(
                client,
                csrf,
                task_a_id,
                column_id=progress_id,
                position=0,
                task_version=a["version"],
                board_version=initial_board_version,
            )
            assert move_a.status_code == 200
            move_payload = move_a.json()
            assert move_payload["column_id"] == str(progress_id)
            assert move_payload["position"] == 0
            assert move_payload["board_version"] == initial_board_version + 1
            assert move_payload["task_version"] == a["version"] + 1

            board = await support._get_board(client, project_id)
            assert [task["title"] for task in board["columns"][0]["tasks"]] == ["B", "C"]
            assert [task["position"] for task in board["columns"][0]["tasks"]] == [0, 1]
            assert [task["title"] for task in board["columns"][1]["tasks"]] == ["A"]

            # Внутри одной колонки: B -> конец (позиция 1).
            task_b_view = next(
                task for task in board["columns"][0]["tasks"] if task["id"] == b["id"]
            )
            move_b = await support._move_task(
                client,
                csrf,
                uuid.UUID(b["id"]),
                column_id=todo_id,
                position=1,
                task_version=task_b_view["version"],
                board_version=move_payload["board_version"],
            )
            assert move_b.status_code == 200
            board = await support._get_board(client, project_id)
            assert [task["title"] for task in board["columns"][0]["tasks"]] == ["C", "B"]
            assert [task["position"] for task in board["columns"][0]["tasks"]] == [0, 1]

            # Перемещение в начало целевой колонки и в завершённую колонку.
            task_c = board["columns"][0]["tasks"][0]
            move_c_to_progress = await support._move_task(
                client,
                csrf,
                uuid.UUID(task_c["id"]),
                column_id=progress_id,
                position=0,
                task_version=task_c["version"],
                board_version=board["version"],
            )
            assert move_c_to_progress.status_code == 200
            board = await support._get_board(client, project_id)
            assert [task["title"] for task in board["columns"][1]["tasks"]] == ["C", "A"]
            assert [task["position"] for task in board["columns"][1]["tasks"]] == [0, 1]

            task_c_progress = board["columns"][1]["tasks"][0]
            move_c_done = await support._move_task(
                client,
                csrf,
                uuid.UUID(task_c_progress["id"]),
                column_id=done_id,
                position=0,
                task_version=task_c_progress["version"],
                board_version=board["version"],
            )
            assert move_c_done.status_code == 200
            assert move_c_done.json()["completed_at"] is not None
            completed_at_c = move_c_done.json()["completed_at"]
            board = await support._get_board(client, project_id)
            task_c_done = board["columns"][3]["tasks"][0]
            assert task_c_done["completed_at"] == completed_at_c

            # Перемещение между двумя завершёнными колонками сохраняет completed_at.
            completed_column = await client.post(
                f"/api/v1/boards/{board_id}/columns",
                headers=support._headers(csrf),
                json={
                    "name": "Выпущено",
                    "is_completed": True,
                    "expected_board_version": board["version"],
                },
            )
            assert completed_column.status_code == 201
            extra_done_id = uuid.UUID(completed_column.json()["id"])
            move_c_extra_done = await support._move_task(
                client,
                csrf,
                uuid.UUID(task_c_done["id"]),
                column_id=extra_done_id,
                position=0,
                task_version=task_c_done["version"],
                board_version=completed_column.json()["board_version"],
            )
            assert move_c_extra_done.status_code == 200
            assert move_c_extra_done.json()["completed_at"] == completed_at_c

            board = await support._get_board(client, project_id)
            task_c_extra = board["columns"][4]["tasks"][0]
            # Возврат в незавершённую колонку очищает completed_at.
            move_c_back = await support._move_task(
                client,
                csrf,
                uuid.UUID(task_c_extra["id"]),
                column_id=todo_id,
                position=0,
                task_version=task_c_extra["version"],
                board_version=board["version"],
            )
            assert move_c_back.status_code == 200
            assert move_c_back.json()["completed_at"] is None

            # Устаревшие версии и неверная позиция.
            board = await support._get_board(client, project_id)
            task_a_view = next(
                task
                for column in board["columns"]
                for task in column["tasks"]
                if task["title"] == "A"
            )
            stale_board = await support._move_task(
                client,
                csrf,
                uuid.UUID(task_a_view["id"]),
                column_id=review_id,
                position=0,
                task_version=task_a_view["version"],
                board_version=board["version"] + 99,
            )
            assert stale_board.status_code == 409
            assert stale_board.json()["board_version"] == board["version"]
            stale_task = await support._move_task(
                client,
                csrf,
                uuid.UUID(task_a_view["id"]),
                column_id=review_id,
                position=0,
                task_version=task_a_view["version"] + 10,
                board_version=board["version"],
            )
            assert stale_task.status_code == 409
            assert stale_task.json()["task_version"] == task_a_view["version"]
            invalid_position = await support._move_task(
                client,
                csrf,
                uuid.UUID(task_a_view["id"]),
                column_id=review_id,
                position=5,
                task_version=task_a_view["version"],
                board_version=board["version"],
            )
            assert invalid_position.status_code == 422
            board_after_errors = await support._get_board(client, project_id)
            assert board_after_errors["version"] == board["version"]

            # Перемещение в колонку другой доски запрещено.
            other_project = await support._create_project(client, csrf, company_id, "Другая доска")
            other_board = await support._get_board(client, uuid.UUID(other_project["id"]))
            other_column_id = uuid.UUID(other_board["columns"][0]["id"])
            cross_board = await support._move_task(
                client,
                csrf,
                uuid.UUID(task_a_view["id"]),
                column_id=other_column_id,
                position=0,
                task_version=task_a_view["version"],
                board_version=board["version"],
            )
            assert cross_board.status_code == 404

            # Перемещение без изменения позиции не создаёт событие и не меняет версии.
            board = await support._get_board(client, project_id)
            task_a_progress = next(
                task
                for column in board["columns"]
                for task in column["tasks"]
                if task["title"] == "A"
            )
            events_before = len(
                await support._events(project_database, uuid.UUID(task_a_progress["id"]))
            )
            no_op = await support._move_task(
                client,
                csrf,
                uuid.UUID(task_a_progress["id"]),
                column_id=progress_id,
                position=0,
                task_version=task_a_progress["version"],
                board_version=board["version"],
            )
            assert no_op.status_code == 200
            assert no_op.json()["board_version"] == board["version"]
            assert no_op.json()["task_version"] == task_a_progress["version"]
            assert (
                len(await support._events(project_database, uuid.UUID(task_a_progress["id"])))
                == events_before
            )

            # Позиции активных карточек каждой колонки остаются уникальными и непрерывными.
            for column in board["columns"]:
                positions = [task["position"] for task in column["tasks"]]
                assert positions == list(range(len(positions)))

    run_async(scenario())
