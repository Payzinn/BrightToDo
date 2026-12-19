"""Uvicorn-обёртка для локальных измерений стабильности.

Запускает то же приложение BrightToDo и периодически записывает в файл число
активных asyncio-задач и WebSocket-соединений. Используется только локальным
инструментом scripts/performance/stability.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import uvicorn


class ProbeServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, probe_file: Path) -> None:
        super().__init__(config)
        self.probe_file = probe_file
        self._probe_task: asyncio.Task[None] | None = None

    async def serve(self, sockets=None) -> None:
        from app.main import app as fastapi_app

        async def write_probe() -> None:
            while True:
                manager = getattr(fastapi_app.state, "realtime_manager", None)
                payload = {
                    "timestamp": time.time(),
                    "pid": os.getpid(),
                    "asyncio_tasks": max(0, len(asyncio.all_tasks()) - 1),
                    "ws_connections": manager.connection_count() if manager else None,
                }
                temporary = self.probe_file.with_suffix(".tmp")
                temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                os.replace(temporary, self.probe_file)
                await asyncio.sleep(1.0)

        self._probe_task = asyncio.create_task(write_probe(), name="perf-probe")
        try:
            await super().serve(sockets=sockets)
        finally:
            if self._probe_task is not None:
                self._probe_task.cancel()
                try:
                    await self._probe_task
                except asyncio.CancelledError:
                    pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальный Uvicorn с probe-метриками")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--probe-file", required=True)
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("Отказ: probe-сервер разрешён только для localhost/127.0.0.1.")
    config = uvicorn.Config(
        "app.main:app",
        host=args.host,
        port=args.port,
        loop="app.core.event_loop:create_event_loop",
        log_level="info",
        access_log=False,
        timeout_graceful_shutdown=5,
        proxy_headers=False,
    )
    server = ProbeServer(config, Path(args.probe_file))
    started = time.time()
    print(f"probe-server started at {datetime.fromtimestamp(started, UTC).isoformat()}")
    server.run()


if __name__ == "__main__":
    main()
