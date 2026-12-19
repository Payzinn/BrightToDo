"""Ограниченная по времени проверка стабильности BrightToDo.

Запускает умеренную смешанную нагрузку (WebSocket-наблюдатели, правки,
перемещения, открытие досок, переподключения) и периодически снимает метрики
процесса, PostgreSQL и probe-файла сервера. Работает только с локальным
стендом и тестовой базой *_test.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg
from sqlalchemy.engine import make_url
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
PROBE_HOSTS = ALLOWED_HOSTS | {"postgres"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Проверка стабильности BrightToDo")
    parser.add_argument("--base-url", default="http://127.0.0.1:8011")
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--duration", type=int, default=300)
    parser.add_argument("--sample-interval", type=int, default=15)
    parser.add_argument("--ws-clients", type=int, default=25)
    parser.add_argument("--active-workers", type=int, default=5)
    parser.add_argument("--settle-seconds", type=int, default=10)
    parser.add_argument("--spawn-server", action="store_true")
    parser.add_argument("--server-pid", type=int, default=0)
    parser.add_argument("--probe-file", default="")
    parser.add_argument("--database-url", default="")
    parser.add_argument("--output", default="")
    return parser.parse_args()


def _psycopg_dsn(database_url: str) -> str:
    parsed = make_url(database_url)
    if parsed.drivername == "postgresql+psycopg":
        parsed = parsed.set(drivername="postgresql")
    return parsed.render_as_string(hide_password=False)


def _validate_database_url(database_url: str) -> str:
    parsed = make_url(database_url)
    database = parsed.database or ""
    if not database.endswith("_test") or database == "_test":
        raise SystemExit("Отказ: stability разрешён только для тестовой базы *_test.")
    if (parsed.host or "").lower() not in PROBE_HOSTS:
        raise SystemExit("Отказ: допустима только локальная тестовая PostgreSQL.")
    return database_url


class ProcessSampler:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._last_cpu_seconds: float | None = None
        self._last_wall: float | None = None
        if os.name == "nt":
            self._open_process = ctypes.windll.kernel32.OpenProcess
            self._close_handle = ctypes.windll.kernel32.CloseHandle
            self._get_times = ctypes.windll.kernel32.GetProcessTimes
            self._get_memory = ctypes.windll.psapi.GetProcessMemoryInfo

    def _windows_times(self, handle: int) -> float:
        class FileTime(ctypes.Structure):
            _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]

        creation = FileTime()
        exit_time = FileTime()
        kernel = FileTime()
        user = FileTime()
        ok = self._get_times(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            raise OSError("GetProcessTimes failed")
        ticks = ((kernel.high << 32) | kernel.low) + ((user.high << 32) | user.low)
        return ticks / 10_000_000.0

    def _windows_memory(self, handle: int) -> tuple[int, int]:
        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_uint32),
                ("PageFaultCount", ctypes.c_uint32),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(ProcessMemoryCounters)
        ok = self._get_memory(handle, ctypes.byref(counters), counters.cb)
        if not ok:
            raise OSError("GetProcessMemoryInfo failed")
        return int(counters.WorkingSetSize), int(counters.PeakWorkingSetSize)

    def _sample_windows(self) -> tuple[int, int, float]:
        handle = self._open_process(0x0400 | 0x0010, False, self.pid)
        if not handle:
            raise OSError(f"OpenProcess failed for pid {self.pid}")
        try:
            rss, peak = self._windows_memory(handle)
            cpu = self._windows_times(handle)
            return rss, peak, cpu
        finally:
            self._close_handle(handle)

    def _sample_linux(self) -> tuple[int, int, float]:
        raw_stat = Path(f"/proc/{self.pid}/stat").read_text(encoding="utf-8")
        fields = raw_stat.rsplit(")", 1)[1].split()
        ticks = os.sysconf("SC_CLK_TCK")
        cpu = (int(fields[11]) + int(fields[12])) / float(ticks)
        status = Path(f"/proc/{self.pid}/status").read_text(encoding="utf-8")
        rss_kb = 0
        peak_kb = 0
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                rss_kb = int(line.split()[1])
            elif line.startswith("VmHWM:"):
                peak_kb = int(line.split()[1])
        return rss_kb * 1024, peak_kb * 1024, cpu

    def sample(self) -> dict[str, Any]:
        wall = time.perf_counter()
        if os.name == "nt":
            rss, peak, cpu = self._sample_windows()
        else:
            rss, peak, cpu = self._sample_linux()
        cpu_percent: float | None = None
        if self._last_cpu_seconds is not None and self._last_wall is not None:
            elapsed = wall - self._last_wall
            if elapsed > 0:
                cpu_percent = round((cpu - self._last_cpu_seconds) / elapsed * 100.0, 2)
        self._last_cpu_seconds = cpu
        self._last_wall = wall
        return {
            "rss_mb": round(rss / (1024 * 1024), 2),
            "peak_rss_mb": round(peak / (1024 * 1024), 2),
            "cpu_percent": cpu_percent,
        }


class DatabaseSampler:
    def __init__(self, database_url: str) -> None:
        self.connection = psycopg.connect(
            _psycopg_dsn(database_url), autocommit=True, connect_timeout=5
        )

    def sample(self) -> dict[str, Any]:
        row = self.connection.execute(
            """
            SELECT
                count(*) FILTER (WHERE pid <> pg_backend_pid()),
                count(*) FILTER (WHERE pid <> pg_backend_pid() AND state = 'active'),
                count(*) FILTER (WHERE pid <> pg_backend_pid() AND state = 'idle'),
                count(*) FILTER (
                    WHERE pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'
                ),
                count(*) FILTER (WHERE pid <> pg_backend_pid() AND wait_event_type = 'Lock'),
                coalesce(extract(epoch FROM max(now() - xact_start)), 0)::float,
                count(*) FILTER (
                    WHERE pid <> pg_backend_pid()
                      AND application_name = 'brighttodo_realtime_listener'
                )
            FROM pg_stat_activity
            WHERE datname = current_database()
            """
        ).fetchone()
        waiting_locks = self.connection.execute(
            "SELECT count(*) FROM pg_locks WHERE NOT granted"
        ).fetchone()[0]
        assert row is not None
        return {
            "connections": int(row[0]),
            "active": int(row[1]),
            "idle": int(row[2]),
            "idle_in_transaction": int(row[3]),
            "lock_waiting_connections": int(row[4]),
            "max_transaction_seconds": round(float(row[5]), 3),
            "listener_connections": int(row[6]),
            "waiting_locks": int(waiting_locks),
        }

    def close(self) -> None:
        self.connection.close()


@dataclass
class Counters:
    board_events: int = 0
    sync_required: int = 0
    mutations_ok: int = 0
    mutation_conflicts: int = 0
    board_reads_ok: int = 0
    board_read_errors: int = 0
    html_reads_ok: int = 0
    html_read_errors: int = 0
    health_failures: int = 0
    ready_failures: int = 0
    ws_connects: int = 0
    ws_disconnects: int = 0
    ws_reconnects: int = 0
    churn_cycles: int = 0
    errors: int = 0


def _read_probe(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _ws_url(base_url: str, project_id: str) -> str:
    ws_base = base_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    return f"{ws_base}/api/v1/projects/{project_id}/board/ws"


async def _connect_ws(base_url: str, project_id: str, session: dict[str, Any]):
    return await connect(
        _ws_url(base_url, project_id),
        origin=base_url,
        additional_headers={"Cookie": session["session_cookie"]},
        open_timeout=10,
        max_size=1024 * 1024,
    )


def _make_client(base_url: str, session: dict[str, Any]) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        headers={"Cookie": session["cookie_header"]},
        follow_redirects=False,
        timeout=30.0,
    )


async def _measure_http(client: httpx.AsyncClient, path: str) -> tuple[int, float, int]:
    started = time.perf_counter()
    response = await client.get(path)
    elapsed = (time.perf_counter() - started) * 1000.0
    return response.status_code, elapsed, len(response.content)


async def run_scenario(args: argparse.Namespace, state: dict[str, Any]) -> dict[str, Any]:
    base_url = args.base_url.rstrip("/")
    url = httpx.URL(base_url)
    if url.host not in ALLOWED_HOSTS:
        raise SystemExit("Отказ: stability разрешён только для localhost/127.0.0.1.")
    database_url = _validate_database_url(
        args.database_url
        or os.environ.get("PERFORMANCE_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or ""
    )
    if args.duration < 30:
        raise SystemExit("Отказ: минимальная длительность stability — 30 секунд.")
    if args.sample_interval < 1:
        raise SystemExit("Отказ: интервал выборки должен быть положительным.")
    project = state["projects"]["100"]
    project_id = project["project_id"]
    todo_id = project["columns"]["todo"]
    progress_id = project["columns"]["progress"]
    sample_task_ids = project["sample_task_ids"]
    workers = state["accounts"]["workers"]
    observers = state["accounts"]["observers"]
    if args.ws_clients > 100 or args.ws_clients < 1:
        raise SystemExit("Отказ: число WebSocket-клиентов должно быть от 1 до 100.")
    max_steady = min(args.ws_clients, len(workers[:90]) + len(observers))
    steady_sessions = (workers[:90] + observers)[:max_steady]
    active_sessions = workers[90 : 90 + args.active_workers]
    churn_sessions = workers[95:100]
    if len(active_sessions) < 2 or len(churn_sessions) < 1:
        raise SystemExit("Отказ: недостаточно сессий для активных и churn-клиентов.")

    probe_file = Path(args.probe_file) if args.probe_file else None
    server_process: subprocess.Popen[bytes] | None = None
    server_log_path: Path | None = None
    server_log_handle = None
    if args.spawn_server:
        parsed = httpx.URL(base_url)
        if parsed.scheme != "http":
            raise SystemExit("Отказ: --spawn-server поддерживает только http://localhost.")
        if not os.environ.get("CSRF_SECRET"):
            raise SystemExit("Отказ: для --spawn-server нужен CSRF_SECRET как при seed.")
        temp_dir = Path(tempfile.gettempdir())
        probe_file = temp_dir / f"brighttodo-stability-probe-{os.getpid()}.json"
        server_log_path = temp_dir / f"brighttodo-stability-server-{os.getpid()}.log"
        env = os.environ.copy()
        env.update(
            {
                "DATABASE_URL": database_url,
                "APP_ENV": "testing",
                "APP_DEBUG": "false",
                "SESSION_COOKIE_SECURE": "false",
                "ALLOWED_ORIGINS": "",
                "REALTIME_REVALIDATE_SECONDS": os.environ.get("REALTIME_REVALIDATE_SECONDS", "15"),
                "PYTHONUNBUFFERED": "1",
            }
        )
        server_log_handle = server_log_path.open("wb")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        server_process = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "scripts" / "performance" / "probe_server.py"),
                "--host",
                parsed.host or "127.0.0.1",
                "--port",
                str(parsed.port or 80),
                "--probe-file",
                str(probe_file),
            ],
            cwd=ROOT,
            env=env,
            stdout=server_log_handle,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        process_pid = server_process.pid
    else:
        if not args.server_pid:
            raise SystemExit("Укажите --spawn-server или --server-pid для замера процесса.")
        if not probe_file:
            raise SystemExit("Для замера asyncio-задач укажите --probe-file или --spawn-server.")
        process_pid = args.server_pid

    counters = Counters()
    process_sampler: ProcessSampler | None = None
    db_sampler: DatabaseSampler | None = None
    start_wall = datetime.now(UTC)
    environment = {
        "base_url": base_url,
        "https": base_url.startswith("https://"),
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "server_pid": process_pid,
        "duration_seconds": args.duration,
        "sample_interval_seconds": args.sample_interval,
        "settle_seconds": args.settle_seconds,
        "ws_clients": len(steady_sessions),
        "active_workers": len(active_sessions),
        "board_size": 100,
        "revalidate_seconds": int(os.environ.get("REALTIME_REVALIDATE_SECONDS", "15")),
        "started_at": start_wall.isoformat(),
    }
    samples: list[dict[str, Any]] = []
    phase = "before"

    async def http_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=base_url,
            headers={"Cookie": state["accounts"]["owner"]["cookie_header"]},
            follow_redirects=False,
            timeout=30.0,
        )

    async def wait_ready(client: httpx.AsyncClient, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if server_process is not None and server_process.poll() is not None:
                startup_log = (
                    server_log_path.read_text(encoding="utf-8", errors="replace")
                    if server_log_path
                    else ""
                )
                raise RuntimeError(f"Probe-сервер завершился до готовности: {startup_log[:1000]}")
            try:
                response = await client.get("/ready")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.25)
        raise RuntimeError("Сервер не стал ready за отведённое время.")

    async def take_sample(client: httpx.AsyncClient, label: str) -> dict[str, Any]:
        assert process_sampler is not None and db_sampler is not None
        process_metrics = await asyncio.to_thread(process_sampler.sample)
        db_metrics = await asyncio.to_thread(db_sampler.sample)
        health_started = time.perf_counter()
        try:
            health_response = await client.get("/health")
            health_status = health_response.status_code
            health_ms = (time.perf_counter() - health_started) * 1000.0
        except httpx.HTTPError:
            health_status = 0
            health_ms = (time.perf_counter() - health_started) * 1000.0
        ready_started = time.perf_counter()
        try:
            ready_response = await client.get("/ready")
            ready_status = ready_response.status_code
            ready_ms = (time.perf_counter() - ready_started) * 1000.0
        except httpx.HTTPError:
            ready_status = 0
            ready_ms = (time.perf_counter() - ready_started) * 1000.0
        if health_status != 200:
            counters.health_failures += 1
        if ready_status != 200:
            counters.ready_failures += 1
        probe = await asyncio.to_thread(_read_probe, probe_file) if probe_file is not None else None
        return {
            "phase": phase,
            "label": label,
            "elapsed_seconds": round((datetime.now(UTC) - start_wall).total_seconds(), 2),
            **process_metrics,
            "postgres": db_metrics,
            "probe": probe,
            "health_status": health_status,
            "health_ms": round(health_ms, 2),
            "ready_status": ready_status,
            "ready_ms": round(ready_ms, 2),
            "counters": dict(counters.__dict__),
        }

    steady_sockets: list[Any] = []
    clients: list[httpx.AsyncClient] = []
    stop_event = asyncio.Event()

    async def reader(ws) -> None:
        try:
            async for raw in ws:
                message = json.loads(raw)
                kind = message.get("type")
                if kind == "board.changed":
                    counters.board_events += 1
                elif kind == "sync.required":
                    counters.sync_required += 1
        except ConnectionClosed:
            if not stop_event.is_set():
                counters.errors += 1
        except Exception:  # noqa: BLE001
            counters.errors += 1

    async def editor_worker(session: dict[str, Any], index: int) -> None:
        client = _make_client(base_url, session)
        clients.append(client)
        task_id = sample_task_ids[index]
        version = 1
        cycle = 0
        try:
            task_response = await client.get(f"/api/v1/tasks/{task_id}")
            if task_response.status_code == 200:
                version = task_response.json()["version"]
            else:
                counters.errors += 1
            while not stop_event.is_set():
                cycle += 1
                response = await client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers={"X-CSRF-Token": session["csrf_token"]},
                    json={
                        "title": f"Stability worker {index} cycle {cycle}",
                        "expected_task_version": version,
                    },
                )
                if response.status_code == 200:
                    counters.mutations_ok += 1
                    version = response.json()["version"]
                elif response.status_code == 409:
                    counters.mutation_conflicts += 1
                    fresh = await client.get(f"/api/v1/tasks/{task_id}")
                    if fresh.status_code == 200:
                        version = fresh.json()["version"]
                    else:
                        counters.errors += 1
                elif response.status_code >= 500:
                    counters.errors += 1
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=0.35)
                except TimeoutError:
                    pass
        except httpx.HTTPError:
            if not stop_event.is_set():
                counters.errors += 1
        finally:
            await client.aclose()

    async def mover_worker(session: dict[str, Any]) -> None:
        client = _make_client(base_url, session)
        clients.append(client)
        task_id = sample_task_ids[5]
        cycle = 0
        target_column = progress_id
        try:
            while not stop_event.is_set():
                cycle += 1
                task_response = await client.get(f"/api/v1/tasks/{task_id}")
                board_response = await client.get(f"/api/v1/projects/{project_id}/board")
                if task_response.status_code != 200 or board_response.status_code != 200:
                    counters.errors += 1
                    await asyncio.sleep(0.5)
                    continue
                task_payload = task_response.json()
                target_column = todo_id if task_payload["column_id"] == progress_id else progress_id
                response = await client.post(
                    f"/api/v1/tasks/{task_id}/move",
                    headers={"X-CSRF-Token": session["csrf_token"]},
                    json={
                        "target_column_id": target_column,
                        "target_position": 0,
                        "expected_task_version": task_payload["version"],
                        "expected_board_version": board_response.json()["version"],
                    },
                )
                if response.status_code == 200:
                    counters.mutations_ok += 1
                elif response.status_code == 409:
                    counters.mutation_conflicts += 1
                elif response.status_code >= 500:
                    counters.errors += 1
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=0.6)
                except TimeoutError:
                    pass
        except httpx.HTTPError:
            if not stop_event.is_set():
                counters.errors += 1
        finally:
            await client.aclose()

    async def board_reader() -> None:
        client = _make_client(base_url, state["accounts"]["owner"])
        clients.append(client)
        board_latencies: list[float] = []
        html_latencies: list[float] = []
        cycle = 0
        try:
            while not stop_event.is_set():
                cycle += 1
                try:
                    board_status, board_ms, _ = await _measure_http(
                        client, f"/api/v1/projects/{project_id}/board"
                    )
                    if board_status == 200:
                        counters.board_reads_ok += 1
                        board_latencies.append(board_ms)
                    else:
                        counters.board_read_errors += 1
                    if cycle % 3 == 0:
                        html_status, html_ms, _ = await _measure_http(
                            client, f"/projects/{project_id}"
                        )
                        if html_status == 200:
                            counters.html_reads_ok += 1
                            html_latencies.append(html_ms)
                        else:
                            counters.html_read_errors += 1
                    if cycle % 5 == 0:
                        dashboard_status, _, _ = await _measure_http(client, "/dashboard")
                        if dashboard_status != 200:
                            counters.errors += 1
                except httpx.HTTPError:
                    counters.errors += 1
                    counters.board_read_errors += 1
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)
                except TimeoutError:
                    pass
        finally:
            counters_summary["board_http_p50_ms"] = (
                round(statistics.median(board_latencies), 2) if board_latencies else None
            )
            counters_summary["board_http_p95_ms"] = (
                round(statistics.quantiles(board_latencies, n=20)[18], 2)
                if len(board_latencies) >= 2
                else None
            )
            counters_summary["html_http_p50_ms"] = (
                round(statistics.median(html_latencies), 2) if html_latencies else None
            )
            await client.aclose()

    async def churn_worker() -> None:
        cycle = 0
        active_ws = None
        try:
            while not stop_event.is_set():
                session = churn_sessions[cycle % len(churn_sessions)]
                cycle += 1
                try:
                    active_ws = await _connect_ws(base_url, project_id, session)
                    counters.ws_connects += 1
                    if cycle > len(churn_sessions):
                        counters.ws_reconnects += 1
                    first = json.loads(await asyncio.wait_for(active_ws.recv(), timeout=8))
                    if first != {"type": "sync.required", "reason": "connected"}:
                        counters.errors += 1
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and not stop_event.is_set():
                        try:
                            await asyncio.wait_for(active_ws.recv(), timeout=0.2)
                        except TimeoutError:
                            continue
                        except ConnectionClosed:
                            break
                    await active_ws.close()
                    active_ws = None
                    counters.ws_disconnects += 1
                    counters.churn_cycles += 1
                except (ConnectionClosed, OSError, TimeoutError, InvalidStatus, ValueError):
                    counters.errors += 1
                finally:
                    if active_ws is not None:
                        try:
                            await active_ws.close()
                        except Exception:  # noqa: BLE001
                            pass
                        active_ws = None
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                except TimeoutError:
                    pass
        finally:
            if active_ws is not None:
                try:
                    await active_ws.close()
                except Exception:  # noqa: BLE001
                    pass

    counters_summary: dict[str, Any] = {}
    warnings_found: list[str] = []
    try:
        http = await http_client()
        try:
            await wait_ready(http)
            sampled_pid = process_pid
            if probe_file is not None:
                for _ in range(100):
                    probe_payload = await asyncio.to_thread(_read_probe, probe_file)
                    if probe_payload and isinstance(probe_payload.get("pid"), int):
                        sampled_pid = int(probe_payload["pid"])
                        break
                    await asyncio.sleep(0.05)
            environment["server_pid"] = sampled_pid
            process_sampler = ProcessSampler(sampled_pid)
            db_sampler = DatabaseSampler(database_url)
            await asyncio.sleep(1.2)
            samples.append(await take_sample(http, "before_idle"))
            phase = "load"
            load_started = datetime.now(UTC)
            load_tasks: list[asyncio.Task[None]] = []
            for session in steady_sessions:
                ws = await _connect_ws(base_url, project_id, session)
                counters.ws_connects += 1
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
                if first != {"type": "sync.required", "reason": "connected"}:
                    counters.errors += 1
                steady_sockets.append(ws)
                load_tasks.append(asyncio.create_task(reader(ws)))
            for index, session in enumerate(active_sessions[:-1]):
                load_tasks.append(asyncio.create_task(editor_worker(session, index)))
            load_tasks.append(asyncio.create_task(mover_worker(active_sessions[-1])))
            load_tasks.append(asyncio.create_task(board_reader()))
            load_tasks.append(asyncio.create_task(churn_worker()))

            sample_interval = float(args.sample_interval)
            next_sample = time.monotonic() + sample_interval
            deadline = time.monotonic() + args.duration
            while time.monotonic() < deadline:
                await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
                if time.monotonic() >= next_sample:
                    samples.append(
                        await take_sample(
                            http,
                            f"load_t{int((datetime.now(UTC) - load_started).total_seconds())}",
                        )
                    )
                    next_sample += sample_interval
            samples.append(await take_sample(http, "load_end"))
            stop_event.set()
            for task in load_tasks:
                task.cancel()
            await asyncio.gather(*load_tasks, return_exceptions=True)
            for ws in steady_sockets:
                try:
                    await ws.close()
                    counters.ws_disconnects += 1
                except Exception:  # noqa: BLE001
                    pass

            phase = "settle"
            settle_started = time.monotonic()
            settle_interval = max(1.0, min(2.0, args.settle_seconds / 5.0))
            while time.monotonic() - settle_started < args.settle_seconds:
                await asyncio.sleep(settle_interval)
                samples.append(
                    await take_sample(
                        http,
                        f"settle_{int(time.monotonic() - settle_started)}s",
                    )
                )
            # Проверка восстановления соединения после завершения нагрузки.
            recovery_ws = None
            try:
                recovery_ws = await _connect_ws(base_url, project_id, churn_sessions[0])
                counters.ws_connects += 1
                first = json.loads(await asyncio.wait_for(recovery_ws.recv(), timeout=8))
                if first != {"type": "sync.required", "reason": "connected"}:
                    counters.errors += 1
                await recovery_ws.close()
                counters.ws_disconnects += 1
            except (OSError, TimeoutError, InvalidStatus, ValueError):
                counters.errors += 1
                if recovery_ws is not None:
                    try:
                        await recovery_ws.close()
                    except Exception:  # noqa: BLE001
                        pass
            await asyncio.sleep(1.2)
            samples.append(await take_sample(http, "after"))
        finally:
            await http.aclose()
    finally:
        if db_sampler is not None:
            db_sampler.close()
        if server_process is not None:
            server_process.terminate()
            try:
                server_process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                server_process.kill()
                server_process.wait(timeout=5)
        if server_log_handle is not None:
            server_log_handle.close()
        if server_log_path is not None and server_log_path.exists():
            log_text = server_log_path.read_text(encoding="utf-8", errors="replace")
            for line in log_text.splitlines():
                upper = line.upper()
                if any(token in upper for token in ("WARNING", "ERROR", "TRACEBACK")):
                    warnings_found.append(line[:300])
        if probe_file is not None and probe_file.exists():
            try:
                probe_file.unlink()
            except OSError:
                pass

    before = samples[0]
    during = [sample for sample in samples if sample["phase"] in {"load"}]
    after = samples[-1]
    peak_rss = max(sample["rss_mb"] for sample in samples)
    peak_tasks = max((sample["probe"] or {}).get("asyncio_tasks") or 0 for sample in samples)
    peak_ws = max((sample["probe"] or {}).get("ws_connections") or 0 for sample in samples)
    peak_cpu = max(sample["cpu_percent"] or 0.0 for sample in samples)
    after_ws_connections = (after["probe"] or {}).get("ws_connections")
    checks = {
        "health_ok": counters.health_failures == 0,
        "ready_ok": counters.ready_failures == 0,
        "no_internal_errors": counters.errors == 0,
        "board_read_errors_zero": counters.board_read_errors == 0,
        "html_read_errors_zero": counters.html_read_errors == 0,
        "ws_connections_released": after_ws_connections == 0,
        "listener_single_connection": all(
            sample["postgres"]["listener_connections"] == 1 for sample in samples
        ),
        "no_lock_waits": all(
            sample["postgres"]["waiting_locks"] == 0
            and sample["postgres"]["lock_waiting_connections"] == 0
            for sample in samples
        ),
    }
    if not all(checks.values()):
        checks["failed"] = True
    summary: dict[str, Any] = {
        "before": {
            "rss_mb": before["rss_mb"],
            "peak_rss_mb": before["peak_rss_mb"],
            "asyncio_tasks": (before["probe"] or {}).get("asyncio_tasks"),
            "ws_connections": (before["probe"] or {}).get("ws_connections"),
            "postgres_connections": before["postgres"]["connections"],
        },
        "during": {
            "samples": len(during),
            "peak_rss_mb": peak_rss,
            "peak_cpu_percent": peak_cpu,
            "asyncio_tasks_max": peak_tasks,
            "ws_connections_max": peak_ws,
            "board_events": counters.board_events,
            "sync_required": counters.sync_required,
        },
        "after": {
            "rss_mb": after["rss_mb"],
            "asyncio_tasks": (after["probe"] or {}).get("asyncio_tasks"),
            "ws_connections": (after["probe"] or {}).get("ws_connections"),
            "postgres_connections": after["postgres"]["connections"],
            "postgres_idle": after["postgres"]["idle"],
            "listener_connections": after["postgres"]["listener_connections"],
        },
        "counters": dict(counters.__dict__),
        "checks": checks,
        "server_log_warnings": len(warnings_found),
        "server_log_warning_samples": warnings_found[:5],
    }
    result: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "environment": environment,
        "summary": summary,
        "http_counters_summary": counters_summary,
        "samples": samples,
    }
    return result


def main() -> None:
    args = parse_args()
    state = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
    result = asyncio.run(run_scenario(args, state))
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(output, encoding="utf-8")
        print(f"Результаты stability сохранены: {output_path}")
    else:
        print(output)
    summary = result["summary"]
    print(
        f"[stability] rss_before={summary['before']['rss_mb']}MB "
        f"rss_peak={summary['during']['peak_rss_mb']}MB "
        f"rss_after={summary['after']['rss_mb']}MB "
        f"tasks={summary['before']['asyncio_tasks']}->"
        f"{summary['during']['asyncio_tasks_max']}->"
        f"{summary['after']['asyncio_tasks']} ws={summary['during']['ws_connections_max']} "
        f"events={summary['during']['board_events']} "
        f"errors={summary['counters']['errors']} checks={summary['checks']}",
        flush=True,
    )
    if not all(value for key, value in summary["checks"].items() if key != "failed"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
