import json
import re
import uuid

from tests import project_support as support

HUGE_INTEGER = "9" * 30


def _page_data(html: str) -> dict:
    match = re.search(
        r'<script type="application/json" id="project-board-data">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None
    return json.loads(match.group(1))


def test_extreme_pagination_values_do_not_cause_server_errors(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, "e09-pagination@example.com", display_name="Владелец Пагинации"
        )
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Компания пагинации")
            project = await support._create_project(client, csrf, company_id, "Проект пагинации")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = board["columns"][0]["id"]
            created = await support._create_task(
                client, csrf, project_id, "Задача пагинации", column_id=todo_id
            )
            assert created.status_code == 201
            task_id = created.json()["id"]

            history_api = await client.get(f"/api/v1/tasks/{task_id}/history?offset={HUGE_INTEGER}")
            assert history_api.status_code == 422
            assert history_api.json()["detail"] == "Некорректное смещение"

            archive_api = await client.get(
                f"/api/v1/projects/{project_id}/archive/tasks?offset={HUGE_INTEGER}"
            )
            assert archive_api.status_code == 422
            assert archive_api.json()["detail"] == "Некорректное смещение"

            for path in (
                f"/api/v1/tasks/{task_id}/history?offset=1000001",
                f"/api/v1/projects/{project_id}/archive/tasks?offset=1000001",
            ):
                response = await client.get(path)
                assert response.status_code == 422, path

            history_page = await client.get(f"/tasks/{task_id}?history_page={HUGE_INTEGER}")
            assert history_page.status_code == 200
            assert "Задача пагинации" in history_page.text
            assert "NumericValueOutOfRange" not in history_page.text
            assert "Internal Server Error" not in history_page.text

            malformed_history_page = await client.get(f"/tasks/{task_id}?history_page=abc")
            assert malformed_history_page.status_code == 200
            assert "Задача пагинации" in malformed_history_page.text

            members_page = await client.get(
                f"/companies/{company_id}?section=members&members_page={HUGE_INTEGER}"
            )
            assert members_page.status_code == 200
            dashboard_page = await client.get(f"/dashboard?page={HUGE_INTEGER}")
            assert dashboard_page.status_code == 200

            valid_history = await client.get(f"/api/v1/tasks/{task_id}/history?offset=0")
            assert valid_history.status_code == 200
            valid_archive = await client.get(
                f"/api/v1/projects/{project_id}/archive/tasks?offset=0"
            )
            assert valid_archive.status_code == 200

    run_async(scenario())


def test_company_member_roster_is_hidden_without_member_view(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database,
            "e09-owner@example.com",
            display_name="Владелец Секретный",
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания видимости")
            manager, manager_member = await support._add_company_member(
                project_database,
                company_id,
                "e09-manager@example.com",
                "manager",
                "Мария Менеджер",
            )
            employee, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "e09-employee@example.com",
                "employee",
                "Анна Сотрудник",
            )
            viewer, viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "e09-viewer@example.com",
                "viewer",
                "Виктор Наблюдатель",
            )
            await support._add_company_member(
                project_database,
                company_id,
                "e09-hidden@example.com",
                "manager",
                "Скрытый Участник",
            )

            async with support._client() as manager_client:
                manager_csrf = await support._login_client(manager_client, manager.email)
                project = await support._create_project(
                    manager_client, manager_csrf, company_id, "Проект видимости"
                )
                project_id = uuid.UUID(project["id"])
                board = await support._get_board(manager_client, project_id)
                todo_id = board["columns"][0]["id"]
                created = await support._create_task(
                    manager_client,
                    manager_csrf,
                    project_id,
                    "Задача видимости",
                    column_id=todo_id,
                    assignee_member_id=str(employee_member.id),
                )
                assert created.status_code == 201
                task_id = created.json()["id"]

                private_project = await support._create_project(
                    manager_client,
                    manager_csrf,
                    company_id,
                    "Закрытый проект видимости",
                    visibility="private",
                )
                private_id = uuid.UUID(private_project["id"])
                added = await manager_client.post(
                    f"/api/v1/projects/{private_id}/members",
                    headers=support._headers(manager_csrf),
                    json={"company_member_id": str(viewer_member.id)},
                )
                assert added.status_code == 201

            async with support._client() as viewer_client:
                await support._login_client(viewer_client, viewer.email)
                viewer_page = await viewer_client.get(f"/projects/{project_id}")
                assert viewer_page.status_code == 200
                viewer_data = _page_data(viewer_page.text)
                assert {item["label"] for item in viewer_data["members"]} <= {
                    "Мария Менеджер",
                    "Анна Сотрудник",
                }
                for hidden_name in ("Владелец Секретный", "Скрытый Участник"):
                    assert hidden_name not in viewer_page.text

                viewer_members_section = await viewer_client.get(
                    f"/companies/{company_id}?section=members"
                )
                assert viewer_members_section.status_code == 403

                viewer_private = await viewer_client.get(f"/projects/{private_id}")
                assert viewer_private.status_code == 200
                for hidden_name in ("Владелец Секретный", "Скрытый Участник"):
                    assert hidden_name not in viewer_private.text

                viewer_task = await viewer_client.get(f"/tasks/{task_id}")
                assert viewer_task.status_code == 200
                assert "Анна Сотрудник" in viewer_task.text
                assert "Мария Менеджер" in viewer_task.text
                assert "Владелец Секретный" not in viewer_task.text
                assert "Скрытый Участник" not in viewer_task.text

            async with support._client() as employee_client:
                await support._login_client(employee_client, employee.email)
                employee_page = await employee_client.get(f"/projects/{project_id}")
                assert employee_page.status_code == 200
                employee_data = _page_data(employee_page.text)
                assert {item["label"] for item in employee_data["members"]} <= {
                    "Мария Менеджер",
                    "Анна Сотрудник",
                }
                for hidden_name in ("Владелец Секретный", "Скрытый Участник"):
                    assert hidden_name not in employee_page.text
                employee_members_section = await employee_client.get(
                    f"/companies/{company_id}?section=members"
                )
                assert employee_members_section.status_code == 403

            async with support._client() as manager_client:
                await support._login_client(manager_client, manager.email)
                manager_page = await manager_client.get(f"/projects/{project_id}")
                assert manager_page.status_code == 200
                manager_data = _page_data(manager_page.text)
                manager_labels = {item["label"] for item in manager_data["members"]}
                assert {
                    "Владелец Секретный",
                    "Скрытый Участник",
                    "Мария Менеджер",
                    "Анна Сотрудник",
                    "Виктор Наблюдатель",
                } <= manager_labels

                manager_private = await manager_client.get(f"/projects/{private_id}")
                assert manager_private.status_code == 200
                assert "Скрытый Участник" in manager_private.text

            assert manager_member.id and employee_member.id and viewer_member.id
            assert viewer.email

    run_async(scenario())
