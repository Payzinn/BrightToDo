"""Аудит SQL-запросов и EXPLAIN (ANALYZE, BUFFERS) на изолированной базе."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SQL-аудит BrightToDo")
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--output", default="")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    state = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
    database_url = os.environ.get("PERFORMANCE_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Не задан PERFORMANCE_DATABASE_URL/DATABASE_URL.")
    parsed = make_url(database_url)
    database = parsed.database or ""
    if not database.endswith("_test") or database == "_test":
        raise SystemExit("SQL-аудит разрешён только для тестовой базы *_test.")
    if (parsed.host or "").lower() not in {"127.0.0.1", "localhost", "::1", "postgres"}:
        raise SystemExit("SQL-аудит разрешён только для локальной тестовой PostgreSQL.")
    os.environ["DATABASE_URL"] = database_url
    os.environ.setdefault("APP_ENV", "testing")
    os.environ.setdefault("SESSION_COOKIE_SECURE", "false")

    from sqlalchemy import event

    from app.db.session import dispose_engine, get_engine
    from app.main import app

    counter = {"sql": 0, "select_rows": 0, "dml_rows": 0, "active": False, "statements": []}

    def before(conn, cursor, statement, parameters, context, executemany):
        if counter["active"]:
            counter["sql"] += 1
            if len(counter["statements"]) < 20:
                counter["statements"].append(statement.lstrip().split(None, 2)[0].upper())

    def after(conn, cursor, statement, parameters, context, executemany):
        if not counter["active"]:
            return
        command = statement.lstrip().split(None, 1)[0].upper()
        rows = max(cursor.rowcount or 0, 0)
        if command in {"UPDATE", "INSERT", "DELETE"}:
            counter["dml_rows"] += rows
        elif command in {"SELECT", "WITH"}:
            counter["select_rows"] += rows

    async def scenario() -> dict:
        sync_engine = get_engine().sync_engine
        event.listen(sync_engine, "before_cursor_execute", before)
        event.listen(sync_engine, "after_cursor_execute", after)
        owner = state["accounts"]["owner"]
        headers = {
            "Cookie": owner["cookie_header"],
            "X-CSRF-Token": owner["csrf_token"],
        }
        results: dict[str, dict] = {}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://audit.local",
            follow_redirects=False,
            timeout=60,
        ) as client:

            async def measure(label: str, method: str, path: str, **kwargs) -> httpx.Response:
                extra_headers = kwargs.pop("extra_headers", {})
                request_headers = {**headers, **extra_headers}
                counter.update(sql=0, select_rows=0, dml_rows=0, active=True, statements=[])
                started = time.perf_counter()
                try:
                    response = await client.request(
                        method,
                        path,
                        headers=request_headers,
                        **kwargs,
                    )
                finally:
                    counter["active"] = False
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                results[label] = {
                    "status": response.status_code,
                    "sql": counter["sql"],
                    "select_rows": counter["select_rows"],
                    "dml_rows": counter["dml_rows"],
                    "ms": round(elapsed_ms, 2),
                    "bytes": len(response.content),
                    "statements": list(counter["statements"]),
                }
                return response

            await measure("dashboard_html", "GET", "/dashboard")
            await measure("companies_api", "GET", "/api/v1/companies")
            main_company_id = state["companies"]["main"]["id"]
            await measure("projects_api", "GET", f"/api/v1/companies/{main_company_id}/projects")
            for size in ("25", "100", "500", "1000", "3000"):
                profile = state["projects"][size]
                project_id = profile["project_id"]
                task_id = profile["sample_task_ids"][0]
                await measure(f"board_html_{size}", "GET", f"/projects/{project_id}")
                await measure(f"board_json_{size}", "GET", f"/api/v1/projects/{project_id}/board")
                if size == "1000":
                    await measure(f"task_open_{size}", "GET", f"/api/v1/tasks/{task_id}")
                    await measure(
                        f"task_history_{size}",
                        "GET",
                        f"/api/v1/tasks/{task_id}/history?limit=10&offset=0",
                    )
            profile = state["projects"]["100"]
            project_id = profile["project_id"]
            todo_id = profile["columns"]["todo"]
            progress_id = profile["columns"]["progress"]
            create = await measure(
                "task_create_100",
                "POST",
                f"/api/v1/projects/{project_id}/tasks",
                json={
                    "title": "SQL audit temp task",
                    "description": "Временная задача SQL-аудита.",
                    "column_id": todo_id,
                    "priority": "normal",
                },
            )
            created = create.json()
            task_id = created["id"]
            version = created["version"]
            edit = await measure(
                "task_edit_100",
                "PATCH",
                f"/api/v1/tasks/{task_id}",
                json={
                    "title": "SQL audit temp task edited",
                    "description": "Обновлено.",
                    "priority": "high",
                    "expected_task_version": version,
                },
            )
            version = edit.json()["version"]
            assign = await measure(
                "task_assign_100",
                "POST",
                f"/api/v1/tasks/{task_id}/assign",
                json={
                    "assignee_member_id": state["member_ids"]["manager"],
                    "expected_task_version": version,
                },
            )
            version = assign.json()["version"]
            board_version = assign.json()["board_version"]
            board_snapshot = (
                await client.get(
                    f"/api/v1/projects/{project_id}/board",
                    headers=headers,
                )
            ).json()
            progress_column = next(
                column for column in board_snapshot["columns"] if column["id"] == progress_id
            )
            remaining_target_ids = [
                item["id"] for item in progress_column["tasks"] if item["id"] != task_id
            ]
            move = await measure(
                "task_move_100",
                "POST",
                f"/api/v1/tasks/{task_id}/move",
                json={
                    "target_column_id": progress_id,
                    "target_position": 0,
                    "expected_task_version": version,
                    "expected_board_version": board_version,
                    "target_prev_task_id": None,
                    "target_next_task_id": remaining_target_ids[0]
                    if remaining_target_ids
                    else None,
                },
            )
            version = move.json()["task_version"]
            await measure(
                "task_delete_100",
                "DELETE",
                f"/api/v1/tasks/{task_id}",
                extra_headers={"Content-Type": "application/json"},
                content=json.dumps({"confirm": True, "expected_task_version": version}),
            )
        await dispose_engine()

        psycopg_dsn = (
            parsed.set(drivername="postgresql").render_as_string(hide_password=False)
            if parsed.drivername == "postgresql+psycopg"
            else parsed.render_as_string(hide_password=False)
        )
        import psycopg

        explain_results: dict[str, object] = {}
        with psycopg.connect(psycopg_dsn) as conn:
            board_1000 = state["projects"]["1000"]
            task_1000 = board_1000["sample_task_ids"][0]
            explain_queries = {
                "board_tasks_1000": (
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
                    "SELECT t.id, t.column_id, t.title, t.priority, t.due_date, "
                    "t.assignee_member_id, t.position, t.version, t.completed_at, "
                    "u.display_name, u.email "
                    "FROM tasks t "
                    "LEFT JOIN company_members cm ON cm.id = t.assignee_member_id "
                    "LEFT JOIN users u ON u.id = cm.user_id "
                    "WHERE t.board_id = %s AND t.archived_at IS NULL "
                    "ORDER BY t.column_id, t.position, t.id",
                    (board_1000["board_id"],),
                ),
                "task_history": (
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
                    "SELECT id, task_id, actor_id, event_type, created_at, changes "
                    "FROM task_events WHERE task_id = %s "
                    "ORDER BY created_at DESC, id DESC LIMIT 10 OFFSET 0",
                    (task_1000,),
                ),
                "projects_list": (
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
                    "SELECT * FROM projects WHERE company_id = %s "
                    "ORDER BY archived_at IS NOT NULL, lower(name), id",
                    (state["companies"]["main"]["id"],),
                ),
            }
            for name, (sql, params) in explain_queries.items():
                plan = conn.execute(sql, params).fetchone()[0]
                entry = plan[0] if isinstance(plan, list) else plan
                explain_results[name] = {
                    "planning_time_ms": entry.get("Planning Time"),
                    "execution_time_ms": entry.get("Execution Time"),
                    "root_node": entry["Plan"].get("Node Type"),
                    "index_names": sorted(
                        {
                            node.get("Index Name")
                            for node in _walk_plan(entry["Plan"])
                            if node.get("Index Name")
                        }
                    ),
                    "shared_hit_blocks": entry["Plan"].get("Shared Hit Blocks"),
                    "shared_read_blocks": entry["Plan"].get("Shared Read Blocks"),
                }
        return {"queries": results, "explain": explain_results}

    output = _run(scenario())
    text_output = json.dumps(output, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text_output, encoding="utf-8")
        print(f"SQL-аудит сохранён: {args.output}")
    else:
        print(text_output)


def _run(coro):
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(coro)
    return asyncio.run(coro)


def _walk_plan(node: dict):
    yield node
    for child in node.get("Plans", []) or []:
        yield from _walk_plan(child)


if __name__ == "__main__":
    main()
