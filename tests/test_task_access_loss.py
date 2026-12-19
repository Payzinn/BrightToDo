import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.modules.companies.models import Company, CompanyMember, CompanyRole
from app.modules.companies.permissions import STANDARD_ROLE_PERMISSIONS
from app.modules.projects.models import ProjectMember
from tests import project_support as support


async def _company_member_by_user(
    database_url: str,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
) -> CompanyMember:
    async with support._db_session(database_url) as db:
        return (
            await db.execute(
                select(CompanyMember).where(
                    CompanyMember.company_id == company_id,
                    CompanyMember.user_id == user_id,
                )
            )
        ).scalar_one()


async def _project_member_ids(database_url: str, project_id: uuid.UUID) -> set[uuid.UUID]:
    async with support._db_session(database_url) as db:
        rows = (
            await db.execute(
                select(ProjectMember.company_member_id).where(
                    ProjectMember.project_id == project_id
                )
            )
        ).scalars()
        return set(rows.all())


def test_project_membership_and_visibility_access_loss(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Доступ проекта")
            employee_user, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
                "Сотрудник",
            )
            manager_user, manager_member = await support._add_company_member(
                project_database,
                company_id,
                "manager@example.com",
                "manager",
                "Менеджер",
            )
            owner_member = await _company_member_by_user(
                project_database,
                company_id,
                owner.id,
            )
            project = await support._create_project(
                owner_client, csrf, company_id, "Открытый проект"
            )
            project_id = uuid.UUID(project["id"])
            other_project = await support._create_project(
                owner_client, csrf, company_id, "Другой проект"
            )
            other_project_id = uuid.UUID(other_project["id"])
            board = await support._get_board(owner_client, project_id)
            other_board = await support._get_board(owner_client, other_project_id)
            todo_id = board["columns"][0]["id"]
            other_todo_id = other_board["columns"][0]["id"]
            add_manager = await owner_client.post(
                f"/api/v1/projects/{project_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(manager_member.id)},
            )
            assert add_manager.status_code == 201

            task_a_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача сотрудника",
                column_id=todo_id,
                assignee_member_id=str(employee_member.id),
            )
            task_b_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Архивная задача сотрудника",
                column_id=todo_id,
                assignee_member_id=str(employee_member.id),
            )
            task_c_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача менеджера",
                column_id=todo_id,
                assignee_member_id=str(manager_member.id),
            )
            other_task_response = await support._create_task(
                owner_client,
                csrf,
                other_project_id,
                "Задача в другом проекте",
                column_id=other_todo_id,
                assignee_member_id=str(employee_member.id),
            )
            assert (
                task_a_response.status_code
                == task_b_response.status_code
                == task_c_response.status_code
                == other_task_response.status_code
                == 201
            )
            task_a_id = uuid.UUID(task_a_response.json()["id"])
            task_b_id = uuid.UUID(task_b_response.json()["id"])
            task_c_id = uuid.UUID(task_c_response.json()["id"])
            other_task_id = uuid.UUID(other_task_response.json()["id"])
            archived = await owner_client.post(
                f"/api/v1/tasks/{task_b_id}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 1},
            )
            assert archived.status_code == 200
            assert archived.json()["version"] == 2

            board_version_before = (await support._get_board(owner_client, project_id))["version"]
            other_board_version_before = (await support._get_board(owner_client, other_project_id))[
                "version"
            ]
            closed = await owner_client.patch(
                f"/api/v1/projects/{project_id}",
                headers=support._headers(csrf),
                json={"visibility": "private"},
            )
            assert closed.status_code == 200
            assert closed.json()["visibility"] == "private"

            task_a = await support._task_row(project_database, task_a_id)
            task_b = await support._task_row(project_database, task_b_id)
            task_c = await support._task_row(project_database, task_c_id)
            other_task = await support._task_row(project_database, other_task_id)
            assert task_a is not None and task_a.assignee_member_id is None
            assert task_a.version == 2
            assert task_a.title == "Задача сотрудника"
            assert task_a.creator_id == owner.id
            assert task_b is not None and task_b.assignee_member_id is None
            assert task_b.version == 3
            assert task_b.archived_at is not None
            assert task_c is not None and task_c.assignee_member_id == manager_member.id
            assert task_c.version == 2
            assert other_task is not None
            assert other_task.assignee_member_id == employee_member.id
            assert other_task.version == 1
            assert (await support._get_board(owner_client, project_id))["version"] == (
                board_version_before + 1
            )
            assert (await support._get_board(owner_client, other_project_id))["version"] == (
                other_board_version_before
            )
            assert await _project_member_ids(project_database, project_id) == {
                owner_member.id,
                manager_member.id,
            }
            for task_id in (task_a_id, task_b_id):
                events = await support._events(project_database, task_id)
                removed = [event for event in events if event.event_type == "assignee_removed"]
                assert removed[-1].actor_id == owner.id
                assert removed[-1].changes == {"assignee_member_id": None}

            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                assert (
                    await employee_client.get(f"/api/v1/projects/{project_id}")
                ).status_code == 404
                hidden_task = await employee_client.get(f"/api/v1/tasks/{task_a_id}")
                assert hidden_task.status_code == 404
                assert "Задача сотрудника" not in hidden_task.text
                assert (
                    await employee_client.get(f"/api/v1/projects/{other_project_id}")
                ).status_code == 200
                other_view = await employee_client.get(f"/api/v1/tasks/{other_task_id}")
                assert other_view.status_code == 200
                assert other_view.json()["assignee_member_id"] == str(employee_member.id)
                assert employee_csrf

            re_added = await owner_client.post(
                f"/api/v1/projects/{project_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(employee_member.id)},
            )
            assert re_added.status_code == 201
            async with support._client() as employee_client:
                await support._login_client(employee_client, employee_user.email)
                restored_access = await employee_client.get(f"/api/v1/tasks/{task_a_id}")
                assert restored_access.status_code == 200
                assert restored_access.json()["assignee_member_id"] is None
            reassigned = await owner_client.post(
                f"/api/v1/tasks/{task_a_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 2,
                },
            )
            assert reassigned.status_code == 200
            assert reassigned.json()["version"] == 3
            removed = await owner_client.delete(
                f"/api/v1/projects/{project_id}/members/{employee_member.id}",
                headers=support._headers(csrf),
            )
            assert removed.status_code == 204
            task_a_after_remove = await support._task_row(project_database, task_a_id)
            assert task_a_after_remove is not None
            assert task_a_after_remove.assignee_member_id is None
            assert task_a_after_remove.version == 4
            assert task_a_after_remove.title == "Задача сотрудника"
            other_task_after = await support._task_row(project_database, other_task_id)
            assert other_task_after is not None
            assert other_task_after.assignee_member_id == employee_member.id
            assert other_task_after.version == 1
            assert await _project_member_ids(project_database, project_id) == {
                owner_member.id,
                manager_member.id,
            }

            owner_task_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача владельца",
                column_id=todo_id,
                assignee_member_id=str(owner_member.id),
            )
            assert owner_task_response.status_code == 201
            owner_task_id = uuid.UUID(owner_task_response.json()["id"])
            owner_removed = await owner_client.delete(
                f"/api/v1/projects/{project_id}/members/{owner_member.id}",
                headers=support._headers(csrf),
            )
            assert owner_removed.status_code == 204
            owner_task = await support._task_row(project_database, owner_task_id)
            assert owner_task is not None
            assert owner_task.assignee_member_id == owner_member.id
            assert owner_task.version == 1
            assert await _project_member_ids(project_database, project_id) == {
                manager_member.id,
            }
            owner_view = await owner_client.get(f"/api/v1/tasks/{owner_task_id}")
            assert owner_view.status_code == 200
            assert owner_view.json()["assignee_member_id"] == str(owner_member.id)
            manager_view = await owner_client.get(f"/api/v1/tasks/{task_c_id}")
            assert manager_view.status_code == 200
            assert manager_view.json()["assignee_member_id"] == str(manager_member.id)
            assert manager_user

    run_async(scenario())


def test_role_permission_and_member_role_access_loss(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Права ролей")
            employee_user, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
            )
            viewer_user, viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "viewer@example.com",
                "viewer",
            )
            employee_role = await support._role_by_key(project_database, company_id, "employee")
            viewer_role = await support._role_by_key(project_database, company_id, "viewer")
            project = await support._create_project(owner_client, csrf, company_id, "Проект ролей")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = board["columns"][0]["id"]
            active_task_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Активная задача сотрудника",
                column_id=todo_id,
                assignee_member_id=str(employee_member.id),
            )
            archived_task_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Архивная задача сотрудника",
                column_id=todo_id,
                assignee_member_id=str(employee_member.id),
            )
            viewer_task_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача наблюдателя",
                column_id=todo_id,
                assignee_member_id=str(viewer_member.id),
            )
            assert (
                active_task_response.status_code
                == archived_task_response.status_code
                == viewer_task_response.status_code
                == 201
            )
            active_task_id = uuid.UUID(active_task_response.json()["id"])
            archived_task_id = uuid.UUID(archived_task_response.json()["id"])
            viewer_task_id = uuid.UUID(viewer_task_response.json()["id"])
            archived = await owner_client.post(
                f"/api/v1/tasks/{archived_task_id}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 1},
            )
            assert archived.status_code == 200

            base_permissions = {
                "company.view",
                "project.view",
                "task.view",
                "task.move_assigned",
                "task.comment",
            }
            without_project_view = sorted(base_permissions - {"project.view"})
            edit_employee_role = await owner_client.post(
                f"/companies/{company_id}/roles/{employee_role.id}",
                data={
                    "csrf_token": csrf,
                    "permissions": without_project_view,
                },
            )
            assert edit_employee_role.status_code == 303
            active_task = await support._task_row(project_database, active_task_id)
            archived_task = await support._task_row(project_database, archived_task_id)
            viewer_task = await support._task_row(project_database, viewer_task_id)
            assert active_task is not None and active_task.assignee_member_id is None
            assert active_task.version == 2
            assert active_task.title == "Активная задача сотрудника"
            assert archived_task is not None and archived_task.assignee_member_id is None
            assert archived_task.version == 3
            assert archived_task.archived_at is not None
            assert viewer_task is not None and viewer_task.assignee_member_id == viewer_member.id
            assert viewer_task.version == 2
            assert await _project_member_ids(project_database, project_id) == set()
            for task_id in (active_task_id, archived_task_id):
                events = await support._events(project_database, task_id)
                removed_events = [
                    event for event in events if event.event_type == "assignee_removed"
                ]
                assert removed_events[-1].actor_id == owner.id
            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                denied_project = await employee_client.get(f"/api/v1/projects/{project_id}")
                assert denied_project.status_code == 403
                assert (
                    await employee_client.get(f"/api/v1/tasks/{active_task_id}")
                ).status_code == 403
                assert employee_csrf

            restored_permissions = sorted(base_permissions)
            restore_role = await owner_client.post(
                f"/companies/{company_id}/roles/{employee_role.id}",
                data={"csrf_token": csrf, "permissions": restored_permissions},
            )
            assert restore_role.status_code == 303
            async with support._client() as employee_client:
                await support._login_client(employee_client, employee_user.email)
                restored_task = await employee_client.get(f"/api/v1/tasks/{active_task_id}")
                assert restored_task.status_code == 200
                assert restored_task.json()["assignee_member_id"] is None
                assert restored_task.json()["version"] == 2
            reassign_active = await owner_client.post(
                f"/api/v1/tasks/{active_task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 2,
                },
            )
            assert reassign_active.status_code == 200
            reassign_archived = await owner_client.post(
                f"/api/v1/tasks/{archived_task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 3,
                },
            )
            assert reassign_archived.status_code == 200
            assert reassign_active.json()["version"] == 3
            assert reassign_archived.json()["version"] == 4

            without_task_view = sorted(base_permissions - {"task.view"})
            remove_task_view = await owner_client.post(
                f"/companies/{company_id}/roles/{employee_role.id}",
                data={"csrf_token": csrf, "permissions": without_task_view},
            )
            assert remove_task_view.status_code == 303
            active_task = await support._task_row(project_database, active_task_id)
            archived_task = await support._task_row(project_database, archived_task_id)
            assert active_task is not None and active_task.assignee_member_id is None
            assert active_task.version == 4
            assert archived_task is not None and archived_task.assignee_member_id is None
            assert archived_task.version == 5
            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                assert (
                    await employee_client.get(f"/api/v1/projects/{project_id}")
                ).status_code == 200
                assert (
                    await employee_client.get(f"/api/v1/projects/{project_id}/board")
                ).status_code == 403
                assert (
                    await employee_client.get(f"/api/v1/tasks/{active_task_id}")
                ).status_code == 403
                assert employee_csrf

            restore_task_view = await owner_client.post(
                f"/companies/{company_id}/roles/{employee_role.id}",
                data={"csrf_token": csrf, "permissions": restored_permissions},
            )
            assert restore_task_view.status_code == 303
            reassign_after_task_view = await owner_client.post(
                f"/api/v1/tasks/{active_task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 4,
                },
            )
            assert reassign_after_task_view.status_code == 200
            assert reassign_after_task_view.json()["version"] == 5

            without_move = sorted(base_permissions - {"task.move_assigned"})
            remove_move_only = await owner_client.post(
                f"/companies/{company_id}/roles/{employee_role.id}",
                data={"csrf_token": csrf, "permissions": without_move},
            )
            assert remove_move_only.status_code == 303
            task_still_assigned = await support._task_row(project_database, active_task_id)
            assert task_still_assigned is not None
            assert task_still_assigned.assignee_member_id == employee_member.id
            assert task_still_assigned.version == 5
            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                employee_board = await support._get_board(employee_client, project_id)
                moved_denied = await support._move_task(
                    employee_client,
                    employee_csrf,
                    active_task_id,
                    column_id=uuid.UUID(employee_board["columns"][1]["id"]),
                    position=0,
                    task_version=5,
                    board_version=employee_board["version"],
                )
                assert moved_denied.status_code == 403
            restore_move = await owner_client.post(
                f"/companies/{company_id}/roles/{employee_role.id}",
                data={"csrf_token": csrf, "permissions": restored_permissions},
            )
            assert restore_move.status_code == 303

            change_to_viewer = await owner_client.post(
                f"/companies/{company_id}/members/{employee_member.id}/role",
                data={"csrf_token": csrf, "role_id": str(viewer_role.id)},
            )
            assert change_to_viewer.status_code == 303
            task_after_viewer = await support._task_row(project_database, active_task_id)
            assert task_after_viewer is not None
            assert task_after_viewer.assignee_member_id == employee_member.id
            assert task_after_viewer.version == 5

            project_only_role = await support._create_custom_company_role(
                project_database,
                company_id,
                "Только проект без задач",
                ["company.view", "project.view"],
            )
            change_to_project_only = await owner_client.post(
                f"/companies/{company_id}/members/{employee_member.id}/role",
                data={"csrf_token": csrf, "role_id": str(project_only_role.id)},
            )
            assert change_to_project_only.status_code == 303
            task_after_project_only = await support._task_row(project_database, active_task_id)
            assert task_after_project_only is not None
            assert task_after_project_only.assignee_member_id is None
            assert task_after_project_only.version == 6
            archived_after_project_only = await support._task_row(
                project_database, archived_task_id
            )
            assert archived_after_project_only is not None
            assert archived_after_project_only.assignee_member_id is None
            assert archived_after_project_only.version == 5
            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                assert (
                    await employee_client.get(f"/api/v1/projects/{project_id}")
                ).status_code == 200
                assert (
                    await employee_client.get(f"/api/v1/tasks/{active_task_id}")
                ).status_code == 403
                assert employee_csrf
            viewer_task_after = await support._task_row(project_database, viewer_task_id)
            assert viewer_task_after is not None
            assert viewer_task_after.assignee_member_id == viewer_member.id
            assert viewer_user and viewer_role and viewer_task

    run_async(scenario())


def test_open_to_private_keeps_creator_explicit_member_and_owner_assignments(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Создатель и участники")
            manager_user, manager_member = await support._add_company_member(
                project_database,
                company_id,
                "manager@example.com",
                "manager",
            )
            viewer_user, viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "viewer@example.com",
                "viewer",
            )
            employee_user, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
            )
            owner_member = await _company_member_by_user(
                project_database,
                company_id,
                owner.id,
            )
            async with support._client() as manager_client:
                manager_csrf = await support._login_client(manager_client, manager_user.email)
                project = await support._create_project(
                    manager_client, manager_csrf, company_id, "Проект создателя"
                )
                project_id = uuid.UUID(project["id"])
                board = await support._get_board(manager_client, project_id)
                todo_id = board["columns"][0]["id"]
                add_viewer = await owner_client.post(
                    f"/api/v1/projects/{project_id}/members",
                    headers=support._headers(csrf),
                    json={"company_member_id": str(viewer_member.id)},
                )
                assert add_viewer.status_code == 201
                tasks = {}
                for title, member in (
                    ("manager-task", manager_member),
                    ("viewer-task", viewer_member),
                    ("employee-task", employee_member),
                    ("owner-task", owner_member),
                ):
                    response = await support._create_task(
                        owner_client,
                        csrf,
                        project_id,
                        title,
                        column_id=todo_id,
                        assignee_member_id=str(member.id),
                    )
                    assert response.status_code == 201
                    tasks[title] = uuid.UUID(response.json()["id"])
                closed = await owner_client.patch(
                    f"/api/v1/projects/{project_id}",
                    headers=support._headers(csrf),
                    json={"visibility": "private"},
                )
                assert closed.status_code == 200
                expected_assignees = {
                    "manager-task": manager_member.id,
                    "viewer-task": viewer_member.id,
                    "employee-task": None,
                    "owner-task": owner_member.id,
                }
                for title, expected_member in expected_assignees.items():
                    row = await support._task_row(project_database, tasks[title])
                    assert row is not None
                    assert row.assignee_member_id == expected_member
                    assert row.version == (2 if expected_member is None else 1)
                assert await _project_member_ids(project_database, project_id) == {
                    manager_member.id,
                    viewer_member.id,
                }
                assert employee_user and viewer_user

    run_async(scenario())


def test_losing_task_move_or_edit_keeps_assignment_when_view_remains(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(
                owner_client, csrf, "Без просмотра не снимаем"
            )
            manager_user, manager_member = await support._add_company_member(
                project_database,
                company_id,
                "manager@example.com",
                "manager",
            )
            employee_user, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
            )
            manager_role = await support._role_by_key(project_database, company_id, "manager")
            employee_role = await support._role_by_key(project_database, company_id, "employee")
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = board["columns"][0]["id"]
            manager_task = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача менеджера",
                column_id=todo_id,
                assignee_member_id=str(manager_member.id),
            )
            employee_task = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача сотрудника",
                column_id=todo_id,
                assignee_member_id=str(employee_member.id),
            )
            manager_task_id = uuid.UUID(manager_task.json()["id"])
            employee_task_id = uuid.UUID(employee_task.json()["id"])
            manager_permissions = sorted(STANDARD_ROLE_PERMISSIONS["manager"] - {"task.edit"})
            employee_permissions = sorted(
                STANDARD_ROLE_PERMISSIONS["employee"] - {"task.move_assigned"}
            )
            for role_id, permissions in (
                (manager_role.id, manager_permissions),
                (employee_role.id, employee_permissions),
            ):
                response = await owner_client.post(
                    f"/companies/{company_id}/roles/{role_id}",
                    data={"csrf_token": csrf, "permissions": permissions},
                )
                assert response.status_code == 303
            manager_row = await support._task_row(project_database, manager_task_id)
            employee_row = await support._task_row(project_database, employee_task_id)
            assert manager_row is not None
            assert manager_row.assignee_member_id == manager_member.id
            assert manager_row.version == 1
            assert employee_row is not None
            assert employee_row.assignee_member_id == employee_member.id
            assert employee_row.version == 1
            async with support._client() as manager_client:
                manager_csrf = await support._login_client(manager_client, manager_user.email)
                edit_denied = await manager_client.patch(
                    f"/api/v1/tasks/{manager_task_id}",
                    headers=support._headers(manager_csrf),
                    json={"title": "Нельзя", "expected_task_version": 1},
                )
                assert edit_denied.status_code == 403
                manager_board = await support._get_board(manager_client, project_id)
                manager_move = await support._move_task(
                    manager_client,
                    manager_csrf,
                    manager_task_id,
                    column_id=uuid.UUID(manager_board["columns"][1]["id"]),
                    position=0,
                    task_version=1,
                    board_version=manager_board["version"],
                )
                assert manager_move.status_code == 200
            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                employee_board = await support._get_board(employee_client, project_id)
                move_denied = await support._move_task(
                    employee_client,
                    employee_csrf,
                    employee_task_id,
                    column_id=uuid.UUID(employee_board["columns"][1]["id"]),
                    position=0,
                    task_version=1,
                    board_version=employee_board["version"],
                )
                assert move_denied.status_code == 403
            assert manager_user

    run_async(scenario())


def test_member_reentry_and_ownership_transfer_keep_access_rules(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Повторный вход")
            employee_user, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee-rejoin@example.com",
                "employee",
            )
            open_project = await support._create_project(
                owner_client, csrf, company_id, "Открытый для возврата"
            )
            open_project_id = uuid.UUID(open_project["id"])
            private_project = await support._create_project(
                owner_client,
                csrf,
                company_id,
                "Закрытый для возврата",
                visibility="private",
            )
            private_project_id = uuid.UUID(private_project["id"])
            board = await support._get_board(owner_client, open_project_id)
            private_board = await support._get_board(owner_client, private_project_id)
            add_to_private = await owner_client.post(
                f"/api/v1/projects/{private_project_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(employee_member.id)},
            )
            assert add_to_private.status_code == 201
            open_task_response = await support._create_task(
                owner_client,
                csrf,
                open_project_id,
                "Открытая задача возврата",
                column_id=board["columns"][0]["id"],
                assignee_member_id=str(employee_member.id),
            )
            private_task_response = await support._create_task(
                owner_client,
                csrf,
                private_project_id,
                "Закрытая задача возврата",
                column_id=private_board["columns"][0]["id"],
                assignee_member_id=str(employee_member.id),
            )
            assert open_task_response.status_code == private_task_response.status_code == 201
            open_task_id = uuid.UUID(open_task_response.json()["id"])
            private_task_id = uuid.UUID(private_task_response.json()["id"])
            removed = await owner_client.post(
                f"/companies/{company_id}/members/{employee_member.id}/remove",
                data={"csrf_token": csrf},
            )
            assert removed.status_code == 303
            removed_task = await support._task_row(project_database, open_task_id)
            assert removed_task is not None
            assert removed_task.assignee_member_id is None
            assert removed_task.version == 2
            assert employee_member.id not in await _project_member_ids(
                project_database, private_project_id
            )

            employee_role = await support._role_by_key(project_database, company_id, "employee")
            async with support._db_session(project_database) as db:
                rejoined_member = CompanyMember(
                    company_id=company_id,
                    user_id=employee_user.id,
                    role_id=employee_role.id,
                    joined_at=datetime.now(UTC),
                )
                db.add(rejoined_member)
                await db.commit()
                rejoined_member_id = rejoined_member.id
            assert rejoined_member_id != employee_member.id
            still_unassigned = await support._task_row(project_database, open_task_id)
            assert still_unassigned is not None
            assert still_unassigned.assignee_member_id is None
            assert still_unassigned.version == 2
            assert "Открытая задача возврата" == still_unassigned.title
            private_unassigned = await support._task_row(project_database, private_task_id)
            assert private_unassigned is not None
            assert private_unassigned.assignee_member_id is None
            assert private_unassigned.version == 2
            async with support._client() as employee_client:
                await support._login_client(employee_client, employee_user.email)
                open_view = await employee_client.get(f"/api/v1/tasks/{open_task_id}")
                assert open_view.status_code == 200
                assert open_view.json()["assignee_member_id"] is None
                private_view = await employee_client.get(f"/api/v1/projects/{private_project_id}")
                assert private_view.status_code == 404
            assign_private_after_rejoin = await owner_client.post(
                f"/api/v1/tasks/{private_task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(rejoined_member_id),
                    "expected_task_version": 2,
                },
            )
            assert assign_private_after_rejoin.status_code == 400
            assign_open_after_rejoin = await owner_client.post(
                f"/api/v1/tasks/{open_task_id}/assign",
                headers=support._headers(csrf),
                json={
                    "assignee_member_id": str(rejoined_member_id),
                    "expected_task_version": 2,
                },
            )
            assert assign_open_after_rejoin.status_code == 200
            assert assign_open_after_rejoin.json()["assignee_member_id"] == str(rejoined_member_id)

            transfer_company = await support._create_company(
                owner_client, csrf, "Передача владения"
            )
            manager_user, manager_member = await support._add_company_member(
                project_database,
                transfer_company,
                "new-owner@example.com",
                "manager",
            )
            old_owner_member = await _company_member_by_user(
                project_database,
                transfer_company,
                owner.id,
            )
            manager_client = support._client()
            async with manager_client as manager_client:
                manager_csrf = await support._login_client(manager_client, manager_user.email)
                manager_private = await support._create_project(
                    manager_client,
                    manager_csrf,
                    transfer_company,
                    "Закрытый проект менеджера",
                    visibility="private",
                )
                manager_private_id = uuid.UUID(manager_private["id"])
                manager_open = await support._create_project(
                    manager_client,
                    manager_csrf,
                    transfer_company,
                    "Открытый проект компании",
                )
                manager_open_id = uuid.UUID(manager_open["id"])
                manager_private_board = await support._get_board(manager_client, manager_private_id)
                manager_open_board = await support._get_board(manager_client, manager_open_id)
                private_owner_task_response = await support._create_task(
                    owner_client,
                    csrf,
                    manager_private_id,
                    "Задача старого владельца в закрытом проекте",
                    column_id=manager_private_board["columns"][0]["id"],
                    assignee_member_id=str(old_owner_member.id),
                )
                private_manager_task_response = await support._create_task(
                    owner_client,
                    csrf,
                    manager_private_id,
                    "Задача нового владельца",
                    column_id=manager_private_board["columns"][0]["id"],
                    assignee_member_id=str(manager_member.id),
                )
                open_owner_task_response = await support._create_task(
                    owner_client,
                    csrf,
                    manager_open_id,
                    "Задача старого владельца в открытом проекте",
                    column_id=manager_open_board["columns"][0]["id"],
                    assignee_member_id=str(old_owner_member.id),
                )
                assert (
                    private_owner_task_response.status_code
                    == private_manager_task_response.status_code
                    == open_owner_task_response.status_code
                    == 201
                )
                private_owner_task_id = uuid.UUID(private_owner_task_response.json()["id"])
                private_manager_task_id = uuid.UUID(private_manager_task_response.json()["id"])
                open_owner_task_id = uuid.UUID(open_owner_task_response.json()["id"])

                board_version_before = (
                    await support._get_board(manager_client, manager_private_id)
                )["version"]
                transfer = await owner_client.post(
                    f"/companies/{transfer_company}/transfer",
                    data={
                        "csrf_token": csrf,
                        "member_id": str(manager_member.id),
                        "password": support.PASSWORD,
                        "confirm": "1",
                    },
                )
                assert transfer.status_code == 303
                assert transfer.headers["location"] == (
                    f"/companies/{transfer_company}?ownership_transferred=1"
                )

                async with support._db_session(project_database) as db:
                    company_row = await db.get(Company, transfer_company)
                    assert company_row is not None
                    assert company_row.owner_id == manager_user.id
                    old_owner_row = await db.get(CompanyMember, old_owner_member.id)
                    manager_member_row = await db.get(CompanyMember, manager_member.id)
                    assert old_owner_row is not None and manager_member_row is not None
                    old_owner_role = await db.get(CompanyRole, old_owner_row.role_id)
                    manager_role = await db.get(CompanyRole, manager_member_row.role_id)
                    assert old_owner_role is not None and old_owner_role.system_key == "admin"
                    assert manager_role is not None and manager_role.system_key == "owner"

                private_owner_task = await support._task_row(
                    project_database, private_owner_task_id
                )
                manager_task = await support._task_row(project_database, private_manager_task_id)
                open_owner_task = await support._task_row(project_database, open_owner_task_id)
                assert private_owner_task is not None
                assert private_owner_task.assignee_member_id is None
                assert private_owner_task.version == 2
                assert private_owner_task.title == ("Задача старого владельца в закрытом проекте")
                assert manager_task is not None
                assert manager_task.assignee_member_id == manager_member.id
                assert manager_task.version == 1
                assert open_owner_task is not None
                assert open_owner_task.assignee_member_id == old_owner_member.id
                assert open_owner_task.version == 1
                assert (await support._get_board(manager_client, manager_private_id))[
                    "version"
                ] == board_version_before + 1
                private_events = await support._events(project_database, private_owner_task_id)
                removed_events = [
                    event for event in private_events if event.event_type == "assignee_removed"
                ]
                assert removed_events[-1].actor_id == owner.id
                assert removed_events[-1].changes == {"assignee_member_id": None}

                async with support._client() as old_owner_client:
                    await support._login_client(old_owner_client, owner.email)
                    assert (
                        await old_owner_client.get(f"/api/v1/projects/{manager_private_id}")
                    ).status_code == 404
                    hidden = await old_owner_client.get(f"/api/v1/tasks/{private_owner_task_id}")
                    assert hidden.status_code == 404
                    open_view = await old_owner_client.get(f"/api/v1/tasks/{open_owner_task_id}")
                    assert open_view.status_code == 200
                    assert open_view.json()["assignee_member_id"] == str(old_owner_member.id)
                manager_private_view = await manager_client.get(
                    f"/api/v1/tasks/{private_owner_task_id}"
                )
                assert manager_private_view.status_code == 200
                assert manager_private_view.json()["assignee_member_id"] is None

    run_async(scenario())
