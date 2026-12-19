import asyncio
import json
import uuid
from typing import Any

import psycopg
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.engine import make_url

from app.modules.boards import service as boards_service
from app.modules.companies.exceptions import CompanyError
from app.modules.companies.models import CompanyMember
from app.modules.tasks import service as tasks_service
from app.modules.tasks.models import Task, TaskEvent
from tests import project_support as support


def _psycopg_dsn(database_url: str) -> str:
    parsed = make_url(database_url)
    if parsed.drivername == "postgresql+psycopg":
        parsed = parsed.set(drivername="postgresql")
    return parsed.render_as_string(hide_password=False)


def _gate_after_lock(
    monkeypatch: pytest.MonkeyPatch,
    module,
    attribute: str,
) -> tuple[asyncio.Event, asyncio.Event]:
    original = getattr(module, attribute)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def wrapper(*args, **kwargs):
        result = await original(*args, **kwargs)
        if not entered.is_set():
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(module, attribute, wrapper)
    return entered, release


def _gate_board_lock(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    return _gate_after_lock(monkeypatch, tasks_service, "_lock_board_with_project")


async def _run_ordered(
    first,
    second,
    entered: asyncio.Event,
    release: asyncio.Event,
):
    first_task = asyncio.create_task(first)
    await asyncio.wait_for(entered.wait(), timeout=5)
    second_task = asyncio.create_task(second)
    await asyncio.sleep(0.05)
    release.set()
    return await asyncio.wait_for(
        asyncio.gather(first_task, second_task),
        timeout=15,
    )


async def _login_two(email: str):
    clients = []
    for _ in range(2):
        client = support._client()
        await client.__aenter__()
        csrf = await support._login_client(client, email)
        clients.append((client, csrf))
    return clients


async def _close_clients(clients) -> None:
    for client, _csrf in clients:
        await client.__aexit__(None, None, None)


async def _create_board(
    database_url: str,
    prefix: str,
    layout: dict[int, list[str]],
) -> dict[str, Any]:
    owner = await support._create_user(database_url, f"{prefix}-owner@example.com")
    async with support._client() as client:
        csrf = await support._login_client(client, owner.email)
        company_id = await support._create_company(client, csrf, f"Компания {prefix}")
        project = await support._create_project(client, csrf, company_id, f"Проект {prefix}")
        project_id = uuid.UUID(project["id"])
        board = await support._get_board(client, project_id)
        columns = [uuid.UUID(column["id"]) for column in board["columns"]]
        tasks: dict[str, uuid.UUID] = {}
        for column_index, titles in layout.items():
            for title in titles:
                response = await support._create_task(
                    client,
                    csrf,
                    project_id,
                    title,
                    column_id=str(columns[column_index]),
                )
                assert response.status_code == 201, response.text
                tasks[title] = uuid.UUID(response.json()["id"])
    return {
        "owner": owner,
        "company_id": company_id,
        "project_id": project_id,
        "columns": columns,
        "tasks": tasks,
    }


def _column_task_ids(board: dict[str, Any], column_id: uuid.UUID) -> list[str]:
    for column in board["columns"]:
        if column["id"] == str(column_id):
            return [task["id"] for task in column["tasks"]]
    raise AssertionError(f"column {column_id} not found")


def _task_from_board(board: dict[str, Any], task_id: uuid.UUID) -> dict[str, Any]:
    for column in board["columns"]:
        for task in column["tasks"]:
            if task["id"] == str(task_id):
                return task
    raise AssertionError(f"task {task_id} not found")


def _move_payload(
    *,
    target_column_id: uuid.UUID,
    target_position: int,
    expected_task_version: int,
    expected_board_version: int,
    target_ids: list[str],
    moved_task_id: uuid.UUID,
    anchor_index: int,
    anchors: bool = True,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "target_column_id": str(target_column_id),
        "target_position": target_position,
        "expected_task_version": expected_task_version,
        "expected_board_version": expected_board_version,
    }
    if anchors:
        remaining = [task_id for task_id in target_ids if task_id != str(moved_task_id)]
        index = max(0, min(anchor_index, len(remaining)))
        payload["target_prev_task_id"] = remaining[index - 1] if index > 0 else None
        payload["target_next_task_id"] = remaining[index] if index < len(remaining) else None
    return payload


async def _move(
    client,
    csrf: str,
    task_id: uuid.UUID,
    payload: dict[str, Any],
):
    return await client.post(
        f"/api/v1/tasks/{task_id}/move",
        headers=support._headers(csrf),
        json=payload,
    )


async def _task_row(database_url: str, task_id: uuid.UUID) -> Task:
    row = await support._task_row(database_url, task_id)
    assert row is not None
    return row


async def _assert_clean_database(database_url: str) -> None:
    async with await psycopg.AsyncConnection.connect(_psycopg_dsn(database_url)) as conn:
        cursor = await conn.execute(
            """
            SELECT count(*)
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND pid <> pg_backend_pid()
              AND (state LIKE 'idle in transaction%' OR wait_event_type = 'Lock')
            """
        )
        row = await cursor.fetchone()
        assert row is not None and row[0] == 0, (
            "найдена зависшая транзакция или ожидание блокировки"
        )
        cursor = await conn.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
        row = await cursor.fetchone()
        assert row is not None and row[0] == 0, "найдена невыданная блокировка"


async def _assert_board_invariants(
    database_url: str,
    client,
    project_id: uuid.UUID,
    *,
    expected_count: int,
    expected_version: int | None = None,
) -> dict[str, Any]:
    board = await support._get_board(client, project_id)
    if expected_version is not None:
        assert board["version"] == expected_version, board["version"]
    seen: set[str] = set()
    column_positions = [int(column["position"]) for column in board["columns"]]
    assert column_positions == list(range(len(board["columns"])))
    total = 0
    for column in board["columns"]:
        tasks = column["tasks"]
        assert [task["position"] for task in tasks] == list(range(len(tasks)))
        for task in tasks:
            assert task["id"] not in seen, f"дубликат задачи {task['id']}"
            seen.add(task["id"])
            assert task["column_id"] == column["id"]
            assert task["version"] >= 1
            total += 1
    assert total == expected_count, (total, expected_count)
    async with support._db_session(database_url) as db:
        rows = (
            await db.execute(
                select(Task.column_id, Task.position, func.count())
                .where(
                    Task.board_id == uuid.UUID(board["id"]),
                    Task.archived_at.is_(None),
                )
                .group_by(Task.column_id, Task.position)
            )
        ).all()
        assert sum(int(row[2]) for row in rows) == expected_count
        assert all(int(row[2]) == 1 for row in rows)
        duplicate_events = (
            await db.execute(
                select(TaskEvent.id, func.count())
                .where(TaskEvent.task_id.in_([uuid.UUID(task_id) for task_id in seen]))
                .group_by(TaskEvent.id)
            )
        ).all()
        assert all(int(row[1]) == 1 for row in duplicate_events)
    await _assert_clean_database(database_url)
    return board


def test_independent_anchor_moves_accept_stale_board_and_legacy_stays_strict(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        setup = await _create_board(
            project_database,
            "anchor-independent",
            {0: ["A", "B"], 1: ["C", "D"], 2: ["E", "F"], 3: ["G"]},
        )
        project_id = setup["project_id"]
        cols = setup["columns"]
        tasks = setup["tasks"]
        clients = await _login_two(setup["owner"].email)
        try:
            (client_one, csrf_one), (client_two, csrf_two) = clients
            board = await support._get_board(client_one, project_id)
            version = board["version"]
            payload_one = _move_payload(
                target_column_id=cols[1],
                target_position=1,
                expected_task_version=1,
                expected_board_version=version,
                target_ids=_column_task_ids(board, cols[1]),
                moved_task_id=tasks["A"],
                anchor_index=1,
            )
            payload_two = _move_payload(
                target_column_id=cols[3],
                target_position=0,
                expected_task_version=1,
                expected_board_version=version,
                target_ids=_column_task_ids(board, cols[3]),
                moved_task_id=tasks["E"],
                anchor_index=0,
            )
            entered, release = _gate_board_lock(monkeypatch)
            first, second = await _run_ordered(
                _move(client_one, csrf_one, tasks["A"], payload_one),
                _move(client_two, csrf_two, tasks["E"], payload_two),
                entered,
                release,
            )
            assert [first.status_code, second.status_code] == [200, 200], (
                first.text,
                second.text,
            )
            assert first.json()["board_version"] == version + 1
            assert second.json()["board_version"] == version + 2
            board_after = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=7,
                expected_version=version + 2,
            )
            assert _column_task_ids(board_after, cols[0]) == [str(tasks["B"])]
            assert _column_task_ids(board_after, cols[1]) == [
                str(tasks["C"]),
                str(tasks["A"]),
                str(tasks["D"]),
            ]
            assert _column_task_ids(board_after, cols[2]) == [str(tasks["F"])]
            assert _column_task_ids(board_after, cols[3]) == [
                str(tasks["E"]),
                str(tasks["G"]),
            ]
            assert (await _task_row(project_database, tasks["A"])).version == 2
            assert (await _task_row(project_database, tasks["E"])).version == 2
            assert (await _task_row(project_database, tasks["D"])).version == 2
            assert (await _task_row(project_database, tasks["G"])).version == 2
            assert (
                len(
                    [
                        event
                        for event in await support._events(project_database, tasks["A"])
                        if event.event_type == "moved"
                    ]
                )
                == 1
            )
            board_two = await support._get_board(client_two, project_id)
            assert board_after == board_two

            # Старый клиент без соседей с устаревшей версией доски получает 409.
            stale_board = await support._get_board(client_one, project_id)
            stale_version = stale_board["version"]
            edit = await client_one.patch(
                f"/api/v1/tasks/{tasks['C']}",
                headers=support._headers(csrf_one),
                json={
                    "title": "C изменена",
                    "expected_task_version": _task_from_board(stale_board, tasks["C"])["version"],
                },
            )
            assert edit.status_code == 200, edit.text
            legacy_payload = {
                "target_column_id": str(cols[0]),
                "target_position": 0,
                "expected_task_version": _task_from_board(stale_board, tasks["F"])["version"],
                "expected_board_version": stale_version,
            }
            legacy = await _move(client_two, csrf_two, tasks["F"], legacy_payload)
            assert legacy.status_code == 409, legacy.text
            assert legacy.json()["board_version"] == stale_version + 1
            await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=7,
                expected_version=stale_version + 1,
            )
        finally:
            await _close_clients(clients)

    run_async(scenario())


def test_same_task_and_same_slot_anchor_conflicts(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        setup = await _create_board(
            project_database,
            "anchor-conflicts",
            {0: ["A", "B", "X", "Y"], 1: ["P", "Q"], 2: [], 3: []},
        )
        project_id = setup["project_id"]
        cols = setup["columns"]
        tasks = setup["tasks"]
        clients = await _login_two(setup["owner"].email)
        try:
            (client_one, csrf_one), (client_two, csrf_two) = clients
            board = await support._get_board(client_one, project_id)
            version = board["version"]
            # 1. Две одновременные заявки на одну карточку: побеждает одна, вторая 409.
            first_payload = _move_payload(
                target_column_id=cols[1],
                target_position=0,
                expected_task_version=1,
                expected_board_version=version,
                target_ids=_column_task_ids(board, cols[1]),
                moved_task_id=tasks["A"],
                anchor_index=0,
            )
            second_payload = _move_payload(
                target_column_id=cols[1],
                target_position=1,
                expected_task_version=1,
                expected_board_version=version,
                target_ids=_column_task_ids(board, cols[1]),
                moved_task_id=tasks["A"],
                anchor_index=1,
            )
            entered, release = _gate_board_lock(monkeypatch)
            first, second = await _run_ordered(
                _move(client_one, csrf_one, tasks["A"], first_payload),
                _move(client_two, csrf_two, tasks["A"], second_payload),
                entered,
                release,
            )
            assert [first.status_code, second.status_code] == [200, 409], (
                first.text,
                second.text,
            )
            assert second.json()["task_version"] == 2
            row_a = await _task_row(project_database, tasks["A"])
            assert row_a.column_id == cols[1]
            assert row_a.version == 2
            moved_events = [
                event
                for event in await support._events(project_database, tasks["A"])
                if event.event_type == "moved"
            ]
            assert len(moved_events) == 1

            # 2. Две разные карточки в пустую общую колонку на одну позицию:
            # первая занимает место, вторая получает 409 и не исчезает.
            board = await support._get_board(client_one, project_id)
            version = board["version"]
            target_empty = cols[2]
            both_payloads = []
            for moved in (tasks["X"], tasks["Y"]):
                both_payloads.append(
                    {
                        "target_column_id": str(target_empty),
                        "target_position": 0,
                        "expected_task_version": _task_from_board(board, moved)["version"],
                        "expected_board_version": version,
                        "target_prev_task_id": None,
                        "target_next_task_id": None,
                    }
                )
            entered, release = _gate_board_lock(monkeypatch)
            x_resp, y_resp = await _run_ordered(
                _move(client_one, csrf_one, tasks["X"], both_payloads[0]),
                _move(client_two, csrf_two, tasks["Y"], both_payloads[1]),
                entered,
                release,
            )
            assert [x_resp.status_code, y_resp.status_code] == [200, 409], (
                x_resp.text,
                y_resp.text,
            )
            board = await support._get_board(client_one, project_id)
            assert _column_task_ids(board, cols[2]) == [str(tasks["X"])]
            assert str(tasks["Y"]) in _column_task_ids(board, cols[0])
            assert (await _task_row(project_database, tasks["Y"])).version == 3

            # 3. Две разные карточки в один и тот же слот между P и Q: вторая 409.
            version = board["version"]
            p_row = _task_from_board(board, tasks["P"])
            slot_payloads = []
            for moved, target_position in (
                (tasks["X"], 2),
                (tasks["Y"], 2),
            ):
                slot_payloads.append(
                    {
                        "target_column_id": str(cols[1]),
                        "target_position": target_position,
                        "expected_task_version": _task_from_board(board, moved)["version"],
                        "expected_board_version": version,
                        "target_prev_task_id": str(tasks["P"]),
                        "target_next_task_id": str(tasks["Q"]),
                    }
                )
            entered, release = _gate_board_lock(monkeypatch)
            x_resp, y_resp = await _run_ordered(
                _move(client_one, csrf_one, tasks["X"], slot_payloads[0]),
                _move(client_two, csrf_two, tasks["Y"], slot_payloads[1]),
                entered,
                release,
            )
            assert [x_resp.status_code, y_resp.status_code] == [200, 409], (
                x_resp.text,
                y_resp.text,
            )
            assert "Порядок карточек изменился" in y_resp.json()["detail"]
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=6,
            )
            assert _column_task_ids(board, cols[1]) == [
                str(tasks["A"]),
                str(tasks["P"]),
                str(tasks["X"]),
                str(tasks["Q"]),
            ]
            assert _column_task_ids(board, cols[2]) == []
            assert str(tasks["Y"]) in _column_task_ids(board, cols[0])
            row_p = await _task_row(project_database, tasks["P"])
            assert row_p.position == 1 and row_p.version == 2
            assert (await _task_row(project_database, tasks["Q"])).position == 3
            assert (await _task_row(project_database, tasks["Q"])).version == 3
            assert p_row["position"] == 1
        finally:
            await _close_clients(clients)

    run_async(scenario())


def test_shared_target_and_within_column_anchor_moves(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        setup = await _create_board(
            project_database,
            "anchor-shared",
            {0: ["A", "B"], 1: ["P", "Q"], 2: ["R", "S"]},
        )
        project_id = setup["project_id"]
        cols = setup["columns"]
        tasks = setup["tasks"]
        clients = await _login_two(setup["owner"].email)
        try:
            (client_one, csrf_one), (client_two, csrf_two) = clients
            board = await support._get_board(client_one, project_id)
            version = board["version"]
            # Разные исходные колонки, общая целевая: A дописывается после Q,
            # R вставляется между P и Q. Намерения по соседям совместимы.
            a_payload = {
                "target_column_id": str(cols[1]),
                "target_position": len(_column_task_ids(board, cols[1])),
                "expected_task_version": 1,
                "expected_board_version": version,
                "target_prev_task_id": str(tasks["Q"]),
                "target_next_task_id": None,
            }
            r_payload = {
                "target_column_id": str(cols[1]),
                "target_position": 1,
                "expected_task_version": 1,
                "expected_board_version": version,
                "target_prev_task_id": str(tasks["P"]),
                "target_next_task_id": str(tasks["Q"]),
            }
            entered, release = _gate_board_lock(monkeypatch)
            a_resp, r_resp = await _run_ordered(
                _move(client_one, csrf_one, tasks["A"], a_payload),
                _move(client_two, csrf_two, tasks["R"], r_payload),
                entered,
                release,
            )
            assert [a_resp.status_code, r_resp.status_code] == [200, 200], (
                a_resp.text,
                r_resp.text,
            )
            board_after = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=6,
                expected_version=version + 2,
            )
            assert _column_task_ids(board_after, cols[1]) == [
                str(tasks["P"]),
                str(tasks["R"]),
                str(tasks["Q"]),
                str(tasks["A"]),
            ]
            assert _column_task_ids(board_after, cols[0]) == [str(tasks["B"])]
            assert _column_task_ids(board_after, cols[2]) == [str(tasks["S"])]
            assert (await _task_row(project_database, tasks["P"])).position == 0
            assert (await _task_row(project_database, tasks["Q"])).position == 2
            assert (await _task_row(project_database, tasks["A"])).position == 3
        finally:
            await _close_clients(clients)

        setup = await _create_board(
            project_database,
            "anchor-within",
            {0: ["A", "B", "C", "D", "E", "F"]},
        )
        project_id = setup["project_id"]
        cols = setup["columns"]
        tasks = setup["tasks"]
        clients = await _login_two(setup["owner"].email)
        try:
            (client_one, csrf_one), (client_two, csrf_two) = clients
            board = await support._get_board(client_one, project_id)
            version = board["version"]
            column_ids = _column_task_ids(board, cols[0])
            # A: 0 -> 1 (между B и C), F: 5 -> 4 (между D и E): диапазоны не пересекаются.
            a_payload = {
                "target_column_id": str(cols[0]),
                "target_position": 1,
                "expected_task_version": 1,
                "expected_board_version": version,
                "target_prev_task_id": str(tasks["B"]),
                "target_next_task_id": str(tasks["C"]),
            }
            f_payload = {
                "target_column_id": str(cols[0]),
                "target_position": 4,
                "expected_task_version": 1,
                "expected_board_version": version,
                "target_prev_task_id": str(tasks["D"]),
                "target_next_task_id": str(tasks["E"]),
            }
            entered, release = _gate_board_lock(monkeypatch)
            a_resp, f_resp = await _run_ordered(
                _move(client_one, csrf_one, tasks["A"], a_payload),
                _move(client_two, csrf_two, tasks["F"], f_payload),
                entered,
                release,
            )
            assert [a_resp.status_code, f_resp.status_code] == [200, 200], (
                a_resp.text,
                f_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=6,
                expected_version=version + 2,
            )
            assert _column_task_ids(board, cols[0]) == [
                str(tasks["B"]),
                str(tasks["A"]),
                str(tasks["C"]),
                str(tasks["D"]),
                str(tasks["F"]),
                str(tasks["E"]),
            ]
            assert column_ids == [
                str(tasks["A"]),
                str(tasks["B"]),
                str(tasks["C"]),
                str(tasks["D"]),
                str(tasks["E"]),
                str(tasks["F"]),
            ]
            for title in ("A", "B", "F", "E"):
                assert (await _task_row(project_database, tasks[title])).version == 2
            for title in ("C", "D"):
                assert (await _task_row(project_database, tasks[title])).version == 1

            # Пересекающиеся перемещения внутри колонки: вторая операция получает 409.
            version = board["version"]
            overlap_a = {
                "target_column_id": str(cols[0]),
                "target_position": 5,
                "expected_task_version": _task_from_board(board, tasks["A"])["version"],
                "expected_board_version": version,
                "target_prev_task_id": str(tasks["E"]),
                "target_next_task_id": None,
            }
            overlap_c = {
                "target_column_id": str(cols[0]),
                "target_position": 0,
                "expected_task_version": _task_from_board(board, tasks["C"])["version"],
                "expected_board_version": version,
                "target_prev_task_id": None,
                "target_next_task_id": str(tasks["B"]),
            }
            entered, release = _gate_board_lock(monkeypatch)
            a_resp, c_resp = await _run_ordered(
                _move(client_one, csrf_one, tasks["A"], overlap_a),
                _move(client_two, csrf_two, tasks["C"], overlap_c),
                entered,
                release,
            )
            assert [a_resp.status_code, c_resp.status_code] == [200, 409], (
                a_resp.text,
                c_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=6,
                expected_version=version + 1,
            )
            assert _column_task_ids(board, cols[0]) == [
                str(tasks["B"]),
                str(tasks["C"]),
                str(tasks["D"]),
                str(tasks["F"]),
                str(tasks["E"]),
                str(tasks["A"]),
            ]
        finally:
            await _close_clients(clients)

    run_async(scenario())


def test_move_conflicts_with_edit_delete_archive_column_and_revocation(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        setup = await _create_board(
            project_database,
            "anchor-conflict-kinds",
            {0: ["A", "B", "C", "D"], 1: ["Q", "R"], 2: [], 3: []},
        )
        project_id = setup["project_id"]
        cols = setup["columns"]
        tasks = setup["tasks"]
        clients = await _login_two(setup["owner"].email)
        try:
            (client_one, csrf_one), (client_two, csrf_two) = clients
            board = await support._get_board(client_one, project_id)
            version = board["version"]
            edit_a = client_one.patch(
                f"/api/v1/tasks/{tasks['A']}",
                headers=support._headers(csrf_one),
                json={"title": "A изменена", "expected_task_version": 1},
            )
            move_a = _move(
                client_two,
                csrf_two,
                tasks["A"],
                _move_payload(
                    target_column_id=cols[1],
                    target_position=1,
                    expected_task_version=1,
                    expected_board_version=version,
                    target_ids=_column_task_ids(board, cols[1]),
                    moved_task_id=tasks["A"],
                    anchor_index=1,
                ),
            )
            entered, release = _gate_board_lock(monkeypatch)
            edit_resp, move_resp = await _run_ordered(edit_a, move_a, entered, release)
            assert [edit_resp.status_code, move_resp.status_code] == [200, 409], (
                edit_resp.text,
                move_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=6,
                expected_version=version + 1,
            )
            row_a = await _task_row(project_database, tasks["A"])
            assert row_a.title == "A изменена" and row_a.column_id == cols[0]
            assert row_a.version == 2
            assert [
                event.event_type for event in await support._events(project_database, tasks["A"])
            ] == [
                "created",
                "updated",
            ]

            version = board["version"]
            move_b = _move(
                client_two,
                csrf_two,
                tasks["B"],
                {
                    "target_column_id": str(cols[1]),
                    "target_position": 2,
                    "expected_task_version": 1,
                    "expected_board_version": version,
                    "target_prev_task_id": str(tasks["R"]),
                    "target_next_task_id": None,
                },
            )
            edit_b = client_one.patch(
                f"/api/v1/tasks/{tasks['B']}",
                headers=support._headers(csrf_one),
                json={"title": "B изменена", "expected_task_version": 1},
            )
            entered, release = _gate_board_lock(monkeypatch)
            move_resp, edit_resp = await _run_ordered(move_b, edit_b, entered, release)
            assert [move_resp.status_code, edit_resp.status_code] == [200, 409], (
                move_resp.text,
                edit_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=6,
                expected_version=version + 1,
            )
            assert _column_task_ids(board, cols[1]) == [
                str(tasks["Q"]),
                str(tasks["R"]),
                str(tasks["B"]),
            ]
            row_b = await _task_row(project_database, tasks["B"])
            assert row_b.title == "B" and row_b.version == 2

            version = board["version"]
            c_version = _task_from_board(board, tasks["C"])["version"]
            delete_c = client_one.request(
                "DELETE",
                f"/api/v1/tasks/{tasks['C']}",
                headers={**support._headers(csrf_one), "Content-Type": "application/json"},
                content=json.dumps({"confirm": True, "expected_task_version": c_version}),
            )
            move_c = _move(
                client_two,
                csrf_two,
                tasks["C"],
                {
                    "target_column_id": str(cols[2]),
                    "target_position": 0,
                    "expected_task_version": c_version,
                    "expected_board_version": version,
                    "target_prev_task_id": None,
                    "target_next_task_id": None,
                },
            )
            entered, release = _gate_board_lock(monkeypatch)
            delete_resp, move_resp = await _run_ordered(delete_c, move_c, entered, release)
            assert [delete_resp.status_code, move_resp.status_code] == [204, 404], (
                delete_resp.text,
                move_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=5,
                expected_version=version + 1,
            )
            assert str(tasks["C"]) not in [
                task["id"] for column in board["columns"] for task in column["tasks"]
            ]

            version = board["version"]
            d_version = _task_from_board(board, tasks["D"])["version"]
            move_d = _move(
                client_two,
                csrf_two,
                tasks["D"],
                {
                    "target_column_id": str(cols[2]),
                    "target_position": 0,
                    "expected_task_version": d_version,
                    "expected_board_version": version,
                    "target_prev_task_id": None,
                    "target_next_task_id": None,
                },
            )
            delete_d = client_one.request(
                "DELETE",
                f"/api/v1/tasks/{tasks['D']}",
                headers={**support._headers(csrf_one), "Content-Type": "application/json"},
                content=json.dumps({"confirm": True, "expected_task_version": d_version}),
            )
            entered, release = _gate_board_lock(monkeypatch)
            move_resp, delete_resp = await _run_ordered(move_d, delete_d, entered, release)
            assert [move_resp.status_code, delete_resp.status_code] == [200, 409], (
                move_resp.text,
                delete_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=5,
                expected_version=version + 1,
            )
            row_d = await _task_row(project_database, tasks["D"])
            assert row_d.column_id == cols[2] and row_d.version == d_version + 1

            version = board["version"]
            archive_q = client_one.post(
                f"/api/v1/tasks/{tasks['Q']}/archive",
                headers=support._headers(csrf_one),
                json={"expected_task_version": 1},
            )
            move_a_again = _move(
                client_two,
                csrf_two,
                tasks["A"],
                {
                    "target_column_id": str(cols[1]),
                    "target_position": 1,
                    "expected_task_version": _task_from_board(board, tasks["A"])["version"],
                    "expected_board_version": version,
                    "target_prev_task_id": str(tasks["Q"]),
                    "target_next_task_id": str(tasks["R"]),
                },
            )
            entered, release = _gate_board_lock(monkeypatch)
            archive_resp, move_resp = await _run_ordered(archive_q, move_a_again, entered, release)
            assert [archive_resp.status_code, move_resp.status_code] == [200, 409], (
                archive_resp.text,
                move_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=4,
                expected_version=version + 1,
            )
            assert (await _task_row(project_database, tasks["Q"])).archived_at is not None
            assert _column_task_ids(board, cols[0]) == [str(tasks["A"])]

            version = board["version"]
            delete_column = client_one.delete(
                f"/api/v1/columns/{cols[3]}?expected_board_version={version}",
                headers=support._headers(csrf_one),
            )
            move_to_deleted = _move(
                client_two,
                csrf_two,
                tasks["A"],
                {
                    "target_column_id": str(cols[3]),
                    "target_position": 0,
                    "expected_task_version": _task_from_board(board, tasks["A"])["version"],
                    "expected_board_version": version,
                    "target_prev_task_id": None,
                    "target_next_task_id": None,
                },
            )
            entered, release = _gate_after_lock(monkeypatch, boards_service, "_load_board_access")
            delete_resp, move_resp = await _run_ordered(
                delete_column, move_to_deleted, entered, release
            )
            assert [delete_resp.status_code, move_resp.status_code] == [204, 404], (
                delete_resp.text,
                move_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=4,
                expected_version=version + 1,
            )
            assert len(board["columns"]) == 3
            assert str(tasks["A"]) in _column_task_ids(board, cols[0])

            manager, manager_member = await support._add_company_member(
                project_database,
                setup["company_id"],
                "fix01-manager@example.com",
                "manager",
            )
            async with support._client() as manager_client:
                manager_csrf = await support._login_client(manager_client, manager.email)
                board_before = await support._get_board(client_one, project_id)
                version = board_before["version"]
                payload = {
                    "target_column_id": str(cols[1]),
                    "target_position": len(_column_task_ids(board_before, cols[1])),
                    "expected_task_version": _task_from_board(board_before, tasks["D"])["version"],
                    "expected_board_version": version,
                    "target_prev_task_id": _column_task_ids(board_before, cols[1])[-1],
                    "target_next_task_id": None,
                }
                viewer_role = await support._role_by_key(
                    project_database, setup["company_id"], "viewer"
                )
                async with support._db_session(project_database) as db:
                    await db.execute(
                        update(CompanyMember)
                        .where(CompanyMember.id == manager_member.id)
                        .values(role_id=viewer_role.id)
                    )
                    await db.commit()
                denied = await _move(manager_client, manager_csrf, tasks["D"], payload)
                assert denied.status_code == 403, denied.text
                board_after = await support._get_board(client_one, project_id)
                assert board_after == board_before
        finally:
            await _close_clients(clients)

    run_async(scenario())


def test_anchor_validation_isolation_stale_repeated_and_rollback(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        setup = await _create_board(
            project_database,
            "anchor-isolation",
            {0: ["A", "B"], 1: ["P", "Q"]},
        )
        project_id = setup["project_id"]
        cols = setup["columns"]
        tasks = setup["tasks"]
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, setup["owner"].email)
            other_project = await support._create_project(
                owner_client, csrf, setup["company_id"], "Другой проект"
            )
            other_project_id = uuid.UUID(other_project["id"])
            other_board = await support._get_board(owner_client, other_project_id)
            other_column = uuid.UUID(other_board["columns"][0]["id"])
            other_created = await support._create_task(
                owner_client, csrf, other_project_id, "O", column_id=str(other_column)
            )
            assert other_created.status_code == 201
            other_task = uuid.UUID(other_created.json()["id"])
            other_company = await support._create_company(owner_client, csrf, "Другая компания")
            foreign_project = await support._create_project(
                owner_client, csrf, other_company, "Чужой проект"
            )
            foreign_project_id = uuid.UUID(foreign_project["id"])
            foreign_board = await support._get_board(owner_client, foreign_project_id)
            foreign_column = uuid.UUID(foreign_board["columns"][0]["id"])
            foreign_created = await support._create_task(
                owner_client,
                csrf,
                foreign_project_id,
                "F",
                column_id=str(foreign_column),
            )
            assert foreign_created.status_code == 201
            foreign_task = uuid.UUID(foreign_created.json()["id"])

            board = await support._get_board(owner_client, project_id)
            version = board["version"]
            target_ids = _column_task_ids(board, cols[1])

            def anchored_payload(**overrides):
                payload = {
                    "target_column_id": str(cols[1]),
                    "target_position": len(target_ids),
                    "expected_task_version": 1,
                    "expected_board_version": version,
                    "target_prev_task_id": target_ids[-1],
                    "target_next_task_id": None,
                }
                payload.update(overrides)
                return payload

            for bad_payload in (
                anchored_payload(target_prev_task_id=str(other_task)),
                anchored_payload(target_next_task_id=str(foreign_task)),
                anchored_payload(target_prev_task_id=str(tasks["B"])),
                anchored_payload(target_prev_task_id=str(tasks["A"]), target_next_task_id=None),
            ):
                response = await _move(owner_client, csrf, tasks["A"], bad_payload)
                assert response.status_code == 409, (bad_payload, response.text)
            # Встроенная проверка target_prev_task_id == A в чужой колонке: A не входит
            # в список соседей целевой колонки и отклонена.
            foreign_target = await _move(
                owner_client,
                csrf,
                tasks["A"],
                anchored_payload(target_column_id=str(other_column)),
            )
            assert foreign_target.status_code in {404, 409}, foreign_target.text
            self_same_column = await _move(
                owner_client,
                csrf,
                tasks["A"],
                anchored_payload(
                    target_column_id=str(cols[0]),
                    target_prev_task_id=str(tasks["A"]),
                    target_next_task_id=str(tasks["B"]),
                ),
            )
            assert self_same_column.status_code == 409, self_same_column.text
            schema_errors = []
            partial = anchored_payload()
            partial.pop("target_next_task_id")
            schema_errors.append(await _move(owner_client, csrf, tasks["A"], partial))
            schema_errors.append(
                await _move(
                    owner_client,
                    csrf,
                    tasks["A"],
                    anchored_payload(
                        target_prev_task_id=str(tasks["B"]),
                        target_next_task_id=str(tasks["B"]),
                    ),
                )
            )
            assert [response.status_code for response in schema_errors] == [422, 422]
            stale_task = await _move(
                owner_client,
                csrf,
                tasks["A"],
                anchored_payload(expected_task_version=999),
            )
            assert stale_task.status_code == 409, stale_task.text
            assert stale_task.json()["task_version"] == 1
            board_unchanged = await support._get_board(owner_client, project_id)
            assert board_unchanged == board

            valid_payload = anchored_payload()
            valid = await _move(owner_client, csrf, tasks["A"], valid_payload)
            assert valid.status_code == 200, valid.text
            assert valid.json()["board_version"] == version + 1
            board_after = await _assert_board_invariants(
                project_database,
                owner_client,
                project_id,
                expected_count=4,
                expected_version=version + 1,
            )
            assert _column_task_ids(board_after, cols[1]) == [
                str(tasks["P"]),
                str(tasks["Q"]),
                str(tasks["A"]),
            ]
            repeated = await _move(owner_client, csrf, tasks["A"], valid_payload)
            assert repeated.status_code == 409, repeated.text
            assert (
                len(
                    [
                        event
                        for event in await support._events(project_database, tasks["A"])
                        if event.event_type == "moved"
                    ]
                )
                == 1
            )
            board_after_repeat = await support._get_board(owner_client, project_id)
            assert board_after_repeat == board_after

            b_version = _task_from_board(board_after, tasks["B"])["version"]
            rollback_payload = {
                "target_column_id": str(cols[1]),
                "target_position": 1,
                "expected_task_version": b_version,
                "expected_board_version": board_after["version"],
                "target_prev_task_id": str(tasks["P"]),
                "target_next_task_id": str(tasks["Q"]),
            }

            async def failing_add_event(*args, **kwargs):
                raise CompanyError("Сбой записи истории", status_code=500)

            with monkeypatch.context() as patch:
                patch.setattr(tasks_service, "_add_event", failing_add_event)
                failed = await _move(owner_client, csrf, tasks["B"], rollback_payload)
            assert failed.status_code == 500, failed.text
            board_rollback = await _assert_board_invariants(
                project_database,
                owner_client,
                project_id,
                expected_count=4,
                expected_version=board_after["version"],
            )
            assert board_rollback == board_after
            row_b = await _task_row(project_database, tasks["B"])
            assert row_b.column_id == cols[0] and row_b.position == 0
            assert row_b.version == b_version
            assert [
                event.event_type for event in await support._events(project_database, tasks["B"])
            ] == ["created"]

    run_async(scenario())


def test_neighbor_edit_column_reorder_and_task_move_under_lock(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        setup = await _create_board(
            project_database,
            "anchor-neighbor-column",
            {0: ["A"], 1: ["P", "Q"], 2: ["C"], 3: ["D"]},
        )
        project_id = setup["project_id"]
        cols = setup["columns"]
        tasks = setup["tasks"]
        clients = await _login_two(setup["owner"].email)
        try:
            (client_one, csrf_one), (client_two, csrf_two) = clients
            board = await support._get_board(client_one, project_id)
            version = board["version"]
            edit_p = client_one.patch(
                f"/api/v1/tasks/{tasks['P']}",
                headers=support._headers(csrf_one),
                json={"title": "P изменена", "expected_task_version": 1},
            )
            move_a = _move(
                client_two,
                csrf_two,
                tasks["A"],
                {
                    "target_column_id": str(cols[1]),
                    "target_position": 1,
                    "expected_task_version": 1,
                    "expected_board_version": version,
                    "target_prev_task_id": str(tasks["P"]),
                    "target_next_task_id": str(tasks["Q"]),
                },
            )
            entered, release = _gate_board_lock(monkeypatch)
            edit_resp, move_resp = await _run_ordered(edit_p, move_a, entered, release)
            assert [edit_resp.status_code, move_resp.status_code] == [200, 200], (
                edit_resp.text,
                move_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=5,
                expected_version=version + 2,
            )
            assert _column_task_ids(board, cols[1]) == [
                str(tasks["P"]),
                str(tasks["A"]),
                str(tasks["Q"]),
            ]
            row_p = await _task_row(project_database, tasks["P"])
            assert row_p.title == "P изменена" and row_p.version == 2
            assert (await _task_row(project_database, tasks["Q"])).version == 2
            assert (await _task_row(project_database, tasks["A"])).version == 2

            version = board["version"]
            move_column = client_one.post(
                f"/api/v1/columns/{cols[2]}/move",
                headers=support._headers(csrf_one),
                json={"position": 0, "expected_board_version": version},
            )
            move_c = _move(
                client_two,
                csrf_two,
                tasks["C"],
                {
                    "target_column_id": str(cols[3]),
                    "target_position": 1,
                    "expected_task_version": 1,
                    "expected_board_version": version,
                    "target_prev_task_id": str(tasks["D"]),
                    "target_next_task_id": None,
                },
            )
            entered, release = _gate_after_lock(monkeypatch, boards_service, "_load_board_access")
            column_resp, task_resp = await _run_ordered(move_column, move_c, entered, release)
            assert [column_resp.status_code, task_resp.status_code] == [200, 200], (
                column_resp.text,
                task_resp.text,
            )
            board = await _assert_board_invariants(
                project_database,
                client_one,
                project_id,
                expected_count=5,
                expected_version=version + 2,
            )
            assert [column["id"] for column in board["columns"]] == [
                str(cols[2]),
                str(cols[0]),
                str(cols[1]),
                str(cols[3]),
            ]
            assert _column_task_ids(board, cols[2]) == []
            assert _column_task_ids(board, cols[3]) == [
                str(tasks["D"]),
                str(tasks["C"]),
            ]
            assert (await _task_row(project_database, tasks["C"])).version == 2
            assert (await _task_row(project_database, tasks["D"])).version == 1
        finally:
            await _close_clients(clients)

    run_async(scenario())


def test_opposite_direction_moves_do_not_deadlock_or_lose_order(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        for reverse_order in (False, True):
            setup = await _create_board(
                project_database,
                f"anchor-opposite-{int(reverse_order)}",
                {0: ["A", "X"], 1: ["B", "Y"], 2: []},
            )
            project_id = setup["project_id"]
            cols = setup["columns"]
            tasks = setup["tasks"]
            clients = await _login_two(setup["owner"].email)
            try:
                (client_one, csrf_one), (client_two, csrf_two) = clients
                board = await support._get_board(client_one, project_id)
                version = board["version"]
                a_payload = {
                    "target_column_id": str(cols[1]),
                    "target_position": 1,
                    "expected_task_version": 1,
                    "expected_board_version": version,
                    "target_prev_task_id": str(tasks["B"]),
                    "target_next_task_id": str(tasks["Y"]),
                }
                b_payload = {
                    "target_column_id": str(cols[0]),
                    "target_position": 0,
                    "expected_task_version": 1,
                    "expected_board_version": version,
                    "target_prev_task_id": None,
                    "target_next_task_id": str(tasks["A"]),
                }
                move_a = _move(client_one, csrf_one, tasks["A"], a_payload)
                move_b = _move(client_two, csrf_two, tasks["B"], b_payload)
                first, second = (move_b, move_a) if reverse_order else (move_a, move_b)
                entered, release = _gate_board_lock(monkeypatch)
                first_resp, second_resp = await _run_ordered(first, second, entered, release)
                assert [first_resp.status_code, second_resp.status_code] == [200, 409], (
                    first_resp.text,
                    second_resp.text,
                )
                detail = second_resp.json()["detail"]
                assert (
                    "Порядок карточек изменился" in detail
                    or "Задача была изменена другим пользователем" in detail
                ), detail
                board_after = await _assert_board_invariants(
                    project_database,
                    client_one,
                    project_id,
                    expected_count=4,
                    expected_version=version + 1,
                )
                if reverse_order:
                    assert _column_task_ids(board_after, cols[0]) == [
                        str(tasks["B"]),
                        str(tasks["A"]),
                        str(tasks["X"]),
                    ]
                    assert _column_task_ids(board_after, cols[1]) == [str(tasks["Y"])]
                    moved_task = tasks["B"]
                    other_task = tasks["A"]
                else:
                    assert _column_task_ids(board_after, cols[0]) == [str(tasks["X"])]
                    assert _column_task_ids(board_after, cols[1]) == [
                        str(tasks["B"]),
                        str(tasks["A"]),
                        str(tasks["Y"]),
                    ]
                    moved_task = tasks["A"]
                    other_task = tasks["B"]
                assert (await _task_row(project_database, moved_task)).version == 2
                expected_other_version = 2 if reverse_order else 1
                assert (
                    await _task_row(project_database, other_task)
                ).version == expected_other_version
                moved_events = [
                    event.event_type
                    for event in await support._events(project_database, moved_task)
                ]
                assert moved_events == ["created", "moved"]
                assert [
                    event.event_type
                    for event in await support._events(project_database, other_task)
                ] == ["created"]
            finally:
                await _close_clients(clients)

    run_async(scenario())


def test_concurrent_permission_revocation_denies_waiting_move(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        setup = await _create_board(
            project_database,
            "anchor-revoke",
            {0: ["A"], 1: ["P"]},
        )
        project_id = setup["project_id"]
        cols = setup["columns"]
        tasks = setup["tasks"]
        manager, manager_member = await support._add_company_member(
            project_database,
            setup["company_id"],
            "fix01-revoked-move@example.com",
            "manager",
        )
        clients = await _login_two(setup["owner"].email)
        try:
            (client_one, csrf_one), _ = clients
            async with support._client() as manager_client:
                manager_csrf = await support._login_client(manager_client, manager.email)
                board = await support._get_board(client_one, project_id)
                version = board["version"]
                move_payload = _move_payload(
                    target_column_id=cols[1],
                    target_position=1,
                    expected_task_version=1,
                    expected_board_version=version,
                    target_ids=_column_task_ids(board, cols[1]),
                    moved_task_id=tasks["A"],
                    anchor_index=1,
                )
                viewer_role = await support._role_by_key(
                    project_database, setup["company_id"], "viewer"
                )

                async def revoke() -> None:
                    async with support._db_session(project_database) as db:
                        await db.execute(
                            update(CompanyMember)
                            .where(CompanyMember.id == manager_member.id)
                            .values(role_id=viewer_role.id)
                        )
                        await db.commit()

                entered, release = _gate_board_lock(monkeypatch)
                move_resp, _ = await _run_ordered(
                    _move(manager_client, manager_csrf, tasks["A"], move_payload),
                    revoke(),
                    entered,
                    release,
                )
                assert move_resp.status_code == 403, move_resp.text
                board_after = await _assert_board_invariants(
                    project_database,
                    client_one,
                    project_id,
                    expected_count=2,
                    expected_version=version,
                )
                assert _column_task_ids(board_after, cols[0]) == [str(tasks["A"])]
                assert _column_task_ids(board_after, cols[1]) == [str(tasks["P"])]
                assert (await _task_row(project_database, tasks["A"])).version == 1
                assert [
                    event.event_type
                    for event in await support._events(project_database, tasks["A"])
                ] == ["created"]
        finally:
            await _close_clients(clients)

    run_async(scenario())
