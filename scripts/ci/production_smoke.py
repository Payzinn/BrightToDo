import argparse
import asyncio
import json
import os
import re
import ssl
import subprocess
import time
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

STATE_PATH = Path(os.environ.get("SMOKE_STATE_FILE", "/tmp/brighttodo-production-smoke.json"))
PASSWORD = os.environ.get("SMOKE_PASSWORD", "")
BASE_URL = os.environ.get("SMOKE_BASE_URL", "https://localhost")
CA_FILE = os.environ.get("SMOKE_CA_FILE", "")
COMPOSE_PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", "")
COMPOSE_FILE = os.environ.get("SMOKE_COMPOSE_FILE", "compose.prod.yaml")
COMPOSE_ENV_FILE = os.environ.get("SMOKE_COMPOSE_ENV_FILE", "")
PROJECT_NAME = "Production smoke"
TASK_TITLE = "Smoke task"


def csrf_from_html(text: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', text)
    if match is None:
        raise AssertionError("csrf token not found")
    return match.group(1)


def cookie_header(client: httpx.AsyncClient) -> str:
    cookie = client.cookies.get("brighttodo_session")
    if not cookie:
        raise AssertionError("session cookie not found")
    return f"brighttodo_session={cookie}"


def compose(*args: str) -> None:
    if not COMPOSE_PROJECT or not COMPOSE_ENV_FILE:
        raise RuntimeError("COMPOSE_PROJECT_NAME and SMOKE_COMPOSE_ENV_FILE are required")
    command = [
        "docker",
        "compose",
        "--env-file",
        COMPOSE_ENV_FILE,
        "-f",
        COMPOSE_FILE,
        "-p",
        COMPOSE_PROJECT,
        *args,
    ]
    subprocess.run(command, check=True)


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=BASE_URL,
        verify=CA_FILE,
        follow_redirects=False,
        timeout=20.0,
    )


def assert_secure_session_cookie(response: httpx.Response) -> None:
    values = response.headers.get_list("set-cookie")
    session_headers = [value for value in values if value.startswith("brighttodo_session=")]
    if not session_headers:
        raise AssertionError("session Set-Cookie header not found")
    lowered = session_headers[0].lower()
    for token in ("secure", "httponly", "samesite=lax"):
        if token not in lowered:
            raise AssertionError(f"session cookie is missing {token}")


async def register(client: httpx.AsyncClient, email: str, display_name: str) -> None:
    page = await client.get("/register")
    assert page.status_code == 200, page.text
    response = await client.post(
        "/register",
        data={
            "csrf_token": csrf_from_html(page.text),
            "email": email,
            "display_name": display_name,
            "password": PASSWORD,
            "password_confirmation": PASSWORD,
        },
    )
    assert response.status_code == 303, response.text


async def login(client: httpx.AsyncClient, email: str) -> str:
    page = await client.get("/login")
    assert page.status_code == 200, page.text
    response = await client.post(
        "/login",
        data={"csrf_token": csrf_from_html(page.text), "email": email, "password": PASSWORD},
    )
    assert response.status_code == 303, response.text
    assert_secure_session_cookie(response)
    dashboard = await client.get("/dashboard")
    assert dashboard.status_code == 200, dashboard.text
    return csrf_from_html(dashboard.text)


async def wait_health(client: httpx.AsyncClient, path: str, expected: int, timeout: float = 45.0):
    deadline = time.monotonic() + timeout
    last_status = None
    while time.monotonic() < deadline:
        try:
            response = await client.get(path)
            last_status = response.status_code
            if response.status_code == expected:
                return response
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.5)
    raise AssertionError(f"{path} did not return {expected}; last status={last_status}")


async def ws_connect(project_id: str, cookies: str, *, origin: str):
    if not CA_FILE:
        raise RuntimeError("SMOKE_CA_FILE is required")
    ssl_context = ssl.create_default_context(cafile=CA_FILE)
    ws_base = BASE_URL.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    return await connect(
        f"{ws_base}/api/v1/projects/{project_id}/board/ws",
        origin=origin,
        additional_headers={"Cookie": cookies},
        ssl=ssl_context,
        open_timeout=10,
    )


async def receive_json(ws, timeout: float = 8.0) -> dict:
    payload = await asyncio.wait_for(ws.recv(), timeout=timeout)
    return json.loads(payload)


async def wait_ws_message(ws, expected_type: str, timeout: float = 12.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.1, deadline - time.monotonic())
        message = await receive_json(ws, timeout=remaining)
        if message.get("type") == expected_type:
            return message
    raise AssertionError(f"WebSocket message {expected_type} not received")


async def wait_ws_close(ws, timeout: float = 10.0) -> int | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.1, deadline - time.monotonic())
        try:
            message = await asyncio.wait_for(ws.recv(), timeout=min(1.0, remaining))
            if isinstance(message, str):
                payload = json.loads(message)
                if payload.get("type") == "sync.required":
                    continue
        except TimeoutError:
            continue
        except ConnectionClosed as exc:
            return exc.rcvd.code if exc.rcvd is not None else 1006
    raise AssertionError("WebSocket did not close")


async def close_ws(ws) -> None:
    try:
        await ws.close()
    except Exception:
        pass


async def invite_member(owner: httpx.AsyncClient, csrf: str, company_id: str) -> str:
    page = await owner.get(f"/companies/{company_id}?section=invitations")
    assert page.status_code == 200, page.text
    roles_match = re.search(
        r'<select id="invite_role" name="role_id" required>(.*?)</select>',
        page.text,
        re.DOTALL,
    )
    assert roles_match is not None, "invite role select not found"
    options = re.findall(
        r'<option value="([^"]+)"[^>]*>\s*([^<]+?)\s*</option>', roles_match.group(1)
    )
    role_id = next(oid for oid, label in options if "Сотрудник" in label)
    response = await owner.post(
        f"/companies/{company_id}/invitations",
        data={"csrf_token": csrf, "role_id": role_id},
    )
    assert response.status_code == 303, response.text
    page_with_invite = await owner.get(f"/companies/{company_id}?invitation_created=1")
    match = re.search(r'value="(https://[^"]+/invitations/[^"]+)"', page_with_invite.text)
    assert match is not None, "HTTPS invitation link with forwarded scheme not found"
    return match.group(1)


async def phase1() -> None:
    if not PASSWORD or not CA_FILE:
        raise RuntimeError("SMOKE_PASSWORD and SMOKE_CA_FILE are required")
    suffix = str(int(time.time()))
    owner_email = f"smoke-owner-{suffix}@example.com"
    member_email = f"smoke-member-{suffix}@example.com"
    owner = make_client()
    member = make_client()
    try:
        await register(owner, owner_email, "Владелец Smoke")
        owner_csrf = await login(owner, owner_email)

        page = await owner.get("/companies/new")
        assert page.status_code == 200, page.text
        company_response = await owner.post(
            "/companies",
            data={
                "csrf_token": csrf_from_html(page.text),
                "name": "Production Smoke Company",
                "description": "Изолированная проверка production-развёртывания.",
            },
        )
        assert company_response.status_code == 303, company_response.text
        company_id = company_response.headers["location"].rsplit("/", 1)[-1]

        invite_link = await invite_member(owner, owner_csrf, company_id)
        await register(member, member_email, "Участник Smoke")
        await login(member, member_email)
        invite_path = httpx.URL(invite_link).raw_path.decode()
        invite_page = await member.get(invite_path)
        assert invite_page.status_code == 200, invite_page.text
        accept = await member.post(
            "/invitations/accept",
            data={
                "csrf_token": csrf_from_html(invite_page.text),
                "token": invite_path.rsplit("/", 1)[-1],
            },
        )
        assert accept.status_code == 303, accept.text
        member_dashboard = await member.get("/dashboard")
        assert member_dashboard.status_code == 200, member_dashboard.text

        project_response = await owner.post(
            f"/api/v1/companies/{company_id}/projects",
            headers={"X-CSRF-Token": owner_csrf},
            json={
                "name": PROJECT_NAME,
                "description": "Production smoke project",
                "visibility": "open",
            },
        )
        assert project_response.status_code == 201, project_response.text
        project_id = project_response.json()["id"]

        board_response = await owner.get(f"/api/v1/projects/{project_id}/board")
        assert board_response.status_code == 200, board_response.text
        board = board_response.json()
        todo_id = board["columns"][0]["id"]
        progress_id = board["columns"][1]["id"]

        task_response = await owner.post(
            f"/api/v1/projects/{project_id}/tasks",
            headers={"X-CSRF-Token": owner_csrf},
            json={
                "title": TASK_TITLE,
                "description": "Задача для production smoke-проверки.",
                "column_id": todo_id,
                "priority": "high",
            },
        )
        assert task_response.status_code == 201, task_response.text
        task = task_response.json()

        ws_b = await ws_connect(project_id, cookie_header(member), origin=BASE_URL)
        try:
            hello = await receive_json(ws_b)
            assert hello == {"type": "sync.required", "reason": "connected"}, hello

            rejected = False
            try:
                async with await ws_connect(
                    project_id, cookie_header(member), origin="https://evil.example"
                ):
                    pass
            except InvalidStatus as exc:
                rejected = exc.response.status_code == 403
            assert rejected, "foreign Origin was not rejected with HTTP 403"

            moved = await owner.post(
                f"/api/v1/tasks/{task['id']}/move",
                headers={"X-CSRF-Token": owner_csrf},
                json={
                    "target_column_id": progress_id,
                    "target_position": 0,
                    "expected_task_version": task["version"],
                    "expected_board_version": task["board_version"],
                },
            )
            assert moved.status_code == 200, moved.text
            moved_payload = moved.json()
            changed = await wait_ws_message(ws_b, "board.changed")
            assert changed["board_id"] == board["id"], changed
            assert changed["board_version"] == moved_payload["board_version"], changed

            member_board = await member.get(f"/api/v1/projects/{project_id}/board")
            assert member_board.status_code == 200, member_board.text
            member_tasks = [
                item
                for column in member_board.json()["columns"]
                for item in column["tasks"]
                if item["id"] == task["id"]
            ]
            assert len(member_tasks) == 1
            assert member_tasks[0]["column_id"] == progress_id

            compose("restart", "app")
            closed_code = await wait_ws_close(ws_b)
            print(f"WEB_SOCKET_CLOSED_AFTER_APP_RESTART={closed_code}")
        finally:
            await close_ws(ws_b)

        await wait_health(owner, "/ready", 200, timeout=60.0)
        ws_reconnected = await ws_connect(project_id, cookie_header(member), origin=BASE_URL)
        try:
            hello = await receive_json(ws_reconnected)
            assert hello == {"type": "sync.required", "reason": "connected"}, hello
            member_board = await member.get(f"/api/v1/projects/{project_id}/board")
            assert member_board.status_code == 200, member_board.text
            moved_back = await owner.post(
                f"/api/v1/tasks/{task['id']}/move",
                headers={"X-CSRF-Token": owner_csrf},
                json={
                    "target_column_id": todo_id,
                    "target_position": 0,
                    "expected_task_version": moved_payload["task_version"],
                    "expected_board_version": moved_payload["board_version"],
                },
            )
            assert moved_back.status_code == 200, moved_back.text
            changed = await wait_ws_message(ws_reconnected, "board.changed")
            assert changed["board_version"] == moved_back.json()["board_version"], changed
        finally:
            await close_ws(ws_reconnected)
    finally:
        await owner.aclose()
        await member.aclose()

    STATE_PATH.write_text(
        json.dumps(
            {
                "company_id": company_id,
                "project_id": project_id,
                "task_id": task["id"],
                "board_id": board["id"],
                "owner_email": owner_email,
                "member_email": member_email,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print("PHASE1_OK")


async def phase2() -> None:
    if not PASSWORD or not CA_FILE:
        raise RuntimeError("SMOKE_PASSWORD and SMOKE_CA_FILE are required")
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    owner = make_client()
    member = make_client()
    try:
        await login(owner, state["owner_email"])
        await login(member, state["member_email"])
        ws_b = await ws_connect(state["project_id"], cookie_header(member), origin=BASE_URL)
        try:
            hello = await receive_json(ws_b)
            assert hello == {"type": "sync.required", "reason": "connected"}, hello

            compose("stop", "postgres")
            try:
                health = await wait_health(owner, "/health", 200, timeout=15.0)
                assert health.json() == {"status": "ok"}
                not_ready = await wait_health(owner, "/ready", 503, timeout=20.0)
                assert not_ready.json() == {"status": "unavailable"}
            finally:
                compose("start", "postgres")
            await wait_health(owner, "/ready", 200, timeout=60.0)
            sync_message = await wait_ws_message(ws_b, "sync.required", timeout=30.0)
            while sync_message.get("reason") != "listener_reconnected":
                sync_message = await wait_ws_message(ws_b, "sync.required", timeout=30.0)
            print(f"LISTENER_RECONNECT_REASON={sync_message['reason']}")

            company_id = state["company_id"]
            members_page = await owner.get(f"/companies/{company_id}?section=members")
            assert members_page.status_code == 200, members_page.text
            remove_match = re.search(
                rf'action="/companies/{company_id}/members/([0-9a-f-]+)/remove"',
                members_page.text,
            )
            assert remove_match is not None, "member remove form not found"
            removed = await owner.post(
                f"/companies/{company_id}/members/{remove_match.group(1)}/remove",
                data={"csrf_token": csrf_from_html(members_page.text)},
            )
            assert removed.status_code == 303, removed.text
            close_code = await wait_ws_close(ws_b)
            assert close_code == 4003, close_code
            denied = await member.get(f"/api/v1/projects/{state['project_id']}/board")
            assert denied.status_code in {403, 404}, denied.status_code
        finally:
            await close_ws(ws_b)

        dashboard = await owner.get("/dashboard")
        assert dashboard.status_code == 200, dashboard.text
        logout = await owner.post("/logout", data={"csrf_token": csrf_from_html(dashboard.text)})
        assert logout.status_code == 303, logout.text
        after_logout = await owner.get("/dashboard")
        assert after_logout.status_code == 303
        assert after_logout.headers["location"] == "/login"
    finally:
        await owner.aclose()
        await member.aclose()
    print("PHASE2_OK")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("phase1", "phase2"))
    args = parser.parse_args()
    if args.phase == "phase1":
        asyncio.run(phase1())
    else:
        asyncio.run(phase2())


if __name__ == "__main__":
    main()
