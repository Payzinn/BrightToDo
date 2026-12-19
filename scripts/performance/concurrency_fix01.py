"""Категории конкурентного перемещения задач E07-B-FIX01.

Запускается только против локального стенда и тестовой базы *_test.
Создаёт отдельный временный проект с десятью колонками, выполняет категории A-G
и удаляет проект после проверок инвариантов.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg
from sqlalchemy.engine import make_url

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
COLUMN_LAYOUT = {
    0: ["A", "B1", "C1", "C2", "D1", "E1", "F1", "G1"],
    1: ["T1", "T2"],
    2: ["B2", "D2", "E2", "F2", "G2"],
    3: ["T3"],
    4: ["F3"],
    5: ["T5"],
    6: ["F4"],
    7: ["T7"],
    8: ["F5"],
    9: ["T9"],
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Категории конкурентного перемещения")
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--rounds", type=int, default=30)
    parser.add_argument("--output", default="")
    return parser.parse_args()


def _client(base_url: str, session: dict[str, Any]) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        headers={"Cookie": session["cookie_header"]},
        follow_redirects=False,
        timeout=60.0,
    )


def _owner_client(base_url: str, session: dict[str, Any]) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        headers={
            "Cookie": session["cookie_header"],
            "X-CSRF-Token": session["csrf_token"],
        },
        follow_redirects=False,
        timeout=60.0,
    )


def _column_tasks(board: dict[str, Any], column_id: str) -> list[dict[str, Any]]:
    column = next(column for column in board["columns"] if column["id"] == column_id)
    return sorted(column["tasks"], key=lambda task: (int(task["position"]), task["id"]))


def _find_task(board: dict[str, Any], task_id: str) -> dict[str, Any]:
    for column in board["columns"]:
        for task in column["tasks"]:
            if task["id"] == task_id:
                return task
    raise AssertionError(f"task {task_id} not found on board")


def _append_payload(
    board: dict[str, Any],
    task_id: str,
    target_column_id: str,
    *,
    prepend: bool = False,
) -> dict[str, Any]:
    task = _find_task(board, task_id)
    target_tasks = [
        item for item in _column_tasks(board, target_column_id) if item["id"] != task_id
    ]
    if prepend:
        anchor_index = 0
        prev_id = None
        next_id = target_tasks[0]["id"] if target_tasks else None
    else:
        anchor_index = len(target_tasks)
        prev_id = target_tasks[-1]["id"] if target_tasks else None
        next_id = None
    return {
        "target_column_id": target_column_id,
        "target_position": anchor_index,
        "expected_task_version": int(task["version"]),
        "expected_board_version": int(board["version"]),
        "target_prev_task_id": prev_id,
        "target_next_task_id": next_id,
    }


def _slot_payload(
    board: dict[str, Any],
    task_id: str,
    target_column_id: str,
    prev_id: str,
    next_id: str,
) -> dict[str, Any]:
    task = _find_task(board, task_id)
    target_tasks = [
        item for item in _column_tasks(board, target_column_id) if item["id"] != task_id
    ]
    ids = [item["id"] for item in target_tasks]
    return {
        "target_column_id": target_column_id,
        "target_position": ids.index(next_id),
        "expected_task_version": int(task["version"]),
        "expected_board_version": int(board["version"]),
        "target_prev_task_id": prev_id,
        "target_next_task_id": next_id,
    }


def _new_stats() -> dict[str, Any]:
    return {
        "attempts": 0,
        "successes": 0,
        "conflicts_409": 0,
        "other_expected_failures": 0,
        "internal_errors": 0,
        "lost_changes": 0,
        "invariant_violations": 0,
    }


async def _post_move(
    client: httpx.AsyncClient, csrf: str, task_id: str, payload: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        f"/api/v1/tasks/{task_id}/move",
        headers={"X-CSRF-Token": csrf},
        json=payload,
    )


def _count_response(stats: dict[str, Any], response: httpx.Response) -> int:
    stats["attempts"] += 1
    status = response.status_code
    if status == 200:
        stats["successes"] += 1
    elif status == 409:
        stats["conflicts_409"] += 1
    elif status >= 500:
        stats["internal_errors"] += 1
    else:
        stats["other_expected_failures"] += 1
    return status


async def _get_board(client: httpx.AsyncClient, project_id: str) -> dict[str, Any]:
    response = await client.get(f"/api/v1/projects/{project_id}/board")
    response.raise_for_status()
    return response.json()


def _verify_board(board: dict[str, Any], expected_count: int) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    total = 0
    columns = board.get("columns") or []
    positions = [int(column["position"]) for column in columns]
    if positions != list(range(len(columns))):
        problems.append(f"column positions: {positions}")
    for column in columns:
        tasks = column["tasks"]
        task_positions = [int(task["position"]) for task in tasks]
        if task_positions != list(range(len(tasks))):
            problems.append(f"column {column['id']} positions: {task_positions[:12]}")
        for task in tasks:
            if task["id"] in seen:
                problems.append(f"duplicate task {task['id']}")
            seen.add(task["id"])
            total += 1
    if total != expected_count:
        problems.append(f"task count {total} != {expected_count}")
    return problems


async def _restore(
    owner: httpx.AsyncClient,
    csrf: str,
    project_id: str,
    task_id: str,
    source_column_id: str,
) -> None:
    for attempt in range(3):
        board = await _get_board(owner, project_id)
        task = _find_task(board, task_id)
        if task["column_id"] == source_column_id:
            return
        payload = _append_payload(board, task_id, source_column_id)
        response = await _post_move(owner, csrf, task_id, payload)
        if response.status_code == 200:
            return
        if response.status_code == 409 and attempt < 2:
            await asyncio.sleep(0.02)
            continue
        raise RuntimeError(
            f"restore failed for {task_id}: {response.status_code} {response.text[:200]}"
        )
    raise RuntimeError(f"restore failed for {task_id}")


async def _verify_db_invariants(database_url: str) -> list[str]:
    parsed = make_url(database_url)
    if parsed.drivername == "postgresql+psycopg":
        parsed = parsed.set(drivername="postgresql")
    problems: list[str] = []
    with psycopg.connect(parsed.render_as_string(hide_password=False)) as conn:
        orphan_tasks = conn.execute(
            "SELECT count(*) FROM tasks t LEFT JOIN boards b ON b.id = t.board_id "
            "WHERE b.id IS NULL"
        ).fetchone()[0]
        orphan_events = conn.execute(
            "SELECT count(*) FROM task_events e LEFT JOIN tasks t ON t.id = e.task_id "
            "WHERE t.id IS NULL"
        ).fetchone()[0]
        duplicates = conn.execute(
            "SELECT count(*) FROM ("
            "SELECT column_id, position, count(*) AS c FROM tasks "
            "WHERE archived_at IS NULL GROUP BY column_id, position HAVING count(*) > 1"
            ") duplicates"
        ).fetchone()[0]
        stuck = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND state LIKE 'idle in transaction%'"
        ).fetchone()[0]
        if orphan_tasks:
            problems.append(f"orphan_tasks={orphan_tasks}")
        if orphan_events:
            problems.append(f"orphan_events={orphan_events}")
        if duplicates:
            problems.append(f"duplicate_positions={duplicates}")
        if stuck:
            problems.append(f"idle_in_transaction={stuck}")
    return problems


async def _check_invariants(
    owner: httpx.AsyncClient,
    project_id: str,
    expected_count: int,
    stats: dict[str, Any],
) -> dict[str, Any]:
    board = await _get_board(owner, project_id)
    problems = _verify_board(board, expected_count)
    if problems:
        stats["invariant_violations"] += len(problems)
        raise AssertionError("; ".join(problems))
    return board


async def _category_a(owner, owner_csrf, project_id, clients, cols, tasks, rounds):
    stats = _new_stats()
    stats["pairs"] = rounds
    (client_one, csrf_one), (client_two, csrf_two) = clients[0], clients[1]
    for _ in range(rounds):
        board = await _check_invariants(owner, project_id, 22, stats)
        first = _append_payload(board, tasks["A"], cols[1])
        second = _append_payload(board, tasks["A"], cols[1], prepend=True)
        responses = await asyncio.gather(
            _post_move(client_one, csrf_one, tasks["A"], first),
            _post_move(client_two, csrf_two, tasks["A"], second),
        )
        statuses = [_count_response(stats, response) for response in responses]
        after = await _get_board(owner, project_id)
        task_after = _find_task(after, tasks["A"])
        winner_index = statuses.index(200) if 200 in statuses else None
        if winner_index is not None:
            winner = responses[winner_index].json()
            if task_after["version"] != winner["task_version"]:
                stats["lost_changes"] += 1
            if statuses.count(200) > 1:
                stats["invariant_violations"] += 1
        await _restore(owner, owner_csrf, project_id, tasks["A"], cols[0])
        await _check_invariants(owner, project_id, 22, stats)
    return stats


async def _category_b(owner, owner_csrf, project_id, clients, cols, tasks, rounds):
    stats = _new_stats()
    stats["pairs"] = rounds
    (client_one, csrf_one), (client_two, csrf_two) = clients[2], clients[3]
    for _ in range(rounds):
        board = await _check_invariants(owner, project_id, 22, stats)
        first = _append_payload(board, tasks["B1"], cols[1])
        second = _append_payload(board, tasks["B2"], cols[3])
        responses = await asyncio.gather(
            _post_move(client_one, csrf_one, tasks["B1"], first),
            _post_move(client_two, csrf_two, tasks["B2"], second),
        )
        for response in responses:
            _count_response(stats, response)
        after = await _get_board(owner, project_id)
        for response, task_id, target_col in (
            (responses[0], tasks["B1"], cols[1]),
            (responses[1], tasks["B2"], cols[3]),
        ):
            if response.status_code == 200:
                task_after = _find_task(after, task_id)
                payload = response.json()
                if (
                    task_after["column_id"] != target_col
                    or task_after["version"] != payload["task_version"]
                ):
                    stats["lost_changes"] += 1
        await _restore(owner, owner_csrf, project_id, tasks["B1"], cols[0])
        await _restore(owner, owner_csrf, project_id, tasks["B2"], cols[2])
        await _check_invariants(owner, project_id, 22, stats)
    return stats


async def _category_c(owner, owner_csrf, project_id, clients, cols, tasks, rounds):
    stats = _new_stats()
    stats["pairs"] = rounds
    (client_one, csrf_one), (client_two, csrf_two) = clients[4], clients[5]
    for _ in range(rounds):
        board = await _check_invariants(owner, project_id, 22, stats)
        first = _append_payload(board, tasks["C1"], cols[1])
        second = _append_payload(board, tasks["C2"], cols[2])
        responses = await asyncio.gather(
            _post_move(client_one, csrf_one, tasks["C1"], first),
            _post_move(client_two, csrf_two, tasks["C2"], second),
        )
        for response in responses:
            _count_response(stats, response)
        after = await _get_board(owner, project_id)
        for response, task_id, target_col, source_col in (
            (responses[0], tasks["C1"], cols[1], cols[0]),
            (responses[1], tasks["C2"], cols[2], cols[0]),
        ):
            task_after = _find_task(after, task_id)
            if response.status_code == 200:
                if (
                    task_after["column_id"] != target_col
                    or task_after["version"] != response.json()["task_version"]
                ):
                    stats["lost_changes"] += 1
            elif task_after["column_id"] != source_col:
                stats["lost_changes"] += 1
        await _restore(owner, owner_csrf, project_id, tasks["C1"], cols[0])
        await _restore(owner, owner_csrf, project_id, tasks["C2"], cols[0])
        await _check_invariants(owner, project_id, 22, stats)
    return stats


async def _category_d(owner, owner_csrf, project_id, clients, cols, tasks, rounds):
    stats = _new_stats()
    stats["pairs"] = rounds
    (client_one, csrf_one), (client_two, csrf_two) = clients[6], clients[7]
    for _ in range(rounds):
        board = await _check_invariants(owner, project_id, 22, stats)
        first = _append_payload(board, tasks["D1"], cols[1], prepend=True)
        second = _append_payload(board, tasks["D2"], cols[1])
        responses = await asyncio.gather(
            _post_move(client_one, csrf_one, tasks["D1"], first),
            _post_move(client_two, csrf_two, tasks["D2"], second),
        )
        for response in responses:
            _count_response(stats, response)
        after = await _get_board(owner, project_id)
        for response, task_id, source_col in (
            (responses[0], tasks["D1"], cols[0]),
            (responses[1], tasks["D2"], cols[2]),
        ):
            task_after = _find_task(after, task_id)
            if response.status_code == 200:
                # Вставка второй карточки в ту же колонку может сдвинуть позицию
                # и увеличить версию первой; изменение сохранено, пока карточка
                # активна в целевой колонке и версия не откатилась.
                if (
                    task_after["column_id"] != cols[1]
                    or task_after["version"] < response.json()["task_version"]
                ):
                    stats["lost_changes"] += 1
            elif task_after["column_id"] != source_col:
                stats["lost_changes"] += 1
        await _restore(owner, owner_csrf, project_id, tasks["D1"], cols[0])
        await _restore(owner, owner_csrf, project_id, tasks["D2"], cols[2])
        await _check_invariants(owner, project_id, 22, stats)
    return stats


async def _category_e(owner, owner_csrf, project_id, clients, cols, tasks, rounds):
    stats = _new_stats()
    stats["pairs"] = rounds
    (client_one, csrf_one), (client_two, csrf_two) = clients[8], clients[9]
    for _ in range(rounds):
        board = await _check_invariants(owner, project_id, 22, stats)
        target_tasks = _column_tasks(board, cols[1])
        prev_id, next_id = target_tasks[0]["id"], target_tasks[1]["id"]
        first = _slot_payload(board, tasks["E1"], cols[1], prev_id, next_id)
        second = _slot_payload(board, tasks["E2"], cols[1], prev_id, next_id)
        responses = await asyncio.gather(
            _post_move(client_one, csrf_one, tasks["E1"], first),
            _post_move(client_two, csrf_two, tasks["E2"], second),
        )
        for response in responses:
            _count_response(stats, response)
        after = await _get_board(owner, project_id)
        for response, task_id, source_col in (
            (responses[0], tasks["E1"], cols[0]),
            (responses[1], tasks["E2"], cols[2]),
        ):
            task_after = _find_task(after, task_id)
            if response.status_code == 200:
                if (
                    task_after["column_id"] != cols[1]
                    or task_after["version"] != response.json()["task_version"]
                ):
                    stats["lost_changes"] += 1
            elif task_after["column_id"] != source_col:
                stats["lost_changes"] += 1
        await _restore(owner, owner_csrf, project_id, tasks["E1"], cols[0])
        await _restore(owner, owner_csrf, project_id, tasks["E2"], cols[2])
        await _check_invariants(owner, project_id, 22, stats)
    return stats


async def _category_f(owner, owner_csrf, project_id, worker_clients, cols, tasks, rounds):
    stats = _new_stats()
    stats["workers"] = 5
    pairs = [
        (cols[0], cols[1], tasks["F1"]),
        (cols[2], cols[3], tasks["F2"]),
        (cols[4], cols[5], tasks["F3"]),
        (cols[6], cols[7], tasks["F4"]),
        (cols[8], cols[9], tasks["F5"]),
    ]
    attempts_per_worker = max(6, rounds // 5)

    async def worker(index: int) -> None:
        client, csrf = worker_clients[index]
        source_col, target_col, task_id = pairs[index]
        current_col = source_col
        initial_version = _find_task(await _get_board(owner, project_id), task_id)["version"]
        for step in range(attempts_per_worker):
            await asyncio.sleep(0.12 + 0.035 * index + 0.01 * step)
            board = await _get_board(client, project_id)
            target = target_col if current_col == source_col else source_col
            payload = _append_payload(board, task_id, target)
            response = await _post_move(client, csrf, task_id, payload)
            status = _count_response(stats, response)
            if status == 200:
                current_col = target
            else:
                current_col = _find_task(board, task_id)["column_id"]
        final_board = await _check_invariants(owner, project_id, 22, stats)
        task_after = _find_task(final_board, task_id)
        if task_after["column_id"] != source_col:
            stats["lost_changes"] += 1
        if (
            attempts_per_worker % 2 == 0
            and task_after["version"] != initial_version + attempts_per_worker
        ):
            # Перемещения соседних карточек не должны менять версию вне своей пары.
            stats["lost_changes"] += 1

    await asyncio.gather(*(worker(index) for index in range(5)))
    await _check_invariants(owner, project_id, 22, stats)
    return stats


async def _category_g(owner, owner_csrf, project_id, worker_clients, cols, tasks, rounds):
    stats = _new_stats()
    stats["workers"] = 5
    pairs = [
        (cols[0], cols[1], tasks["G1"]),
        (cols[2], cols[3], tasks["G2"]),
        (cols[4], cols[5], tasks["F3"]),
        (cols[6], cols[7], tasks["F4"]),
        (cols[8], cols[9], tasks["F5"]),
    ]
    rounds_completed = max(6, rounds // 5)
    for _ in range(rounds_completed):
        board = await _check_invariants(owner, project_id, 22, stats)
        snapshot = await _get_board(owner, project_id)
        responses = await asyncio.gather(
            *(
                _post_move(
                    worker_clients[index][0],
                    worker_clients[index][1],
                    task_id,
                    _append_payload(snapshot, task_id, target_col),
                )
                for index, (_source, target_col, task_id) in enumerate(pairs)
            )
        )
        for response in responses:
            _count_response(stats, response)
        after = await _get_board(owner, project_id)
        for response, (_source, target_col, task_id) in zip(responses, pairs, strict=True):
            if response.status_code == 200:
                task_after = _find_task(after, task_id)
                if (
                    task_after["column_id"] != target_col
                    or task_after["version"] != response.json()["task_version"]
                ):
                    stats["lost_changes"] += 1
        for source_col, _target_col, task_id in pairs:
            await _restore(owner, owner_csrf, project_id, task_id, source_col)
        await _check_invariants(owner, project_id, 22, stats)
    _ = board  # последний снимок уже проверен
    return stats


async def run(args: argparse.Namespace) -> dict[str, Any]:
    parsed_url = httpx.URL(args.base_url)
    if parsed_url.host not in ALLOWED_HOSTS:
        raise SystemExit("Отказ: только localhost/127.0.0.1.")
    state = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
    owner_account = state["accounts"]["owner"]
    owner = _owner_client(args.base_url, owner_account)
    owner_csrf = owner_account["csrf_token"]
    worker_sessions = state["accounts"]["workers"]
    clients = [
        (
            _client(args.base_url, worker_sessions[10 + index]),
            worker_sessions[10 + index]["csrf_token"],
        )
        for index in range(10)
    ]
    worker_clients = [
        (
            _client(args.base_url, worker_sessions[25 + index]),
            worker_sessions[25 + index]["csrf_token"],
        )
        for index in range(5)
    ]
    created_project_id: str | None = None
    project_name = f"FIX01 concurrency {uuid.uuid4().hex[:8]}"
    try:
        created = await owner.post(
            f"/api/v1/companies/{state['companies']['main']['id']}/projects",
            json={
                "name": project_name,
                "description": "Временный проект для категорий конкурентности",
                "visibility": "open",
            },
        )
        if created.status_code != 201:
            raise RuntimeError(f"project create failed: {created.status_code} {created.text}")
        created_project_id = created.json()["id"]
        board = await _get_board(owner, created_project_id)
        board_id = board["id"]
        for index in range(6):
            column_response = await owner.post(
                f"/api/v1/boards/{board_id}/columns",
                json={
                    "name": f"Доп. колонка {index + 1}",
                    "is_completed": False,
                    "expected_board_version": board["version"],
                },
            )
            if column_response.status_code != 201:
                raise RuntimeError(
                    f"column create failed: {column_response.status_code} {column_response.text}"
                )
            board = await _get_board(owner, created_project_id)
        if len(board["columns"]) != 10:
            raise RuntimeError(f"expected 10 columns, got {len(board['columns'])}")
        cols = [column["id"] for column in board["columns"]]
        tasks: dict[str, str] = {}
        for column_index, titles in COLUMN_LAYOUT.items():
            for title in titles:
                response = await owner.post(
                    f"/api/v1/projects/{created_project_id}/tasks",
                    json={
                        "title": f"{title} {uuid.uuid4().hex[:4]}",
                        "description": "",
                        "column_id": cols[column_index],
                    },
                )
                if response.status_code != 201:
                    raise RuntimeError(
                        f"task create failed: {response.status_code} {response.text}"
                    )
                tasks[title] = response.json()["id"]
        initial_board = await _check_invariants(owner, created_project_id, 22, _new_stats())
        if len(initial_board["columns"]) != 10:
            raise RuntimeError("board invariants lost columns")

        categories: dict[str, Any] = {}
        started = time.perf_counter()
        categories["A_same_card"] = await _category_a(
            owner, owner_csrf, created_project_id, clients, cols, tasks, 10
        )
        categories["B_diff_cards_disjoint_columns"] = await _category_b(
            owner, owner_csrf, created_project_id, clients, cols, tasks, max(30, args.rounds)
        )
        categories["C_diff_cards_same_source"] = await _category_c(
            owner, owner_csrf, created_project_id, clients, cols, tasks, 10
        )
        categories["D_diff_cards_same_target"] = await _category_d(
            owner, owner_csrf, created_project_id, clients, cols, tasks, 15
        )
        categories["E_diff_cards_same_slot"] = await _category_e(
            owner, owner_csrf, created_project_id, clients, cols, tasks, 10
        )
        categories["F_teamwork_pauses"] = await _category_f(
            owner, owner_csrf, created_project_id, worker_clients, cols, tasks, 30
        )
        categories["G_rapid_series_same_snapshot"] = await _category_g(
            owner, owner_csrf, created_project_id, worker_clients, cols, tasks, 30
        )
        elapsed = time.perf_counter() - started
        db_url = os.environ.get("PERFORMANCE_DATABASE_URL")
        db_problems: list[str] = []
        if db_url:
            parsed_db = make_url(db_url)
            if (parsed_db.database or "").endswith("_test"):
                db_problems = await _verify_db_invariants(db_url)
        for stats in categories.values():
            stats["conflict_share"] = (
                round(stats["conflicts_409"] / stats["attempts"], 4) if stats["attempts"] else 0.0
            )
            stats["success_share"] = (
                round(stats["successes"] / stats["attempts"], 4) if stats["attempts"] else 0.0
            )
        final_board = await _get_board(owner, created_project_id)
        final_problems = _verify_board(final_board, 22)
        return {
            "generated_at": datetime.now(UTC).isoformat(),
            "environment": {
                "base_url": args.base_url,
                "platform": sys.platform,
                "project_id": created_project_id,
                "board_id": board_id,
                "columns": 10,
                "tasks": 22,
                "duration_seconds": round(elapsed, 2),
                "csrf_and_sessions": "seed synthetic test sessions",
            },
            "categories": categories,
            "final_board": {
                "version": final_board["version"],
                "tasks": sum(len(column["tasks"]) for column in final_board["columns"]),
                "columns": len(final_board["columns"]),
                "problems": final_problems,
            },
            "database_problems": db_problems,
        }
    finally:
        if created_project_id is not None:
            delete = await owner.request(
                "DELETE",
                f"/api/v1/projects/{created_project_id}",
                json={"confirm_name": project_name},
            )
            if delete.status_code != 204:
                print(
                    f"WARN: cleanup project failed: {delete.status_code} {delete.text[:120]}",
                    file=sys.stderr,
                )
        await owner.aclose()
        await asyncio.gather(
            *(client.aclose() for client, _csrf in clients + worker_clients),
            return_exceptions=True,
        )


def main() -> None:
    args = parse_args()
    result = asyncio.run(run(args))
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(f"Результаты категорий сохранены: {args.output}")
    else:
        print(output)
    for name, stats in result["categories"].items():
        print(
            f"[concurrency-fix01] {name}: attempts={stats['attempts']} "
            f"success={stats['successes']} 409={stats['conflicts_409']} "
            f"share409={stats['conflict_share']} other={stats['other_expected_failures']} "
            f"internal={stats['internal_errors']} lost={stats['lost_changes']} "
            f"invariants={stats['invariant_violations']}",
            flush=True,
        )
    bad = [
        name
        for name, stats in result["categories"].items()
        if stats["internal_errors"]
        or stats["lost_changes"]
        or stats["invariant_violations"]
        or stats["other_expected_failures"]
    ]
    if bad or result["final_board"]["problems"] or result["database_problems"]:
        raise SystemExit(
            f"Есть проблемы конкурентных категорий: {bad}, "
            f"final={result['final_board']['problems']}, db={result['database_problems']}"
        )


if __name__ == "__main__":
    main()
