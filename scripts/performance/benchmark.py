"""Воспроизводимые нагрузочные измерения BrightToDo на изолированном стенде.

Инструмент не предназначен для внешних адресов: разрешены только localhost/127.0.0.1
и локальный HTTPS-стенд. Результаты выводятся в JSON-файл вне Git.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import math
import os
import re
import ssl
import statistics
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_PROFILES = (25, 100, 500, 1000, 3000)
REALTIME_TIERS = (1, 5, 10, 25, 50, 100)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * p
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    fraction = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * fraction


def summarize(
    samples_ms: list[float],
    *,
    bytes_list: list[int] | None = None,
    errors: int = 0,
    total_wall_s: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "count": len(samples_ms),
        "errors": errors,
        "p50_ms": round(percentile(samples_ms, 0.50), 2),
        "p95_ms": round(percentile(samples_ms, 0.95), 2),
        "p99_ms": round(percentile(samples_ms, 0.99), 2),
        "max_ms": round(max(samples_ms) if samples_ms else 0.0, 2),
        "mean_ms": round(statistics.fmean(samples_ms), 2) if samples_ms else 0.0,
    }
    if bytes_list:
        result["median_bytes"] = int(statistics.median(bytes_list))
        result["total_bytes"] = int(sum(bytes_list))
    if total_wall_s and total_wall_s > 0 and samples_ms:
        result["ops_per_sec"] = round(len(samples_ms) / total_wall_s, 2)
    if extra:
        result.update(extra)
    return result


def validate_base_url(base_url: str) -> None:
    parsed = httpx.URL(base_url)
    if parsed.host not in ALLOWED_HOSTS:
        raise SystemExit("Отказ: нагрузочные сценарии разрешены только для localhost/127.0.0.1.")


def make_client(base_url: str, ca_file: str | None, cookie_header: str) -> httpx.AsyncClient:
    verify: bool | str = ca_file if ca_file else True
    return httpx.AsyncClient(
        base_url=base_url,
        verify=verify,
        follow_redirects=False,
        timeout=60.0,
        headers={"Cookie": cookie_header},
    )


def load_state(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class HttpResult:
    name: str
    summary: dict[str, Any]
    samples: list[float] = field(default_factory=list)


async def run_http_suite(
    base_url: str,
    ca_file: str | None,
    state: dict[str, Any],
    sizes: tuple[int, ...],
    read_samples: int,
    mutation_samples: int,
) -> dict[str, Any]:
    accounts = state["accounts"]
    owner = accounts["owner"]
    owner_cookies = owner["cookie_header"]
    csrf_headers = {"X-CSRF-Token": owner["csrf_token"]}
    main_company_id = state["companies"]["main"]["id"]
    results: dict[str, Any] = {}
    client = make_client(base_url, ca_file, owner_cookies)
    try:
        for size in sizes:
            profile = state["projects"][str(size)]
            project_id = profile["project_id"]
            columns = profile["columns"]
            todo_id = columns["todo"]
            progress_id = columns["progress"]
            sample_task_id = profile["sample_task_ids"][0]
            n_read = read_samples if size <= 1000 else max(10, read_samples // 2)
            n_mut = mutation_samples if size <= 1000 else max(6, mutation_samples // 2)
            board_url = f"/api/v1/projects/{project_id}/board"
            html_url = f"/projects/{project_id}"

            # Warmup + fresh board JSON for gzip size.
            await client.get("/dashboard")
            board_response = await client.get(board_url)
            board_body = board_response.content
            board_json = board_response.json()
            json_gzip_bytes = len(gzip.compress(board_body, compresslevel=6))
            html_response = await client.get(html_url)
            html_gzip_bytes = len(gzip.compress(html_response.content, compresslevel=6))
            del board_json

            endpoints: list[tuple[str, str, str]] = [
                ("dashboard_html", "/dashboard", "owner"),
                ("companies_api", "/api/v1/companies", "owner"),
                (
                    "projects_api",
                    f"/api/v1/companies/{main_company_id}/projects",
                    "owner",
                ),
                ("board_html", html_url, "owner"),
                ("board_json", board_url, "owner"),
                ("task_open", f"/api/v1/tasks/{sample_task_id}", "owner"),
                (
                    "task_history",
                    f"/api/v1/tasks/{sample_task_id}/history?limit=10&offset=0",
                    "owner",
                ),
            ]
            size_result: dict[str, Any] = {
                "board_html_bytes": len(html_response.content),
                "board_html_gzip_bytes": html_gzip_bytes,
                "board_json_bytes": len(board_body),
                "board_json_gzip_bytes": json_gzip_bytes,
                "reads": {},
                "mutations": {},
            }
            for name, path, _account in endpoints:
                for _ in range(3):
                    await client.get(path)
                latencies: list[float] = []
                byte_sizes: list[int] = []
                errors = 0
                started = time.perf_counter()
                for _ in range(n_read):
                    request_start = time.perf_counter()
                    response = await client.get(path)
                    latency_ms = (time.perf_counter() - request_start) * 1000.0
                    if response.status_code != 200:
                        errors += 1
                    else:
                        latencies.append(latency_ms)
                        byte_sizes.append(len(response.content))
                wall = time.perf_counter() - started
                size_result["reads"][name] = summarize(
                    latencies,
                    bytes_list=byte_sizes,
                    errors=errors,
                    total_wall_s=wall,
                    extra={"observations": n_read},
                )

            async def timed_cycle(
                cycle: int,
                *,
                size: int = size,
                project_id: str = project_id,
                todo_id: str = todo_id,
                progress_id: str = progress_id,
            ) -> dict[str, list[float]]:
                samples: dict[str, list[float]] = {
                    "create": [],
                    "edit": [],
                    "assign": [],
                    "move": [],
                }
                title = f"PERF HTTP {size} {cycle} {uuid.uuid4().hex[:6]}"
                started = time.perf_counter()
                response = await client.post(
                    f"/api/v1/projects/{project_id}/tasks",
                    headers=csrf_headers,
                    json={
                        "title": title,
                        "description": "Временная задача для замера HTTP API.",
                        "column_id": todo_id,
                        "priority": "normal",
                    },
                )
                if response.status_code != 201:
                    raise RuntimeError(
                        f"create failed: {response.status_code} {response.text[:200]}"
                    )
                samples["create"].append((time.perf_counter() - started) * 1000.0)
                created = response.json()
                task_id = created["id"]
                version = created["version"]

                started = time.perf_counter()
                response = await client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers=csrf_headers,
                    json={
                        "title": f"{title} изменена",
                        "description": "Обновлённое описание для замера.",
                        "priority": "high",
                        "expected_task_version": version,
                    },
                )
                if response.status_code != 200:
                    raise RuntimeError(f"edit failed: {response.status_code} {response.text[:200]}")
                samples["edit"].append((time.perf_counter() - started) * 1000.0)
                version = response.json()["version"]

                started = time.perf_counter()
                response = await client.post(
                    f"/api/v1/tasks/{task_id}/assign",
                    headers=csrf_headers,
                    json={
                        "assignee_member_id": state["member_ids"]["manager"],
                        "expected_task_version": version,
                    },
                )
                if response.status_code != 200:
                    raise RuntimeError(
                        f"assign failed: {response.status_code} {response.text[:200]}"
                    )
                samples["assign"].append((time.perf_counter() - started) * 1000.0)
                assigned = response.json()
                version = assigned["version"]
                board_version = assigned["board_version"]

                started = time.perf_counter()
                response = await client.post(
                    f"/api/v1/tasks/{task_id}/move",
                    headers=csrf_headers,
                    json={
                        "target_column_id": progress_id,
                        "target_position": 0,
                        "expected_task_version": version,
                        "expected_board_version": board_version,
                    },
                )
                if response.status_code != 200:
                    raise RuntimeError(f"move failed: {response.status_code} {response.text[:200]}")
                samples["move"].append((time.perf_counter() - started) * 1000.0)
                moved = response.json()
                delete_response = await client.request(
                    "DELETE",
                    f"/api/v1/tasks/{task_id}",
                    headers={**csrf_headers, "Content-Type": "application/json"},
                    content=json.dumps(
                        {
                            "confirm": True,
                            "expected_task_version": moved["task_version"],
                        }
                    ),
                )
                if delete_response.status_code != 204:
                    raise RuntimeError(
                        "cleanup failed: "
                        f"{delete_response.status_code} {delete_response.text[:200]}"
                    )
                return samples

            for cycle in range(3):
                await timed_cycle(-cycle - 1)
            mutation_samples_map: dict[str, list[float]] = {
                "create": [],
                "edit": [],
                "assign": [],
                "move": [],
            }
            for cycle in range(n_mut):
                cycle_samples = await timed_cycle(cycle)
                for key, values in cycle_samples.items():
                    mutation_samples_map[key].extend(values)
            for key, values in mutation_samples_map.items():
                size_result["mutations"][key] = summarize(
                    values,
                    errors=0,
                    extra={"observations": n_mut},
                )
            results[str(size)] = size_result
            print(
                f"[http] size={size} json={len(board_body)}B/{json_gzip_bytes}B "
                f"html={len(html_response.content)}B/{html_gzip_bytes}B "
                f"board_p95={size_result['reads']['board_json']['p95_ms']}ms "
                f"move_p95={size_result['mutations']['move']['p95_ms']}ms",
                flush=True,
            )
    finally:
        await client.aclose()
    return results


async def _ws_connect(
    base_url: str,
    ca_file: str | None,
    path: str,
    *,
    cookies: str,
    origin: str,
):
    ssl_context = ssl.create_default_context(cafile=ca_file) if ca_file else None
    ws_base = base_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    return await connect(
        f"{ws_base}{path}",
        origin=origin,
        additional_headers={"Cookie": cookies},
        ssl=ssl_context,
        open_timeout=10,
        max_size=1024 * 1024,
    )


async def connect_ws_clients(
    *,
    base_url: str,
    ca_file: str | None,
    project_id: str,
    sessions: list[dict[str, Any]],
) -> tuple[list[Any], list[float], list[float]]:
    path = f"/api/v1/projects/{project_id}/board/ws"
    connect_times: list[float] = []
    sync_times: list[float] = []
    errors: list[Exception] = []

    async def one(session: dict[str, Any]):
        started = time.perf_counter()
        try:
            ws = await _ws_connect(
                base_url,
                ca_file,
                path,
                cookies=session["session_cookie"],
                origin=base_url,
            )
            opened = time.perf_counter()
            message = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            synced = time.perf_counter()
            assert message == {"type": "sync.required", "reason": "connected"}, message
            return ws, (opened - started) * 1000.0, (synced - opened) * 1000.0
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
            return None

    outcomes = await asyncio.gather(*(one(session) for session in sessions))
    if errors:
        raise RuntimeError(f"WebSocket connect failed: {errors[:3]}")
    sockets = []
    for outcome in outcomes:
        ws, connect_ms, sync_ms = outcome
        assert ws is not None
        sockets.append(ws)
        connect_times.append(connect_ms)
        sync_times.append(sync_ms)
    return sockets, connect_times, sync_times


async def close_sockets(sockets: list[Any], timeout: float = 10.0) -> float:
    started = time.perf_counter()
    await asyncio.wait_for(
        asyncio.gather(*(ws.close() for ws in sockets), return_exceptions=True),
        timeout=timeout,
    )
    return (time.perf_counter() - started) * 1000.0


async def _wait_for_event(ws) -> tuple[float, dict[str, Any], int]:
    while True:
        payload = await ws.recv()
        received = time.perf_counter()
        size = len(payload) if isinstance(payload, (str, bytes)) else 0
        message = json.loads(payload)
        if message.get("type") == "board.changed":
            return received, message, size


async def run_realtime_suite(
    base_url: str,
    ca_file: str | None,
    state: dict[str, Any],
    *,
    board_key: str = "100",
    tiers: tuple[int, ...] = REALTIME_TIERS,
    rounds: int = 5,
) -> dict[str, Any]:
    profile = state["projects"][board_key]
    project_id = profile["project_id"]
    task_id = profile["sample_task_ids"][0]
    owner = state["accounts"]["owner"]
    owner_client = make_client(base_url, ca_file, owner["cookie_header"])
    csrf_headers = {"X-CSRF-Token": owner["csrf_token"]}
    sessions = state["accounts"]["workers"] + state["accounts"]["observers"]
    results: dict[str, Any] = {}
    try:
        task_state = (await owner_client.get(f"/api/v1/tasks/{task_id}")).json()
        for tier in tiers:
            if tier > len(sessions):
                raise SystemExit(f"Недостаточно подготовленных сессий для {tier} клиентов.")
            sockets, connect_times, sync_times = await connect_ws_clients(
                base_url=base_url,
                ca_file=ca_file,
                project_id=project_id,
                sessions=sessions[:tier],
            )
            sim_clients = [
                make_client(base_url, ca_file, session["cookie_header"])
                for session in sessions[:tier]
            ]
            event_latencies: list[float] = []
            event_before_confirm = 0
            event_sizes: list[int] = []
            get_completion_latencies: list[float] = []
            get_request_latencies: list[float] = []
            get_bytes: list[int] = []
            errors = 0
            try:
                for round_index in range(rounds):
                    title = f"Realtime tier {tier} round {round_index} {uuid.uuid4().hex[:5]}"
                    receivers = [asyncio.create_task(_wait_for_event(ws)) for ws in sockets]
                    started = time.perf_counter()
                    response = await owner_client.patch(
                        f"/api/v1/tasks/{task_id}",
                        headers=csrf_headers,
                        json={
                            "title": title,
                            "expected_task_version": task_state["version"],
                        },
                    )
                    confirmed = time.perf_counter()
                    if response.status_code != 200:
                        raise RuntimeError(
                            f"realtime edit failed: {response.status_code} {response.text[:200]}"
                        )
                    task_state = response.json()
                    board_version = task_state["board_version"]
                    received = await asyncio.gather(*receivers)

                    async def fetch_board(client, received_at):
                        get_started = time.perf_counter()
                        try:
                            get_response = await client.get(f"/api/v1/projects/{project_id}/board")
                        except Exception:  # noqa: BLE001
                            get_response = None
                        completed = time.perf_counter()
                        return (
                            get_response,
                            (completed - get_started) * 1000.0,
                            (completed - received_at) * 1000.0,
                        )

                    get_tasks = []
                    for client, (received_at, message, event_size) in zip(
                        sim_clients, received, strict=True
                    ):
                        event_sizes.append(event_size)
                        if received_at < confirmed:
                            event_before_confirm += 1
                            event_latencies.append((received_at - started) * 1000.0)
                        else:
                            event_latencies.append((received_at - confirmed) * 1000.0)
                        if message.get("board_version") != board_version:
                            errors += 1
                        get_tasks.append(fetch_board(client, received_at))
                    fetched = await asyncio.gather(*get_tasks)
                    for get_response, request_ms, complete_ms in fetched:
                        get_request_latencies.append(request_ms)
                        get_completion_latencies.append(complete_ms)
                        if get_response is None or get_response.status_code != 200:
                            errors += 1
                            continue
                        try:
                            board_payload = get_response.json()
                        except ValueError:
                            errors += 1
                            continue
                        if board_payload.get("version", 0) < board_version:
                            errors += 1
                        get_bytes.append(len(get_response.content))
            finally:
                await close_sockets(sockets)
                await asyncio.gather(*(sim_client.aclose() for sim_client in sim_clients))

            results[str(tier)] = {
                "connections": tier,
                "connect_p50_ms": round(percentile(connect_times, 0.50), 2),
                "connect_p95_ms": round(percentile(connect_times, 0.95), 2),
                "sync_p50_ms": round(percentile(sync_times, 0.50), 2),
                "sync_p95_ms": round(percentile(sync_times, 0.95), 2),
                "event_count": len(event_latencies),
                "event_p50_ms": round(percentile(event_latencies, 0.50), 2),
                "event_p95_ms": round(percentile(event_latencies, 0.95), 2),
                "event_p99_ms": round(percentile(event_latencies, 0.99), 2),
                "event_max_ms": round(max(event_latencies) if event_latencies else 0.0, 2),
                "event_before_confirm": event_before_confirm,
                "event_median_bytes": int(statistics.median(event_sizes)) if event_sizes else 0,
                "get_p50_ms": round(percentile(get_completion_latencies, 0.50), 2),
                "get_p95_ms": round(percentile(get_completion_latencies, 0.95), 2),
                "get_p99_ms": round(percentile(get_completion_latencies, 0.99), 2),
                "get_max_ms": round(
                    max(get_completion_latencies) if get_completion_latencies else 0.0, 2
                ),
                "get_request_p50_ms": round(percentile(get_request_latencies, 0.50), 2),
                "get_total_requests": len(get_completion_latencies),
                "get_median_bytes": int(statistics.median(get_bytes)) if get_bytes else 0,
                "get_total_bytes": int(sum(get_bytes)),
                "errors": errors,
                "rounds": rounds,
            }
            print(
                f"[realtime] tier={tier} event_p95={results[str(tier)]['event_p95_ms']}ms "
                f"get_p95={results[str(tier)]['get_p95_ms']}ms "
                f"before_confirm={event_before_confirm} errors={errors}",
                flush=True,
            )
    finally:
        await owner_client.aclose()
    return results


async def run_traffic_suite(
    base_url: str,
    ca_file: str | None,
    state: dict[str, Any],
    *,
    board_sizes: tuple[int, ...] = (100, 500, 1000),
    observer_counts: tuple[int, ...] = (10, 25, 50),
    coalesce_ms: int = 60,
    max_coalesce_ms: int = 250,
) -> dict[str, Any]:
    owner = state["accounts"]["owner"]
    owner_client = make_client(base_url, ca_file, owner["cookie_header"])
    csrf_headers = {"X-CSRF-Token": owner["csrf_token"]}
    results: dict[str, Any] = {}

    class CoalescingClient:
        def __init__(self, client: httpx.AsyncClient, ws, project_id: str, board_id: str):
            self.client = client
            self.ws = ws
            self.project_id = project_id
            self.board_id = board_id
            self.synced_version = 0
            self.pending_version: int | None = None
            self.scheduled = False
            self.in_flight = False
            self.get_count = 0
            self.total_bytes = 0
            self.total_wire_bytes = 0
            self.total_gzip_bytes = 0
            self.event_count = 0
            self.event_bytes = 0
            self.errors = 0
            self.stop = False
            self.task: asyncio.Task[None] | None = None
            self.event_seq = 0
            self.coalesce_s = coalesce_ms / 1000.0
            self.max_coalesce_s = max_coalesce_ms / 1000.0

        async def initial_sync(self) -> None:
            response = await self.client.get(f"/api/v1/projects/{self.project_id}/board")
            response.raise_for_status()
            payload = response.json()
            self.synced_version = int(payload["version"])
            self.board_id = payload["id"]

        async def schedule(self) -> None:
            try:
                while (
                    self.pending_version is not None and self.pending_version > self.synced_version
                ):
                    first_wait = time.monotonic()
                    while True:
                        sequence = self.event_seq
                        await asyncio.sleep(self.coalesce_s)
                        if self.event_seq == sequence:
                            break
                        if time.monotonic() - first_wait >= self.max_coalesce_s:
                            break
                    if self.pending_version is None or self.pending_version <= self.synced_version:
                        break
                    self.pending_version = None
                    self.in_flight = True
                    self.get_count += 1
                    try:
                        response = await self.client.get(
                            f"/api/v1/projects/{self.project_id}/board"
                        )
                        if response.status_code != 200:
                            self.errors += 1
                            continue
                        payload = response.json()
                        self.total_bytes += len(response.content)
                        self.total_wire_bytes += response.num_bytes_downloaded
                        self.total_gzip_bytes += len(gzip.compress(response.content, 6))
                        self.synced_version = max(self.synced_version, int(payload["version"]))
                        self.board_id = payload["id"]
                    except Exception:
                        self.errors += 1
                    finally:
                        self.in_flight = False
            finally:
                self.scheduled = False
                if (
                    self.pending_version is not None
                    and self.pending_version > self.synced_version
                    and not self.in_flight
                ):
                    self.scheduled = True
                    asyncio.create_task(self.schedule())

        async def run(self) -> None:
            try:
                async for raw in self.ws:
                    size = len(raw) if isinstance(raw, (str, bytes)) else 0
                    message = json.loads(raw)
                    if message.get("type") != "board.changed":
                        continue
                    if message.get("board_id") != self.board_id:
                        continue
                    version = int(message.get("board_version", 0))
                    if version > self.synced_version:
                        self.event_count += 1
                        self.event_bytes += size
                        self.event_seq += 1
                        self.pending_version = max(self.pending_version or 0, version)
                        if not self.scheduled and not self.in_flight:
                            self.scheduled = True
                            asyncio.create_task(self.schedule())
            except ConnectionClosed:
                pass

        async def settle(self, timeout: float = 10.0) -> None:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if (
                    not self.in_flight
                    and not self.scheduled
                    and (
                        self.pending_version is None or self.pending_version <= self.synced_version
                    )
                ):
                    return
                await asyncio.sleep(0.02)
            self.errors += 1

        async def close(self) -> None:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
            await self.client.aclose()

    try:
        for size in board_sizes:
            profile = state["projects"][str(size)]
            project_id = profile["project_id"]
            columns = profile["columns"]
            task_id = profile["sample_task_ids"][0]
            for observers in observer_counts:
                task_state = (await owner_client.get(f"/api/v1/tasks/{task_id}")).json()
                sessions = state["accounts"]["workers"][:observers]
                sockets, _, _ = await connect_ws_clients(
                    base_url=base_url,
                    ca_file=ca_file,
                    project_id=project_id,
                    sessions=sessions,
                )
                clients: list[CoalescingClient] = []
                tasks: list[asyncio.Task[None]] = []
                try:
                    for session, ws in zip(sessions, sockets, strict=True):
                        client = CoalescingClient(
                            make_client(base_url, ca_file, session["cookie_header"]),
                            ws,
                            project_id,
                            profile["board_id"],
                        )
                        await client.initial_sync()
                        clients.append(client)
                        tasks.append(asyncio.create_task(client.run()))

                    # One move from owner; measure GET requests and bytes per observer.
                    current_column = task_state["column_id"]
                    target = (
                        columns["todo"]
                        if current_column != columns["todo"]
                        else columns["progress"]
                    )
                    before_board = (
                        await owner_client.get(f"/api/v1/projects/{project_id}/board")
                    ).json()
                    response = await owner_client.post(
                        f"/api/v1/tasks/{task_id}/move",
                        headers=csrf_headers,
                        json={
                            "target_column_id": target,
                            "target_position": 0,
                            "expected_task_version": task_state["version"],
                            "expected_board_version": before_board["version"],
                        },
                    )
                    if response.status_code != 200:
                        raise RuntimeError(
                            f"traffic move failed: {response.status_code} {response.text[:200]}"
                        )
                    moved = response.json()
                    task_state = {
                        **task_state,
                        "version": moved["task_version"],
                        "board_version": moved["board_version"],
                        "column_id": target,
                    }
                    for _ in range(100):
                        if all(client.event_count > 0 for client in clients):
                            break
                        await asyncio.sleep(0.02)
                    await asyncio.sleep(0.05)
                    await asyncio.gather(*(client.settle() for client in clients))
                    single_get_counts = [client.get_count for client in clients]
                    single_bytes = [client.total_bytes for client in clients]
                    single_wire_bytes = [client.total_wire_bytes for client in clients]
                    single_gzip_bytes = [client.total_gzip_bytes for client in clients]
                    for client in clients:
                        client.get_count = 0
                        client.total_bytes = 0
                        client.total_wire_bytes = 0
                        client.total_gzip_bytes = 0
                        client.event_count = 0
                        client.event_bytes = 0

                    # Ten rapid alternating moves (no intermediate GET from the mutator).
                    for _move_index in range(10):
                        target_column = (
                            columns["todo"]
                            if task_state["column_id"] != columns["todo"]
                            else columns["progress"]
                        )
                        response = await owner_client.post(
                            f"/api/v1/tasks/{task_id}/move",
                            headers=csrf_headers,
                            json={
                                "target_column_id": target_column,
                                "target_position": 0,
                                "expected_task_version": task_state["version"],
                                "expected_board_version": task_state["board_version"],
                            },
                        )
                        if response.status_code != 200:
                            raise RuntimeError(
                                "traffic burst move failed: "
                                f"{response.status_code} {response.text[:200]}"
                            )
                        moved = response.json()
                        task_state = {
                            **task_state,
                            "version": moved["task_version"],
                            "board_version": moved["board_version"],
                            "column_id": target_column,
                        }
                        await asyncio.sleep(0)
                    for _ in range(100):
                        if all(client.event_count > 0 for client in clients):
                            break
                        await asyncio.sleep(0.02)
                    await asyncio.sleep(0.1)
                    await asyncio.gather(*(client.settle() for client in clients))
                    burst_counts = [client.get_count for client in clients]
                    burst_bytes = [client.total_bytes for client in clients]
                    burst_wire_bytes = [client.total_wire_bytes for client in clients]
                    burst_gzip_bytes = [client.total_gzip_bytes for client in clients]
                    mass_errors = sum(client.errors for client in clients)
                    results[f"{size}/{observers}"] = {
                        "board_size": size,
                        "observers": observers,
                        "single_move_gets_per_client": {
                            "min": min(single_get_counts) if single_get_counts else 0,
                            "max": max(single_get_counts) if single_get_counts else 0,
                            "avg": round(statistics.fmean(single_get_counts), 2)
                            if single_get_counts
                            else 0,
                        },
                        "single_move_bytes_per_client": int(
                            statistics.fmean(single_bytes) if single_bytes else 0
                        ),
                        "single_move_wire_bytes_per_client": int(
                            statistics.fmean(single_wire_bytes) if single_wire_bytes else 0
                        ),
                        "single_move_gzip_bytes_per_client": int(
                            statistics.fmean(single_gzip_bytes) if single_gzip_bytes else 0
                        ),
                        "burst10_gets_per_client": {
                            "min": min(burst_counts) if burst_counts else 0,
                            "max": max(burst_counts) if burst_counts else 0,
                            "avg": round(statistics.fmean(burst_counts), 2) if burst_counts else 0,
                        },
                        "burst10_bytes_per_client": int(
                            statistics.fmean(burst_bytes) if burst_bytes else 0
                        ),
                        "burst10_wire_bytes_per_client": int(
                            statistics.fmean(burst_wire_bytes) if burst_wire_bytes else 0
                        ),
                        "burst10_gzip_bytes_per_client": int(
                            statistics.fmean(burst_gzip_bytes) if burst_gzip_bytes else 0
                        ),
                        "burst10_event_bytes_per_client": int(
                            statistics.fmean([client.event_bytes for client in clients])
                            if clients
                            else 0
                        ),
                        "errors": mass_errors,
                    }
                    traffic_summary = results[f"{size}/{observers}"]
                    print(
                        f"[traffic] size={size} observers={observers} "
                        f"single_gets={traffic_summary['single_move_gets_per_client']} "
                        f"burst_gets={traffic_summary['burst10_gets_per_client']}",
                        flush=True,
                    )
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await asyncio.gather(*(client.close() for client in clients))
    finally:
        await owner_client.aclose()
    return results


async def run_concurrency_suite(
    base_url: str,
    ca_file: str | None,
    state: dict[str, Any],
    *,
    rounds: int = 10,
) -> dict[str, Any]:
    owner = state["accounts"]["owner"]
    workers = state["accounts"]["workers"]
    owner_client = make_client(base_url, ca_file, owner["cookie_header"])
    owner_csrf = {"X-CSRF-Token": owner["csrf_token"]}
    profile = state["projects"]["100"]
    project_id = profile["project_id"]
    columns = profile["columns"]

    def worker_client(index: int) -> tuple[httpx.AsyncClient, dict[str, str]]:
        account = workers[index % len(workers)]
        return (
            make_client(base_url, ca_file, account["cookie_header"]),
            {"X-CSRF-Token": account["csrf_token"]},
        )

    async def board_state(client: httpx.AsyncClient) -> dict[str, Any]:
        response = await client.get(f"/api/v1/projects/{project_id}/board")
        response.raise_for_status()
        return response.json()

    async def board_tasks(client: httpx.AsyncClient) -> list[dict[str, Any]]:
        board = await board_state(client)
        return [task for column in board["columns"] for task in column["tasks"]]

    def verify_board_invariants(board: dict[str, Any], expected_total: int | None = None) -> None:
        seen: set[str] = set()
        total = 0
        for column in board["columns"]:
            positions = [task["position"] for task in column["tasks"]]
            if positions != list(range(len(column["tasks"]))):
                raise AssertionError(
                    f"non-sequential positions in {column['name']}: {positions[:10]}"
                )
            for task in column["tasks"]:
                if task["id"] in seen:
                    raise AssertionError(f"duplicate task {task['id']}")
                seen.add(task["id"])
                if task["column_id"] != column["id"]:
                    raise AssertionError("task column mismatch")
                total += 1
        if expected_total is not None and total != expected_total:
            raise AssertionError(f"task count changed: {total} != {expected_total}")

    async def temp_task(client: httpx.AsyncClient, csrf: dict[str, str]) -> dict[str, Any]:
        response = await client.post(
            f"/api/v1/projects/{project_id}/tasks",
            headers=csrf,
            json={
                "title": f"Concurrency temp {uuid.uuid4().hex[:8]}",
                "column_id": columns["todo"],
            },
        )
        response.raise_for_status()
        return response.json()

    async def delete_task(client, csrf, task_id: str, version: int):
        response = await client.request(
            "DELETE",
            f"/api/v1/tasks/{task_id}",
            headers={**csrf, "Content-Type": "application/json"},
            content=json.dumps({"confirm": True, "expected_task_version": version}),
        )
        return response

    def move_anchors(
        board: dict[str, Any],
        task_id: str,
        target_column_id: str,
        target_position: int,
    ) -> dict[str, str | None]:
        target_column = next(
            column for column in board["columns"] if column["id"] == target_column_id
        )
        remaining = sorted(
            (task for task in target_column["tasks"] if task["id"] != task_id),
            key=lambda task: (int(task["position"]), task["id"]),
        )
        index = max(0, min(int(target_position), len(remaining)))
        return {
            "target_prev_task_id": remaining[index - 1]["id"] if index > 0 else None,
            "target_next_task_id": remaining[index]["id"] if index < len(remaining) else None,
        }

    results: dict[str, Any] = {
        "initial_constraints": None,
    }
    clients: list[httpx.AsyncClient] = []
    try:
        # Verify expected board state initially.
        initial_board = await board_state(owner_client)
        initial_count = sum(len(column["tasks"]) for column in initial_board["columns"])
        verify_board_invariants(initial_board, initial_count)
        c1, h1 = worker_client(0)
        c2, h2 = worker_client(1)
        clients.extend([c1, c2])

        # 1. Two users move the same task.
        task = await temp_task(owner_client, owner_csrf)
        response = await owner_client.get(f"/api/v1/tasks/{task['id']}")
        task_version = response.json()["version"]
        start_board = await board_state(owner_client)
        same_anchors = move_anchors(start_board, task["id"], columns["progress"], 0)
        same_results = await asyncio.gather(
            c1.post(
                f"/api/v1/tasks/{task['id']}/move",
                headers=h1,
                json={
                    "target_column_id": columns["progress"],
                    "target_position": 0,
                    "expected_task_version": task_version,
                    "expected_board_version": start_board["version"],
                    **same_anchors,
                },
            ),
            c2.post(
                f"/api/v1/tasks/{task['id']}/move",
                headers=h2,
                json={
                    "target_column_id": columns["progress"],
                    "target_position": 0,
                    "expected_task_version": task_version,
                    "expected_board_version": start_board["version"],
                    **same_anchors,
                },
            ),
        )
        statuses = sorted(resp.status_code for resp in same_results)
        results["same_task_move"] = {
            "statuses": statuses,
            "success": statuses.count(200),
            "conflicts": statuses.count(409),
            "internal_errors": sum(1 for s in statuses if s >= 500),
        }
        winner = next((resp.json() for resp in same_results if resp.status_code == 200), None)
        if winner:
            await delete_task(owner_client, owner_csrf, task["id"], winner["task_version"])

        # 2. Two users move different tasks (same board version race).
        temp_a = await temp_task(owner_client, owner_csrf)
        temp_b = await temp_task(owner_client, owner_csrf)
        version_a = (await owner_client.get(f"/api/v1/tasks/{temp_a['id']}")).json()["version"]
        version_b = (await owner_client.get(f"/api/v1/tasks/{temp_b['id']}")).json()["version"]
        race_board = await board_state(owner_client)
        race_a_anchors = move_anchors(race_board, temp_a["id"], columns["progress"], 0)
        race_b_anchors = move_anchors(race_board, temp_b["id"], columns["review"], 0)
        race_results = await asyncio.gather(
            c1.post(
                f"/api/v1/tasks/{temp_a['id']}/move",
                headers=h1,
                json={
                    "target_column_id": columns["progress"],
                    "target_position": 0,
                    "expected_task_version": version_a,
                    "expected_board_version": race_board["version"],
                    **race_a_anchors,
                },
            ),
            c2.post(
                f"/api/v1/tasks/{temp_b['id']}/move",
                headers=h2,
                json={
                    "target_column_id": columns["review"],
                    "target_position": 0,
                    "expected_task_version": version_b,
                    "expected_board_version": race_board["version"],
                    **race_b_anchors,
                },
            ),
        )
        statuses = sorted(resp.status_code for resp in race_results)
        results["different_task_move"] = {
            "statuses": statuses,
            "success": statuses.count(200),
            "conflicts_409": statuses.count(409),
            "forbidden": statuses.count(403),
            "internal_errors": sum(1 for s in statuses if s >= 500),
        }
        # Clean up temp tasks via fresh task versions.
        for temp in (temp_a, temp_b):
            current = (await owner_client.get(f"/api/v1/tasks/{temp['id']}")).json()
            if current.get("archived_at") is None:
                await delete_task(owner_client, owner_csrf, temp["id"], current["version"])

        # 3. Two users edit the same task concurrently.
        edit_task = await temp_task(owner_client, owner_csrf)
        edit_version = (await owner_client.get(f"/api/v1/tasks/{edit_task['id']}")).json()[
            "version"
        ]
        edit_results = await asyncio.gather(
            c1.patch(
                f"/api/v1/tasks/{edit_task['id']}",
                headers=h1,
                json={"title": "Concurrent edit A", "expected_task_version": edit_version},
            ),
            c2.patch(
                f"/api/v1/tasks/{edit_task['id']}",
                headers=h2,
                json={"title": "Concurrent edit B", "expected_task_version": edit_version},
            ),
        )
        edit_statuses = sorted(resp.status_code for resp in edit_results)
        results["same_task_edit"] = {
            "statuses": edit_statuses,
            "success": edit_statuses.count(200),
            "conflicts": edit_statuses.count(409),
            "internal_errors": sum(1 for s in edit_statuses if s >= 500),
        }
        current_edit = (await owner_client.get(f"/api/v1/tasks/{edit_task['id']}")).json()
        await delete_task(owner_client, owner_csrf, edit_task["id"], current_edit["version"])

        # 4. Delete vs move concurrently.
        del_task = await temp_task(owner_client, owner_csrf)
        del_state = (await owner_client.get(f"/api/v1/tasks/{del_task['id']}")).json()
        del_board = await board_state(owner_client)
        del_anchors = move_anchors(del_board, del_task["id"], columns["progress"], 0)
        del_results = await asyncio.gather(
            owner_client.request(
                "DELETE",
                f"/api/v1/tasks/{del_task['id']}",
                headers={**owner_csrf, "Content-Type": "application/json"},
                content=json.dumps(
                    {"confirm": True, "expected_task_version": del_state["version"]}
                ),
            ),
            c1.post(
                f"/api/v1/tasks/{del_task['id']}/move",
                headers=h1,
                json={
                    "target_column_id": columns["progress"],
                    "target_position": 0,
                    "expected_task_version": del_state["version"],
                    "expected_board_version": del_board["version"],
                    **del_anchors,
                },
            ),
        )
        del_statuses = [resp.status_code for resp in del_results]
        results["delete_vs_move"] = {
            "statuses": del_statuses,
            "successes": sum(1 for s in del_statuses if s in (200, 204)),
            "expected_failures": sum(1 for s in del_statuses if s in (404, 409)),
            "internal_errors": sum(1 for s in del_statuses if s >= 500),
        }
        final_deleted = await c1.get(f"/api/v1/tasks/{del_task['id']}")
        if final_deleted.status_code == 200:
            task_left = final_deleted.json()
            await delete_task(owner_client, owner_csrf, task_left["id"], task_left["version"])

        # 5. Permission revocation during move: manager role changed to viewer.
        member_id = state["member_ids"]["manager"]
        manager_account = state["accounts"]["manager"]
        manager_client = make_client(base_url, ca_file, manager_account["cookie_header"])
        clients.append(manager_client)
        manager_headers = {"X-CSRF-Token": manager_account["csrf_token"]}
        company_id = state["companies"]["main"]["id"]

        async def role_form_action(target_member_id: str, role_label: str) -> None:
            page = None
            for page_number in range(1, 20):
                candidate = await owner_client.get(
                    f"/companies/{company_id}?section=members&members_page={page_number}"
                )
                candidate.raise_for_status()
                if f"/members/{target_member_id}/role" in candidate.text:
                    page = candidate
                    break
            assert page is not None, "member page not found"
            token_match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
            assert token_match is not None
            form_pattern = re.compile(
                rf'action="/companies/{company_id}/members/{target_member_id}/role".*?'
                r'<select[^>]*name="role_id"[^>]*>(.*?)</select>',
                re.DOTALL,
            )
            match = form_pattern.search(page.text)
            assert match is not None, "role form not found"
            options = re.findall(
                r'<option value="([^"]+)"[^>]*>\s*([^<]+?)\s*</option>',
                match.group(1),
            )
            role_id = next(oid for oid, label in options if role_label in label)
            response = await owner_client.post(
                f"/companies/{company_id}/members/{target_member_id}/role",
                data={"csrf_token": token_match.group(1), "role_id": role_id},
            )
            assert response.status_code == 303, response.text

        rev_task = await temp_task(owner_client, owner_csrf)
        rev_version = (await owner_client.get(f"/api/v1/tasks/{rev_task['id']}")).json()["version"]
        rev_board = await board_state(owner_client)
        rev_anchors = move_anchors(rev_board, rev_task["id"], columns["progress"], 0)
        try:
            rev_results = await asyncio.gather(
                manager_client.post(
                    f"/api/v1/tasks/{rev_task['id']}/move",
                    headers=manager_headers,
                    json={
                        "target_column_id": columns["progress"],
                        "target_position": 0,
                        "expected_task_version": rev_version,
                        "expected_board_version": rev_board["version"],
                        **rev_anchors,
                    },
                ),
                role_form_action(member_id, "Наблюдатель"),
            )
            move_response = rev_results[0]
            after_revoke = await manager_client.post(
                f"/api/v1/tasks/{rev_task['id']}/move",
                headers=manager_headers,
                json={
                    "target_column_id": columns["progress"],
                    "target_position": 0,
                    "expected_task_version": rev_version,
                    "expected_board_version": rev_board["version"],
                    **rev_anchors,
                },
            )
            results["revocation_during_move"] = {
                "concurrent_move_status": move_response.status_code,
                "post_revocation_move_status": after_revoke.status_code,
                "post_revocation_denied": after_revoke.status_code == 403,
            }
        finally:
            await role_form_action(member_id, "Менеджер")
            current_rev = (await owner_client.get(f"/api/v1/tasks/{rev_task['id']}")).json()
            await delete_task(owner_client, owner_csrf, rev_task["id"], current_rev["version"])

        # 6/7. Multiple users move different cards concurrently and count 409 share.
        burst_results: dict[str, Any] = {}
        burst_modes = {
            "same_column": [columns["progress"]] * 5,
            "different_columns": [
                columns["progress"],
                columns["progress"],
                columns["review"],
                columns["review"],
                columns["done"],
            ],
        }
        for mode, target_columns in burst_modes.items():
            successes = 0
            conflicts = 0
            internal_errors = 0
            lost_changes = 0
            for _round_index in range(rounds):
                burst_clients = [worker_client(index) for index in range(5)]
                clients.extend(client for client, _ in burst_clients)
                tasks = [await temp_task(owner_client, owner_csrf) for _ in range(5)]
                base_board = await board_state(owner_client)
                versions = [
                    (await owner_client.get(f"/api/v1/tasks/{task['id']}")).json()["version"]
                    for task in tasks
                ]
                responses = await asyncio.gather(
                    *[
                        burst_clients[index][0].post(
                            f"/api/v1/tasks/{tasks[index]['id']}/move",
                            headers=burst_clients[index][1],
                            json={
                                "target_column_id": target_columns[index],
                                "target_position": 0,
                                "expected_task_version": versions[index],
                                "expected_board_version": base_board["version"],
                                **move_anchors(
                                    base_board,
                                    tasks[index]["id"],
                                    target_columns[index],
                                    0,
                                ),
                            },
                        )
                        for index in range(5)
                    ]
                )
                for index, resp in enumerate(responses):
                    if resp.status_code == 200:
                        successes += 1
                    elif resp.status_code == 409:
                        conflicts += 1
                    elif resp.status_code >= 500:
                        internal_errors += 1
                    task_after = (
                        await owner_client.get(f"/api/v1/tasks/{tasks[index]['id']}")
                    ).json()
                    if resp.status_code == 200:
                        moved = resp.json()
                        if (
                            task_after["column_id"] != target_columns[index]
                            or task_after["version"] < moved["task_version"]
                        ):
                            lost_changes += 1
                for task in tasks:
                    current = (await owner_client.get(f"/api/v1/tasks/{task['id']}")).json()
                    cleanup = await delete_task(
                        owner_client, owner_csrf, task["id"], current["version"]
                    )
                    if cleanup.status_code != 204:
                        raise RuntimeError(
                            f"temp task cleanup failed: {cleanup.status_code} {cleanup.text[:120]}"
                        )
                await board_state(owner_client)
            attempts = rounds * 5
            burst_results[mode] = {
                "rounds": rounds,
                "users_per_round": 5,
                "attempts": attempts,
                "successes": successes,
                "conflicts_409": conflicts,
                "internal_errors": internal_errors,
                "conflict_share": round(conflicts / attempts, 4),
                "lost_changes": lost_changes,
            }
        results["different_cards_concurrent_moves"] = burst_results

        final_board = await board_state(owner_client)
        verify_board_invariants(final_board, initial_count)
        results["final_board"] = {
            "version": final_board["version"],
            "tasks": sum(len(column["tasks"]) for column in final_board["columns"]),
            "positions_contiguous": True,
        }
        states = [
            await c1.get(f"/api/v1/projects/{project_id}/board"),
            await c2.get(f"/api/v1/projects/{project_id}/board"),
        ]
        snapshots = [resp.json() for resp in states if resp.status_code == 200]
        if len(snapshots) == 2:
            results["clients_same_board_version"] = (
                snapshots[0]["version"] == snapshots[1]["version"]
            )
            results["clients_same_snapshot"] = snapshots[0] == snapshots[1]
        else:
            results["clients_same_board_version"] = False
            results["clients_same_snapshot"] = False
        db_url = os.environ.get("PERFORMANCE_DATABASE_URL")
        if db_url:
            try:
                import psycopg
                from sqlalchemy.engine import make_url

                parsed = make_url(db_url)
                if not (parsed.database or "").endswith("_test"):
                    raise RuntimeError("PERFORMANCE_DATABASE_URL должен указывать на базу *_test")
                if (parsed.host or "").lower() not in {
                    "127.0.0.1",
                    "localhost",
                    "::1",
                    "postgres",
                }:
                    raise RuntimeError("PERFORMANCE_DATABASE_URL должен быть локальным")
                if parsed.drivername == "postgresql+psycopg":
                    parsed = parsed.set(drivername="postgresql")
                with psycopg.connect(parsed.render_as_string(hide_password=False)) as conn:
                    orphan_tasks = conn.execute(
                        "SELECT count(*) FROM tasks t LEFT JOIN boards b ON b.id = t.board_id "
                        "WHERE b.id IS NULL"
                    ).fetchone()[0]
                    orphan_events = conn.execute(
                        "SELECT count(*) FROM task_events e LEFT JOIN tasks t ON t.id = e.task_id "
                        "WHERE t.id IS NULL"
                    ).fetchone()[0]
                    duplicate_positions = conn.execute(
                        "SELECT count(*) FROM (SELECT column_id, position, count(*) AS c "
                        "FROM tasks WHERE archived_at IS NULL GROUP BY column_id, position "
                        "HAVING count(*) > 1) duplicates"
                    ).fetchone()[0]
                results["database"] = {
                    "orphan_tasks": orphan_tasks,
                    "orphan_events": orphan_events,
                    "duplicate_positions": duplicate_positions,
                }
            except Exception as exc:  # noqa: BLE001
                results["database"] = {"error": type(exc).__name__}
    finally:
        await asyncio.gather(*(client.aclose() for client in clients), return_exceptions=True)
        await owner_client.aclose()
    return results


def compute_error_extra(extra: dict[str, Any] | None, errors: int) -> dict[str, Any]:
    return {**(extra or {}), "errors": errors}


def parse_sizes(value: str) -> tuple[int, ...]:
    return tuple(int(part.strip()) for part in value.split(",") if part.strip())


def main() -> None:
    parser = argparse.ArgumentParser(description="Нагрузочные измерения BrightToDo")
    parser.add_argument(
        "--base-url", default=os.environ.get("PERF_BASE_URL", "http://127.0.0.1:8000")
    )
    parser.add_argument("--ca-file", default=os.environ.get("PERF_CA_FILE", ""))
    parser.add_argument("--state-file", default=os.environ.get("PERFORMANCE_STATE_FILE", ""))
    parser.add_argument("--suite", default="http")
    parser.add_argument("--sizes", default="25,100,500,1000,3000")
    parser.add_argument("--read-samples", type=int, default=40)
    parser.add_argument("--mutation-samples", type=int, default=20)
    parser.add_argument("--realtime-board", default="100")
    parser.add_argument("--realtime-rounds", type=int, default=5)
    parser.add_argument("--realtime-tiers", default="1,5,10,25,50,100")
    parser.add_argument("--traffic-sizes", default="100,500,1000")
    parser.add_argument("--traffic-observers", default="10,25,50")
    parser.add_argument("--coalesce-ms", type=int, default=60)
    parser.add_argument("--max-coalesce-ms", type=int, default=250)
    parser.add_argument("--concurrency-rounds", type=int, default=10)
    parser.add_argument("--output", default="")
    args = parser.parse_args()
    validate_base_url(args.base_url)
    if not args.state_file:
        raise SystemExit("Укажите --state-file (или PERFORMANCE_STATE_FILE).")
    state_path = Path(args.state_file)
    state = load_state(state_path)
    ca_file = args.ca_file or None
    result: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "base_url": args.base_url,
        "https": args.base_url.startswith("https://"),
        "state_file": str(state_path),
        "suites": {},
    }
    suites = [part.strip() for part in args.suite.split(",") if part.strip()]
    if "http" in suites:
        result["suites"]["http"] = asyncio.run(
            run_http_suite(
                args.base_url,
                ca_file,
                state,
                parse_sizes(args.sizes),
                args.read_samples,
                args.mutation_samples,
            )
        )
    if "realtime" in suites:
        result["suites"]["realtime"] = asyncio.run(
            run_realtime_suite(
                args.base_url,
                ca_file,
                state,
                board_key=args.realtime_board,
                tiers=parse_sizes(args.realtime_tiers),
                rounds=args.realtime_rounds,
            )
        )
    if "traffic" in suites:
        result["suites"]["traffic"] = asyncio.run(
            run_traffic_suite(
                args.base_url,
                ca_file,
                state,
                board_sizes=parse_sizes(args.traffic_sizes),
                observer_counts=parse_sizes(args.traffic_observers),
                coalesce_ms=args.coalesce_ms,
                max_coalesce_ms=args.max_coalesce_ms,
            )
        )
    if "concurrency" in suites:
        result["suites"]["concurrency"] = asyncio.run(
            run_concurrency_suite(
                args.base_url,
                ca_file,
                state,
                rounds=args.concurrency_rounds,
            )
        )
    output = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(output, encoding="utf-8")
        print(f"Результаты сохранены: {output_path}")
    else:
        print(output)


if __name__ == "__main__":
    main()
