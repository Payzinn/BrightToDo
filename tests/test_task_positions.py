import asyncio
import uuid

from app.modules.boards.models import BoardColumn
from app.modules.tasks.models import Task
from tests import project_support as support

MAX_DB_INTEGER = 2_147_483_647


def test_positions_large_values_no_overflow_and_archived_integrity(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "positions-large@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Большие позиции")
            project = await support._create_project(client, csrf, company_id, "Проект позиций")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            board_id = uuid.UUID(board["id"])
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            done_id = uuid.UUID(board["columns"][3]["id"])

            responses = {}
            for title, column_id in (
                ("todo-a", todo_id),
                ("todo-b", todo_id),
                ("archived", todo_id),
            ):
                response = await support._create_task(
                    client, csrf, project_id, title, column_id=str(column_id)
                )
                assert response.status_code == 201
                responses[title] = response.json()
            archived_id = uuid.UUID(responses["archived"]["id"])
            archived = await client.post(
                f"/api/v1/tasks/{archived_id}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 1},
            )
            assert archived.status_code == 200
            for title in ("progress-a", "progress-b"):
                response = await support._create_task(
                    client, csrf, project_id, title, column_id=str(progress_id)
                )
                assert response.status_code == 201
                responses[title] = response.json()
            todo_a_id = uuid.UUID(responses["todo-a"]["id"])
            todo_b_id = uuid.UUID(responses["todo-b"]["id"])
            progress_a_id = uuid.UUID(responses["progress-a"]["id"])
            progress_b_id = uuid.UUID(responses["progress-b"]["id"])

            async with support._db_session(project_database) as db:
                for task_id, position in (
                    (todo_a_id, MAX_DB_INTEGER - 1),
                    (todo_b_id, MAX_DB_INTEGER),
                    (archived_id, MAX_DB_INTEGER),
                    (progress_a_id, MAX_DB_INTEGER - 1),
                    (progress_b_id, MAX_DB_INTEGER),
                ):
                    task_row = await db.get(Task, task_id)
                    assert task_row is not None
                    task_row.position = position
                await db.commit()

            board = await support._get_board(client, project_id)
            initial_board_version = board["version"]
            assert [task["title"] for task in board["columns"][0]["tasks"]] == ["todo-a", "todo-b"]
            assert [task["position"] for task in board["columns"][0]["tasks"]] == [
                MAX_DB_INTEGER - 1,
                MAX_DB_INTEGER,
            ]
            archived_row = await support._task_row(project_database, archived_id)
            assert archived_row is not None
            assert archived_row.position == MAX_DB_INTEGER
            assert archived_row.version == 2

            moved_within = await support._move_task(
                client,
                csrf,
                todo_a_id,
                column_id=todo_id,
                position=1,
                task_version=1,
                board_version=initial_board_version,
            )
            assert moved_within.status_code == 200
            assert moved_within.json()["position"] == 1
            assert moved_within.json()["task_version"] == 2
            assert moved_within.json()["board_version"] == initial_board_version + 1
            todo_a_row = await support._task_row(project_database, todo_a_id)
            todo_b_row = await support._task_row(project_database, todo_b_id)
            assert todo_a_row is not None and todo_b_row is not None
            assert todo_a_row.position == 1 and todo_a_row.version == 2
            assert todo_b_row.position == 0 and todo_b_row.version == 2
            archived_after = await support._task_row(project_database, archived_id)
            assert archived_after is not None
            assert archived_after.position == MAX_DB_INTEGER
            assert archived_after.version == 2
            assert archived_after.archived_at is not None
            archived_events = await support._events(project_database, archived_id)
            assert [event.event_type for event in archived_events] == ["created", "archived"]

            board = await support._get_board(client, project_id)
            moved_cross = await support._move_task(
                client,
                csrf,
                progress_a_id,
                column_id=todo_id,
                position=1,
                task_version=1,
                board_version=board["version"],
            )
            assert moved_cross.status_code == 200
            assert moved_cross.json()["position"] == 1
            assert moved_cross.json()["task_version"] == 2
            board = await support._get_board(client, project_id)
            assert [task["title"] for task in board["columns"][0]["tasks"]] == [
                "todo-b",
                "progress-a",
                "todo-a",
            ]
            assert [task["position"] for task in board["columns"][0]["tasks"]] == [0, 1, 2]
            assert [task["title"] for task in board["columns"][1]["tasks"]] == ["progress-b"]
            assert [task["position"] for task in board["columns"][1]["tasks"]] == [0]
            task_versions = {}
            for task_id in (todo_a_id, todo_b_id, progress_a_id, progress_b_id):
                task_row = await support._task_row(project_database, task_id)
                assert task_row is not None
                task_versions[task_id] = task_row.version
            assert task_versions[todo_a_id] == 3
            assert task_versions[todo_b_id] == 2
            assert task_versions[progress_a_id] == 2
            assert task_versions[progress_b_id] == 2

            async with support._db_session(project_database) as db:
                columns = list(
                    (
                        await db.execute(
                            BoardColumn.__table__.select()
                            .where(BoardColumn.board_id == board_id)
                            .order_by(BoardColumn.position)
                        )
                    ).all()
                )
                large_positions = [
                    0,
                    MAX_DB_INTEGER - 2,
                    MAX_DB_INTEGER - 1,
                    MAX_DB_INTEGER,
                ]
                for column_row, position in zip(columns, large_positions, strict=True):
                    column_obj = await db.get(BoardColumn, column_row.id)
                    assert column_obj is not None
                    column_obj.position = position
                await db.commit()

            board = await support._get_board(client, project_id)
            assert board["version"] == 9
            assert board["columns"][3]["id"] == str(done_id)
            moved_column = await client.post(
                f"/api/v1/columns/{done_id}/move",
                headers=support._headers(csrf),
                json={"position": 0, "expected_board_version": board["version"]},
            )
            assert moved_column.status_code == 200
            assert moved_column.json()["position"] == 0
            assert moved_column.json()["board_version"] == board["version"] + 1
            board_after_column_move = await support._get_board(client, project_id)
            assert [column["name"] for column in board_after_column_move["columns"]] == [
                "Готово",
                "Нужно сделать",
                "В работе",
                "На проверке",
            ]
            assert [column["position"] for column in board_after_column_move["columns"]] == [
                0,
                1,
                2,
                3,
            ]

    run_async(scenario())


def test_move_affects_only_necessary_ranges_and_noop(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "positions-range@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Диапазоны позиций")
            project = await support._create_project(client, csrf, company_id, "Проект диапазонов")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            review_id = uuid.UUID(board["columns"][2]["id"])
            task_ids: dict[str, uuid.UUID] = {}
            for title in ("A", "B", "C", "D", "E", "F", "G", "H"):
                response = await support._create_task(
                    client, csrf, project_id, title, column_id=str(todo_id)
                )
                assert response.status_code == 201
                task_ids[title] = uuid.UUID(response.json()["id"])
            board = await support._get_board(client, project_id)

            async def task_state() -> dict[str, tuple[int, int, int]]:
                state = {}
                for title, task_id in task_ids.items():
                    row = await support._task_row(project_database, task_id)
                    assert row is not None
                    state[title] = (row.position, row.version, row.column_id.int)
                return state

            async def move(title: str, column_id: uuid.UUID, position: int) -> dict:
                nonlocal board
                current = next(
                    task
                    for column in board["columns"]
                    for task in column["tasks"]
                    if task["id"] == str(task_ids[title])
                )
                response = await support._move_task(
                    client,
                    csrf,
                    task_ids[title],
                    column_id=column_id,
                    position=position,
                    task_version=current["version"],
                    board_version=board["version"],
                )
                assert response.status_code == 200, response.text
                board = await support._get_board(client, project_id)
                return response.json()

            before = await task_state()
            moved = await move("F", todo_id, 6)
            after = await task_state()
            assert moved["position"] == 6
            for title in ("A", "B", "C", "D", "E", "H"):
                assert after[title][:2] == before[title][:2]
                assert after[title][0] == before[title][0]
            assert after["F"][0] == 6 and after["F"][1] == before["F"][1] + 1
            assert after["G"][0] == 5 and after["G"][1] == before["G"][1] + 1
            assert [
                len(
                    [
                        event
                        for event in await support._events(project_database, task_ids[title])
                        if event.event_type == "moved"
                    ]
                )
                for title in ("A", "B", "C", "D", "E", "F", "G", "H")
            ] == [0, 0, 0, 0, 0, 1, 0, 0]

            before = await task_state()
            await move("F", todo_id, 2)
            after = await task_state()
            for title in ("A", "B", "H"):
                assert after[title][:2] == before[title][:2]
            for title in ("C", "D", "E", "G"):
                assert after[title][0] == before[title][0] + 1
                assert after[title][1] == before[title][1] + 1
            assert after["F"][0] == 2 and after["F"][1] == before["F"][1] + 1
            assert (
                next(
                    task
                    for column in board["columns"]
                    for task in column["tasks"]
                    if task["id"] == str(task_ids["F"])
                )["position"]
                == 2
            )

            for title in ("P0", "P1", "P2", "P3"):
                response = await support._create_task(
                    client, csrf, project_id, title, column_id=str(progress_id)
                )
                assert response.status_code == 201
                task_ids[title] = uuid.UUID(response.json()["id"])
            board = await support._get_board(client, project_id)
            before = await task_state()
            moved_cross = await move("C", progress_id, 2)
            after = await task_state()
            assert moved_cross["column_id"] == str(progress_id)
            for title in ("A", "B", "F", "P0", "P1"):
                assert after[title] == before[title]
            for title in ("D", "E", "G", "H"):
                assert after[title][0] == before[title][0] - 1
                assert after[title][1] == before[title][1] + 1
            for title in ("P2", "P3"):
                assert after[title][0] == before[title][0] + 1
                assert after[title][1] == before[title][1] + 1
            assert after["C"][0] == 2 and after["C"][2] == progress_id.int
            assert after["C"][1] == before["C"][1] + 1
            assert [task["title"] for task in board["columns"][0]["tasks"]] == [
                "A",
                "B",
                "F",
                "D",
                "E",
                "G",
                "H",
            ]
            assert [task["title"] for task in board["columns"][1]["tasks"]] == [
                "P0",
                "P1",
                "C",
                "P2",
                "P3",
            ]

            before = await task_state()
            board_before_empty_move = board["version"]
            await move("E", review_id, 0)
            after = await task_state()
            for title in ("A", "B", "F", "D"):
                assert after[title] == before[title]
            for title in ("G", "H"):
                assert after[title][0] == before[title][0] - 1
                assert after[title][1] == before[title][1] + 1
            assert after["E"][0] == 0 and after["E"][2] == review_id.int
            assert board["version"] == board_before_empty_move + 1

            before = await task_state()
            events_before = {
                title: len(await support._events(project_database, task_ids[title]))
                for title in ("A", "B", "F", "D", "G", "H", "E")
            }
            board_version_before_noop = board["version"]
            no_op = await move("F", todo_id, 2)
            assert no_op["position"] == 2
            assert no_op["task_version"] == before["F"][1]
            assert no_op["board_version"] == board_version_before_noop
            assert await task_state() == before
            assert board["version"] == board_version_before_noop
            for title in ("A", "B", "F", "D", "G", "H", "E"):
                assert (
                    len(await support._events(project_database, task_ids[title]))
                    == events_before[title]
                )

    run_async(scenario())


def test_archive_restore_delete_integrity_and_completed_toggle_with_archived(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "positions-compact@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Целостность позиций")
            project = await support._create_project(client, csrf, company_id, "Проект целостности")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            review_id = uuid.UUID(board["columns"][2]["id"])
            tasks: dict[str, uuid.UUID] = {}
            for title in ("A", "B", "C", "D"):
                response = await support._create_task(
                    client, csrf, project_id, title, column_id=str(todo_id)
                )
                assert response.status_code == 201
                tasks[title] = uuid.UUID(response.json()["id"])
            board = await support._get_board(client, project_id)

            archived = await client.post(
                f"/api/v1/tasks/{tasks['B']}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 1},
            )
            assert archived.status_code == 200
            archived_b = archived.json()
            assert archived_b["position"] == 1
            assert archived_b["version"] == 2
            board = await support._get_board(client, project_id)
            assert [(task["title"], task["position"]) for task in board["columns"][0]["tasks"]] == [
                ("A", 0),
                ("C", 1),
                ("D", 2),
            ]
            for title, expected_version in (("A", 1), ("C", 2), ("D", 2)):
                row = await support._task_row(project_database, tasks[title])
                assert row is not None
                assert row.version == expected_version

            restored = await client.post(
                f"/api/v1/tasks/{tasks['B']}/restore",
                headers=support._headers(csrf),
                json={"expected_task_version": 2},
            )
            assert restored.status_code == 200
            assert restored.json()["position"] == 3
            assert restored.json()["version"] == 3
            assert restored.json()["archived_at"] is None
            board = await support._get_board(client, project_id)
            assert [(task["title"], task["position"]) for task in board["columns"][0]["tasks"]] == [
                ("A", 0),
                ("C", 1),
                ("D", 2),
                ("B", 3),
            ]

            deleted = await client.delete(
                f"/api/v1/tasks/{tasks['C']}?expected_task_version=2&confirm=true",
                headers=support._headers(csrf),
            )
            assert deleted.status_code == 204
            board = await support._get_board(client, project_id)
            assert [(task["title"], task["position"]) for task in board["columns"][0]["tasks"]] == [
                ("A", 0),
                ("D", 1),
                ("B", 2),
            ]
            d_row = await support._task_row(project_database, tasks["D"])
            b_row = await support._task_row(project_database, tasks["B"])
            a_row = await support._task_row(project_database, tasks["A"])
            assert d_row is not None and d_row.version == 3
            assert b_row is not None and b_row.version == 4
            assert a_row is not None and a_row.version == 1
            assert await support._task_row(project_database, tasks["C"]) is None
            assert await support._events(project_database, tasks["C"]) == []

            active_complete = await support._create_task(
                client, csrf, project_id, "E-active", column_id=str(review_id)
            )
            archived_complete = await support._create_task(
                client, csrf, project_id, "F-archived", column_id=str(review_id)
            )
            assert active_complete.status_code == archived_complete.status_code == 201
            active_complete_id = uuid.UUID(active_complete.json()["id"])
            archived_complete_id = uuid.UUID(archived_complete.json()["id"])
            archive_f = await client.post(
                f"/api/v1/tasks/{archived_complete_id}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 1},
            )
            assert archive_f.status_code == 200
            assert archive_f.json()["version"] == 2
            board = await support._get_board(client, project_id)
            complete_column = await client.patch(
                f"/api/v1/columns/{review_id}",
                headers=support._headers(csrf),
                json={"is_completed": True, "expected_board_version": board["version"]},
            )
            assert complete_column.status_code == 200
            e_row = await support._task_row(project_database, active_complete_id)
            f_row = await support._task_row(project_database, archived_complete_id)
            assert e_row is not None and e_row.completed_at is not None
            assert e_row.version == 2 and e_row.position == 0
            assert f_row is not None and f_row.completed_at is not None
            assert f_row.version == 3 and f_row.position == 1
            assert f_row.archived_at is not None
            assert any(
                event.event_type == "completed"
                for event in await support._events(project_database, active_complete_id)
            )
            assert any(
                event.event_type == "completed"
                for event in await support._events(project_database, archived_complete_id)
            )
            reopened = await client.patch(
                f"/api/v1/columns/{review_id}",
                headers=support._headers(csrf),
                json={
                    "is_completed": False,
                    "expected_board_version": complete_column.json()["board_version"],
                },
            )
            assert reopened.status_code == 200
            e_row = await support._task_row(project_database, active_complete_id)
            f_row = await support._task_row(project_database, archived_complete_id)
            assert e_row is not None and e_row.completed_at is None and e_row.version == 3
            assert f_row is not None and f_row.completed_at is None and f_row.version == 4
            assert f_row.archived_at is not None
            assert any(
                event.event_type == "reopened"
                for event in await support._events(project_database, archived_complete_id)
            )

    run_async(scenario())


def test_concurrent_restore_and_move_after_column_reorder(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "positions-concurrent@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Восстановление")
            project = await support._create_project(
                client, csrf, company_id, "Проект восстановления"
            )
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            r1_response = await support._create_task(
                client, csrf, project_id, "R1", column_id=str(todo_id)
            )
            r2_response = await support._create_task(
                client, csrf, project_id, "R2", column_id=str(todo_id)
            )
            r1_id = uuid.UUID(r1_response.json()["id"])
            r2_id = uuid.UUID(r2_response.json()["id"])
            archive_r2 = await client.post(
                f"/api/v1/tasks/{r2_id}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 1},
            )
            archive_r1 = await client.post(
                f"/api/v1/tasks/{r1_id}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 1},
            )
            assert archive_r2.status_code == archive_r1.status_code == 200
            board = await support._get_board(client, project_id)
            assert board["columns"][0]["tasks"] == []
            board_version_before_restore = board["version"]

        async with support._client() as client_one, support._client() as client_two:
            csrf_one = await support._login_client(client_one, owner.email)
            csrf_two = await support._login_client(client_two, owner.email)
            restore_one, restore_two = await asyncio.gather(
                client_one.post(
                    f"/api/v1/tasks/{r1_id}/restore",
                    headers=support._headers(csrf_one),
                    json={"expected_task_version": 2},
                ),
                client_two.post(
                    f"/api/v1/tasks/{r2_id}/restore",
                    headers=support._headers(csrf_two),
                    json={"expected_task_version": 2},
                ),
            )
            assert [restore_one.status_code, restore_two.status_code] == [200, 200]
            async with support._client() as check_client:
                check_csrf = await support._login_client(check_client, owner.email)
                board = await support._get_board(check_client, project_id)
                restored_tasks = board["columns"][0]["tasks"]
                assert [task["title"] for task in restored_tasks] in (
                    ["R1", "R2"],
                    ["R2", "R1"],
                )
                assert [task["position"] for task in restored_tasks] == [0, 1]
                assert board["version"] == board_version_before_restore + 2
                for task_id in (r1_id, r2_id):
                    row = await support._task_row(project_database, task_id)
                    assert row is not None
                    assert row.version == 3
                    assert row.archived_at is None
                    events = await support._events(project_database, task_id)
                    assert any(event.event_type == "restored" for event in events)

                reorder_project = await support._create_project(
                    check_client, check_csrf, company_id, "Проект порядка колонок"
                )
                reorder_project_id = uuid.UUID(reorder_project["id"])
                reorder_board = await support._get_board(check_client, reorder_project_id)
                board_id = uuid.UUID(reorder_board["id"])
                todo_id = uuid.UUID(reorder_board["columns"][0]["id"])
                created_column = await check_client.post(
                    f"/api/v1/boards/{board_id}/columns",
                    headers=support._headers(check_csrf),
                    json={"name": "Промежуточная", "expected_board_version": 1},
                )
                assert created_column.status_code == 201
                new_column_id = uuid.UUID(created_column.json()["id"])
                moved_column = await check_client.post(
                    f"/api/v1/columns/{new_column_id}/move",
                    headers=support._headers(check_csrf),
                    json={"position": 1, "expected_board_version": 2},
                )
                assert moved_column.status_code == 200
                reorder_board = await support._get_board(check_client, reorder_project_id)
                assert [column["name"] for column in reorder_board["columns"]] == [
                    "Нужно сделать",
                    "Промежуточная",
                    "В работе",
                    "На проверке",
                    "Готово",
                ]
                moved_task = await support._create_task(
                    check_client,
                    check_csrf,
                    reorder_project_id,
                    "Задача после перестановки",
                    column_id=str(todo_id),
                )
                assert moved_task.status_code == 201
                task_id = uuid.UUID(moved_task.json()["id"])
                moved_after_reorder = await support._move_task(
                    check_client,
                    check_csrf,
                    task_id,
                    column_id=new_column_id,
                    position=0,
                    task_version=1,
                    board_version=moved_task.json()["board_version"],
                )
                assert moved_after_reorder.status_code == 200
                assert moved_after_reorder.json()["column_id"] == str(new_column_id)
                reorder_board = await support._get_board(check_client, reorder_project_id)
                assert [task["title"] for task in reorder_board["columns"][1]["tasks"]] == [
                    "Задача после перестановки"
                ]

    run_async(scenario())
