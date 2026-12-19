"""Production Compose профили E07-B-FIX01 через HTTPS/WSS (Caddy).

Профиль A: доска 100 задач, 10 подключений, 4 активных участника.
Профиль B: доска 1000 задач, 25 подключений, 4 активных участника.
Наблюдатели получают board.changed по WSS и выполняют объединённые GET доски.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parents[1]
for entry in (str(ROOT), str(SCRIPT_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from production_benchmark import (  # noqa: E402
    ALLOWED_HOSTS,
    DockerStatsSampler,
    build_stats_summary,
    run_checks,
)
from profile_common import (  # noqa: E402
    CoalescingBoardObserver,
    board_task_count,
    build_focus_move_payload,
    summarize_ms,
    verify_board_structure,
)

PROFILE_CONFIGS = {
    "A": {
        "board_key": "100",
        "expected_tasks": 100,
        "connections": 10,
        "focus_interval": 0.75,
        "editor_interval": 1.2,
    },
    "B": {
        "board_key": "1000",
        "expected_tasks": 1000,
        "connections": 25,
        "focus_interval": 0.85,
        "editor_interval": 2.5,
    },
}


def render_markdown(result: dict[str, Any]) -> str:
    checks = result["checks"]
    lines = [
        "### Performance benchmark E07-B-FIX01: production Compose",
        "",
        "- Стенд: GitHub Actions ubuntu-24.04, `compose.prod.yaml`: PostgreSQL 17.12, "
        "один worker Uvicorn, Caddy HTTPS/WSS/gzip.",
        f"- Base URL: `{result['base_url']}`, проверка сертификата через локальный CA, "
        f"Python `{result['environment']['python']}`.",
        "- Профили: A — 100 задач / 10 подключений; B — 1000 задач / 25 подключений; "
        "по 4 активных участника (перемещение по соседям + 3 редактора).",
        f"- Ошибки сценария: `{result['errors']}`.",
        "",
        "#### Проверки production-стека",
        "",
        "| Проверка | Результат |",
        "|---|---|",
        f"| `/health` | {checks['health_status']} |",
        f"| `/ready` | {checks['ready_status']} |",
        f"| gzip статики | `{checks['static_gzip_encoding']}`, "
        f"{checks['static_decoded_bytes']} → {checks['static_wire_bytes']} байт |",
        f"| Secure/HttpOnly/SameSite cookie | {checks['secure_cookie']} |",
        f"| WSS + чужой Origin | подключение ok, чужой Origin отклонён 403 |",
        f"| Нет idle-in-transaction в idle/after | {checks['idle_transactions_clear']} |",
        f"| Итоговая согласованность обоих профилей | {checks['profiles_consistent']} |",
        "",
        "#### Профили нагрузки",
        "",
        "| Профиль | Доска / подключений | Действий | 409 | Move p50/p95, мс | "
        "WS p50/p95, мс | GET p50/p95, мс | Событие→GET p50/p95, мс | Ошибки | "
        "Health/ready ошибок | PG соед. avg/max | Listener min | Idle-in-tx max |",
        "|---|---|---:|---:|---|---|---|---:|---:|---:|---|---:|---:|",
    ]
    for key, profile in result["profiles"].items():
        lines.append(
            f"| {key} | {profile['board_size']} / {profile['connections']} | "
            f"{profile['actions_success_total']} | {profile['conflicts_total']} | "
            f"{profile['move_latency']['p50_ms']:.1f}/"
            f"{profile['move_latency']['p95_ms']:.1f} | "
            f"{profile['action_to_ws_ms']['p50_ms']:.1f}/"
            f"{profile['action_to_ws_ms']['p95_ms']:.1f} | "
            f"{profile['all_observer_get_latency']['p50_ms']:.1f}/"
            f"{profile['all_observer_get_latency']['p95_ms']:.1f} | "
            f"{profile['event_to_get_complete_ms']['p50_ms']:.1f}/"
            f"{profile['event_to_get_complete_ms']['p95_ms']:.1f} | "
            f"{profile['internal_errors_total']} | "
            f"{profile['health_failures'] + profile['ready_failures']} | "
            f"{profile['pg_connections']['avg_total']}/"
            f"{profile['pg_connections']['max_total']} | "
            f"{profile['pg_connections']['min_listener']} | "
            f"{profile['pg_connections']['max_idle_in_transaction']} |"
        )
    lines.extend(
        [
            "",
            "#### Размеры и gzip",
            "",
            "| Профиль | JSON декодировано, Б | JSON gzip по сети, Б | "
            "Gzip-оценка, Б | Content-Encoding | GET всего | "
            "События WS min/max |",
            "|---|---:|---:|---:|---|---:|---|",
        ]
    )
    for key, profile in result["profiles"].items():
        bytes_info = profile["board_payload"]
        lines.append(
            f"| {key} | {bytes_info['decoded_bytes']} | {bytes_info['wire_bytes']} | "
            f"{bytes_info['gzip_estimate_bytes']} | {bytes_info['content_encoding']} | "
            f"{profile['all_observer_get_count']} | "
            f"{profile['observer_events_min']}/{profile['observer_events_max']} |"
        )
    lines.extend(
        [
            "",
            "#### Потребление контейнеров (docker stats)",
            "",
            "| Фаза | Контейнер | Сэмплов | CPU avg/max, % | RAM max, MiB | "
            "Net RX/TX, MiB | Block R/W, MiB | PIDs |",
            "|---|---|---:|---|---:|---|---|---:|",
        ]
    )
    for phase in result["stats"]:
        for service in ("postgres", "app", "caddy"):
            row = result["stats"][phase][service]
            mib = lambda value: round(value / (1024 * 1024), 3)  # noqa: E731
            lines.append(
                f"| {phase} | {service} | {row['samples']} | "
                f"{row['cpu_avg_percent']:.2f}/{row['cpu_max_percent']:.2f} | "
                f"{row['mem_max_mb']:.1f} | "
                f"{mib(row['net_rx_bytes'])}/{mib(row['net_tx_bytes'])} | "
                f"{mib(row['block_read_bytes'])}/{mib(row['block_write_bytes'])} | "
                f"{row['pids']} |"
            )
    return "\n".join(lines) + "\n"


def _http_client(base_url: str, ca_file: str, session: dict[str, Any]) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        verify=ca_file,
        headers={"Cookie": session["cookie_header"], "Accept-Encoding": "gzip"},
        follow_redirects=False,
        timeout=60.0,
    )


def _select_editor_tasks(board: dict[str, Any], excluded: set[str]) -> list[str]:
    selected: list[str] = []
    for column in board["columns"]:
        if column["id"] in excluded:
            continue
        for task in column["tasks"]:
            if task["id"] not in selected:
                selected.append(task["id"])
            if len(selected) == 3:
                return selected
    raise RuntimeError("Недостаточно задач вне todo/progress для редакторов")


def _pg_connection_snapshot(*, project: str, env_file: str, compose_file: str) -> dict[str, int]:
    query = (
        "SELECT 'total', count(*) FROM pg_stat_activity WHERE datname = current_database() "
        "UNION ALL SELECT 'active', count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND state = 'active' "
        "UNION ALL SELECT 'idle', count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND state = 'idle' "
        "UNION ALL SELECT 'idle_in_tx', count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND state LIKE 'idle in transaction%' "
        "UNION ALL SELECT 'listener', count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() "
        "AND application_name = 'brighttodo_realtime_listener'"
    )
    shell_command = f'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -F "|" -c "{query}"'
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            env_file,
            "-f",
            compose_file,
            "-p",
            project,
            "exec",
            "-T",
            "postgres",
            "sh",
            "-c",
            shell_command,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    counts = {
        "total": 0,
        "active": 0,
        "idle": 0,
        "idle_in_tx": 0,
        "listener": 0,
    }
    for line in result.stdout.splitlines():
        if "|" not in line:
            continue
        key, value = line.split("|", 1)
        if key in counts:
            counts[key] = int(value.strip())
    # исключаем сам psql-запрос из total/active
    counts["total"] = max(0, counts["total"] - 1)
    counts["active"] = max(0, counts["active"] - 1)
    return counts


async def _profile_pg_snapshot(args: argparse.Namespace) -> dict[str, int]:
    return await asyncio.to_thread(
        _pg_connection_snapshot,
        project=args.compose_project,
        env_file=args.compose_env_file,
        compose_file=args.compose_file,
    )


async def _editor_loop(
    *,
    client: httpx.AsyncClient,
    csrf: str,
    task_id: str,
    version: int,
    interval: float,
    stop_event: asyncio.Event,
    results: list[dict[str, Any]],
    profile_key: str,
) -> None:
    counter = 0
    next_time = time.monotonic()
    current_version = version
    while not stop_event.is_set():
        delay = next_time - time.monotonic()
        if delay > 0:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
                break
            except TimeoutError:
                pass
        if stop_event.is_set():
            break
        counter += 1
        started = time.time() * 1000.0
        status = 0
        board_version = None
        try:
            response = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers={"X-CSRF-Token": csrf},
                json={
                    "title": f"FIX01 production {profile_key} edit {counter}",
                    "expected_task_version": current_version,
                },
            )
            status = response.status_code
            confirm = time.time() * 1000.0
            if status == 200:
                body = response.json()
                current_version = int(body["version"])
                board_version = int(body["board_version"])
            elif status == 409:
                fresh = await client.get(f"/api/v1/tasks/{task_id}")
                if fresh.status_code == 200:
                    current_version = int(fresh.json()["version"])
        except httpx.HTTPError:
            confirm = time.time() * 1000.0
        results.append(
            {
                "status": status,
                "latency_ms": confirm - started,
                "board_version": board_version,
                "task_id": task_id,
            }
        )
        next_time = max(next_time + interval, time.monotonic() + 0.05)


async def run_production_profile(
    *,
    args: argparse.Namespace,
    state: dict[str, Any],
    profile_key: str,
    duration: float,
    warmup: float,
) -> dict[str, Any]:
    config = PROFILE_CONFIGS[profile_key]
    profile = state["projects"][str(config["board_key"])]
    project_id = profile["project_id"]
    board_id = profile["board_id"]
    expected_tasks = int(config["expected_tasks"])
    connections = int(config["connections"])
    first_column = profile["columns"]["todo"]
    second_column = profile["columns"]["progress"]
    focus_task_id = str(profile["sample_task_ids"][0])
    sessions = state["accounts"]["workers"][:connections]
    owner = state["accounts"]["owner"]
    owner_client = _http_client(args.base_url, args.ca_file, owner)
    observers: list[CoalescingBoardObserver] = []
    clients: list[httpx.AsyncClient] = []
    try:
        initial_response = await owner_client.get(
            f"/api/v1/projects/{project_id}/board",
            headers={"Accept-Encoding": "gzip"},
        )
        initial_response.raise_for_status()
        encoding = initial_response.headers.get("content-encoding", "")
        if "gzip" not in encoding.lower():
            raise RuntimeError(f"JSON доски не сжат Caddy: {encoding!r}")
        initial_board = initial_response.json()
        initial_problems = verify_board_structure(initial_board, expected_tasks)
        if initial_problems:
            raise RuntimeError("Начальная доска некорректна: " + "; ".join(initial_problems))
        decoded_bytes = len(initial_response.content)
        wire_bytes = initial_response.num_bytes_downloaded
        gzip_estimate = len(gzip.compress(initial_response.content, 6))
        if wire_bytes >= decoded_bytes:
            raise RuntimeError(
                f"gzip не уменьшил трафик: decoded={decoded_bytes}, wire={wire_bytes}"
            )
        editor_task_ids = _select_editor_tasks(initial_board, {first_column, second_column})

        for index, session in enumerate(sessions):
            observer = CoalescingBoardObserver(
                session=session,
                base_url=args.base_url,
                ca_file=args.ca_file,
                project_id=project_id,
                board_id=board_id,
                keep_board=(index == 0),
            )
            await observer.initial_sync()
            await observer.connect()
            observers.append(observer)
        focus_observer = observers[0]
        focus_client = _http_client(args.base_url, args.ca_file, sessions[0])

        # Прогрев: перемещения focus-карточки по соседям.
        warmup_errors = 0
        warmup_deadline = time.monotonic() + warmup
        while time.monotonic() < warmup_deadline:
            if focus_observer.board is None:
                await asyncio.sleep(0.05)
                continue
            try:
                payload, _target = build_focus_move_payload(
                    focus_observer.board,
                    focus_task_id=focus_task_id,
                    first_column_id=first_column,
                    second_column_id=second_column,
                )
                response = await focus_client.post(
                    f"/api/v1/tasks/{focus_task_id}/move",
                    headers={"X-CSRF-Token": sessions[0]["csrf_token"]},
                    json=payload,
                )
                if response.status_code != 200:
                    warmup_errors += 1
                    break
                version = int(response.json()["board_version"])
                await focus_observer.wait_event(version, timeout=10)
                await focus_observer.wait_synced(version, timeout=20)
            except Exception:  # noqa: BLE001
                warmup_errors += 1
                break
            await asyncio.sleep(0.2)
        await asyncio.sleep(0.5)
        baseline_response = await owner_client.get(f"/api/v1/projects/{project_id}/board")
        baseline_response.raise_for_status()
        baseline_board = baseline_response.json()
        if verify_board_structure(baseline_board, expected_tasks):
            raise RuntimeError("Доска повреждена после прогрева")
        baseline_version = int(baseline_board["version"])
        for observer in observers:
            await observer.wait_synced(baseline_version, timeout=15)

        for observer in observers:
            observer.reset_stats()
        editor_clients = [
            _http_client(args.base_url, args.ca_file, session) for session in sessions[1:4]
        ]
        clients.extend(editor_clients)
        editor_versions: list[int] = []
        for task_id, client in zip(editor_task_ids, editor_clients, strict=True):
            response = await client.get(f"/api/v1/tasks/{task_id}")
            response.raise_for_status()
            editor_versions.append(int(response.json()["version"]))

        focus_results: dict[str, Any] = {
            "attempts": 0,
            "successes": 0,
            "conflicts": 0,
            "errors": 0,
            "move_latencies": [],
            "action_to_ws": [],
            "event_to_get": [],
        }
        editor_rows: list[dict[str, Any]] = []
        health_statuses: list[int] = []
        ready_statuses: list[int] = []
        health_failures = 0
        ready_failures = 0
        pg_snapshot_errors = 0
        pg_samples: list[dict[str, int]] = []
        stop_event = asyncio.Event()
        measure_started = time.monotonic()

        async def monitor_loop() -> None:
            nonlocal health_failures, ready_failures, pg_snapshot_errors
            while True:
                try:
                    async with httpx.AsyncClient(
                        base_url=args.base_url,
                        verify=args.ca_file,
                        timeout=15.0,
                        follow_redirects=False,
                    ) as probe_client:
                        health = await probe_client.get("/health")
                        ready = await probe_client.get("/ready")
                    health_statuses.append(health.status_code)
                    ready_statuses.append(ready.status_code)
                    if health.status_code != 200:
                        health_failures += 1
                    if ready.status_code != 200:
                        ready_failures += 1
                except Exception:  # noqa: BLE001
                    health_failures += 1
                    ready_failures += 1
                try:
                    pg_samples.append(await _profile_pg_snapshot(args))
                except Exception:  # noqa: BLE001
                    pg_snapshot_errors += 1
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                    break
                except TimeoutError:
                    continue

        monitor_task = asyncio.create_task(monitor_loop())
        editor_tasks = [
            asyncio.create_task(
                _editor_loop(
                    client=client,
                    csrf=session["csrf_token"],
                    task_id=task_id,
                    version=version,
                    interval=float(config["editor_interval"]),
                    stop_event=stop_event,
                    results=editor_rows,
                    profile_key=profile_key,
                )
            )
            for client, session, task_id, version in zip(
                editor_clients,
                sessions[1:4],
                editor_task_ids,
                editor_versions,
                strict=True,
            )
        ]

        async def timer() -> None:
            await asyncio.sleep(duration)
            stop_event.set()

        timer_task = asyncio.create_task(timer())

        async def focus_loop() -> None:
            next_time = time.monotonic()
            while not stop_event.is_set():
                delay = next_time - time.monotonic()
                if delay > 0:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                        break
                    except TimeoutError:
                        pass
                if stop_event.is_set():
                    break
                if focus_observer.board is None:
                    await asyncio.sleep(0.05)
                    continue
                focus_results["attempts"] += 1
                action_start = time.time() * 1000.0
                try:
                    payload, _target = build_focus_move_payload(
                        focus_observer.board,
                        focus_task_id=focus_task_id,
                        first_column_id=first_column,
                        second_column_id=second_column,
                    )
                    response = await focus_client.post(
                        f"/api/v1/tasks/{focus_task_id}/move",
                        headers={"X-CSRF-Token": sessions[0]["csrf_token"]},
                        json=payload,
                    )
                    confirm = time.time() * 1000.0
                except httpx.HTTPError:
                    focus_results["errors"] += 1
                    next_time = max(next_time + float(config["focus_interval"]), time.monotonic())
                    continue
                if response.status_code == 409:
                    focus_results["conflicts"] += 1
                    next_time = max(next_time + float(config["focus_interval"]), time.monotonic())
                    continue
                if response.status_code != 200:
                    focus_results["errors"] += 1
                    next_time = max(next_time + float(config["focus_interval"]), time.monotonic())
                    continue
                focus_results["successes"] += 1
                focus_results["move_latencies"].append(confirm - action_start)
                event_version = int(response.json()["board_version"])
                try:
                    event_recv = await focus_observer.wait_event(event_version, timeout=10)
                    await focus_observer.wait_synced(event_version, timeout=20)
                except Exception:  # noqa: BLE001
                    focus_results["errors"] += 1
                    event_recv = None
                if event_recv is not None:
                    focus_results["action_to_ws"].append(event_recv - action_start)
                    matching_gets = [
                        entry
                        for entry in focus_observer.get_entries
                        if entry["version"] >= event_version and entry["end_ms"] >= event_recv
                    ]
                    if matching_gets:
                        first_get = min(matching_gets, key=lambda entry: entry["end_ms"])
                        focus_results["event_to_get"].append(first_get["end_ms"] - event_recv)
                next_time = max(
                    next_time + float(config["focus_interval"]), time.monotonic() + 0.05
                )

        try:
            await focus_loop()
            stop_event.set()
            timer_task.cancel()
            await asyncio.gather(timer_task, return_exceptions=True)
            await asyncio.gather(*editor_tasks)
        finally:
            stop_event.set()
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)
            await focus_client.aclose()
        measure_ended = time.monotonic()
        await asyncio.sleep(0.6)

        expected_events = int(focus_results["successes"]) + sum(
            1 for row in editor_rows if row["status"] == 200
        )
        for observer in observers:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if (
                    observer.event_count >= expected_events
                    and not observer.in_flight
                    and not observer.scheduled
                    and (
                        observer.pending_version is None
                        or observer.pending_version <= observer.synced_version
                    )
                ):
                    break
                await asyncio.sleep(0.02)
            try:
                await observer.wait_synced(
                    max(observer.synced_version, observer.pending_version or 0),
                    timeout=10,
                )
            except Exception:  # noqa: BLE001
                observer.errors += 1

        final_response = await owner_client.get(f"/api/v1/projects/{project_id}/board")
        final_response.raise_for_status()
        final_board = final_response.json()
        final_problems = verify_board_structure(final_board, expected_tasks)
        if final_problems:
            raise RuntimeError("Доска повреждена после измерения: " + "; ".join(final_problems))
        actions_success = expected_events
        editor_success = sum(1 for row in editor_rows if row["status"] == 200)
        editor_conflicts = sum(1 for row in editor_rows if row["status"] == 409)
        editor_errors = sum(1 for row in editor_rows if row["status"] not in (200, 409))
        focus_conflicts = int(focus_results["conflicts"])
        focus_errors = int(focus_results["errors"])
        total_conflicts = focus_conflicts + editor_conflicts
        total_errors = (
            focus_errors
            + editor_errors
            + warmup_errors
            + sum(observer.errors for observer in observers)
            + health_failures
            + ready_failures
            + pg_snapshot_errors
        )
        all_gets = [latency for observer in observers for latency in observer.get_latencies]
        observer_events_min = min(observer.event_count for observer in observers)
        observer_events_max = max(observer.event_count for observer in observers)
        all_synced_final = all(
            observer.synced_version >= int(final_board["version"]) for observer in observers
        )
        events_ok = all(observer.event_count == expected_events for observer in observers)
        version_delta_ok = int(final_board["version"]) - baseline_version == actions_success
        pg_totals = [sample["total"] for sample in pg_samples]
        pg_active = [sample["active"] for sample in pg_samples]
        pg_listener = [sample["listener"] for sample in pg_samples]
        pg_idle_tx = [sample["idle_in_tx"] for sample in pg_samples]
        pg_summary = {
            "samples": len(pg_samples),
            "avg_total": round(sum(pg_totals) / len(pg_totals), 2) if pg_totals else 0,
            "max_total": max(pg_totals, default=0),
            "max_active": max(pg_active, default=0),
            "min_listener": min(pg_listener, default=0),
            "max_listener": max(pg_listener, default=0),
            "max_idle_in_transaction": max(pg_idle_tx, default=0),
            "samples_with_idle_in_transaction": sum(1 for value in pg_idle_tx if value > 0),
        }
        integrity = {
            "version_delta_ok": int(final_board["version"]) - baseline_version == actions_success,
            "counts_before_ok": board_task_count(initial_board) == expected_tasks,
            "counts_after_ok": board_task_count(final_board) == expected_tasks,
            "errors_zero": total_errors == 0,
            "warmup_errors_zero": warmup_errors == 0,
            "focus_enough": focus_results["successes"] >= 30,
            "conflicts_zero": total_conflicts == 0,
            "all_synced_final": all_synced_final,
            "events_ok": events_ok,
            "health_ok": bool(health_statuses) and all(status == 200 for status in health_statuses),
            "ready_ok": bool(ready_statuses) and all(status == 200 for status in ready_statuses),
            "pg_samples_ok": pg_summary["samples"] > 0 and pg_snapshot_errors == 0,
            "pg_listener_ok": pg_summary["min_listener"] >= 1,
        }
        passed_integrity = all(integrity.values())
        result = {
            "profile": profile_key,
            "board_size": expected_tasks,
            "connections": connections,
            "active_users": 4,
            "duration_seconds": round(measure_ended - measure_started, 3),
            "warmup_seconds": warmup,
            "warmup_errors": warmup_errors,
            "focus_attempts": focus_results["attempts"],
            "focus_successes": int(focus_results["successes"]),
            "focus_conflicts": focus_conflicts,
            "focus_errors": focus_errors,
            "editor_actions": len(editor_rows),
            "editor_successes": editor_success,
            "editor_conflicts": editor_conflicts,
            "editor_errors": editor_errors,
            "actions_success_total": actions_success,
            "conflicts_total": total_conflicts,
            "internal_errors_total": total_errors,
            "move_latency": summarize_ms(focus_results["move_latencies"]),
            "edit_latency": summarize_ms(
                [row["latency_ms"] for row in editor_rows if row["status"] == 200]
            ),
            "action_to_ws_ms": summarize_ms(focus_results["action_to_ws"]),
            "event_to_get_complete_ms": summarize_ms(focus_results["event_to_get"]),
            "all_observer_get_latency": summarize_ms(all_gets),
            "all_observer_get_count": len(all_gets),
            "observer_decoded_bytes": sum(observer.decoded_bytes for observer in observers),
            "observer_wire_bytes": sum(observer.wire_bytes for observer in observers),
            "observer_events_min": observer_events_min,
            "observer_events_max": observer_events_max,
            "observer_errors": sum(observer.errors for observer in observers),
            "all_synced_final": all_synced_final,
            "events_ok": events_ok,
            "version_delta_ok": version_delta_ok,
            "board_task_count_before": board_task_count(initial_board),
            "board_task_count_after": board_task_count(final_board),
            "board_version_baseline": baseline_version,
            "board_version_final": int(final_board["version"]),
            "health_checks": len(health_statuses),
            "ready_checks": len(ready_statuses),
            "health_failures": health_failures,
            "ready_failures": ready_failures,
            "pg_snapshot_errors": pg_snapshot_errors,
            "pg_connections": pg_summary,
            "integrity": integrity,
            "board_payload": {
                "decoded_bytes": decoded_bytes,
                "wire_bytes": wire_bytes,
                "gzip_estimate_bytes": gzip_estimate,
                "content_encoding": encoding,
            },
            "passed_integrity": passed_integrity,
        }
        return result
    finally:
        await owner_client.aclose()
        await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)
        await asyncio.gather(*(observer.close() for observer in observers), return_exceptions=True)


async def wait_phase_samples(
    sampler: DockerStatsSampler, phase: str, minimum: int = 3, timeout: float = 30.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sampler.phase_count(phase) >= minimum:
            return
        await asyncio.sleep(0.1)
    raise RuntimeError(f"docker stats: фаза {phase} получила {sampler.phase_count(phase)} снимков")


async def run(args: argparse.Namespace) -> dict[str, Any]:
    parsed = httpx.URL(args.base_url)
    if parsed.host not in ALLOWED_HOSTS:
        raise SystemExit("Отказ: production profiles разрешены только для localhost.")
    if parsed.scheme != "https":
        raise SystemExit("Отказ: production profiles требуют HTTPS/WSS.")
    state = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
    checks, ssl_context = await run_checks(
        args.base_url, args.ca_file, args.login_email, args.login_password
    )
    owner = state["accounts"]["owner"]
    profile_a_project = state["projects"]["100"]["project_id"]
    try:
        async with await connect(
            f"{args.base_url.replace('https://', 'wss://')}"
            f"/api/v1/projects/{profile_a_project}/board/ws",
            origin="https://evil.example",
            additional_headers={"Cookie": owner["session_cookie"]},
            ssl=ssl_context,
            open_timeout=15,
        ):
            pass
        foreign_rejected = False
    except InvalidStatus as exc:
        foreign_rejected = exc.response.status_code == 403
    if not foreign_rejected:
        raise RuntimeError("WSS с чужим Origin не отклонён с HTTP 403")
    checks["foreign_origin_rejected"] = True

    sampler = DockerStatsSampler(
        project=args.compose_project,
        env_file=args.compose_env_file,
        compose_file=args.compose_file,
    )
    sampler.start()
    phases = ["idle", "A", "B", "after"]
    profile_results: dict[str, Any] = {}
    errors = 0
    try:
        sampler.set_phase("idle")
        await wait_phase_samples(sampler, "idle", 3)
        idle_pg = await _profile_pg_snapshot(args)
        for key in ("A", "B"):
            sampler.set_phase(key)
            print(f"[production-profiles] profile {key} start", flush=True)
            result = await run_production_profile(
                args=args,
                state=state,
                profile_key=key,
                duration=args.duration,
                warmup=args.warmup,
            )
            profile_results[key] = result
            errors += int(result["internal_errors_total"]) + int(result["conflicts_total"])
            print(
                f"[production-profiles] profile={key} actions={result['actions_success_total']} "
                f"conflicts={result['conflicts_total']} "
                f"move_p95={result['move_latency']['p95_ms']}ms "
                f"get_p95={result['all_observer_get_latency']['p95_ms']}ms "
                f"event_to_get_p95={result['event_to_get_complete_ms']['p95_ms']}ms "
                f"errors={result['internal_errors_total']} "
                f"events={result['observer_events_min']}/{result['observer_events_max']} "
                f"pg={result['pg_connections']['samples']} "
                f"listener={result['pg_connections']['min_listener']} "
                f"idle_tx_samples="
                f"{result['pg_connections']['samples_with_idle_in_transaction']} "
                f"passed={result['passed_integrity']} "
                f"failed={[name for name, ok in result['integrity'].items() if not ok]}",
                flush=True,
            )
            await wait_phase_samples(sampler, key, 3)
        sampler.set_phase("after")
        await asyncio.sleep(2.5)
        await wait_phase_samples(sampler, "after", 3)
        after_pg = await _profile_pg_snapshot(args)
    finally:
        sampler.stop()

    if not sampler.samples:
        raise RuntimeError("docker stats не собрал данные")
    stats = build_stats_summary(sampler.samples, phases)
    profiles_consistent = all(
        result["passed_integrity"] and result["version_delta_ok"]
        for result in profile_results.values()
    )
    checks["profiles_consistent"] = profiles_consistent
    checks["idle_transactions_clear"] = idle_pg["idle_in_tx"] == 0 and after_pg["idle_in_tx"] == 0
    if not profiles_consistent or errors != 0 or not checks["idle_transactions_clear"]:
        failed = {
            key: [name for name, ok in value["integrity"].items() if not ok]
            for key, value in profile_results.items()
        }
        raise RuntimeError(
            f"Профили не прошли проверки целостности: errors={errors}, failed={failed}, "
            f"idle_pg={idle_pg}, after_pg={after_pg}"
        )
    result: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "base_url": args.base_url,
        "environment": {
            "runner": "GitHub Actions ubuntu-24.04 (Docker)",
            "python": sys.version.split()[0],
            "app_workers": 1,
            "postgres": "17.12-alpine",
            "caddy": "2.11.9-alpine",
        },
        "checks": checks,
        "errors": errors,
        "profiles": profile_results,
        "pg_idle": idle_pg,
        "pg_after": after_pg,
        "stats": stats,
        "stats_samples_total": len(sampler.samples),
        "stats_errors": sampler.errors,
    }
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Production Compose profiles FIX01")
    parser.add_argument("--base-url", default="https://localhost")
    parser.add_argument("--ca-file", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--compose-project", required=True)
    parser.add_argument("--compose-env-file", required=True)
    parser.add_argument("--compose-file", default="compose.prod.yaml")
    parser.add_argument("--login-email", default="perf-owner@example.com")
    parser.add_argument("--login-password", default=os.environ.get("PERF_LOGIN_PASSWORD", ""))
    parser.add_argument("--duration", type=float, default=65.0)
    parser.add_argument("--warmup", type=float, default=5.0)
    parser.add_argument("--output", default="")
    parser.add_argument("--summary", default="")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    result = asyncio.run(run(args))
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
    markdown = render_markdown(result)
    if args.summary:
        Path(args.summary).write_text(markdown, encoding="utf-8")
    print(markdown)


if __name__ == "__main__":
    main()
