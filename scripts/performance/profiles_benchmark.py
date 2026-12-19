"""Совмещённые профили E07-B-FIX01: доска/подключения, реальный UI через Playwright.

Профиль A: 100 задач, 10 подключённых пользователей, 4 активных участника.
Профиль B: 1000 задач, 25 подключённых пользователей, 4 активных участника.
Минимум два независимых браузерных контекста наблюдают перемещение карточки.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import platform
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from playwright.async_api import Browser, BrowserContext, Page, async_playwright

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.performance.profile_common import (  # noqa: E402
    CoalescingBoardObserver,
    board_task_count,
    build_focus_move_payload,
    summarize_ms,
    verify_board_structure,
)

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
PROFILES = {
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
EDGE_SCRIPT = """
{
    const origFetch = window.fetch.bind(window);
    window.__perfBoardGets = [];
    window.__perfBoardGetsInFlight = 0;
    window.__domProbe = {done: null, token: null};
    window.__domProbeToken = null;
    window.fetch = async (...args) => {
        const input = args[0];
        const init = args[1];
        const url = typeof input === 'string' ? input : (input && input.url) || '';
        const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
        const isBoard = method === 'GET' && url.includes('/api/v1/projects/')
            && url.endsWith('/board');
        if (!isBoard) {
            return origFetch(...args);
        }
        const start = Date.now();
        window.__perfBoardGetsInFlight += 1;
        try {
            const response = await origFetch(...args);
            window.__perfBoardGets.push({url, start, end: Date.now(), status: response.status});
            return response;
        } catch (error) {
            window.__perfBoardGets.push({url, start, end: Date.now(), status: 0});
            throw error;
        } finally {
            window.__perfBoardGetsInFlight -= 1;
        }
    };
}
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Совмещённые профили производительности")
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--profile", choices=("A", "B", "all"), default="all")
    parser.add_argument("--duration", type=float, default=65.0)
    parser.add_argument("--warmup", type=float, default=5.0)
    parser.add_argument("--output", default="")
    return parser.parse_args()


def _http_client(base_url: str, session: dict[str, Any]) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        headers={"Cookie": session["cookie_header"], "Accept-Encoding": "gzip"},
        follow_redirects=False,
        timeout=60.0,
    )


class BrowserProbe:
    def __init__(self, index: int, context: BrowserContext, page: Page) -> None:
        self.index = index
        self.context = context
        self.page = page
        self.events: dict[int, float] = {}
        self.page_errors: list[str] = []
        self.console_errors: list[str] = []
        self.offset_py_minus_page = 0.0
        self.offset_before = 0.0
        self.offset_after = 0.0

    @classmethod
    async def create(
        cls,
        browser: Browser,
        index: int,
        base_url: str,
        board_url: str,
        session: dict[str, Any],
        expected_cards: int,
    ) -> BrowserProbe:
        context = await browser.new_context(viewport={"width": 1366, "height": 768}, locale="ru-RU")
        await context.add_cookies(
            [
                {
                    "name": "brighttodo_session",
                    "value": session["session_token"],
                    "url": base_url,
                    "httpOnly": True,
                },
                {
                    "name": "brighttodo_csrf",
                    "value": session["csrf_token"],
                    "url": base_url,
                    "httpOnly": True,
                },
            ]
        )
        await context.add_init_script(EDGE_SCRIPT)
        page = await context.new_page()
        probe = cls(index, context, page)
        page.on("pageerror", lambda error: probe.page_errors.append(str(error)))
        page.on(
            "console",
            lambda message: (
                probe.console_errors.append(message.text) if message.type == "error" else None
            ),
        )

        def on_websocket(ws):
            def on_frame(payload: Any) -> None:
                try:
                    text = payload if isinstance(payload, str) else bytes(payload).decode()
                    message = json.loads(text)
                except Exception:  # noqa: BLE001
                    return
                if not isinstance(message, dict) or message.get("type") != "board.changed":
                    return
                version = int(message.get("board_version", 0))
                probe.events[version] = time.time() * 1000.0

            ws.on("framereceived", on_frame)

        page.on("websocket", on_websocket)
        await page.goto(board_url, wait_until="load", timeout=120000)
        await page.wait_for_function(
            "() => document.body.dataset.realtimeState === 'connected'", timeout=20000
        )
        await page.wait_for_function(
            "(expected) => document.querySelectorAll('.task-card').length === expected",
            arg=expected_cards,
            timeout=60000,
        )
        await asyncio.sleep(0.5)
        return probe

    async def sample_clock(self) -> float:
        before = time.time() * 1000.0
        page_now = float(await self.page.evaluate("() => Date.now()"))
        after = time.time() * 1000.0
        return (before + after) / 2.0 - page_now

    async def arm_dom_probe(self, task_id: str, target_column_id: str) -> None:
        await self.page.evaluate(
            """([taskId, targetColumnId]) => {
                const token = {};
                window.__domProbeToken = token;
                window.__domProbe = {done: null, token};
                const check = () => {
                    if (window.__domProbeToken !== token) {
                        return;
                    }
                    const card = document.querySelector(
                        `.task-card[data-task-id="${CSS.escape(taskId)}"]`
                    );
                    if (card?.closest('.board-column')?.dataset.columnId === targetColumnId) {
                        window.__domProbe = {done: Date.now(), token};
                        return;
                    }
                    requestAnimationFrame(check);
                };
                check();
            }""",
            [task_id, target_column_id],
        )

    async def wait_dom_probe(self, timeout: float = 10.0) -> float | None:
        try:
            await self.page.wait_for_function(
                "() => window.__domProbe && window.__domProbe.done !== null",
                timeout=timeout * 1000.0,
            )
            return float(await self.page.evaluate("() => window.__domProbe.done"))
        except Exception:  # noqa: BLE001
            return None

    async def wait_board_idle(self, timeout: float = 15.0) -> None:
        await self.page.wait_for_function(
            "() => window.__perfBoardGetsInFlight === 0",
            timeout=timeout * 1000.0,
        )

    async def reset_stats(self) -> None:
        self.events.clear()
        self.page_errors.clear()
        self.console_errors.clear()
        await self.page.evaluate("() => { window.__perfBoardGets = []; }")

    async def collect_gets(self) -> list[dict[str, Any]]:
        entries = await self.page.evaluate("() => window.__perfBoardGets")
        return list(entries or [])

    async def close(self) -> None:
        await self.context.close()


def _select_editor_tasks(board: dict[str, Any], excluded_columns: set[str]) -> list[str]:
    selected: list[str] = []
    for column in board["columns"]:
        if column["id"] in excluded_columns:
            continue
        for task in column["tasks"]:
            task_id = str(task["id"])
            if task_id not in selected:
                selected.append(task_id)
            if len(selected) == 3:
                return selected
    raise RuntimeError("Недостаточно задач вне todo/progress для редакторов")


async def _warmup_focus(
    client: httpx.AsyncClient,
    observer: CoalescingBoardObserver,
    *,
    csrf: str,
    task_id: str,
    first_column: str,
    second_column: str,
    deadline: float,
) -> int:
    errors = 0
    while time.monotonic() < deadline:
        if observer.board is None:
            await asyncio.sleep(0.05)
            continue
        payload, target_column = build_focus_move_payload(
            observer.board,
            focus_task_id=task_id,
            first_column_id=first_column,
            second_column_id=second_column,
        )
        try:
            response = await client.post(
                f"/api/v1/tasks/{task_id}/move",
                headers={"X-CSRF-Token": csrf},
                json=payload,
            )
            if response.status_code != 200:
                errors += 1
                await asyncio.sleep(0.2)
                continue
            version = int(response.json()["board_version"])
            await observer.wait_event(version, timeout=10)
            await observer.wait_synced(version, timeout=20)
        except Exception:  # noqa: BLE001
            errors += 1
            await asyncio.sleep(0.2)
        await asyncio.sleep(0.2)
    return errors


async def _warmup_editors(
    base_url: str,
    editor_sessions: list[dict[str, Any]],
    editor_task_ids: list[str],
    *,
    deadline: float,
) -> int:
    errors = 0
    clients = [_http_client(base_url, session) for session in editor_sessions]
    try:
        versions: dict[str, int] = {}
        for task_id, client in zip(editor_task_ids, clients, strict=True):
            response = await client.get(f"/api/v1/tasks/{task_id}")
            if response.status_code != 200:
                errors += 1
                continue
            versions[task_id] = int(response.json()["version"])
        counter = 0
        while time.monotonic() < deadline:
            counter += 1
            for task_id, session, client in zip(
                editor_task_ids, editor_sessions, clients, strict=True
            ):
                if task_id not in versions:
                    continue
                response = await client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers={"X-CSRF-Token": session["csrf_token"]},
                    json={
                        "title": f"FIX01 warmup {task_id[:8]} {counter}",
                        "expected_task_version": versions[task_id],
                    },
                )
                if response.status_code == 200:
                    versions[task_id] = int(response.json()["version"])
                else:
                    errors += 1
            await asyncio.sleep(0.35)
    finally:
        await asyncio.gather(*(client.aclose() for client in clients))
    return errors


async def _editor_loop(
    *,
    session: dict[str, Any],
    client: httpx.AsyncClient,
    task_id: str,
    interval: float,
    stop_event: asyncio.Event,
    results: list[dict[str, Any]],
    versions: dict[str, int],
    profile_key: str,
) -> None:
    counter = 0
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
        counter += 1
        started = time.time() * 1000.0
        try:
            response = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers={"X-CSRF-Token": session["csrf_token"]},
                json={
                    "title": f"FIX01 {profile_key} edit {task_id[:8]} {counter}",
                    "expected_task_version": versions[task_id],
                },
            )
            confirm = time.time() * 1000.0
            status = response.status_code
            board_version = None
            if status == 200:
                body = response.json()
                versions[task_id] = int(body["version"])
                board_version = int(body["board_version"])
            results.append(
                {
                    "status": status,
                    "latency_ms": confirm - started,
                    "board_version": board_version,
                }
            )
        except httpx.HTTPError:
            confirm = time.time() * 1000.0
            results.append({"status": 0, "latency_ms": confirm - started, "board_version": None})
        next_time = max(next_time + interval, time.monotonic() + 0.05)


async def _safe_wait_event(observer: CoalescingBoardObserver, version: int) -> float | None:
    try:
        return await observer.wait_event(version, timeout=10.0)
    except Exception:  # noqa: BLE001
        return None


async def _safe_wait_synced(observer: CoalescingBoardObserver, version: int) -> bool:
    try:
        await observer.wait_synced(version, timeout=20.0)
        return True
    except Exception:  # noqa: BLE001
        return False


async def _run_measurement(
    *,
    profile_key: str,
    config: dict[str, Any],
    base_url: str,
    browser_pages: list[BrowserProbe],
    lightweight_observers: list[tuple[int, CoalescingBoardObserver]],
    editor_sessions: list[dict[str, Any]],
    editor_task_ids: list[str],
    focus_session: dict[str, Any],
    focus_observer: CoalescingBoardObserver,
    focus_task_id: str,
    first_column: str,
    second_column: str,
    baseline_version: int,
    duration: float,
) -> dict[str, Any]:
    stop_event = asyncio.Event()
    focus_results: dict[str, Any] = {
        "attempts": 0,
        "successes": 0,
        "conflicts": 0,
        "errors": 0,
        "latencies_ms": [],
        "observations": [],
    }
    editor_results: list[dict[str, Any]] = []
    editor_clients = [_http_client(base_url, session) for session in editor_sessions]
    focus_client = _http_client(base_url, focus_session)
    editor_versions: dict[str, int] = {}
    try:
        for task_id, client in zip(editor_task_ids, editor_clients, strict=True):
            response = await client.get(f"/api/v1/tasks/{task_id}")
            response.raise_for_status()
            editor_versions[task_id] = int(response.json()["version"])

        editor_tasks = [
            asyncio.create_task(
                _editor_loop(
                    session=session,
                    client=client,
                    task_id=task_id,
                    interval=float(config["editor_interval"]),
                    stop_event=stop_event,
                    results=editor_results,
                    versions=editor_versions,
                    profile_key=profile_key,
                )
            )
            for session, client, task_id in zip(
                editor_sessions, editor_clients, editor_task_ids, strict=True
            )
        ]

        async def stop_later() -> None:
            await asyncio.sleep(duration)
            stop_event.set()

        timer_task = asyncio.create_task(stop_later())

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
                    payload, target_column_id = build_focus_move_payload(
                        focus_observer.board,
                        focus_task_id=focus_task_id,
                        first_column_id=first_column,
                        second_column_id=second_column,
                    )
                    await asyncio.gather(
                        *(
                            probe.arm_dom_probe(focus_task_id, target_column_id)
                            for probe in browser_pages
                        )
                    )
                    response = await focus_client.post(
                        f"/api/v1/tasks/{focus_task_id}/move",
                        headers={"X-CSRF-Token": focus_session["csrf_token"]},
                        json=payload,
                    )
                    confirm = time.time() * 1000.0
                except Exception:  # noqa: BLE001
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
                focus_results["latencies_ms"].append(confirm - action_start)
                body = response.json()
                event_version = int(body["board_version"])
                dom_tasks = [probe.wait_dom_probe() for probe in browser_pages]
                results = await asyncio.gather(
                    _safe_wait_event(focus_observer, event_version),
                    _safe_wait_synced(focus_observer, event_version),
                    *dom_tasks,
                )
                event_recv, synced_ok = results[0], results[1]
                dom_values = results[2:]
                if not synced_ok:
                    focus_results["errors"] += 1
                focus_results["observations"].append(
                    {
                        "action_start": action_start,
                        "confirm": confirm,
                        "event_version": event_version,
                        "target_column_id": target_column_id,
                        "event_recv_focus": event_recv,
                        "dom_page": {
                            probe.index: dom_value
                            for probe, dom_value in zip(browser_pages, dom_values, strict=True)
                        },
                    }
                )
                next_time = max(
                    next_time + float(config["focus_interval"]), time.monotonic() + 0.05
                )

        await focus_loop()
        stop_event.set()
        timer_task.cancel()
        await asyncio.gather(timer_task, return_exceptions=True)
        await asyncio.gather(*editor_tasks)
    finally:
        await asyncio.gather(*(client.aclose() for client in editor_clients))
        await focus_client.aclose()

    await asyncio.sleep(0.5)
    expected_events = int(focus_results["successes"]) + sum(
        1 for row in editor_results if row["status"] == 200
    )
    for _, observer in lightweight_observers:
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
                max(observer.synced_version, observer.pending_version or 0), timeout=10
            )
        except Exception:  # noqa: BLE001
            observer.errors += 1
    for probe in browser_pages:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            measured = sum(1 for version in probe.events if version > baseline_version)
            if measured >= expected_events:
                break
            await asyncio.sleep(0.02)
    return {
        "focus": focus_results,
        "editors": editor_results,
    }


def _aggregate_browser_observations(
    *,
    browser_pages: list[BrowserProbe],
    focus_observations: list[dict[str, Any]],
    fetch_logs_by_page: dict[int, list[dict[str, Any]]],
    offsets: dict[int, float],
) -> dict[str, Any]:
    action_to_dom: list[float] = []
    confirm_to_dom: list[float] = []
    action_to_ws: list[float] = []
    ws_to_get: list[float] = []
    ws_to_dom: list[float] = []
    matched_by_page: dict[str, int] = {}
    unmatched_by_page: dict[str, dict[str, int]] = {}
    ws_before_confirm = 0
    browser_get_latencies: list[float] = []
    browser_get_errors = 0
    matched_total = 0

    for probe in browser_pages:
        page_key = str(probe.index)
        matched_by_page[page_key] = 0
        unmatched_by_page[page_key] = {
            "missing_event": 0,
            "missing_dom": 0,
            "missing_get": 0,
            "get_before_event": 0,
        }
        offset = offsets[probe.index]
        entries = []
        for raw in fetch_logs_by_page.get(probe.index, []):
            entry = {
                "start_py": float(raw["start"]) + offset,
                "end_py": float(raw["end"]) + offset,
                "status": int(raw["status"]),
                "latency_ms": float(raw["end"]) - float(raw["start"]),
            }
            entries.append(entry)
            if entry["status"] == 200:
                browser_get_latencies.append(entry["latency_ms"])
            else:
                browser_get_errors += 1
        for observation in focus_observations:
            version = int(observation["event_version"])
            action_start = float(observation["action_start"])
            confirm = float(observation["confirm"])
            event_recv = probe.events.get(version)
            dom_page_ms = observation["dom_page"].get(probe.index)
            if event_recv is None:
                unmatched_by_page[page_key]["missing_event"] += 1
                continue
            if dom_page_ms is None:
                unmatched_by_page[page_key]["missing_dom"] += 1
                continue
            dom_py = float(dom_page_ms) + offset
            candidates = [
                entry
                for entry in entries
                if entry["status"] == 200
                and entry["end_py"] <= dom_py + 6.0
                and entry["end_py"] >= action_start - 50.0
            ]
            if not candidates:
                unmatched_by_page[page_key]["missing_get"] += 1
                continue
            delivering = max(candidates, key=lambda entry: entry["end_py"])
            if (
                delivering["start_py"] < event_recv - 10.0
                or delivering["end_py"] < event_recv - 5.0
            ):
                unmatched_by_page[page_key]["get_before_event"] += 1
                continue
            matched_by_page[page_key] += 1
            matched_total += 1
            action_to_dom.append(dom_py - action_start)
            confirm_to_dom.append(dom_py - confirm)
            action_to_ws.append(event_recv - action_start)
            ws_to_get.append(delivering["end_py"] - event_recv)
            ws_to_dom.append(dom_py - event_recv)
            if event_recv < confirm:
                ws_before_confirm += 1

    return {
        "matched_by_page": matched_by_page,
        "unmatched_by_page": unmatched_by_page,
        "matched_total": matched_total,
        "expected_observations": len(focus_observations) * len(browser_pages),
        "unmatched_total": len(focus_observations) * len(browser_pages) - matched_total,
        "ws_before_http_confirm": ws_before_confirm,
        "action_to_ws_ms": summarize_ms(action_to_ws),
        "ws_to_get_complete_ms": summarize_ms(ws_to_get),
        "confirm_to_dom_ms": summarize_ms(confirm_to_dom),
        "ws_to_dom_ms": summarize_ms(ws_to_dom),
        "action_to_dom_ms": summarize_ms(action_to_dom),
        "browser_get_latencies_ms": browser_get_latencies,
        "browser_get_errors": browser_get_errors,
    }


async def run_profile(
    browser: Browser,
    *,
    profile_key: str,
    state: dict[str, Any],
    base_url: str,
    duration: float,
    warmup: float,
) -> dict[str, Any]:
    config = PROFILES[profile_key]
    board_key = str(config["board_key"])
    expected_tasks = int(config["expected_tasks"])
    connections = int(config["connections"])
    profile = state["projects"][board_key]
    project_id = profile["project_id"]
    board_id = profile["board_id"]
    first_column = profile["columns"]["todo"]
    second_column = profile["columns"]["progress"]
    focus_task_id = str(profile["sample_task_ids"][0])
    workers = state["accounts"]["workers"]
    if len(workers) < connections:
        raise RuntimeError("Недостаточно сессий для профиля")
    sessions = workers[:connections]
    browser_sessions = sessions[:2]
    focus_session = sessions[2]
    editor_sessions = sessions[3:6]
    lightweight_sessions = sessions[2:]
    owner = state["accounts"]["owner"]

    owner_client = _http_client(base_url, owner)
    browser_pages: list[BrowserProbe] = []
    lightweight_observers: list[tuple[int, CoalescingBoardObserver]] = []
    try:
        initial_response = await owner_client.get(f"/api/v1/projects/{project_id}/board")
        initial_response.raise_for_status()
        initial_board = initial_response.json()
        initial_problems = verify_board_structure(initial_board, expected_tasks)
        if initial_problems:
            raise RuntimeError(
                "Начальное состояние доски некорректно: " + "; ".join(initial_problems)
            )
        board_json_bytes = len(initial_response.content)
        board_json_gzip_bytes = len(gzip.compress(initial_response.content, 6))
        board_task_count_before = board_task_count(initial_board)
        editor_task_ids = _select_editor_tasks(initial_board, {first_column, second_column})

        board_url = f"{base_url}/projects/{project_id}"
        for index, session in enumerate(browser_sessions):
            browser_pages.append(
                await BrowserProbe.create(
                    browser,
                    index,
                    base_url,
                    board_url,
                    session,
                    expected_tasks,
                )
            )
        for session_index, session in enumerate(lightweight_sessions, start=2):
            observer = CoalescingBoardObserver(
                session=session,
                base_url=base_url,
                ca_file=None,
                project_id=project_id,
                board_id=board_id,
                keep_board=(session_index == 2),
            )
            await observer.initial_sync()
            await observer.connect()
            lightweight_observers.append((session_index, observer))
        focus_observer = next(
            observer for session_index, observer in lightweight_observers if session_index == 2
        )

        warmup_errors = 0
        if warmup > 0:
            warmup_deadline = time.monotonic() + warmup
            focus_client = _http_client(base_url, focus_session)
            try:
                focus_warmup, editor_warmup = await asyncio.gather(
                    _warmup_focus(
                        focus_client,
                        focus_observer,
                        csrf=focus_session["csrf_token"],
                        task_id=focus_task_id,
                        first_column=first_column,
                        second_column=second_column,
                        deadline=warmup_deadline,
                    ),
                    _warmup_editors(
                        base_url,
                        editor_sessions,
                        editor_task_ids,
                        deadline=warmup_deadline,
                    ),
                )
            finally:
                await focus_client.aclose()
            warmup_errors += focus_warmup + editor_warmup
        await asyncio.sleep(0.4)
        baseline_response = await owner_client.get(f"/api/v1/projects/{project_id}/board")
        baseline_response.raise_for_status()
        baseline_board = baseline_response.json()
        problems_after_warmup = verify_board_structure(baseline_board, expected_tasks)
        if problems_after_warmup:
            raise RuntimeError(
                "Доска повреждена после прогрева: " + "; ".join(problems_after_warmup)
            )
        baseline_version = int(baseline_board["version"])
        for _, observer in lightweight_observers:
            try:
                await observer.wait_synced(baseline_version, timeout=15)
            except Exception:  # noqa: BLE001
                observer.errors += 1
        for probe in browser_pages:
            try:
                await probe.wait_board_idle()
            except Exception:  # noqa: BLE001
                probe.page_errors.append("board GET did not settle after warmup")
        await asyncio.sleep(0.35)
        for probe in browser_pages:
            try:
                await probe.wait_board_idle()
            except Exception:  # noqa: BLE001
                probe.page_errors.append("board GET did not settle before reset")

        for _, observer in lightweight_observers:
            observer.reset_stats()
        for probe in browser_pages:
            probe.offset_before = await probe.sample_clock()
        measure_started = time.time()
        measurement = await _run_measurement(
            profile_key=profile_key,
            config=config,
            base_url=base_url,
            browser_pages=browser_pages,
            lightweight_observers=lightweight_observers,
            editor_sessions=editor_sessions,
            editor_task_ids=editor_task_ids,
            focus_session=focus_session,
            focus_observer=focus_observer,
            focus_task_id=focus_task_id,
            first_column=first_column,
            second_column=second_column,
            baseline_version=baseline_version,
            duration=duration,
        )
        measure_ended = time.time()
        final_response = await owner_client.get(f"/api/v1/projects/{project_id}/board")
        final_response.raise_for_status()
        final_board = final_response.json()
        final_problems = verify_board_structure(final_board, expected_tasks)
        if final_problems:
            raise RuntimeError("Доска повреждена после измерения: " + "; ".join(final_problems))
        board_task_count_after = board_task_count(final_board)

        focus = measurement["focus"]
        editor_rows = measurement["editors"]
        focus_success = int(focus["successes"])
        focus_conflicts = int(focus["conflicts"])
        focus_errors = int(focus["errors"])
        editor_success = sum(1 for row in editor_rows if row["status"] == 200)
        editor_conflicts = sum(1 for row in editor_rows if row["status"] == 409)
        editor_errors = sum(1 for row in editor_rows if row["status"] not in (200, 409))
        total_success = focus_success + editor_success
        total_conflicts = focus_conflicts + editor_conflicts
        total_errors = focus_errors + editor_errors

        light_get_latencies = [
            latency for _, observer in lightweight_observers for latency in observer.get_latencies
        ]
        light_get_count = sum(observer.get_count for _, observer in lightweight_observers)
        light_decoded_bytes = sum(observer.decoded_bytes for _, observer in lightweight_observers)
        light_wire_bytes = sum(observer.wire_bytes for _, observer in lightweight_observers)
        light_events_total = sum(observer.event_count for _, observer in lightweight_observers)
        light_errors = sum(observer.errors for _, observer in lightweight_observers)
        light_events_min = min(observer.event_count for _, observer in lightweight_observers)
        light_events_max = max(observer.event_count for _, observer in lightweight_observers)
        final_observer_versions = {
            str(session_index): observer.synced_version
            for session_index, observer in lightweight_observers
        }
        final_observer_all_synced = all(
            version >= int(final_board["version"]) for version in final_observer_versions.values()
        )

        offsets: dict[int, float] = {}
        fetch_logs_by_page: dict[int, list[dict[str, Any]]] = {}
        browser_get_errors_page = 0
        for probe in browser_pages:
            probe.offset_after = await probe.sample_clock()
            offsets[probe.index] = (probe.offset_before + probe.offset_after) / 2.0
            fetch_logs_by_page[probe.index] = await probe.collect_gets()
            browser_get_errors_page += len(probe.page_errors) + len(probe.console_errors)
        browser_summary = _aggregate_browser_observations(
            browser_pages=browser_pages,
            focus_observations=focus["observations"],
            fetch_logs_by_page=fetch_logs_by_page,
            offsets=offsets,
        )
        combined_get_latencies = light_get_latencies + list(
            browser_summary["browser_get_latencies_ms"]
        )
        total_errors += (
            light_errors + browser_get_errors_page + browser_summary["browser_get_errors"]
        )

        move_latencies = list(focus["latencies_ms"])
        edit_latencies = list(row["latency_ms"] for row in editor_rows if row["status"] == 200)
        expected_browser_events = total_success
        browser_event_counts = {
            str(probe.index): sum(1 for version in probe.events if version > baseline_version)
            for probe in browser_pages
        }
        browser_events_ok = all(
            count == expected_browser_events for count in browser_event_counts.values()
        )
        version_delta_ok = int(final_board["version"]) - baseline_version == total_success
        board_structure_ok = not final_problems
        counts_ok = (
            board_task_count_before == expected_tasks and board_task_count_after == expected_tasks
        )
        result = {
            "profile": profile_key,
            "board_size": expected_tasks,
            "connections": connections,
            "browser_contexts": len(browser_pages),
            "active_users": 4,
            "duration_seconds": round(measure_ended - measure_started, 3),
            "warmup_seconds": warmup,
            "focus_attempts": focus["attempts"],
            "focus_successes": focus_success,
            "focus_conflicts": focus_conflicts,
            "focus_errors": focus_errors,
            "editor_actions": len(editor_rows),
            "editor_successes": editor_success,
            "editor_conflicts": editor_conflicts,
            "editor_errors": editor_errors,
            "actions_success_total": total_success,
            "conflicts_total": total_conflicts,
            "internal_errors_total": total_errors,
            "move_latency": summarize_ms(move_latencies),
            "edit_latency": summarize_ms(edit_latencies),
            "lightweight_observers": {
                "connections": len(lightweight_observers),
                "get_count": light_get_count,
                "get_latency": summarize_ms(light_get_latencies),
                "decoded_bytes": light_decoded_bytes,
                "wire_bytes": light_wire_bytes,
                "events_total": light_events_total,
                "events_per_observer_min": light_events_min,
                "events_per_observer_max": light_events_max,
                "errors": light_errors,
                "all_synced_final": final_observer_all_synced,
            },
            "browser_observers": {
                **{
                    key: value
                    for key, value in browser_summary.items()
                    if key != "browser_get_latencies_ms"
                },
                "browser_get_total": len(browser_summary["browser_get_latencies_ms"]),
                "browser_get_latency": summarize_ms(
                    list(browser_summary["browser_get_latencies_ms"])
                ),
                "browser_event_counts": browser_event_counts,
                "required_actions": total_success,
                "browser_events_ok": browser_events_ok,
                "page_errors": {
                    str(probe.index): probe.page_errors + probe.console_errors
                    for probe in browser_pages
                },
            },
            "all_observer_get_latency": summarize_ms(combined_get_latencies),
            "all_observer_get_count": len(combined_get_latencies),
            "board_task_count_before": board_task_count_before,
            "board_task_count_after": board_task_count_after,
            "board_version_baseline": baseline_version,
            "board_version_final": int(final_board["version"]),
            "version_delta_ok": version_delta_ok,
            "board_structure_ok": board_structure_ok,
            "counts_ok": counts_ok,
            "warmup_errors": warmup_errors,
            "initial_board_json_bytes": board_json_bytes,
            "initial_board_json_gzip_bytes": board_json_gzip_bytes,
            "server_errors_total": total_errors + warmup_errors,
        }
        result["passed_integrity"] = bool(
            counts_ok
            and board_structure_ok
            and version_delta_ok
            and total_errors == 0
            and warmup_errors == 0
            and total_conflicts == 0
            and browser_events_ok
            and final_observer_all_synced
            and browser_summary["matched_by_page"]
            and all(count >= 50 for count in browser_summary["matched_by_page"].values())
        )
        return result
    finally:
        await owner_client.aclose()
        await asyncio.gather(*(probe.close() for probe in browser_pages), return_exceptions=True)
        await asyncio.gather(
            *(observer.close() for _, observer in lightweight_observers),
            return_exceptions=True,
        )


async def run_all(args: argparse.Namespace, state: dict[str, Any]) -> dict[str, Any]:
    profile_keys = ("A", "B") if args.profile == "all" else (args.profile,)
    results: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "environment": {
            "base_url": args.base_url,
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "https": args.base_url.startswith("https://"),
            "compression_on_wire": False,
            "coalesce_ms": 60,
            "max_coalesce_ms": 250,
            "duration_seconds": args.duration,
            "warmup_seconds": args.warmup,
            "single_uvicorn_worker": True,
        },
        "profiles": {},
    }
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            for profile_key in profile_keys:
                print(f"[profiles] profile {profile_key} start", flush=True)
                profile_result = await run_profile(
                    browser,
                    profile_key=profile_key,
                    state=state,
                    base_url=args.base_url,
                    duration=args.duration,
                    warmup=args.warmup,
                )
                results["profiles"][profile_key] = profile_result
                action_to_dom_p95 = profile_result["browser_observers"]["action_to_dom_ms"][
                    "p95_ms"
                ]
                print(
                    f"[profiles] profile={profile_key} connections={profile_result['connections']} "
                    f"actions={profile_result['actions_success_total']} "
                    f"conflicts={profile_result['conflicts_total']} "
                    f"move_p95={profile_result['move_latency']['p95_ms']}ms "
                    f"get_p95={profile_result['all_observer_get_latency']['p95_ms']}ms "
                    f"action_to_dom_p95={action_to_dom_p95}ms "
                    f"matched={profile_result['browser_observers']['matched_total']} "
                    f"errors={profile_result['internal_errors_total']} "
                    f"passed={profile_result['passed_integrity']}",
                    flush=True,
                )
        finally:
            await browser.close()
    return results


def main() -> None:
    args = parse_args()
    parsed = httpx.URL(args.base_url)
    if parsed.host not in ALLOWED_HOSTS:
        raise SystemExit("Отказ: профили разрешены только для localhost/127.0.0.1.")
    if parsed.scheme != "http":
        raise SystemExit("Отказ: локальный профиль ожидает http://localhost.")
    if args.duration < 60:
        raise SystemExit("Отказ: длительность измерения профиля должна быть не менее 60 с.")
    state = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
    results = asyncio.run(run_all(args, state))
    output = json.dumps(results, ensure_ascii=False, indent=2)
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(output, encoding="utf-8")
        print(f"Результаты профилей сохранены: {output_path}")
    else:
        print(output)
    failed = [
        key for key, value in results["profiles"].items() if not value.get("passed_integrity")
    ]
    if failed:
        raise SystemExit(f"Профили с замечаниями целостности/ошибок: {failed}")


if __name__ == "__main__":
    main()
