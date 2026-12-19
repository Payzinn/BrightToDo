import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.modules.boards.models import Board
from app.modules.companies.models import CompanyMember
from app.modules.projects.models import ProjectMember
from app.modules.tasks.models import Task
from tests import project_support as support


def test_api_csrf_authentication_permissions_and_isolation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        outsider = await support._create_user(project_database, "outsider@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Основная компания")
            viewer_user, viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "viewer@example.com",
                "viewer",
                "Наблюдатель",
            )
            project = await support._create_project(
                owner_client, csrf, company_id, "Открытый проект"
            )
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            board_id = uuid.UUID(board["id"])
            todo_id = uuid.UUID(board["columns"][0]["id"])
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Видимая задача",
                column_id=str(todo_id),
            )
            assert created.status_code == 201
            task_id = uuid.UUID(created.json()["id"])

            private_project = await support._create_project(
                owner_client,
                csrf,
                company_id,
                "Закрытый проект",
                visibility="private",
            )
            private_id = uuid.UUID(private_project["id"])
            private_board = await support._get_board(owner_client, private_id)
            private_column_id = uuid.UUID(private_board["columns"][0]["id"])
            private_task_response = await support._create_task(
                owner_client,
                csrf,
                private_id,
                "Секретная задача",
                column_id=str(private_column_id),
            )
            assert private_task_response.status_code == 201
            private_task_id = uuid.UUID(private_task_response.json()["id"])

            async with support._client() as guest:
                for path in (
                    f"/api/v1/projects/{project_id}",
                    f"/api/v1/projects/{project_id}/board",
                    f"/api/v1/tasks/{task_id}",
                    f"/api/v1/tasks/{task_id}/history",
                ):
                    response = await guest.get(path)
                    assert response.status_code == 401
                    assert "detail" in response.json()
                html_guest = await guest.get(f"/projects/{project_id}")
                assert html_guest.status_code == 303
                assert html_guest.headers["location"] == "/login"

            missing_csrf = await owner_client.post(
                f"/api/v1/projects/{project_id}/tasks",
                json={"title": "Без CSRF", "column_id": str(todo_id)},
            )
            assert missing_csrf.status_code == 403
            wrong_csrf = await owner_client.post(
                f"/api/v1/projects/{project_id}/tasks",
                headers={"X-CSRF-Token": "not-a-valid-token"},
                json={"title": "Неверный CSRF", "column_id": str(todo_id)},
            )
            assert wrong_csrf.status_code == 403
            query_csrf = await owner_client.post(
                f"/api/v1/projects/{project_id}/tasks?csrf_token={csrf}",
                json={"title": "CSRF в query", "column_id": str(todo_id)},
            )
            assert query_csrf.status_code == 403
            with_header = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "С корректным CSRF",
                column_id=str(todo_id),
            )
            assert with_header.status_code == 201
            extra_field = await owner_client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=support._headers(csrf),
                json={
                    "title": "Подмена",
                    "creator_id": str(owner.id),
                    "expected_task_version": 1,
                },
            )
            assert extra_field.status_code == 422
            form_without_csrf = await owner_client.post(
                f"/companies/{company_id}/projects",
                data={"name": "Форма без CSRF", "visibility": "open"},
            )
            assert form_without_csrf.status_code == 403
            assert "CSRF" in form_without_csrf.text

            async with support._client() as viewer_client:
                viewer_csrf = await support._login_client(viewer_client, viewer_user.email)
                assert (
                    await viewer_client.get(f"/api/v1/projects/{project_id}")
                ).status_code == 200
                assert (
                    await viewer_client.get(f"/api/v1/projects/{project_id}/board")
                ).status_code == 200
                assert (await viewer_client.get(f"/api/v1/tasks/{task_id}")).status_code == 200
                assert (
                    await viewer_client.get(f"/api/v1/tasks/{task_id}/history")
                ).status_code == 200
                listed = await viewer_client.get(f"/api/v1/companies/{company_id}/projects")
                assert listed.status_code == 200
                assert [item["name"] for item in listed.json()] == ["Открытый проект"]

                for private_path in (
                    f"/api/v1/projects/{private_id}",
                    f"/api/v1/projects/{private_id}/board",
                    f"/api/v1/projects/{private_id}/members",
                    f"/api/v1/tasks/{private_task_id}",
                    f"/api/v1/tasks/{private_task_id}/history",
                ):
                    response = await viewer_client.get(private_path)
                    assert response.status_code == 404
                    assert "Секретная задача" not in response.text
                private_page = await viewer_client.get(f"/projects/{private_id}")
                assert private_page.status_code == 404
                assert "Секретная задача" not in private_page.text

                denied_calls = [
                    await viewer_client.patch(
                        f"/api/v1/projects/{project_id}",
                        headers=support._headers(viewer_csrf),
                        json={"name": "Нельзя"},
                    ),
                    await viewer_client.post(
                        f"/api/v1/boards/{board_id}/columns",
                        headers=support._headers(viewer_csrf),
                        json={"name": "Нельзя", "expected_board_version": 3},
                    ),
                    await viewer_client.patch(
                        f"/api/v1/columns/{todo_id}",
                        headers=support._headers(viewer_csrf),
                        json={"name": "Нельзя", "expected_board_version": 3},
                    ),
                    await viewer_client.post(
                        f"/api/v1/projects/{project_id}/tasks",
                        headers=support._headers(viewer_csrf),
                        json={"title": "Нельзя", "column_id": str(todo_id)},
                    ),
                    await viewer_client.patch(
                        f"/api/v1/tasks/{task_id}",
                        headers=support._headers(viewer_csrf),
                        json={"title": "Нельзя", "expected_task_version": 1},
                    ),
                    await viewer_client.post(
                        f"/api/v1/tasks/{task_id}/assign",
                        headers=support._headers(viewer_csrf),
                        json={
                            "assignee_member_id": None,
                            "expected_task_version": 1,
                        },
                    ),
                    await viewer_client.post(
                        f"/api/v1/tasks/{task_id}/move",
                        headers=support._headers(viewer_csrf),
                        json={
                            "target_column_id": str(todo_id),
                            "target_position": 0,
                            "expected_task_version": 1,
                            "expected_board_version": 1,
                        },
                    ),
                    await viewer_client.post(
                        f"/api/v1/tasks/{task_id}/archive",
                        headers=support._headers(viewer_csrf),
                        json={"expected_task_version": 1},
                    ),
                    await viewer_client.post(
                        f"/api/v1/tasks/{task_id}/restore",
                        headers=support._headers(viewer_csrf),
                        json={"expected_task_version": 1},
                    ),
                    await support._delete_json(
                        viewer_client,
                        f"/api/v1/tasks/{task_id}",
                        viewer_csrf,
                        {"confirm": True, "expected_task_version": 1},
                    ),
                    await viewer_client.post(
                        f"/api/v1/projects/{project_id}/archive",
                        headers=support._headers(viewer_csrf),
                    ),
                    await support._delete_json(
                        viewer_client,
                        f"/api/v1/projects/{project_id}",
                        viewer_csrf,
                        {"confirm_name": "Открытый проект"},
                    ),
                ]
                assert [response.status_code for response in denied_calls] == [403] * len(
                    denied_calls
                )
                assert viewer_member.id

            async with support._client() as outsider_client:
                outsider_csrf = await support._login_client(outsider_client, outsider.email)
                await support._create_company(outsider_client, outsider_csrf, "Чужая компания")
                for path in (
                    f"/api/v1/projects/{project_id}",
                    f"/api/v1/projects/{project_id}/board",
                    f"/api/v1/projects/{private_id}",
                    f"/api/v1/tasks/{task_id}",
                    f"/api/v1/tasks/{task_id}/history",
                    f"/api/v1/tasks/{private_task_id}",
                ):
                    response = await outsider_client.get(path)
                    assert response.status_code == 404
                    assert "Секретная задача" not in response.text
                outsider_patch = await outsider_client.patch(
                    f"/api/v1/tasks/{private_task_id}",
                    headers=support._headers(outsider_csrf),
                    json={
                        "title": "Чужое изменение",
                        "expected_task_version": 1,
                    },
                )
                assert outsider_patch.status_code == 404
                outsider_move = await outsider_client.post(
                    f"/api/v1/tasks/{private_task_id}/move",
                    headers=support._headers(outsider_csrf),
                    json={
                        "target_column_id": str(private_column_id),
                        "target_position": 0,
                        "expected_task_version": 1,
                        "expected_board_version": 1,
                    },
                )
                assert outsider_move.status_code == 404

    run_async(scenario())


def test_role_permissions_assignment_rules_and_effective_owner_role(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        employee_user = await support._create_user(project_database, "employee@example.com")
        manager_user = await support._create_user(project_database, "manager@example.com")
        admin_user = await support._create_user(project_database, "admin@example.com")
        system_owner_user = await support._create_user(project_database, "sysowner@example.com")
        no_task_user = await support._create_user(project_database, "projectviewer@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Роли и права")
            employee_role = await support._role_by_key(project_database, company_id, "employee")
            manager_role = await support._role_by_key(project_database, company_id, "manager")
            admin_role = await support._role_by_key(project_database, company_id, "admin")
            owner_role = await support._role_by_key(project_database, company_id, "owner")
            no_task_role = await support._create_custom_company_role(
                project_database,
                company_id,
                "Только просмотр проекта",
                ["company.view", "project.view"],
            )
            async with support._db_session(project_database) as db:
                employee_member = CompanyMember(
                    company_id=company_id,
                    user_id=employee_user.id,
                    role_id=employee_role.id,
                    joined_at=datetime.now(UTC),
                )
                manager_member = CompanyMember(
                    company_id=company_id,
                    user_id=manager_user.id,
                    role_id=manager_role.id,
                    joined_at=datetime.now(UTC),
                )
                admin_member = CompanyMember(
                    company_id=company_id,
                    user_id=admin_user.id,
                    role_id=admin_role.id,
                    joined_at=datetime.now(UTC),
                )
                system_owner_member = CompanyMember(
                    company_id=company_id,
                    user_id=system_owner_user.id,
                    role_id=owner_role.id,
                    joined_at=datetime.now(UTC),
                )
                no_task_member = CompanyMember(
                    company_id=company_id,
                    user_id=no_task_user.id,
                    role_id=no_task_role.id,
                    joined_at=datetime.now(UTC),
                )
                db.add_all(
                    [
                        employee_member,
                        manager_member,
                        admin_member,
                        system_owner_member,
                        no_task_member,
                    ]
                )
                await db.commit()
                employee_member_id = employee_member.id
                system_owner_member_id = system_owner_member.id
                no_task_member_id = no_task_member.id
                manager_member_id = manager_member.id

            project = await support._create_project(
                owner_client, csrf, company_id, "Рабочий проект"
            )
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            assigned_task_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача сотрудника",
                column_id=str(todo_id),
                assignee_member_id=str(employee_member_id),
            )
            assert assigned_task_response.status_code == 201
            assigned_task = assigned_task_response.json()
            assigned_task_id = uuid.UUID(assigned_task["id"])
            free_task_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Свободная задача",
                column_id=str(todo_id),
            )
            assert free_task_response.status_code == 201
            free_task_id = uuid.UUID(free_task_response.json()["id"])

            assign_system_owner = await owner_client.post(
                f"/api/v1/tasks/{free_task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(system_owner_member_id),
                    "expected_task_version": 1,
                },
            )
            assert assign_system_owner.status_code == 400
            assign_no_task = await owner_client.post(
                f"/api/v1/tasks/{free_task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(no_task_member_id),
                    "expected_task_version": 1,
                },
            )
            assert assign_no_task.status_code == 400
            assert manager_member_id

            private_project = await support._create_project(
                owner_client,
                csrf,
                company_id,
                "Закрытый рабочий проект",
                visibility="private",
            )
            private_id = uuid.UUID(private_project["id"])
            private_board = await support._get_board(owner_client, private_id)
            private_column_id = uuid.UUID(private_board["columns"][0]["id"])
            private_task_response = await support._create_task(
                owner_client,
                csrf,
                private_id,
                "Закрытая задача",
                column_id=str(private_column_id),
            )
            assert private_task_response.status_code == 201
            private_task_id = uuid.UUID(private_task_response.json()["id"])
            assign_outside_private = await owner_client.post(
                f"/api/v1/tasks/{private_task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(employee_member_id),
                    "expected_task_version": 1,
                },
            )
            assert assign_outside_private.status_code == 400
            add_member = await owner_client.post(
                f"/api/v1/projects/{private_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(employee_member_id)},
            )
            assert add_member.status_code == 201
            assign_private = await owner_client.post(
                f"/api/v1/tasks/{private_task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(employee_member_id),
                    "expected_task_version": 1,
                },
            )
            assert assign_private.status_code == 200
            remove_member = await owner_client.delete(
                f"/api/v1/projects/{private_id}/members/{employee_member_id}",
                headers=support._headers(csrf),
            )
            assert remove_member.status_code == 204
            private_task_after = await owner_client.get(f"/api/v1/tasks/{private_task_id}")
            assert private_task_after.status_code == 200
            assert private_task_after.json()["assignee_member_id"] is None
            assert private_task_after.json()["version"] == 3
            private_history = await owner_client.get(f"/api/v1/tasks/{private_task_id}/history")
            assert any(
                item["event_type"] == "assignee_removed" for item in private_history.json()["items"]
            )
            open_task_after = await owner_client.get(f"/api/v1/tasks/{assigned_task_id}")
            assert open_task_after.json()["assignee_member_id"] == str(employee_member_id)

            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                assert (
                    await employee_client.get(f"/api/v1/tasks/{assigned_task_id}")
                ).status_code == 200
                assert (
                    await employee_client.get(f"/api/v1/tasks/{assigned_task_id}/history")
                ).status_code == 200
                employee_board = await support._get_board(employee_client, project_id)
                employee_task = next(
                    task
                    for column in employee_board["columns"]
                    for task in column["tasks"]
                    if task["id"] == str(assigned_task_id)
                )
                moved_by_employee = await support._move_task(
                    employee_client,
                    employee_csrf,
                    assigned_task_id,
                    column_id=progress_id,
                    position=0,
                    task_version=employee_task["version"],
                    board_version=employee_board["version"],
                )
                assert moved_by_employee.status_code == 200
                current_board = await support._get_board(employee_client, project_id)
                free_task_view = next(
                    task
                    for column in current_board["columns"]
                    for task in column["tasks"]
                    if task["id"] == str(free_task_id)
                )
                move_free_denied = await support._move_task(
                    employee_client,
                    employee_csrf,
                    free_task_id,
                    column_id=progress_id,
                    position=0,
                    task_version=free_task_view["version"],
                    board_version=current_board["version"],
                )
                assert move_free_denied.status_code == 403
                edit_denied = await employee_client.patch(
                    f"/api/v1/tasks/{assigned_task_id}",
                    headers=support._headers(employee_csrf),
                    json={"title": "Нельзя", "expected_task_version": 2},
                )
                assert edit_denied.status_code == 403
                assign_denied = await employee_client.post(
                    f"/api/v1/tasks/{assigned_task_id}/assign",
                    headers=support._headers(employee_csrf),
                    json={
                        "assignee_member_id": str(employee_member_id),
                        "expected_task_version": 2,
                    },
                )
                assert assign_denied.status_code == 403
                create_denied = await support._create_task(
                    employee_client,
                    employee_csrf,
                    project_id,
                    "Нельзя",
                    column_id=str(todo_id),
                )
                assert create_denied.status_code == 403
                delete_denied = await support._delete_json(
                    employee_client,
                    f"/api/v1/tasks/{assigned_task_id}",
                    employee_csrf,
                    {"confirm": True, "expected_task_version": 2},
                )
                assert delete_denied.status_code == 403
                private_denied = await employee_client.get(f"/api/v1/projects/{private_id}")
                assert private_denied.status_code == 404
                private_task_denied = await employee_client.get(f"/api/v1/tasks/{private_task_id}")
                assert private_task_denied.status_code == 404
                assert "Закрытая задача" not in private_task_denied.text

            async with support._client() as manager_client:
                manager_csrf = await support._login_client(manager_client, manager_user.email)
                manager_project = await support._create_project(
                    manager_client,
                    manager_csrf,
                    company_id,
                    "Проект менеджера",
                )
                manager_project_id = uuid.UUID(manager_project["id"])
                manager_board = await support._get_board(manager_client, manager_project_id)
                manager_column_id = manager_board["columns"][0]["id"]
                created_by_manager = await support._create_task(
                    manager_client,
                    manager_csrf,
                    manager_project_id,
                    "Задача менеджера",
                    column_id=manager_column_id,
                )
                assert created_by_manager.status_code == 201
                manager_task_id = created_by_manager.json()["id"]
                edited_by_manager = await manager_client.patch(
                    f"/api/v1/tasks/{manager_task_id}",
                    headers=support._headers(manager_csrf),
                    json={"title": "Изменено менеджером", "expected_task_version": 1},
                )
                assert edited_by_manager.status_code == 200
                manager_assign = await manager_client.post(
                    f"/api/v1/tasks/{manager_task_id}/assign",
                    headers=support._headers(manager_csrf),
                    json={
                        "assignee_member_id": str(employee_member_id),
                        "expected_task_version": 2,
                    },
                )
                assert manager_assign.status_code == 200
                manager_delete_task = await support._delete_json(
                    manager_client,
                    f"/api/v1/tasks/{manager_task_id}",
                    manager_csrf,
                    {"confirm": True, "expected_task_version": 3},
                )
                assert manager_delete_task.status_code == 403
                manager_delete_project = await support._delete_json(
                    manager_client,
                    f"/api/v1/projects/{manager_project_id}",
                    manager_csrf,
                    {"confirm_name": "Проект менеджера"},
                )
                assert manager_delete_project.status_code == 403

                async with support._client() as admin_client:
                    admin_csrf = await support._login_client(admin_client, admin_user.email)
                    assert (
                        await admin_client.get(f"/api/v1/projects/{project_id}")
                    ).status_code == 200
                    admin_delete = await support._delete_json(
                        admin_client,
                        f"/api/v1/projects/{manager_project_id}",
                        admin_csrf,
                        {"confirm_name": "Проект менеджера"},
                    )
                    assert admin_delete.status_code == 204

            async with support._client() as no_task_client:
                no_task_csrf = await support._login_client(no_task_client, no_task_user.email)
                assert (
                    await no_task_client.get(f"/api/v1/projects/{project_id}")
                ).status_code == 200
                assert (
                    await no_task_client.get(f"/api/v1/projects/{project_id}/board")
                ).status_code == 403
                assert (
                    await no_task_client.get(f"/api/v1/tasks/{assigned_task_id}")
                ).status_code == 403
                project_page = await no_task_client.get(f"/projects/{project_id}")
                assert project_page.status_code == 200
                assert "Недостаточно прав для просмотра задач" in project_page.text
                assert "Задача сотрудника" not in project_page.text
                assert no_task_csrf

            async with support._client() as system_owner_client:
                await support._login_client(system_owner_client, system_owner_user.email)
                assert (
                    await system_owner_client.get(f"/api/v1/companies/{company_id}/projects")
                ).status_code == 403
                assert (
                    await system_owner_client.get(f"/api/v1/projects/{project_id}")
                ).status_code == 403

    run_async(scenario())


def test_remove_and_leave_member_clear_assignments_and_project_memberships(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания удаления")
            employee_user, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee-remove@example.com",
                "employee",
            )
            project_one = await support._create_project(owner_client, csrf, company_id, "Первый")
            project_two = await support._create_project(owner_client, csrf, company_id, "Второй")
            project_private = await support._create_project(
                owner_client,
                csrf,
                company_id,
                "Закрытый",
                visibility="private",
            )
            project_one_id = uuid.UUID(project_one["id"])
            project_two_id = uuid.UUID(project_two["id"])
            project_private_id = uuid.UUID(project_private["id"])
            board_one = await support._get_board(owner_client, project_one_id)
            board_two = await support._get_board(owner_client, project_two_id)
            board_private = await support._get_board(owner_client, project_private_id)
            todo_one = board_one["columns"][0]["id"]
            todo_two = board_two["columns"][0]["id"]
            todo_private = board_private["columns"][0]["id"]
            add_private_member = await owner_client.post(
                f"/api/v1/projects/{project_private_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(employee_member.id)},
            )
            assert add_private_member.status_code == 201

            task_one = await support._create_task(
                owner_client,
                csrf,
                project_one_id,
                "Задача один",
                column_id=todo_one,
                assignee_member_id=str(employee_member.id),
            )
            archived_task = await support._create_task(
                owner_client,
                csrf,
                project_one_id,
                "Архивная задача",
                column_id=todo_one,
                assignee_member_id=str(employee_member.id),
            )
            task_two = await support._create_task(
                owner_client,
                csrf,
                project_two_id,
                "Задача два",
                column_id=todo_two,
                assignee_member_id=str(employee_member.id),
            )
            private_task = await support._create_task(
                owner_client,
                csrf,
                project_private_id,
                "Закрытая задача",
                column_id=todo_private,
                assignee_member_id=str(employee_member.id),
            )
            assert (
                task_one.status_code
                == archived_task.status_code
                == task_two.status_code
                == private_task.status_code
                == 201
            )
            archive_response = await owner_client.post(
                f"/api/v1/tasks/{archived_task.json()['id']}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 1},
            )
            assert archive_response.status_code == 200

            task_ids = [
                uuid.UUID(task_one.json()["id"]),
                uuid.UUID(archived_task.json()["id"]),
                uuid.UUID(task_two.json()["id"]),
                uuid.UUID(private_task.json()["id"]),
            ]
            versions_before = {
                task_id: (await support._task_row(project_database, task_id)).version
                for task_id in task_ids
            }
            board_ids = {
                project_one_id: (
                    await support._board_by_project(project_database, project_one_id)
                ).id,
                project_two_id: (
                    await support._board_by_project(project_database, project_two_id)
                ).id,
                project_private_id: (
                    await support._board_by_project(project_database, project_private_id)
                ).id,
            }
            board_versions_before = {
                project_id: (await support._board_by_project(project_database, project_id)).version
                for project_id in board_ids
            }
            remove_response = await owner_client.post(
                f"/companies/{company_id}/members/{employee_member.id}/remove",
                data={"csrf_token": csrf},
            )
            assert remove_response.status_code == 303
            assert remove_response.headers["location"].endswith("member_removed=1")

            async with support._db_session(project_database) as db:
                assert await db.get(CompanyMember, employee_member.id) is None
                project_members = list(
                    (
                        await db.execute(
                            select(ProjectMember).where(
                                ProjectMember.company_member_id == employee_member.id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert project_members == []
                for task_id in task_ids:
                    task_row = await db.get(Task, task_id)
                    assert task_row is not None
                    assert task_row.assignee_member_id is None
                    assert task_row.version == versions_before[task_id] + 1
                for project_id, board_id in board_ids.items():
                    board_row = await db.get(Board, board_id)
                    assert board_row is not None
                    assert board_row.version == board_versions_before[project_id] + 1

            for task_id in task_ids:
                events = await support._events(project_database, task_id)
                removal_events = [
                    event for event in events if event.event_type == "assignee_removed"
                ]
                assert removal_events
                assert removal_events[-1].actor_id == owner.id
                assert removal_events[-1].changes == {"assignee_member_id": None}

            async with support._client() as employee_client:
                await support._login_client(employee_client, employee_user.email)
                denied_project = await employee_client.get(f"/api/v1/projects/{project_one_id}")
                assert denied_project.status_code == 404
                denied_private = await employee_client.get(f"/api/v1/projects/{project_private_id}")
                assert denied_private.status_code == 404
                denied_task = await employee_client.get(f"/api/v1/tasks/{task_ids[0]}")
                assert denied_task.status_code == 404
                assert "Задача один" not in denied_task.text

            company_leave = await support._create_company(owner_client, csrf, "Компания выхода")
            leaver_user, leaver_member = await support._add_company_member(
                project_database,
                company_leave,
                "leaver@example.com",
                "employee",
            )
            leave_project = await support._create_project(
                owner_client, csrf, company_leave, "Проект выхода"
            )
            leave_private = await support._create_project(
                owner_client,
                csrf,
                company_leave,
                "Закрытый проект выхода",
                visibility="private",
            )
            leave_project_id = uuid.UUID(leave_project["id"])
            leave_private_id = uuid.UUID(leave_private["id"])
            leave_board = await support._get_board(owner_client, leave_project_id)
            leave_private_board = await support._get_board(owner_client, leave_private_id)
            add_leaver_private = await owner_client.post(
                f"/api/v1/projects/{leave_private_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(leaver_member.id)},
            )
            assert add_leaver_private.status_code == 201
            leave_task = await support._create_task(
                owner_client,
                csrf,
                leave_project_id,
                "Задача выходящего",
                column_id=leave_board["columns"][0]["id"],
                assignee_member_id=str(leaver_member.id),
            )
            leave_private_task = await support._create_task(
                owner_client,
                csrf,
                leave_private_id,
                "Закрытая задача выходящего",
                column_id=leave_private_board["columns"][0]["id"],
                assignee_member_id=str(leaver_member.id),
            )
            assert leave_task.status_code == leave_private_task.status_code == 201
            leave_task_ids = [
                uuid.UUID(leave_task.json()["id"]),
                uuid.UUID(leave_private_task.json()["id"]),
            ]
            leave_task_versions = {
                task_id: (await support._task_row(project_database, task_id)).version
                for task_id in leave_task_ids
            }
            leave_board_versions = {
                leave_project_id: (
                    await support._board_by_project(project_database, leave_project_id)
                ).version,
                leave_private_id: (
                    await support._board_by_project(project_database, leave_private_id)
                ).version,
            }

            async with support._client() as leaver_client:
                leaver_csrf = await support._login_client(leaver_client, leaver_user.email)
                leave_response = await leaver_client.post(
                    f"/companies/{company_leave}/leave",
                    data={"csrf_token": leaver_csrf},
                )
                assert leave_response.status_code == 303
                assert leave_response.headers["location"] == "/dashboard?left_company=1"

            async with support._db_session(project_database) as db:
                assert await db.get(CompanyMember, leaver_member.id) is None
                memberships = list(
                    (
                        await db.execute(
                            select(ProjectMember).where(
                                ProjectMember.company_member_id == leaver_member.id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert memberships == []
                for task_id in leave_task_ids:
                    task_row = await db.get(Task, task_id)
                    assert task_row is not None
                    assert task_row.assignee_member_id is None
                    assert task_row.version == leave_task_versions[task_id] + 1
                for project_id, board_id in (
                    (leave_project_id, leave_board["id"]),
                    (leave_private_id, leave_private_board["id"]),
                ):
                    board_row = await db.get(Board, uuid.UUID(board_id))
                    assert board_row is not None
                    assert board_row.version == leave_board_versions[project_id] + 1

            for task_id in leave_task_ids:
                events = await support._events(project_database, task_id)
                removal_events = [
                    event for event in events if event.event_type == "assignee_removed"
                ]
                assert removal_events[-1].actor_id == leaver_user.id
                assert removal_events[-1].changes == {"assignee_member_id": None}

            for task_id in leave_task_ids:
                checked = await owner_client.get(f"/api/v1/tasks/{task_id}")
                assert checked.status_code == 200
                assert checked.json()["assignee_member_id"] is None

    run_async(scenario())
