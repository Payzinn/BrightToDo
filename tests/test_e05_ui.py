import json
import re
import uuid
from datetime import UTC, datetime

from app.modules.companies.models import CompanyMember
from tests import project_support as support


def _page_data(html: str) -> dict:
    match = re.search(
        r'<script type="application/json" id="project-board-data">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None
    return json.loads(match.group(1))


def test_archive_tasks_api_pagination_permissions_and_isolation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, "archive-owner@example.com", display_name="Владелец Архива"
        )
        archived_ids: list[str] = []
        active_id: str
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Архивная компания")
            project = await support._create_project(client, csrf, company_id, "Архивный проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = board["columns"][0]["id"]
            for title in ("Первая", "Вторая", "Третья"):
                created = await support._create_task(
                    client,
                    csrf,
                    project_id,
                    title,
                    column_id=todo_id,
                    priority="high" if title == "Вторая" else "normal",
                )
                assert created.status_code == 201, created.text
                task_id = created.json()["id"]
                archived = await client.post(
                    f"/api/v1/tasks/{task_id}/archive",
                    headers=support._headers(csrf),
                    json={"expected_task_version": created.json()["version"]},
                )
                assert archived.status_code == 200, archived.text
                archived_ids.append(task_id)
            active = await support._create_task(
                client, csrf, project_id, "Активная", column_id=todo_id
            )
            assert active.status_code == 201
            active_id = active.json()["id"]

            listing = await client.get(
                f"/api/v1/projects/{project_id}/archive/tasks?limit=2&offset=0"
            )
            assert listing.status_code == 200, listing.text
            payload = listing.json()
            assert payload["total"] == 3
            assert payload["limit"] == 2
            assert payload["offset"] == 0
            assert len(payload["items"]) == 2
            assert {item["id"] for item in payload["items"]} <= set(archived_ids)
            assert active_id not in {item["id"] for item in payload["items"]}
            assert all(item["archived_at"] is not None for item in payload["items"])
            second = await client.get(
                f"/api/v1/projects/{project_id}/archive/tasks?limit=2&offset=2"
            )
            assert second.status_code == 200
            assert len(second.json()["items"]) == 1
            all_items = payload["items"] + second.json()["items"]
            assert {item["id"] for item in all_items} == set(archived_ids)
            high_item = next(item for item in all_items if item["title"] == "Вторая")
            assert high_item["priority"] == "high"
            assert high_item["assignee_label"] is None
            assert high_item["version"] == 2

            assert (
                await client.get(f"/api/v1/projects/{project_id}/archive/tasks?limit=0")
            ).status_code == 422
            assert (
                await client.get(f"/api/v1/projects/{project_id}/archive/tasks?limit=101")
            ).status_code == 422
            assert (
                await client.get(f"/api/v1/projects/{project_id}/archive/tasks?offset=-1")
            ).status_code == 422
            assert (
                await client.get(f"/api/v1/projects/{project_id}/archive/tasks?limit=abc")
            ).status_code == 422

        async with support._client() as guest:
            assert (
                await guest.get(f"/api/v1/projects/{project_id}/archive/tasks")
            ).status_code == 401

        other = await support._create_user(project_database, "archive-other@example.com")
        async with support._client() as other_client:
            other_csrf = await support._login_client(other_client, other.email)
            other_company = await support._create_company(
                other_client, other_csrf, "Другая архивная компания"
            )
            other_project = await support._create_project(
                other_client, other_csrf, other_company, "Другой архивный проект"
            )
            isolated = await other_client.get(f"/api/v1/projects/{project_id}/archive/tasks")
            assert isolated.status_code == 404
            assert (
                await other_client.get(f"/api/v1/projects/{other_project['id']}/archive/tasks")
            ).json()["total"] == 0

        viewer, _viewer_member = await support._add_company_member(
            project_database,
            company_id,
            "archive-viewer@example.com",
            "viewer",
            "Наблюдатель Архива",
        )
        async with support._client() as viewer_client:
            viewer_csrf = await support._login_client(viewer_client, viewer.email)
            allowed = await viewer_client.get(
                f"/api/v1/projects/{project_id}/archive/tasks?limit=10&offset=0"
            )
            assert allowed.status_code == 200
            assert allowed.json()["total"] == 3
            restore = await viewer_client.post(
                f"/api/v1/tasks/{archived_ids[0]}/restore",
                headers=support._headers(viewer_csrf),
                json={"expected_task_version": 2},
            )
            assert restore.status_code == 403

        no_task_view_role = await support._create_custom_company_role(
            project_database,
            company_id,
            "Без задач",
            ["company.view", "project.view"],
        )
        limited_user, _limited_member = await support._add_company_member_with_role(
            project_database,
            company_id,
            "archive-no-task-view@example.com",
            no_task_view_role,
        )
        async with support._client() as limited_client:
            await support._login_client(limited_client, limited_user.email)
            denied = await limited_client.get(f"/api/v1/projects/{project_id}/archive/tasks")
            assert denied.status_code == 403
            task_denied = await limited_client.get(f"/api/v1/tasks/{active_id}")
            assert task_denied.status_code == 403
            project_page = await limited_client.get(f"/projects/{project_id}")
            assert project_page.status_code == 200
            assert "Недостаточно прав для просмотра задач" in project_page.text
            assert "Активная" not in project_page.text

    run_async(scenario())


def test_move_response_reports_affected_tasks_for_optimistic_sync(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "affected@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Компания позиций")
            project = await support._create_project(client, csrf, company_id, "Проект позиций")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            tasks: dict[str, dict] = {}
            for title in ("A", "B", "C"):
                created = await support._create_task(
                    client, csrf, project_id, title, column_id=str(todo_id)
                )
                assert created.status_code == 201
                tasks[title] = created.json()
            board = await support._get_board(client, project_id)

            moved = await support._move_task(
                client,
                csrf,
                uuid.UUID(tasks["C"]["id"]),
                column_id=todo_id,
                position=0,
                task_version=1,
                board_version=board["version"],
            )
            assert moved.status_code == 200, moved.text
            moved_payload = moved.json()
            affected = {item["id"]: item for item in moved_payload["affected_tasks"]}
            assert set(affected) == {tasks["A"]["id"], tasks["B"]["id"], tasks["C"]["id"]}
            assert affected[tasks["C"]["id"]] == {
                "id": tasks["C"]["id"],
                "column_id": str(todo_id),
                "position": 0,
                "version": 2,
            }
            assert affected[tasks["A"]["id"]]["position"] == 1
            assert affected[tasks["A"]["id"]]["version"] == 2
            assert affected[tasks["B"]["id"]]["position"] == 2
            assert affected[tasks["B"]["id"]]["version"] == 2
            assert moved_payload["task_version"] == 2
            assert moved_payload["board_version"] == board["version"] + 1

            board = await support._get_board(client, project_id)
            moved_cross = await support._move_task(
                client,
                csrf,
                uuid.UUID(tasks["A"]["id"]),
                column_id=progress_id,
                position=0,
                task_version=2,
                board_version=board["version"],
            )
            assert moved_cross.status_code == 200, moved_cross.text
            cross_payload = moved_cross.json()
            cross_affected = {item["id"]: item for item in cross_payload["affected_tasks"]}
            assert cross_affected[tasks["A"]["id"]] == {
                "id": tasks["A"]["id"],
                "column_id": str(progress_id),
                "position": 0,
                "version": 3,
            }
            assert cross_affected[tasks["B"]["id"]] == {
                "id": tasks["B"]["id"],
                "column_id": str(todo_id),
                "position": 1,
                "version": 3,
            }
            assert tasks["C"]["id"] not in cross_affected
            assert cross_payload["column_id"] == str(progress_id)
            assert cross_payload["position"] == 0

            board = await support._get_board(client, project_id)
            noop = await support._move_task(
                client,
                csrf,
                uuid.UUID(tasks["A"]["id"]),
                column_id=progress_id,
                position=0,
                task_version=3,
                board_version=board["version"],
            )
            assert noop.status_code == 200
            noop_payload = noop.json()
            assert noop_payload["affected_tasks"] == []
            assert noop_payload["task_version"] == 3
            assert noop_payload["board_version"] == board["version"]

    run_async(scenario())


def test_project_page_exposes_server_permissions_and_drag_flags(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, "ui-owner@example.com", display_name="Владелец Интерфейса"
        )
        async with support._client() as owner_client:
            owner_csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, owner_csrf, "UI компания")
            employee_role = await support._role_by_key(project_database, company_id, "employee")
            employee_user = await support._create_user(
                project_database,
                "ui-employee@example.com",
                display_name="Сотрудник Интерфейса",
            )
            async with support._db_session(project_database) as db:
                employee_member = CompanyMember(
                    company_id=company_id,
                    user_id=employee_user.id,
                    role_id=employee_role.id,
                    joined_at=datetime.now(UTC),
                )
                db.add(employee_member)
                await db.commit()
                employee_member_id = str(employee_member.id)

            project = await support._create_project(
                owner_client, owner_csrf, company_id, "Проект интерфейса"
            )
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = board["columns"][0]["id"]
            owner_task = await support._create_task(
                owner_client, owner_csrf, project_id, "Задача владельца", column_id=todo_id
            )
            employee_task = await support._create_task(
                owner_client,
                owner_csrf,
                project_id,
                "Задача сотрудника",
                column_id=todo_id,
                assignee_member_id=employee_member_id,
            )
            assert owner_task.status_code == 201
            assert employee_task.status_code == 201

            owner_page = await owner_client.get(f"/projects/{project_id}")
            assert owner_page.status_code == 200
            owner_data = _page_data(owner_page.text)
            assert owner_data["projectId"] == str(project_id)
            assert owner_data["boardId"] == board["id"]
            assert owner_data["boardVersion"] == board["version"] + 2
            assert owner_data["permissions"]["moveAll"] is True
            assert owner_data["permissions"]["moveAssigned"] is True
            assert owner_data["permissions"]["manageColumns"] is True
            assert owner_data["permissions"]["editTask"] is True
            assert owner_page.text.count('data-can-drag="false"') == 0
            assert "data-open-create-task" in owner_page.text
            assert f'action="/projects/{project_id}/tasks"' in owner_page.text

        async with support._client() as employee_client:
            employee_csrf = await support._login_client(employee_client, employee_user.email)
            page = await employee_client.get(f"/projects/{project_id}")
            assert page.status_code == 200
            data = _page_data(page.text)
            assert data["permissions"]["moveAll"] is False
            assert data["permissions"]["moveAssigned"] is True
            assert data["permissions"]["editTask"] is False
            assert data["permissions"]["createTask"] is False
            assert data["permissions"]["manageColumns"] is False
            assert data["currentMemberId"] == employee_member_id
            assert page.text.count('data-can-drag="true"') == 1
            assert page.text.count('data-can-drag="false"') == 1
            assert "Задача сотрудника" in page.text
            assert "Задача владельца" in page.text
            assert "data-open-column-create" not in page.text

            employee_task_id = employee_task.json()["id"]
            owner_task_id = owner_task.json()["id"]
            moved_own = await support._move_task(
                employee_client,
                employee_csrf,
                uuid.UUID(employee_task_id),
                column_id=uuid.UUID(board["columns"][1]["id"]),
                position=0,
                task_version=1,
                board_version=data["boardVersion"],
            )
            assert moved_own.status_code == 200, moved_own.text
            denied_other = await support._move_task(
                employee_client,
                employee_csrf,
                uuid.UUID(owner_task_id),
                column_id=uuid.UUID(board["columns"][1]["id"]),
                position=0,
                task_version=1,
                board_version=moved_own.json()["board_version"],
            )
            assert denied_other.status_code == 403

    run_async(scenario())


def test_user_companies_api_lists_only_own_companies(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        first_user = await support._create_user(
            project_database, "companies-api-first@example.com", display_name="Первый"
        )
        async with support._client() as first_client:
            first_csrf = await support._login_client(first_client, first_user.email)
            first_company = await support._create_company(
                first_client, first_csrf, "Первая API компания"
            )
            listing = await first_client.get("/api/v1/companies")
            assert listing.status_code == 200
            payload = listing.json()
            assert payload == [
                {
                    "id": str(first_company),
                    "name": "Первая API компания",
                    "role_name": "Владелец",
                    "is_owner": True,
                }
            ]
            assert "email" not in payload[0]
            assert "password_hash" not in payload[0]

        second_user = await support._create_user(
            project_database, "companies-api-second@example.com", display_name="Второй"
        )
        async with support._client() as second_client:
            second_csrf = await support._login_client(second_client, second_user.email)
            await support._create_company(second_client, second_csrf, "Вторая API компания")
            second_listing = await second_client.get("/api/v1/companies")
            assert second_listing.status_code == 200
            names = [item["name"] for item in second_listing.json()]
            assert names == ["Вторая API компания"]
            assert "Первая API компания" not in names

        async with support._client() as guest:
            assert (await guest.get("/api/v1/companies")).status_code == 401

    run_async(scenario())
