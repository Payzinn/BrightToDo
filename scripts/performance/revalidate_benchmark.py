"""Измерение стоимости периодической ревалидации WebSocket-соединений."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class DummyConnection:
    def __init__(self, session_token_hash: str, project_id, signature):
        self.session_token_hash = session_token_hash
        self.project_id = project_id
        self.signature = signature
        self.closed = False
        self.close_request: tuple[int, str] | None = None
        self.sync_reasons: list[str] = []

    def request_close(self, code: int, reason: str) -> None:
        self.close_request = (code, reason)

    def offer_sync(self, reason: str) -> None:
        self.sync_reasons.append(reason)


def main() -> None:
    parser = argparse.ArgumentParser(description="Стоимость ревалидации WS")
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--output", default="")
    args = parser.parse_args()
    state = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
    database_url = os.environ.get("PERFORMANCE_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Не задан PERFORMANCE_DATABASE_URL/DATABASE_URL.")
    parsed = make_url(database_url)
    database = parsed.database or ""
    if not database.endswith("_test") or database == "_test":
        raise SystemExit("Проверка ревалидации разрешена только для тестовой базы *_test.")
    if (parsed.host or "").lower() not in {"127.0.0.1", "localhost", "::1", "postgres"}:
        raise SystemExit("Проверка ревалидации разрешена только для локальной PostgreSQL.")
    os.environ["DATABASE_URL"] = database_url
    os.environ.setdefault("APP_ENV", "testing")

    from app.core.security import hash_session_token
    from app.db.session import dispose_engine, get_engine, get_session_factory
    from app.modules.realtime.access import load_connection_context
    from app.modules.realtime.manager import RealtimeManager

    counter = {"queries": 0, "rows": 0, "active": False}

    def before(conn, cursor, statement, parameters, context, executemany):
        if counter["active"]:
            counter["queries"] += 1

    def after(conn, cursor, statement, parameters, context, executemany):
        if counter["active"]:
            counter["rows"] += max(cursor.rowcount or 0, 0)

    async def scenario() -> dict:
        sync_engine = get_engine().sync_engine
        event.listen(sync_engine, "before_cursor_execute", before)
        event.listen(sync_engine, "after_cursor_execute", after)
        project_id = state["projects"]["100"]["project_id"]
        import uuid

        project_uuid = uuid.UUID(project_id)
        sessions = state["accounts"]["workers"]
        report: dict[str, object] = {}
        for connections_count in (10, 25, 50, 100):
            selected = sessions[:connections_count]
            prepared = []
            counter.update(queries=0, rows=0, active=True)
            started = time.perf_counter()
            async with get_session_factory()() as db:
                for session in selected:
                    token_hash = hash_session_token(session["session_token"])
                    context = await load_connection_context(
                        db,
                        project_id=project_uuid,
                        session_token_hash=token_hash,
                    )
                    prepared.append(
                        (
                            token_hash,
                            DummyConnection(token_hash, project_uuid, context.signature),
                        )
                    )
            counter["active"] = False
            init_ms = (time.perf_counter() - started) * 1000.0
            init_queries = counter["queries"]
            manager = RealtimeManager()
            cycles = 5
            cycle_queries: list[int] = []
            cycle_ms: list[float] = []
            for _ in range(cycles):
                counter.update(queries=0, rows=0, active=True)
                cycle_start = time.perf_counter()
                await manager.revalidate_connections([conn for _, conn in prepared])
                cycle_ms.append((time.perf_counter() - cycle_start) * 1000.0)
                counter["active"] = False
                cycle_queries.append(counter["queries"])
            for _, conn in prepared:
                assert conn.close_request is None, conn.close_request
                assert conn.sync_reasons == [], conn.sync_reasons
            median_queries = statistics.median(cycle_queries)
            interval = int(os.environ.get("REALTIME_REVALIDATE_SECONDS", "15"))
            cycles_per_minute = 60.0 / interval
            report[str(connections_count)] = {
                "connections": connections_count,
                "init_queries_total": init_queries,
                "init_queries_per_connection": round(init_queries / connections_count, 2),
                "init_ms": round(init_ms, 2),
                "cycle_queries_median": median_queries,
                "cycle_queries_samples": cycle_queries,
                "cycle_ms_median": round(statistics.median(cycle_ms), 2),
                "cycle_ms_max": round(max(cycle_ms), 2),
                "queries_per_minute_at_interval": round(median_queries * cycles_per_minute, 1),
                "interval_seconds": interval,
                "per_connection_cycle_ms": round(
                    statistics.median(cycle_ms) / connections_count, 3
                ),
            }
        await dispose_engine()
        return report

    output = _run(scenario())
    text_output = json.dumps(output, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text_output, encoding="utf-8")
        print(f"Результаты ревалидации сохранены: {args.output}")
    else:
        print(text_output)


def _run(coro):
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(coro)
    return asyncio.run(coro)


if __name__ == "__main__":
    main()
