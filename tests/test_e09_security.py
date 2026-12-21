import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

from tests import project_support as support

PROJECT_ROOT = Path(__file__).resolve().parents[1]
HUGE_INTEGER = "9" * 30


def _page_data(html: str) -> dict:
    match = re.search(
        r'<script type="application/json" id="project-board-data">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None
    return json.loads(match.group(1))


def test_project_board_and_task_mutations_require_csrf(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, "e09-csrf@example.com", display_name="Владелец CSRF"
        )
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Компания CSRF E09")
            _, viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "e09-csrf-viewer@example.com",
                "viewer",
            )
            project = await support._create_project(client, csrf, company_id, "Проект CSRF")
            project_id = uuid.UUID(project["id"])
            added_to_project = await client.post(
                f"/api/v1/projects/{project_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(viewer_member.id)},
            )
            assert added_to_project.status_code == 201
            board = await support._get_board(client, project_id)
            board_id = board["id"]
            todo_id = board["columns"][0]["id"]
            progress_id = board["columns"][1]["id"]
            created = await support._create_task(
                client, csrf, project_id, "Защищённая задача", column_id=todo_id
            )
            assert created.status_code == 201
            task_id = created.json()["id"]
            task_version = created.json()["version"]
            board_version = (await support._get_board(client, project_id))["version"]

            api_requests = [
                (
                    "POST",
                    f"/api/v1/companies/{company_id}/projects",
                    {"json": {"name": "Без CSRF", "visibility": "open"}},
                ),
                (
                    "PATCH",
                    f"/api/v1/projects/{project_id}",
                    {"json": {"name": "Взлом проекта"}},
                ),
                ("POST", f"/api/v1/projects/{project_id}/archive", {}),
                ("POST", f"/api/v1/projects/{project_id}/restore", {}),
                (
                    "DELETE",
                    f"/api/v1/projects/{project_id}",
                    {"json": {"confirm_name": "Проект CSRF"}},
                ),
                (
                    "POST",
                    f"/api/v1/projects/{project_id}/members",
                    {"json": {"company_member_id": str(viewer_member.id)}},
                ),
                (
                    "DELETE",
                    f"/api/v1/projects/{project_id}/members/{viewer_member.id}",
                    {},
                ),
                (
                    "POST",
                    f"/api/v1/boards/{board_id}/columns",
                    {"json": {"name": "Без CSRF", "expected_board_version": board_version}},
                ),
                (
                    "PATCH",
                    f"/api/v1/columns/{todo_id}",
                    {"json": {"name": "Без CSRF", "expected_board_version": board_version}},
                ),
                (
                    "DELETE",
                    f"/api/v1/columns/{progress_id}?expected_board_version={board_version}",
                    {},
                ),
                (
                    "POST",
                    f"/api/v1/columns/{todo_id}/move",
                    {"json": {"position": 0, "expected_board_version": board_version}},
                ),
                (
                    "POST",
                    f"/api/v1/projects/{project_id}/tasks",
                    {"json": {"title": "Без CSRF", "column_id": todo_id}},
                ),
                (
                    "PATCH",
                    f"/api/v1/tasks/{task_id}",
                    {"json": {"title": "Взлом задачи", "expected_task_version": task_version}},
                ),
                (
                    "POST",
                    f"/api/v1/tasks/{task_id}/assign",
                    {"json": {"assignee_member_id": None, "expected_task_version": task_version}},
                ),
                (
                    "POST",
                    f"/api/v1/tasks/{task_id}/archive",
                    {"json": {"expected_task_version": task_version}},
                ),
                (
                    "POST",
                    f"/api/v1/tasks/{task_id}/restore",
                    {"json": {"expected_task_version": task_version}},
                ),
                (
                    "POST",
                    f"/api/v1/tasks/{task_id}/move",
                    {
                        "json": {
                            "target_column_id": progress_id,
                            "target_position": 0,
                            "expected_task_version": task_version,
                            "expected_board_version": board_version,
                        }
                    },
                ),
                (
                    "DELETE",
                    f"/api/v1/tasks/{task_id}",
                    {
                        "json": {
                            "confirm": True,
                            "confirm_title": "Защищённая задача",
                            "expected_task_version": task_version,
                        }
                    },
                ),
            ]
            for method, path, kwargs in api_requests:
                response = await client.request(method, path, **kwargs)
                assert response.status_code == 403, (method, path, response.text)

            html_requests = [
                (
                    f"/companies/{company_id}/projects",
                    {"name": "Без CSRF", "visibility": "open"},
                ),
                (
                    f"/projects/{project_id}/edit",
                    {"name": "Взлом", "description": "", "visibility": "open"},
                ),
                (f"/projects/{project_id}/archive", {}),
                (f"/projects/{project_id}/restore", {}),
                (f"/projects/{project_id}/delete", {"confirm_name": "Проект CSRF"}),
                (f"/projects/{project_id}/members", {"company_member_id": str(viewer_member.id)}),
                (f"/projects/{project_id}/members/{viewer_member.id}/remove", {}),
                (
                    f"/projects/{project_id}/tasks",
                    {"title": "Без CSRF", "description": "", "column_id": todo_id},
                ),
                (
                    f"/tasks/{task_id}/edit",
                    {
                        "title": "Взлом",
                        "description": "",
                        "priority": "normal",
                        "due_date": "",
                        "expected_task_version": str(task_version),
                    },
                ),
                (
                    f"/tasks/{task_id}/assign",
                    {"assignee_member_id": "", "expected_task_version": str(task_version)},
                ),
                (
                    f"/tasks/{task_id}/move",
                    {
                        "target_column_id": progress_id,
                        "target_position": "0",
                        "expected_task_version": str(task_version),
                        "expected_board_version": str(board_version),
                    },
                ),
                (f"/tasks/{task_id}/archive", {"expected_task_version": str(task_version)}),
                (f"/tasks/{task_id}/restore", {"expected_task_version": str(task_version)}),
                (
                    f"/tasks/{task_id}/delete",
                    {"confirm": "1", "expected_task_version": str(task_version)},
                ),
            ]
            for path, data in html_requests:
                response = await client.post(path, data=data)
                assert response.status_code == 403, (path, response.text)

            task_after = await client.get(f"/api/v1/tasks/{task_id}")
            assert task_after.status_code == 200
            assert task_after.json()["title"] == "Защищённая задача"
            assert task_after.json()["version"] == task_version
            board_after = await support._get_board(client, project_id)
            assert board_after["version"] == board_version
            project_after = await client.get(f"/api/v1/projects/{project_id}")
            assert project_after.status_code == 200
            assert project_after.json()["name"] == "Проект CSRF"
            assert viewer_member.id

    run_async(scenario())


def test_security_headers_cors_and_production_debug(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with support._client() as client:
            login_page = await client.get("/login", headers={"Origin": "https://evil.example"})
            assert login_page.status_code == 200
            assert login_page.headers["x-content-type-options"] == "nosniff"
            assert login_page.headers["referrer-policy"] == "no-referrer"
            assert login_page.headers["cache-control"] == "no-store"
            assert "access-control-allow-origin" not in login_page.headers
            assert "access-control-allow-credentials" not in login_page.headers

            unauthorized = await client.get(
                "/api/v1/users/me", headers={"Origin": "https://evil.example"}
            )
            assert unauthorized.status_code == 401
            assert "access-control-allow-origin" not in unauthorized.headers
            assert "access-control-allow-credentials" not in unauthorized.headers

            preflight = await client.options(
                "/api/v1/users/me",
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert preflight.status_code == 405
            assert "access-control-allow-origin" not in preflight.headers
            assert "access-control-allow-methods" not in preflight.headers

    run_async(scenario())

    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "production",
            "APP_DEBUG": "true",
            "PYTHONPATH": str(PROJECT_ROOT),
        }
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from app.core.config import APP_DEBUG; print(APP_DEBUG)",
        ],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "False"


def test_project_task_and_member_rendering_escapes_script_payloads(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, "e09-xss@example.com", display_name="Владелец XSS"
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания XSS")
            await support._add_company_member(
                project_database,
                company_id,
                "e09-xss-manager@example.com",
                "manager",
                "</script><img src=x onerror=alert(1)>",
            )
            project_name = "<script>alert(1)</script> Проект"
            project_description = "<img src=x onerror=alert(2)>"
            project = await support._create_project(
                owner_client, csrf, company_id, project_name, description=project_description
            )
            assert project["description"] == project_description
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = board["columns"][0]["id"]
            task_title = "<script>alert(3)</script>"
            task_description = "<img src=x onerror=alert(4)>"
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                task_title,
                column_id=todo_id,
                description=task_description,
            )
            assert created.status_code == 201
            task_id = created.json()["id"]

            project_page = await owner_client.get(f"/projects/{project_id}")
            assert project_page.status_code == 200
            assert "<script>alert(1)</script>" not in project_page.text
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in project_page.text
            assert "<img src=x onerror=alert(2)>" not in project_page.text
            assert "&lt;img src=x onerror=alert(2)&gt;" in project_page.text
            assert "</script><img src=x onerror=alert(1)>" not in project_page.text
            assert "\\u003c/script\\u003e" in project_page.text
            data = _page_data(project_page.text)
            assert data["projectName"] == project_name
            assert any(
                item["label"] == "</script><img src=x onerror=alert(1)>" for item in data["members"]
            )

            task_page = await owner_client.get(f"/tasks/{task_id}")
            assert task_page.status_code == 200
            assert "<script>alert(3)</script>" not in task_page.text
            assert "&lt;script&gt;alert(3)&lt;/script&gt;" in task_page.text
            assert "<img src=x onerror=alert(4)>" not in task_page.text
            assert "&lt;img src=x onerror=alert(4)&gt;" in task_page.text

    run_async(scenario())
