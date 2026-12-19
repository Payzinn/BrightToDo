"""Браузерные измерения интерфейса BrightToDo через Playwright Chromium.

Запускается только против локального HTTP-стенда (localhost/127.0.0.1).
"""

from __future__ import annotations

import argparse
import gzip
import json
import statistics
import time
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import sync_playwright

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Браузерные измерения BrightToDo")
    parser.add_argument("--base-url", default="http://127.0.0.1:8010")
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--sizes", default="25,100,500,1000,3000")
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--moves", type=int, default=3)
    parser.add_argument("--output", default="")
    return parser.parse_args()


def set_cookies(context, base_url: str, account: dict[str, Any]) -> None:
    cookies = []
    cookies.append(
        {
            "name": "brighttodo_session",
            "value": account["session_token"],
            "url": base_url,
            "httpOnly": True,
        }
    )
    cookies.append(
        {
            "name": "brighttodo_csrf",
            "value": account["csrf_token"],
            "url": base_url,
            "httpOnly": True,
        }
    )
    context.add_cookies(cookies)


def api_client(base_url: str, account: dict[str, Any]) -> httpx.Client:
    return httpx.Client(
        base_url=base_url,
        headers={"Cookie": account["cookie_header"]},
        follow_redirects=False,
        timeout=60.0,
    )


def pick_task_in_column(board: dict[str, Any], column_id: str) -> dict[str, Any]:
    for column in board["columns"]:
        if column["id"] == column_id and column["tasks"]:
            return column["tasks"][0]
    raise AssertionError(f"no tasks in column {column_id}")


def main() -> None:
    args = parse_args()
    url = httpx.URL(args.base_url)
    if url.host not in ALLOWED_HOSTS:
        raise SystemExit("Отказ: браузерные измерения разрешены только для localhost.")
    state = json.loads(Path(args.state_file).read_text(encoding="utf-8"))
    owner = state["accounts"]["owner"]
    manager = state["accounts"]["manager"]
    sizes = [int(part.strip()) for part in args.sizes.split(",") if part.strip()]
    results: dict[str, Any] = {"base_url": args.base_url, "sizes": {}}

    mutator = api_client(args.base_url, manager)
    owner_api = api_client(args.base_url, owner)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                for size in sizes:
                    profile = state["projects"][str(size)]
                    project_id = profile["project_id"]
                    columns = profile["columns"]
                    todo_id = columns["todo"]
                    progress_id = columns["progress"]
                    board_url = f"{args.base_url}/projects/{project_id}"

                    page_loads: list[dict[str, Any]] = []
                    for _sample_index in range(args.samples):
                        context = browser.new_context(
                            viewport={"width": 1920, "height": 1080},
                            locale="ru-RU",
                        )
                        page = context.new_page()
                        set_cookies(context, args.base_url, owner)
                        errors: list[str] = []
                        page.on(
                            "pageerror",
                            lambda error, bucket=errors: bucket.append(str(error)),
                        )
                        page.on(
                            "console",
                            lambda message, bucket=errors: (
                                bucket.append(message.text) if message.type == "error" else None
                            ),
                        )
                        started = time.perf_counter()
                        response = page.goto(
                            board_url, wait_until="domcontentloaded", timeout=120000
                        )
                        cards_ready_ms = (time.perf_counter() - started) * 1000.0
                        page.wait_for_selector(".task-card", timeout=30000)
                        initial_html = response.body()
                        page.wait_for_load_state("load", timeout=120000)
                        load_ms = (time.perf_counter() - started) * 1000.0
                        page.wait_for_function(
                            "() => document.body.dataset.realtimeState === 'connected'",
                            timeout=15000,
                        )
                        realtime_ready_ms = (time.perf_counter() - started) * 1000.0
                        metrics = page.evaluate(
                            """() => {
                                const nav = performance.getEntriesByType('navigation')[0];
                                const paints = performance.getEntriesByType('paint');
                                const fcp = paints.find(p => p.name === 'first-contentful-paint');
                                const cards = Array.from(document.querySelectorAll('.task-card'));
                                const cardDomNodes = cards.reduce(
                                    (sum, card) => sum + card.querySelectorAll('*').length + 1, 0
                                );
                                return {
                                    domInteractiveMs: nav ? nav.domInteractive : null,
                                    domContentLoadedMs: nav ? nav.domContentLoadedEventEnd : null,
                                    loadEventEndMs: nav ? nav.loadEventEnd : null,
                                    fcpMs: fcp ? fcp.startTime : null,
                                    cards: cards.length,
                                    domNodes: document.querySelectorAll('*').length,
                                    cardDomNodes,
                                    columns: document.querySelectorAll('.board-column').length,
                                };
                            }"""
                        )
                        metrics["cards_ready_ms"] = round(cards_ready_ms, 2)
                        metrics["load_ms"] = round(load_ms, 2)
                        metrics["realtime_ready_ms"] = round(realtime_ready_ms, 2)
                        metrics["html_bytes"] = len(initial_html)
                        metrics["html_gzip_bytes"] = len(gzip.compress(initial_html, 6))
                        metrics["errors"] = errors
                        page_loads.append(metrics)
                        context.close()

                    median_metrics = {
                        key: round(statistics.median([entry[key] for entry in page_loads]), 2)
                        for key in (
                            "cards_ready_ms",
                            "load_ms",
                            "realtime_ready_ms",
                            "domInteractiveMs",
                            "domContentLoadedMs",
                            "loadEventEndMs",
                            "fcpMs",
                            "domNodes",
                            "cardDomNodes",
                            "html_bytes",
                            "html_gzip_bytes",
                        )
                        if all(entry[key] is not None for entry in page_loads)
                    }
                    median_metrics["cards"] = page_loads[0]["cards"]
                    median_metrics["columns"] = page_loads[0]["columns"]
                    median_metrics["errors"] = sum(len(entry["errors"]) for entry in page_loads)

                    # Realtime DOM update and context preservation.
                    context = browser.new_context(
                        viewport={"width": 1366, "height": 768}, locale="ru-RU"
                    )
                    page = context.new_page()
                    set_cookies(context, args.base_url, owner)
                    page.goto(board_url, wait_until="load", timeout=120000)
                    page.wait_for_function(
                        "() => document.body.dataset.realtimeState === 'connected'",
                        timeout=15000,
                    )
                    move_results: list[dict[str, Any]] = []
                    board = owner_api.get(f"/api/v1/projects/{project_id}/board").json()
                    task = pick_task_in_column(board, todo_id)
                    task_id = task["id"]
                    current_task = owner_api.get(f"/api/v1/tasks/{task_id}").json()
                    for move_index in range(args.moves):
                        source = todo_id if current_task["column_id"] == todo_id else progress_id
                        target = progress_id if source == todo_id else todo_id
                        page.evaluate(
                            """() => {
                                const scroll = document.querySelector('[data-board-scroll]');
                                if (scroll) scroll.scrollLeft = 120;
                            }"""
                        )
                        page.evaluate(
                            """([taskId, targetCol]) => {
                                const workspace = document.querySelector(
                                    '[data-project-workspace]'
                                );
                                window.__probe = {
                                    mutations: 0,
                                    longTasks: [],
                                    changedAt: null,
                                    start: performance.now(),
                                };
                                if (window.__mutObs) window.__mutObs.disconnect();
                                window.__mutObs = new MutationObserver(list => {
                                    window.__probe.mutations += list.length;
                                });
                                window.__mutObs.observe(workspace, {
                                    subtree: true,
                                    childList: true,
                                    characterData: true,
                                    attributes: true
                                });
                                if (window.__longObs) window.__longObs.disconnect();
                                try {
                                    window.__longObs = new PerformanceObserver(list => {
                                        for (const entry of list.getEntries()) {
                                            if (entry.startTime >= window.__probe.start - 5) {
                                                window.__probe.longTasks.push(entry.duration);
                                            }
                                        }
                                    });
                                    window.__longObs.observe({type: 'longtask', buffered: false});
                                } catch (e) {}
                                window.__probe.promise = new Promise(resolve => {
                                    const check = () => {
                                        const card = document.querySelector(
                                            `.task-card[data-task-id="${taskId}"]`
                                        );
                                        const col = card?.closest(
                                            '.board-column'
                                        )?.dataset.columnId;
                                        if (col === targetCol) {
                                            window.__probe.changedAt = Date.now();
                                            resolve();
                                            return;
                                        }
                                        requestAnimationFrame(check);
                                    };
                                    check();
                                });
                            }""",
                            [task_id, target],
                        )
                        action_started_wall_ms = time.time() * 1000.0
                        move_started = time.perf_counter()
                        move_response = mutator.post(
                            f"/api/v1/tasks/{task_id}/move",
                            headers={"X-CSRF-Token": manager["csrf_token"]},
                            json={
                                "target_column_id": target,
                                "target_position": 0,
                                "expected_task_version": current_task["version"],
                                "expected_board_version": board["version"],
                            },
                        )
                        http_ms = (time.perf_counter() - move_started) * 1000.0
                        confirm_ms = time.time() * 1000.0
                        if move_response.status_code != 200:
                            raise RuntimeError(
                                f"browser benchmark move failed: "
                                f"{move_response.status_code} {move_response.text[:200]}"
                            )
                        moved = move_response.json()
                        page.evaluate("() => window.__probe.promise")
                        probe = page.evaluate(
                            """() => {
                                if (window.__mutObs) window.__mutObs.disconnect();
                                if (window.__longObs) window.__longObs.disconnect();
                                const scroll = document.querySelector('[data-board-scroll]');
                                return {
                                    mutations: window.__probe.mutations,
                                    changedAt: window.__probe.changedAt,
                                    longTasks: window.__probe.longTasks,
                                    scrollLeft: scroll ? scroll.scrollLeft : null,
                                };
                            }"""
                        )
                        update_latency_ms = (
                            (probe["changedAt"] - confirm_ms) if probe["changedAt"] else None
                        )
                        action_to_dom_ms = (
                            (probe["changedAt"] - action_started_wall_ms)
                            if probe["changedAt"]
                            else None
                        )
                        move_results.append(
                            {
                                "round": move_index,
                                "http_ms": round(http_ms, 2),
                                "action_to_dom_ms": round(action_to_dom_ms, 2)
                                if action_to_dom_ms is not None
                                else None,
                                "ui_update_ms": round(update_latency_ms, 2)
                                if update_latency_ms is not None
                                else None,
                                "mutations": probe["mutations"],
                                "long_task_count": len(probe["longTasks"]),
                                "long_task_total_ms": round(sum(probe["longTasks"]), 2),
                                "long_task_max_ms": round(max(probe["longTasks"], default=0.0), 2),
                                "scroll_left": probe["scrollLeft"],
                            }
                        )
                        current_task = {
                            **current_task,
                            "version": moved["task_version"],
                            "column_id": target,
                        }
                        board = owner_api.get(f"/api/v1/projects/{project_id}/board").json()
                    context.close()

                    # Drag long tasks and one-POST verification.
                    drag_context = browser.new_context(
                        viewport={"width": 1366, "height": 768}, locale="ru-RU"
                    )
                    drag_page = drag_context.new_page()
                    set_cookies(drag_context, args.base_url, owner)
                    drag_page.goto(board_url, wait_until="load", timeout=120000)
                    drag_page.wait_for_function(
                        "() => document.body.dataset.realtimeState === 'connected'",
                        timeout=15000,
                    )
                    drag_board = owner_api.get(f"/api/v1/projects/{project_id}/board").json()
                    drag_task = pick_task_in_column(drag_board, todo_id)
                    drag_requests: list[str] = []
                    drag_task_id = drag_task["id"]
                    drag_move_url = f"/api/v1/tasks/{drag_task_id}/move"

                    def record_drag_request(request, collected=drag_requests, url=drag_move_url):
                        if request.method == "POST" and request.url.endswith(url):
                            collected.append(request.url)

                    drag_page.on("request", record_drag_request)
                    drag_page.evaluate(
                        """() => {
                            window.__dragLong = [];
                            window.__dragStart = performance.now();
                            if (window.__dragObs) window.__dragObs.disconnect();
                            try {
                                window.__dragObs = new PerformanceObserver(list => {
                                    for (const e of list.getEntries()) {
                                        if (e.startTime >= window.__dragStart - 5)
                                            window.__dragLong.push(e.duration);
                                    }
                                });
                                window.__dragObs.observe({type: 'longtask', buffered: false});
                            } catch (e) {}
                        }"""
                    )
                    grip = drag_page.locator(
                        f'.task-card[data-task-id="{drag_task["id"]}"] [data-drag-handle]'
                    )
                    target_column = drag_page.locator(
                        f'.board-column[data-column-id="{progress_id}"]'
                    )
                    grip_box = grip.bounding_box()
                    column_box = target_column.bounding_box()
                    if grip_box and column_box:
                        drag_requests.clear()
                        drag_started = time.perf_counter()
                        drag_page.mouse.move(
                            grip_box["x"] + grip_box["width"] / 2,
                            grip_box["y"] + grip_box["height"] / 2,
                        )
                        drag_page.mouse.down()
                        drag_page.mouse.move(
                            grip_box["x"] + grip_box["width"] / 2 + 16,
                            grip_box["y"] + grip_box["height"] / 2 + 8,
                            steps=3,
                        )
                        drag_page.mouse.move(
                            column_box["x"] + column_box["width"] / 2,
                            column_box["y"] + 100,
                            steps=8,
                        )
                        drag_page.wait_for_timeout(50)
                        drag_page.mouse.up()
                        drag_page.wait_for_function(
                            """([id, col]) => document.querySelector(
                                `.task-card[data-task-id="${id}"]`
                            )?.closest('.board-column')?.dataset.columnId === col""",
                            arg=[drag_task["id"], progress_id],
                            timeout=10000,
                        )
                        drag_wall_ms = (time.perf_counter() - drag_started) * 1000.0
                        drag_probe = drag_page.evaluate(
                            """() => {
                                if (window.__dragObs) window.__dragObs.disconnect();
                                return {
                                    longTasks: window.__dragLong,
                                };
                            }"""
                        )
                        drag_result = {
                            "wall_ms": round(drag_wall_ms, 2),
                            "long_task_count": len(drag_probe["longTasks"]),
                            "long_task_total_ms": round(sum(drag_probe["longTasks"]), 2),
                            "long_task_max_ms": round(max(drag_probe["longTasks"], default=0.0), 2),
                            "move_requests": len(drag_requests),
                        }
                    else:
                        drag_result = {"error": "drag coordinates unavailable"}
                    drag_context.close()

                    results["sizes"][str(size)] = {
                        "load_samples": args.samples,
                        "load": median_metrics,
                        "realtime_moves": move_results,
                        "drag": drag_result,
                    }
                    print(
                        f"[browser] size={size} load_med={median_metrics['load_ms']}ms "
                        f"dom={median_metrics['domNodes']} "
                        f"mut_med={statistics.median([m['mutations'] for m in move_results])} "
                        f"ui_p95={max(m['ui_update_ms'] or 0 for m in move_results)}ms",
                        flush=True,
                    )
            finally:
                browser.close()
    finally:
        mutator.close()
        owner_api.close()
    output = json.dumps(results, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(f"Браузерные измерения сохранены: {args.output}")
    else:
        print(output)


if __name__ == "__main__":
    main()
