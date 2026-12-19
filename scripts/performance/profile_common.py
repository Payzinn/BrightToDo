"""Общие лёгкие WebSocket/HTTP-клиенты для профилей нагрузки FIX01."""

from __future__ import annotations

import asyncio
import json
import ssl
import time
from typing import Any

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed


def _ws_url(base_url: str, project_id: str) -> str:
    ws_base = base_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    return f"{ws_base}/api/v1/projects/{project_id}/board/ws"


class CoalescingBoardObserver:
    """Наблюдатель с объединением board.changed -> GET как в браузерном frontend."""

    def __init__(
        self,
        *,
        session: dict[str, Any],
        base_url: str,
        ca_file: str | None,
        project_id: str,
        board_id: str,
        coalesce_ms: int = 60,
        max_coalesce_ms: int = 250,
        keep_board: bool = False,
    ) -> None:
        self.session = session
        self.base_url = base_url.rstrip("/")
        self.ca_file = ca_file or None
        self.project_id = project_id
        self.board_id = board_id
        self.coalesce_s = coalesce_ms / 1000.0
        self.max_coalesce_s = max_coalesce_ms / 1000.0
        self.keep_board = keep_board
        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            verify=self.ca_file if self.ca_file else True,
            headers={
                "Cookie": session["cookie_header"],
                "Accept-Encoding": "gzip",
            },
            timeout=60.0,
            follow_redirects=False,
        )
        self.ws: Any = None
        self.reader_task: asyncio.Task[None] | None = None
        self.synced_version = 0
        self.board: dict[str, Any] | None = None
        self.scheduled = False
        self.in_flight = False
        self.pending_version: int | None = None
        self.event_seq = 0
        self.closing = False
        self.event_times: dict[int, float] = {}
        self.event_count = 0
        self.event_bytes = 0
        self.get_count = 0
        self.get_latencies: list[float] = []
        self.get_entries: list[dict[str, Any]] = []
        self.decoded_bytes = 0
        self.wire_bytes = 0
        self.errors = 0

    async def initial_sync(self) -> dict[str, Any]:
        response = await self.client.get(f"/api/v1/projects/{self.project_id}/board")
        response.raise_for_status()
        payload = response.json()
        self.synced_version = int(payload["version"])
        self.board_id = str(payload["id"])
        if self.keep_board:
            self.board = payload
        return payload

    async def connect(self) -> None:
        ssl_context = ssl.create_default_context(cafile=self.ca_file) if self.ca_file else None
        self.ws = await connect(
            _ws_url(self.base_url, self.project_id),
            origin=self.base_url,
            additional_headers={"Cookie": self.session["session_cookie"]},
            ssl=ssl_context,
            open_timeout=15,
            max_size=4 * 1024 * 1024,
        )
        first = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=15))
        if first != {"type": "sync.required", "reason": "connected"}:
            raise RuntimeError(f"Неожиданное первое сообщение WS: {first!r}")
        self.reader_task = asyncio.create_task(self._reader())

    async def _reader(self) -> None:
        try:
            async for raw in self.ws:
                size = len(raw) if isinstance(raw, (str, bytes)) else 0
                message = json.loads(raw)
                if message.get("type") != "board.changed":
                    continue
                if message.get("board_id") != self.board_id:
                    continue
                version = int(message.get("board_version", 0))
                self.event_times[version] = time.time() * 1000.0
                if version > self.synced_version:
                    self.event_count += 1
                    self.event_bytes += size
                    self.event_seq += 1
                    self.pending_version = max(self.pending_version or 0, version)
                    if not self.scheduled and not self.in_flight:
                        self.scheduled = True
                        asyncio.create_task(self._schedule())
        except ConnectionClosed:
            if not self.closing:
                self.errors += 1
        except Exception:  # noqa: BLE001
            self.errors += 1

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
                started_mono = time.monotonic()
                start_ms = time.time() * 1000.0
                try:
                    response = await self.client.get(f"/api/v1/projects/{self.project_id}/board")
                    end_ms = time.time() * 1000.0
                    latency_ms = (time.monotonic() - started_mono) * 1000.0
                    if response.status_code != 200:
                        self.errors += 1
                        continue
                    payload = response.json()
                    version = int(payload.get("version", 0))
                    self.get_latencies.append(latency_ms)
                    self.get_entries.append(
                        {
                            "start_ms": start_ms,
                            "end_ms": end_ms,
                            "latency_ms": latency_ms,
                            "decoded_bytes": len(response.content),
                            "wire_bytes": response.num_bytes_downloaded,
                            "version": version,
                        }
                    )
                    self.decoded_bytes += len(response.content)
                    self.wire_bytes += response.num_bytes_downloaded
                    if self.keep_board:
                        self.board = payload
                    self.synced_version = max(self.synced_version, version)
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
                and not self.closing
            ):
                self.scheduled = True
                asyncio.create_task(self._schedule())

    def reset_stats(self) -> None:
        self.event_times.clear()
        self.event_count = 0
        self.event_bytes = 0
        self.get_count = 0
        self.get_latencies.clear()
        self.get_entries.clear()
        self.decoded_bytes = 0
        self.wire_bytes = 0
        self.errors = 0

    async def wait_event(self, version: int, timeout: float = 10.0) -> float:
        deadline = time.monotonic() + timeout
        while version not in self.event_times:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Событие версии {version} не получено")
            await asyncio.sleep(0.01)
        return self.event_times[version]

    async def wait_synced(self, version: int, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (
                self.synced_version >= version
                and not self.in_flight
                and not self.scheduled
                and (self.pending_version is None or self.pending_version <= self.synced_version)
            ):
                return
            await asyncio.sleep(0.01)
        raise TimeoutError(
            f"Наблюдатель не синхронизировался до версии {version} "
            f"(synced={self.synced_version}, pending={self.pending_version})"
        )

    async def close(self) -> None:
        self.closing = True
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


def board_task_count(board: dict[str, Any]) -> int:
    return sum(len(column.get("tasks") or []) for column in board.get("columns") or [])


def verify_board_structure(board: dict[str, Any], expected_count: int) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    total = 0
    column_positions = [int(column.get("position", -1)) for column in board.get("columns") or []]
    if column_positions != list(range(len(column_positions))):
        problems.append(f"column positions are not contiguous: {column_positions}")
    for column in board.get("columns") or []:
        tasks = column.get("tasks") or []
        positions = [int(task["position"]) for task in tasks]
        if positions != list(range(len(tasks))):
            problems.append(f"column {column.get('id')} positions: {positions[:10]}")
        for task in tasks:
            task_id = str(task["id"])
            if task_id in seen:
                problems.append(f"duplicate task {task_id}")
            seen.add(task_id)
            if str(task.get("column_id")) != str(column.get("id")):
                problems.append(f"task {task_id} column mismatch")
            total += 1
    if total != expected_count:
        problems.append(f"task count {total} != {expected_count}")
    return problems


def build_focus_move_payload(
    board: dict[str, Any],
    *,
    focus_task_id: str,
    first_column_id: str,
    second_column_id: str,
) -> tuple[dict[str, Any], str]:
    focus_task = None
    for column in board.get("columns") or []:
        for task in column.get("tasks") or []:
            if str(task["id"]) == focus_task_id:
                focus_task = task
                break
        if focus_task is not None:
            break
    if focus_task is None:
        raise RuntimeError(f"Focus task {focus_task_id} not found in board")
    current_column = str(focus_task["column_id"])
    target_column = second_column_id if current_column == first_column_id else first_column_id
    target_column_data = next(
        column for column in board["columns"] if str(column["id"]) == target_column
    )
    remaining = [
        task for task in target_column_data.get("tasks") or [] if str(task["id"]) != focus_task_id
    ]
    remaining.sort(key=lambda task: (int(task["position"]), str(task["id"])))
    remaining_ids = [str(task["id"]) for task in remaining]
    target_position = len(remaining_ids)
    payload = {
        "target_column_id": target_column,
        "target_position": target_position,
        "expected_task_version": int(focus_task["version"]),
        "expected_board_version": int(board["version"]),
        "target_prev_task_id": remaining_ids[-1] if remaining_ids else None,
        "target_next_task_id": None,
    }
    return payload, target_column


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * p
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    fraction = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * fraction


def summarize_ms(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50_ms": round(percentile(values, 0.50), 2),
        "p95_ms": round(percentile(values, 0.95), 2),
        "max_ms": round(max(values), 2) if values else 0.0,
    }
