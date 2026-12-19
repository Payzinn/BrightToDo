"""Нагрузочная проверка production Compose через HTTPS/WSS (Caddy).

Запускается на изолированном runner после поднятия compose.prod.yaml с тестовой
базой *_test и синтетическими данными seed.py. Собирает задержки, трафик и
показатели контейнеров через docker stats. Секреты и cookie не печатает.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import ssl
import statistics
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1"}
DOCKER_STATS_FORMAT = (
    "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.NetIO}}\t{{.BlockIO}}\t{{.PIDs}}"
)
SIZE_MULTIPLIERS = {
    "B": 1.0,
    "kB": 1_000.0,
    "KB": 1_000.0,
    "MB": 1_000_000.0,
    "GB": 1_000_000_000.0,
    "KiB": 1024.0,
    "MiB": 1024.0**2,
    "GiB": 1024.0**3,
    "TiB": 1024.0**4,
}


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
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def summarize_ms(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50_ms": round(percentile(values, 0.50), 2),
        "p95_ms": round(percentile(values, 0.95), 2),
        "max_ms": round(max(values), 2) if values else 0.0,
    }


def parse_size(value: str) -> float:
    match = re.fullmatch(r"\s*([0-9.]+)\s*([A-Za-z]+)\s*", value)
    if match is None:
        raise ValueError(f"Неизвестный размер: {value!r}")
    amount = float(match.group(1))
    unit = match.group(2)
    if unit not in SIZE_MULTIPLIERS:
        raise ValueError(f"Неизвестная единица размера: {unit!r}")
    return amount * SIZE_MULTIPLIERS[unit]


def parse_io_pair(value: str) -> tuple[int, int]:
    first, second = value.split("/", 1)
    return int(parse_size(first)), int(parse_size(second))


def parse_stats_line(
    line: str,
    *,
    project: str,
) -> tuple[str, dict[str, Any]] | None:
    parts = line.rstrip("\n").split("\t")
    if len(parts) != 7:
        return None
    name, cpu, mem_usage, mem_perc, net_io, block_io, pids = parts
    prefix = f"{project}-"
    if not name.startswith(prefix):
        return None
    service = name[len(prefix) :].rsplit("-", 1)[0]
    mem_used_raw, mem_limit_raw = mem_usage.split("/", 1)
    net_rx, net_tx = parse_io_pair(net_io)
    block_read, block_write = parse_io_pair(block_io)
    return service, {
        "name": name,
        "cpu_percent": float(cpu.strip().rstrip("%")),
        "mem_used_mb": round(parse_size(mem_used_raw) / (1024 * 1024), 2),
        "mem_limit_mb": round(parse_size(mem_limit_raw) / (1024 * 1024), 2),
        "mem_percent": float(mem_perc.strip().rstrip("%")),
        "net_rx_bytes": net_rx,
        "net_tx_bytes": net_tx,
        "block_read_bytes": block_read,
        "block_write_bytes": block_write,
        "pids": int(pids.strip()),
    }


class DockerStatsSampler:
    def __init__(self, *, project: str, env_file: str, compose_file: str) -> None:
        self.project = project
        self.env_file = env_file
        self.compose_file = compose_file
        self._lock = threading.Lock()
        self._phase = "idle"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.samples: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self._containers = self._resolve_containers()

    def _compose_cmd(self, *args: str) -> list[str]:
        return [
            "docker",
            "compose",
            "--env-file",
            self.env_file,
            "-f",
            self.compose_file,
            "-p",
            self.project,
            *args,
        ]

    def _resolve_containers(self) -> list[str]:
        containers = []
        for service in ("postgres", "app", "caddy"):
            result = subprocess.run(
                self._compose_cmd("ps", "-q", service),
                capture_output=True,
                text=True,
                check=True,
                timeout=20,
            )
            container_id = result.stdout.strip().splitlines()
            if not container_id:
                raise RuntimeError(f"Контейнер сервиса {service} не запущен.")
            containers.append(container_id[0].strip())
        return containers

    def snapshot(self) -> dict[str, dict[str, Any]]:
        result = subprocess.run(
            [
                "docker",
                "stats",
                "--no-stream",
                "--no-trunc",
                "--format",
                DOCKER_STATS_FORMAT,
                *self._containers,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=25,
        )
        services: dict[str, dict[str, Any]] = {}
        for line in result.stdout.splitlines():
            parsed = parse_stats_line(line, project=self.project)
            if parsed is None:
                continue
            service, metrics = parsed
            services[service] = metrics
        if set(services) != {"postgres", "app", "caddy"}:
            raise RuntimeError(f"docker stats вернул неполные данные: {sorted(services)}")
        return services

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.is_set():
                try:
                    services = self.snapshot()
                except Exception as exc:  # noqa: BLE001
                    with self._lock:
                        self.errors.append(f"{type(exc).__name__}: {exc}")
                else:
                    with self._lock:
                        self.samples.append(
                            {
                                "timestamp": time.time(),
                                "phase": self._phase,
                                "services": services,
                            }
                        )
                self._stop.wait(0.55)

        self._thread = threading.Thread(target=loop, name="docker-stats", daemon=True)
        self._thread.start()

    def set_phase(self, phase: str) -> None:
        with self._lock:
            self._phase = phase

    def count(self) -> int:
        with self._lock:
            return len(self.samples)

    def phase_count(self, phase: str) -> int:
        with self._lock:
            return sum(1 for sample in self.samples if sample["phase"] == phase)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)


def ws_url(base_url: str, project_id: str) -> str:
    ws_base = base_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    return f"{ws_base}/api/v1/projects/{project_id}/board/ws"


@dataclass
class Observer:
    session: dict[str, Any]
    base_url: str
    ca_file: str
    ssl_context: ssl.SSLContext
    project_id: str
    board_id: str
    synced_version: int
    coalesce_s: float = 0.06
    max_coalesce_s: float = 0.25
    client: httpx.AsyncClient = field(init=False)
    ws: Any = field(default=None, init=False)
    reader_task: asyncio.Task[None] | None = field(default=None, init=False)
    scheduled: bool = field(default=False, init=False)
    in_flight: bool = field(default=False, init=False)
    pending_version: int | None = field(default=None, init=False)
    event_seq: int = field(default=0, init=False)
    event_times: dict[int, float] = field(default_factory=dict, init=False)
    event_count: int = field(default=0, init=False)
    event_bytes: int = field(default=0, init=False)
    get_count: int = field(default=0, init=False)
    get_latencies: list[float] = field(default_factory=list, init=False)
    decoded_bytes: int = field(default=0, init=False)
    wire_bytes: int = field(default=0, init=False)
    errors: int = field(default=0, init=False)
    connect_ms: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            verify=self.ca_file,
            headers={
                "Cookie": self.session["cookie_header"],
                "Accept-Encoding": "gzip",
            },
            timeout=60.0,
            follow_redirects=False,
        )

    async def connect(self) -> None:
        started = time.perf_counter()
        self.ws = await connect(
            ws_url(self.base_url, self.project_id),
            origin=self.base_url,
            additional_headers={"Cookie": self.session["session_cookie"]},
            ssl=self.ssl_context,
            open_timeout=15,
            max_size=1024 * 1024,
        )
        first = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=15))
        if first != {"type": "sync.required", "reason": "connected"}:
            raise RuntimeError(f"Неожиданное первое сообщение WS: {first!r}")
        self.connect_ms = (time.perf_counter() - started) * 1000.0
        self.reader_task = asyncio.create_task(self._run_reader())

    async def _run_reader(self) -> None:
        try:
            async for raw in self.ws:
                size = len(raw) if isinstance(raw, (str, bytes)) else 0
                message = json.loads(raw)
                if message.get("type") != "board.changed":
                    continue
                if message.get("board_id") != self.board_id:
                    continue
                version = int(message.get("board_version", 0))
                received_at = time.perf_counter()
                self.event_times[version] = received_at
                if version > self.synced_version:
                    self.event_count += 1
                    self.event_bytes += size
                    self.event_seq += 1
                    self.pending_version = max(self.pending_version or 0, version)
                    if not self.scheduled and not self.in_flight:
                        self.scheduled = True
                        asyncio.create_task(self._schedule())
        except ConnectionClosed:
            pass

    async def _schedule(self) -> None:
        try:
            while self.pending_version is not None and self.pending_version > self.synced_version:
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
                started = time.perf_counter()
                try:
                    response = await self.client.get(f"/api/v1/projects/{self.project_id}/board")
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    if response.status_code != 200:
                        self.errors += 1
                        continue
                    self.get_latencies.append(elapsed_ms)
                    self.decoded_bytes += len(response.content)
                    self.wire_bytes += response.num_bytes_downloaded
                    payload = response.json()
                    self.synced_version = max(self.synced_version, int(payload.get("version", 0)))
                except Exception:  # noqa: BLE001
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
                asyncio.create_task(self._schedule())

    async def wait_event(self, version: int, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while version not in self.event_times and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        if version not in self.event_times:
            self.errors += 1
            raise TimeoutError(f"Событие версии {version} не пришло")

    async def wait_idle(self, timeout: float = 45.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (
                not self.in_flight
                and not self.scheduled
                and (self.pending_version is None or self.pending_version <= self.synced_version)
            ):
                return
            await asyncio.sleep(0.01)
        self.errors += 1

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self.reader_task is not None:
            self.reader_task.cancel()
            try:
                await self.reader_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self.client.aclose()


async def wait_phase_samples(
    sampler: DockerStatsSampler, phase: str, minimum: int, timeout: float = 25.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sampler.phase_count(phase) >= minimum:
            return
        await asyncio.sleep(0.1)
    raise RuntimeError(
        f"Не набрано {minimum} снимков docker stats для фазы {phase} "
        f"(есть {sampler.phase_count(phase)})."
    )


async def run_checks(base_url: str, ca_file: str, login_email: str, login_password: str):
    ssl_context = ssl.create_default_context(cafile=ca_file)
    checks: dict[str, Any] = {}
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=ca_file,
        headers={"Accept-Encoding": "gzip"},
        follow_redirects=False,
        timeout=30.0,
    ) as client:
        health = await client.get("/health")
        ready = await client.get("/ready")
        checks["health_status"] = health.status_code
        checks["ready_status"] = ready.status_code
        if health.status_code != 200 or ready.status_code != 200:
            raise RuntimeError(f"health/ready недоступны: {health.status_code}/{ready.status_code}")
        css = await client.get("/static/css/style.css")
        encoding = css.headers.get("content-encoding", "")
        checks["static_gzip_encoding"] = encoding
        checks["static_decoded_bytes"] = len(css.content)
        checks["static_wire_bytes"] = css.num_bytes_downloaded
        if encoding.lower() != "gzip" or css.num_bytes_downloaded >= len(css.content):
            raise RuntimeError(f"gzip для статики не подтверждён: encoding={encoding!r}")

    async with httpx.AsyncClient(
        base_url=base_url,
        verify=ca_file,
        follow_redirects=False,
        timeout=30.0,
    ) as login_client:
        login_page = await login_client.get("/login")
        match = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text)
        if match is None:
            raise RuntimeError("CSRF-токен формы входа не найден")
        login_response = await login_client.post(
            "/login",
            data={
                "csrf_token": match.group(1),
                "email": login_email,
                "password": login_password,
            },
        )
        if login_response.status_code != 303:
            raise RuntimeError(f"Вход через production proxy вернул {login_response.status_code}")
        cookies = [
            value
            for value in login_response.headers.get_list("set-cookie")
            if value.startswith("brighttodo_session=")
        ]
        if not cookies:
            raise RuntimeError("Set-Cookie сессии не найден")
        lowered = cookies[0].lower()
        checks["secure_cookie"] = all(
            token in lowered for token in ("secure", "httponly", "samesite=lax")
        )
        if not checks["secure_cookie"]:
            raise RuntimeError("Cookie сессии не содержит Secure/HttpOnly/SameSite=Lax")

    return checks, ssl_context


async def run_tier(
    *,
    tier: int,
    base_url: str,
    ca_file: str,
    ssl_context: ssl.SSLContext,
    state: dict[str, Any],
    sampler: DockerStatsSampler,
    phase: str,
) -> dict[str, Any]:
    profile = state["projects"]["100"]
    project_id = profile["project_id"]
    board_id = profile["board_id"]
    columns = profile["columns"]
    sample_task_ids = profile["sample_task_ids"][:2]
    manager = state["accounts"]["manager"]
    csrf = {"X-CSRF-Token": manager["csrf_token"]}
    sessions = (state["accounts"]["workers"] + state["accounts"]["observers"])[:tier]

    action_client = httpx.AsyncClient(
        base_url=base_url,
        verify=ca_file,
        headers={
            "Cookie": manager["cookie_header"],
            "Accept-Encoding": "gzip",
        },
        follow_redirects=False,
        timeout=60.0,
    )
    board_url = f"/api/v1/projects/{project_id}/board"
    task_versions: dict[str, int] = {}
    task_columns: dict[str, str] = {}
    try:
        board_response = await action_client.get(board_url)
        board_response.raise_for_status()
        board_version = int(board_response.json()["version"])
        for task_id in sample_task_ids:
            response = await action_client.get(f"/api/v1/tasks/{task_id}")
            response.raise_for_status()
            payload = response.json()
            task_versions[task_id] = payload["version"]
            task_columns[task_id] = payload["column_id"]

        observers: list[Observer] = []
        connect_latencies: list[float] = []
        semaphore = asyncio.Semaphore(20)

        async def connect_observer(session: dict[str, Any]) -> Observer:
            async with semaphore:
                observer = Observer(
                    session=session,
                    base_url=base_url,
                    ca_file=ca_file,
                    ssl_context=ssl_context,
                    project_id=project_id,
                    board_id=board_id,
                    synced_version=board_version,
                )
                await observer.connect()
                connect_latencies.append(observer.connect_ms)
                return observer

        connected = await asyncio.gather(
            *(connect_observer(session) for session in sessions),
            return_exceptions=True,
        )
        failures = [item for item in connected if isinstance(item, BaseException)]
        observers = [item for item in connected if isinstance(item, Observer)]
        if failures:
            raise RuntimeError(f"Ошибка подключения WS на тарифе {tier}: {failures[:3]}")

        action_cycle = [
            ("edit", sample_task_ids[0]),
            ("move", sample_task_ids[0]),
            ("edit", sample_task_ids[1]),
            ("move", sample_task_ids[1]),
        ]
        max_actions = 16
        http_latencies: list[float] = []
        event_latencies: list[float] = []
        missing_events = 0
        statuses: list[int] = []
        try:
            for index in range(max_actions):
                kind, task_id = action_cycle[index % len(action_cycle)]
                started = time.perf_counter()
                if kind == "edit":
                    response = await action_client.patch(
                        f"/api/v1/tasks/{task_id}",
                        headers=csrf,
                        json={
                            "title": f"Production tier {tier} action {index}",
                            "expected_task_version": task_versions[task_id],
                        },
                    )
                else:
                    target = (
                        columns["progress"]
                        if task_columns[task_id] != columns["progress"]
                        else columns["todo"]
                    )
                    response = await action_client.post(
                        f"/api/v1/tasks/{task_id}/move",
                        headers=csrf,
                        json={
                            "target_column_id": target,
                            "target_position": 0,
                            "expected_task_version": task_versions[task_id],
                            "expected_board_version": board_version,
                        },
                    )
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                statuses.append(response.status_code)
                if response.status_code != 200:
                    raise RuntimeError(
                        f"Действие {kind} на тарифе {tier} вернуло "
                        f"{response.status_code}: {response.text[:180]}"
                    )
                payload = response.json()
                http_latencies.append(elapsed_ms)
                if kind == "edit":
                    task_versions[task_id] = int(payload["version"])
                else:
                    task_versions[task_id] = int(payload["task_version"])
                    task_columns[task_id] = (
                        columns["progress"]
                        if task_columns[task_id] != columns["progress"]
                        else columns["todo"]
                    )
                    for affected in payload.get("affected_tasks") or []:
                        affected_id = str(affected.get("id"))
                        if affected_id in task_versions:
                            task_versions[affected_id] = int(affected["version"])
                board_version = int(payload["board_version"])
                event_version = board_version
                await asyncio.gather(
                    *(observer.wait_event(event_version) for observer in observers)
                )
                for observer in observers:
                    received_at = observer.event_times.get(event_version)
                    if received_at is None:
                        missing_events += 1
                    else:
                        event_latencies.append((received_at - started) * 1000.0)
                await asyncio.gather(*(observer.wait_idle(timeout=60.0) for observer in observers))
                if index >= 3 and sampler.phase_count(phase) >= 3:
                    break
                await asyncio.sleep(0.35)
        finally:
            await asyncio.gather(
                *(observer.close() for observer in observers), return_exceptions=True
            )

        get_latencies = [latency for observer in observers for latency in observer.get_latencies]
        errors = sum(observer.errors for observer in observers) + missing_events
        return {
            "users": tier,
            "board_size": 100,
            "connect_ms": summarize_ms(connect_latencies),
            "http_ms": summarize_ms(http_latencies),
            "event_ms": summarize_ms(event_latencies),
            "observer_board_get_ms": summarize_ms(get_latencies),
            "observer_get_total": sum(observer.get_count for observer in observers),
            "observer_get_per_client_avg": round(
                statistics.fmean(observer.get_count for observer in observers), 2
            )
            if observers
            else 0.0,
            "observer_decoded_bytes_total": sum(observer.decoded_bytes for observer in observers),
            "observer_wire_bytes_total": sum(observer.wire_bytes for observer in observers),
            "websocket_event_bytes_per_client": int(
                statistics.fmean(observer.event_bytes for observer in observers)
            )
            if observers
            else 0,
            "websocket_events_per_client": int(
                statistics.fmean(observer.event_count for observer in observers)
            )
            if observers
            else 0,
            "actions_ok": len(statuses),
            "errors": errors,
        }
    finally:
        await action_client.aclose()


async def extended_board_check(
    *, base_url: str, ca_file: str, state: dict[str, Any]
) -> dict[str, Any]:
    owner = state["accounts"]["owner"]
    profile = state["projects"]["1000"]
    project_id = profile["project_id"]
    latencies: list[float] = []
    decoded_sizes: list[int] = []
    wire_sizes: list[int] = []
    encodings: list[str] = []
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=ca_file,
        headers={
            "Cookie": owner["cookie_header"],
            "Accept-Encoding": "gzip",
        },
        timeout=60.0,
        follow_redirects=False,
    ) as client:
        for _ in range(5):
            started = time.perf_counter()
            response = await client.get(f"/api/v1/projects/{project_id}/board")
            latency = (time.perf_counter() - started) * 1000.0
            if response.status_code != 200:
                raise RuntimeError(f"Доска 1000 задач вернула {response.status_code}")
            decodings = response.headers.get("content-encoding", "")
            if "gzip" not in decodings.lower():
                raise RuntimeError(f"JSON доски 1000 задач не сжат: {decodings!r}")
            latencies.append(latency)
            decoded_sizes.append(len(response.content))
            wire_sizes.append(response.num_bytes_downloaded)
            encodings.append(decodings)
    return {
        "requests": len(latencies),
        "latency": summarize_ms(latencies),
        "decoded_bytes_median": int(statistics.median(decoded_sizes)),
        "wire_bytes_median": int(statistics.median(wire_sizes)),
        "encodings": sorted(set(encodings)),
    }


def build_stats_summary(samples: list[dict[str, Any]], phases: list[str]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for phase in phases:
        phase_rows = [sample for sample in samples if sample["phase"] == phase]
        if not phase_rows:
            continue
        first_index = samples.index(phase_rows[0])
        baseline_sample = samples[first_index - 1] if first_index > 0 else None
        phase_summary: dict[str, Any] = {}
        for service in ("postgres", "app", "caddy"):
            rows = [sample["services"][service] for sample in phase_rows]
            cpu_values = [row["cpu_percent"] for row in rows]
            mem_values = [row["mem_used_mb"] for row in rows]
            baseline = (
                baseline_sample["services"][service] if baseline_sample is not None else rows[0]
            )
            last = rows[-1]
            phase_summary[service] = {
                "samples": len(rows),
                "cpu_avg_percent": round(statistics.fmean(cpu_values), 2),
                "cpu_max_percent": round(max(cpu_values), 2),
                "mem_max_mb": round(max(mem_values), 2),
                "mem_end_mb": round(rows[-1]["mem_used_mb"], 2),
                "mem_limit_mb": rows[-1]["mem_limit_mb"],
                "net_rx_bytes": max(0, last["net_rx_bytes"] - baseline["net_rx_bytes"]),
                "net_tx_bytes": max(0, last["net_tx_bytes"] - baseline["net_tx_bytes"]),
                "block_read_bytes": max(0, last["block_read_bytes"] - baseline["block_read_bytes"]),
                "block_write_bytes": max(
                    0, last["block_write_bytes"] - baseline["block_write_bytes"]
                ),
                "cumulative_net_rx_bytes": last["net_rx_bytes"],
                "cumulative_net_tx_bytes": last["net_tx_bytes"],
                "cumulative_block_read_bytes": last["block_read_bytes"],
                "cumulative_block_write_bytes": last["block_write_bytes"],
                "pids": last["pids"],
            }
        summary[phase] = phase_summary
    return summary


def _mib(value: int | float) -> float:
    return round(value / (1024 * 1024), 3)


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        "### Performance benchmark: production Compose",
        "",
        f"- Base URL: `{result['base_url']}`, HTTPS/WSS через Caddy, один worker приложения.",
        f"- Runner: `{result['environment']['runner']}`, "
        f"Python `{result['environment']['python']}`.",
        f"- Данные: seed.py, доска {result['tiers'][0]['board_size']} задач для тарифов; "
        "расширенная проверка — доска 1000 задач.",
        f"- Ошибки сценария: `{result['errors']}`.",
        "",
        "#### Проверки production-стека",
        "",
        "| Проверка | Результат |",
        "|---|---|",
        f"| `/health` | {result['checks']['health_status']} |",
        f"| `/ready` | {result['checks']['ready_status']} |",
        f"| gzip статики | `{result['checks']['static_gzip_encoding']}`, "
        f"{result['checks']['static_decoded_bytes']} → "
        f"{result['checks']['static_wire_bytes']} байт |",
        f"| Secure/HttpOnly/SameSite cookie | {result['checks']['secure_cookie']} |",
        "| WSS + проверка Origin | connect ok, чужой Origin отклонён 403 |",
        f"| Итоговая согласованность доски | {result['checks']['final_board_consistent']} |",
        "",
        "#### Тарифы пользователей",
        "",
        "| Пользователей | Действий | HTTP p50/p95, мс | Событие WS p50/p95, мс | "
        "GET доски p50/p95, мс | GET всего | Ошибки |",
        "|---:|---:|---|---|---|---:|---:|",
    ]
    for tier in result["tiers"]:
        lines.append(
            f"| {tier['users']} | {tier['actions_ok']} | "
            f"{tier['http_ms']['p50_ms']:.1f}/{tier['http_ms']['p95_ms']:.1f} | "
            f"{tier['event_ms']['p50_ms']:.1f}/{tier['event_ms']['p95_ms']:.1f} | "
            f"{tier['observer_board_get_ms']['p50_ms']:.1f}/"
            f"{tier['observer_board_get_ms']['p95_ms']:.1f} | "
            f"{tier['observer_get_total']} | {tier['errors']} |"
        )
    extended = result["extended_1000"]
    lines.extend(
        [
            "",
            "#### Расширенная доска 1000 задач (HTTPS, gzip)",
            "",
            f"- Запросов: {extended['requests']}, latency p50/p95: "
            f"{extended['latency']['p50_ms']:.1f}/{extended['latency']['p95_ms']:.1f} мс",
            f"- Размер в памяти: {extended['decoded_bytes_median']} байт; "
            f"по сети: {extended['wire_bytes_median']} байт; "
            f"encoding: {', '.join(extended['encodings'])}",
            "",
            "#### Потребление контейнеров (docker stats)",
            "",
            "| Фаза | Контейнер | Сэмплов | CPU avg/max, % | RAM max, MiB | Net RX/TX, MiB | "
            "Block R/W, MiB | PIDs |",
            "|---|---|---:|---|---:|---|---|---:|",
        ]
    )
    for phase in result["stats"]:
        for service in ("postgres", "app", "caddy"):
            row = result["stats"][phase][service]
            lines.append(
                f"| {phase} | {service} | {row['samples']} | "
                f"{row['cpu_avg_percent']:.2f}/{row['cpu_max_percent']:.2f} | "
                f"{row['mem_max_mb']:.1f} | "
                f"{_mib(row['net_rx_bytes'])}/{_mib(row['net_tx_bytes'])} | "
                f"{_mib(row['block_read_bytes'])}/{_mib(row['block_write_bytes'])} | "
                f"{row['pids']} |"
            )
    return "\n".join(lines) + "\n"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Production Compose benchmark")
    parser.add_argument("--base-url", default="https://localhost")
    parser.add_argument("--ca-file", required=True)
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--compose-project", required=True)
    parser.add_argument("--compose-env-file", required=True)
    parser.add_argument("--compose-file", default="compose.prod.yaml")
    parser.add_argument("--tiers", default="5,10,25,50,100")
    parser.add_argument("--login-email", default="perf-owner@example.com")
    parser.add_argument("--login-password", default=os.environ.get("PERF_LOGIN_PASSWORD", ""))
    parser.add_argument("--output", default="")
    parser.add_argument("--summary", default="")
    return parser.parse_args()


async def run(args: argparse.Namespace) -> dict[str, Any]:
    parsed = httpx.URL(args.base_url)
    if parsed.host not in ALLOWED_HOSTS:
        raise SystemExit("Отказ: production benchmark разрешён только для localhost.")
    if parsed.scheme != "https":
        raise SystemExit("Отказ: production benchmark требует HTTPS/WSS через Caddy.")
    tiers = [int(part.strip()) for part in args.tiers.split(",") if part.strip()]
    if not tiers or max(tiers) > 110:
        raise SystemExit("Отказ: число пользователей должно быть от 1 до 110.")
    state = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
    checks, ssl_context = await run_checks(
        args.base_url, args.ca_file, args.login_email, args.login_password
    )
    # Проверка отклонения чужого Origin на WSS.
    owner = state["accounts"]["owner"]
    project_id = state["projects"]["100"]["project_id"]
    rejected = False
    try:
        async with await connect(
            ws_url(args.base_url, project_id),
            origin="https://evil.example",
            additional_headers={"Cookie": owner["session_cookie"]},
            ssl=ssl_context,
            open_timeout=15,
        ):
            pass
    except InvalidStatus as exc:
        rejected = exc.response.status_code == 403
    if not rejected:
        raise RuntimeError("WSS с чужим Origin не был отклонён с HTTP 403")
    checks["foreign_origin_rejected"] = True

    sampler = DockerStatsSampler(
        project=args.compose_project,
        env_file=args.compose_env_file,
        compose_file=args.compose_file,
    )
    sampler.start()
    phases = ["idle", *[str(tier) for tier in tiers], "after"]
    tier_results: list[dict[str, Any]] = []
    errors = 0
    try:
        for phase in phases:
            sampler.set_phase(phase)
            if phase == "idle":
                await wait_phase_samples(sampler, phase, 3)
            elif phase == "after":
                await asyncio.sleep(2.0)
                await wait_phase_samples(sampler, phase, 3)
            else:
                tier = int(phase)
                print(f"[production] tier={tier} start", flush=True)
                result = await run_tier(
                    tier=tier,
                    base_url=args.base_url,
                    ca_file=args.ca_file,
                    ssl_context=ssl_context,
                    state=state,
                    sampler=sampler,
                    phase=phase,
                )
                errors += int(result["errors"])
                tier_results.append(result)
                print(
                    f"[production] tier={tier} actions={result['actions_ok']} "
                    f"http_p95={result['http_ms']['p95_ms']}ms "
                    f"event_p95={result['event_ms']['p95_ms']}ms "
                    f"get_p95={result['observer_board_get_ms']['p95_ms']}ms "
                    f"gets={result['observer_get_total']} errors={result['errors']}",
                    flush=True,
                )
                await wait_phase_samples(sampler, phase, 3)
                await asyncio.sleep(0.3)
        extended = await extended_board_check(
            base_url=args.base_url, ca_file=args.ca_file, state=state
        )
    finally:
        sampler.stop()

    # Финальная проверка согласованности доски 100 задач.
    async with httpx.AsyncClient(
        base_url=args.base_url,
        verify=args.ca_file,
        headers={"Cookie": state["accounts"]["owner"]["cookie_header"]},
        timeout=30.0,
        follow_redirects=False,
    ) as client:
        final_board_response = await client.get(
            f"/api/v1/projects/{state['projects']['100']['project_id']}/board"
        )
        final_board_response.raise_for_status()
        final_board = final_board_response.json()
    seen: set[str] = set()
    positions_ok = True
    for column in final_board["columns"]:
        positions = [task["position"] for task in column["tasks"]]
        if positions != list(range(len(column["tasks"]))):
            positions_ok = False
        for task in column["tasks"]:
            if task["id"] in seen:
                positions_ok = False
            seen.add(task["id"])
    final_consistent = positions_ok and len(seen) == 100
    checks["final_board_consistent"] = final_consistent
    if not final_consistent:
        raise RuntimeError("Итоговое состояние доски 100 задач несогласовано")
    if errors != 0:
        raise RuntimeError(f"Сценарий завершился с ошибками: {errors}")

    if not sampler.samples:
        raise RuntimeError(f"docker stats не собрал данные: {sampler.errors[:3]}")
    stats = build_stats_summary(sampler.samples, phases)
    result = {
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
        "tiers": tier_results,
        "extended_1000": extended,
        "stats": stats,
        "stats_samples_total": len(sampler.samples),
        "stats_errors": sampler.errors,
    }
    return result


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
