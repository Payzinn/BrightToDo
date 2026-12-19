import uuid
from datetime import UTC, datetime

from sqlalchemy import event, insert

from app.db.session import get_engine
from app.modules.tasks.models import Task
from tests import project_support as support


def test_move_and_board_sql_queries_and_affected_rows(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "performance@example.com")
        state = {
            "active": False,
            "sql": 0,
            "dml_rows": 0,
            "select_rows": 0,
        }

        def before(conn, cursor, statement, parameters, context, executemany):
            if state["active"]:
                state["sql"] += 1

        def after(conn, cursor, statement, parameters, context, executemany):
            if not state["active"]:
                return
            command_name = statement.lstrip().split(None, 1)[0].upper()
            rows = max(cursor.rowcount or 0, 0)
            if command_name in {"UPDATE", "INSERT", "DELETE"}:
                state["dml_rows"] += rows
            elif command_name in {"SELECT", "WITH"}:
                state["select_rows"] += rows

        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Производительность")
            sync_engine = get_engine().sync_engine
            event.listen(sync_engine, "before_cursor_execute", before)
            event.listen(sync_engine, "after_cursor_execute", after)

            async def create_board(name: str) -> tuple[uuid.UUID, dict]:
                project = await support._create_project(client, csrf, company_id, name)
                project_id = uuid.UUID(project["id"])
                board = await support._get_board(client, project_id)
                return project_id, board

            async def seed(board: dict, layout: dict[str, list[int]]) -> dict[str, list[dict]]:
                now = datetime.now(UTC)
                rows = []
                by_title: dict[str, list[dict]] = {}
                for column_id, titles in layout.items():
                    by_title[column_id] = []
                    for position, title in enumerate(titles):
                        task_id = uuid.uuid4()
                        rows.append(
                            {
                                "id": task_id,
                                "board_id": uuid.UUID(board["id"]),
                                "column_id": uuid.UUID(column_id),
                                "title": title,
                                "description": None,
                                "creator_id": owner.id,
                                "assignee_member_id": None,
                                "priority": "normal",
                                "due_date": None,
                                "position": position,
                                "version": 1,
                                "created_at": now,
                                "updated_at": now,
                                "completed_at": None,
                                "archived_at": None,
                            }
                        )
                        by_title[column_id].append(
                            {
                                "id": task_id,
                                "column_id": uuid.UUID(column_id),
                                "position": position,
                            }
                        )
                async with support._db_session(project_database) as db:
                    await db.execute(insert(Task), rows)
                    await db.commit()
                return by_title

            async def measure(awaitable) -> dict:
                state.update(sql=0, dml_rows=0, select_rows=0, active=True)
                try:
                    response = await awaitable
                finally:
                    state["active"] = False
                assert response.status_code == 200, response.text
                return {
                    "response": response,
                    "sql": state["sql"],
                    "dml_rows": state["dml_rows"],
                    "select_rows": state["select_rows"],
                }

            try:
                for n in (10, 100, 1000):
                    # 1. One-position move: only two cards change.
                    project_id, board = await create_board(f"adjacent-{n}")
                    source = board["columns"][0]["id"]
                    seeded = await seed(board, {source: [f"task-{i}" for i in range(n)]})
                    moved = await measure(
                        support._move_task(
                            client,
                            csrf,
                            seeded[source][0]["id"],
                            column_id=uuid.UUID(source),
                            position=1,
                            task_version=1,
                            board_version=board["version"],
                        )
                    )
                    # Transactional pg_notify adds one SQL statement per successful move.
                    assert moved["sql"] == 13
                    assert moved["dml_rows"] == 4
                    assert moved["select_rows"] == 11
                    assert moved["response"].json()["position"] == 1

                    # 2. Start to end: every active card in the column changes once.
                    project_id, board = await create_board(f"start-end-{n}")
                    source = board["columns"][0]["id"]
                    seeded = await seed(board, {source: [f"task-{i}" for i in range(n)]})
                    moved = await measure(
                        support._move_task(
                            client,
                            csrf,
                            seeded[source][0]["id"],
                            column_id=uuid.UUID(source),
                            position=n - 1,
                            task_version=1,
                            board_version=board["version"],
                        )
                    )
                    assert moved["sql"] == 13
                    assert moved["dml_rows"] == n + 2
                    assert moved["select_rows"] == n + 9
                    assert moved["response"].json()["position"] == n - 1

                    # 3. Between two non-empty columns: only suffixes change.
                    project_id, board = await create_board(f"between-{n}")
                    source = board["columns"][0]["id"]
                    target = board["columns"][1]["id"]
                    source_count = n // 2
                    target_count = n - source_count
                    seeded = await seed(
                        board,
                        {
                            source: [f"source-{i}" for i in range(source_count)],
                            target: [f"target-{i}" for i in range(target_count)],
                        },
                    )
                    source_index = source_count // 2
                    target_position = target_count // 2
                    expected_task_rows = (
                        1 + (source_count - 1 - source_index) + (target_count - target_position)
                    )
                    moved = await measure(
                        support._move_task(
                            client,
                            csrf,
                            seeded[source][source_index]["id"],
                            column_id=uuid.UUID(target),
                            position=target_position,
                            task_version=1,
                            board_version=board["version"],
                        )
                    )
                    assert moved["sql"] == 14
                    assert moved["dml_rows"] == expected_task_rows + 2
                    assert moved["select_rows"] == expected_task_rows + 10
                    assert moved["response"].json()["position"] == target_position

                    # 4. Move to an empty column: only the source suffix changes.
                    project_id, board = await create_board(f"empty-{n}")
                    source = board["columns"][0]["id"]
                    target = board["columns"][1]["id"]
                    seeded = await seed(board, {source: [f"task-{i}" for i in range(n)]})
                    source_index = n // 2
                    expected_task_rows = 1 + (n - 1 - source_index)
                    moved = await measure(
                        support._move_task(
                            client,
                            csrf,
                            seeded[source][source_index]["id"],
                            column_id=uuid.UUID(target),
                            position=0,
                            task_version=1,
                            board_version=board["version"],
                        )
                    )
                    assert moved["sql"] == 14
                    assert moved["dml_rows"] == expected_task_rows + 2
                    assert moved["select_rows"] == expected_task_rows + 9
                    assert moved["response"].json()["position"] == 0

                    # 5. No-op move: no updates, events, or version changes.
                    project_id, board = await create_board(f"noop-{n}")
                    source = board["columns"][0]["id"]
                    seeded = await seed(board, {source: [f"task-{i}" for i in range(n)]})
                    middle = n // 2
                    noop = await measure(
                        support._move_task(
                            client,
                            csrf,
                            seeded[source][middle]["id"],
                            column_id=uuid.UUID(source),
                            position=middle,
                            task_version=1,
                            board_version=board["version"],
                        )
                    )
                    assert noop["sql"] == 8
                    assert noop["dml_rows"] == 0
                    assert noop["select_rows"] == 8
                    assert noop["response"].json()["task_version"] == 1
                    assert noop["response"].json()["board_version"] == board["version"]

                    # 6. Board state: constant query count and one row per card.
                    project_id, board = await create_board(f"board-{n}")
                    source = board["columns"][0]["id"]
                    await seed(board, {source: [f"task-{i}" for i in range(n)]})
                    board_state = await measure(client.get(f"/api/v1/projects/{project_id}/board"))
                    assert board_state["sql"] == 6
                    assert board_state["dml_rows"] == 0
                    assert board_state["select_rows"] == n + 8
                    assert len(board_state["response"].json()["columns"][0]["tasks"]) == n
            finally:
                event.remove(sync_engine, "before_cursor_execute", before)
                event.remove(sync_engine, "after_cursor_execute", after)

    run_async(scenario())
