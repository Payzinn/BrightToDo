import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.modules.boards.models import Board
from app.modules.companies.models import CompanyMember
from app.modules.projects.models import Project, ProjectMember
from app.modules.tasks.models import Task, TaskEvent
from tests import project_support as support


def test_project_creation_board_columns_and_validation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        user = await support._create_user(
            project_database, "owner@example.com", display_name="Владелец"
        )
        async with support._client() as client:
            csrf = await support._login_client(client, user.email)
            company_id = await support._create_company(client, csrf)
            project = await support._create_project(
                client,
                csrf,
                company_id,
                "  Первый проект  ",
                description="  Описание  ",
            )
            project_id = uuid.UUID(project["id"])
            assert project["name"] == "Первый проект"
            assert project["visibility"] == "open"
            assert project["description"] == "Описание"
            assert project["created_by"] == str(user.id)

            listed = await client.get(f"/api/v1/companies/{company_id}/projects")
            assert listed.status_code == 200
            assert [item["id"] for item in listed.json()] == [str(project_id)]
            detail = await client.get(f"/api/v1/projects/{project_id}")
            assert detail.status_code == 200
            assert detail.json()["name"] == "Первый проект"

            board = await support._get_board(client, project_id)
            assert board["project_id"] == str(project_id)
            assert board["version"] == 1
            assert [column["name"] for column in board["columns"]] == [
                "Нужно сделать",
                "В работе",
                "На проверке",
                "Готово",
            ]
            assert [column["position"] for column in board["columns"]] == [0, 1, 2, 3]
            assert [column["is_completed"] for column in board["columns"]] == [
                False,
                False,
                False,
                True,
            ]

            invalid_name = await client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers=support._headers(csrf),
                json={"name": "A", "visibility": "open"},
            )
            assert invalid_name.status_code == 422
            long_description = await client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers=support._headers(csrf),
                json={
                    "name": "Проект 2",
                    "description": "О" * 2001,
                    "visibility": "open",
                },
            )
            assert long_description.status_code == 422
            bad_visibility = await client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers=support._headers(csrf),
                json={"name": "Проект 3", "visibility": "secret"},
            )
            assert bad_visibility.status_code == 422

    run_async(scenario())


def test_private_project_access_and_visibility_change(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        # Компания создаётся владельцем, затем участники добавляются в неё.
        async with support._client() as owner_client:
            owner_csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, owner_csrf)
            admin_user = await support._create_user(project_database, "admin@example.com")
            manager_user = await support._create_user(project_database, "manager@example.com")
            admin_role = await support._role_by_key(project_database, company_id, "admin")
            manager_role = await support._role_by_key(project_database, company_id, "manager")
            async with support._db_session(project_database) as db:
                admin_member = CompanyMember(
                    company_id=company_id,
                    user_id=admin_user.id,
                    role_id=admin_role.id,
                    joined_at=datetime.now(UTC),
                )
                manager_member = CompanyMember(
                    company_id=company_id,
                    user_id=manager_user.id,
                    role_id=manager_role.id,
                    joined_at=datetime.now(UTC),
                )
                db.add_all([admin_member, manager_member])
                await db.commit()
                admin_member_id = admin_member.id
                manager_member_id = manager_member.id

            private_project = await support._create_project(
                owner_client,
                owner_csrf,
                company_id,
                "Закрытый проект",
                visibility="private",
            )
            private_id = uuid.UUID(private_project["id"])
            async with support._db_session(project_database) as db:
                members = list(
                    (
                        await db.execute(
                            select(ProjectMember).where(ProjectMember.project_id == private_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(members) == 1
                assert (
                    members[0].company_member_id
                    == (
                        await db.execute(
                            select(CompanyMember.id).where(
                                CompanyMember.company_id == company_id,
                                CompanyMember.user_id == owner.id,
                            )
                        )
                    ).scalar_one()
                )

            async with support._client() as admin_client:
                await support._login_client(admin_client, "admin@example.com")
                projects = await admin_client.get(f"/api/v1/companies/{company_id}/projects")
                assert projects.status_code == 200
                assert "Закрытый проект" not in [item["name"] for item in projects.json()]
                assert (await admin_client.get(f"/api/v1/projects/{private_id}")).status_code == 404
                assert (
                    await admin_client.get(f"/api/v1/projects/{private_id}/board")
                ).status_code == 404
                assert (
                    await admin_client.get(f"/api/v1/projects/{private_id}/members")
                ).status_code == 404

            # Открытый проект, созданный менеджером, после закрытия сохраняет доступ создателю.
            async with support._client() as manager_client:
                manager_csrf = await support._login_client(manager_client, "manager@example.com")
                open_project = await support._create_project(
                    manager_client,
                    manager_csrf,
                    company_id,
                    "Открытый проект менеджера",
                )
                open_id = uuid.UUID(open_project["id"])
                changed = await manager_client.patch(
                    f"/api/v1/projects/{open_id}",
                    headers=support._headers(manager_csrf),
                    json={"visibility": "private"},
                )
                assert changed.status_code == 200
                assert changed.json()["visibility"] == "private"
                assert (await manager_client.get(f"/api/v1/projects/{open_id}")).status_code == 200

            # Владелец добавляет администратора в участники закрытого проекта.
            added = await owner_client.post(
                f"/api/v1/projects/{private_id}/members",
                headers=support._headers(owner_csrf),
                json={"company_member_id": str(admin_member_id)},
            )
            assert added.status_code == 201
            duplicate = await owner_client.post(
                f"/api/v1/projects/{private_id}/members",
                headers=support._headers(owner_csrf),
                json={"company_member_id": str(admin_member_id)},
            )
            assert duplicate.status_code == 409

            async with support._client() as admin_client:
                await support._login_client(admin_client, "admin@example.com")
                assert (await admin_client.get(f"/api/v1/projects/{private_id}")).status_code == 200
                assert (
                    await admin_client.get(f"/api/v1/projects/{private_id}/board")
                ).status_code == 200
                members_list = await admin_client.get(f"/api/v1/projects/{private_id}/members")
                assert members_list.status_code == 200
                assert len(members_list.json()) == 2

            removed = await owner_client.delete(
                f"/api/v1/projects/{private_id}/members/{admin_member_id}",
                headers=support._headers(owner_csrf),
            )
            assert removed.status_code == 204
            async with support._client() as admin_client:
                await support._login_client(admin_client, "admin@example.com")
                assert (await admin_client.get(f"/api/v1/projects/{private_id}")).status_code == 404
            assert manager_member_id

    run_async(scenario())


def test_project_update_archive_restore_delete_and_permissions(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf)
            other_project = await support._create_project(
                owner_client,
                csrf,
                company_id,
                "Другой проект",
            )
            other_id = uuid.UUID(other_project["id"])
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._board_by_project(project_database, project_id)
            columns = await support._columns(project_database, board.id)
            task_response = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача для каскада",
                column_id=str(columns[0].id),
            )
            assert task_response.status_code == 201
            task_id = uuid.UUID(task_response.json()["id"])

            updated = await owner_client.patch(
                f"/api/v1/projects/{project_id}",
                headers=support._headers(csrf),
                json={"name": "Обновлённый проект", "description": "Новое описание"},
            )
            assert updated.status_code == 200
            assert updated.json()["name"] == "Обновлённый проект"
            archived = await owner_client.post(
                f"/api/v1/projects/{project_id}/archive",
                headers=support._headers(csrf),
            )
            assert archived.status_code == 200
            assert archived.json()["archived_at"] is not None
            blocked_create = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Нельзя",
                column_id=str(columns[0].id),
            )
            assert blocked_create.status_code == 409
            blocked_column = await owner_client.post(
                f"/api/v1/boards/{board.id}/columns",
                headers=support._headers(csrf),
                json={"name": "Нельзя", "expected_board_version": 2},
            )
            assert blocked_column.status_code == 409
            blocked_update = await owner_client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=support._headers(csrf),
                json={"title": "Нельзя", "expected_task_version": 1},
            )
            assert blocked_update.status_code == 409
            assert (await owner_client.get(f"/api/v1/projects/{project_id}")).status_code == 200
            restored = await owner_client.post(
                f"/api/v1/projects/{project_id}/restore",
                headers=support._headers(csrf),
            )
            assert restored.status_code == 200
            assert restored.json()["archived_at"] is None

            viewer_user, _ = await support._add_company_member(
                project_database,
                company_id,
                "viewer@example.com",
                "viewer",
            )
            async with support._client() as viewer_client:
                viewer_csrf = await support._login_client(viewer_client, viewer_user.email)
                denied_patch = await viewer_client.patch(
                    f"/api/v1/projects/{project_id}",
                    headers=support._headers(viewer_csrf),
                    json={"name": "Нельзя"},
                )
                assert denied_patch.status_code == 403
                denied_delete = await support._delete_json(
                    viewer_client,
                    f"/api/v1/projects/{project_id}",
                    viewer_csrf,
                    {"confirm_name": "Обновлённый проект"},
                )
                assert denied_delete.status_code == 403

            bad_confirm = await support._delete_json(
                owner_client,
                f"/api/v1/projects/{project_id}",
                csrf,
                {"confirm_name": "Неверно"},
            )
            assert bad_confirm.status_code == 400
            deleted = await support._delete_json(
                owner_client,
                f"/api/v1/projects/{project_id}",
                csrf,
                {"confirm_name": "Обновлённый проект"},
            )
            assert deleted.status_code == 204
            assert (await owner_client.get(f"/api/v1/projects/{project_id}")).status_code == 404
            assert (await owner_client.get(f"/api/v1/projects/{other_id}")).status_code == 200
            async with support._db_session(project_database) as db:
                assert await db.get(Project, project_id) is None
                assert (
                    await db.scalar(select(Board.id).where(Board.project_id == project_id))
                ) is None
                assert await db.get(Task, task_id) is None
                assert (
                    await db.scalar(
                        select(TaskEvent.id).where(TaskEvent.task_id == task_id).limit(1)
                    )
                ) is None

    run_async(scenario())


def test_html_project_and_task_workflows_with_history_pagination(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "html-owner@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "HTML компания")
            viewer_user, viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "html-viewer@example.com",
                "viewer",
                "Наблюдатель Проекта",
            )
            company_page = await client.get(f"/companies/{company_id}")
            assert company_page.status_code == 200
            assert f'href="/companies/{company_id}/projects/new"' in company_page.text
            assert "Проекты" in company_page.text

            new_page = await client.get(f"/companies/{company_id}/projects/new")
            assert new_page.status_code == 200
            assert "Создание проекта" in new_page.text
            form_without_csrf = await client.post(
                f"/companies/{company_id}/projects",
                data={"name": "Нельзя", "visibility": "private"},
            )
            assert form_without_csrf.status_code == 403
            create_project_response = await client.post(
                f"/companies/{company_id}/projects",
                data={
                    "csrf_token": csrf,
                    "name": "HTML проект",
                    "description": "Описание проекта",
                    "visibility": "private",
                },
            )
            assert create_project_response.status_code == 303
            project_location = create_project_response.headers["location"]
            project_id = uuid.UUID(project_location.rsplit("/", 1)[1])
            project_page = await client.get(project_location)
            assert project_page.status_code == 200
            assert "HTML проект" in project_page.text
            assert "Описание проекта" in project_page.text
            assert "Участники закрытого проекта" in project_page.text
            assert "Нужно сделать" in project_page.text
            assert f'action="/projects/{project_id}/tasks"' in project_page.text

            async with support._client() as guest:
                guest_project = await guest.get(project_location)
                assert guest_project.status_code == 303
                assert guest_project.headers["location"] == "/login"

            add_member_response = await client.post(
                f"/projects/{project_id}/members",
                data={
                    "csrf_token": csrf,
                    "company_member_id": str(viewer_member.id),
                },
            )
            assert add_member_response.status_code == 303
            project_page = await client.get(project_location)
            assert "Наблюдатель Проекта" in project_page.text

            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            create_task_response = await client.post(
                f"/projects/{project_id}/tasks",
                data={
                    "csrf_token": csrf,
                    "title": "HTML задача",
                    "description": "Текст HTML задачи",
                    "column_id": str(todo_id),
                    "assignee_member_id": str(viewer_member.id),
                    "priority": "high",
                    "due_date": "2026-12-31",
                },
            )
            assert create_task_response.status_code == 303
            task_location = create_task_response.headers["location"]
            task_id = uuid.UUID(task_location.rsplit("/", 1)[1])
            task_page = await client.get(task_location)
            assert task_page.status_code == 200
            assert "HTML задача" in task_page.text
            assert "Текст HTML задачи" in task_page.text
            assert "Наблюдатель Проекта" in task_page.text
            assert "Создание задачи" in task_page.text
            assert "История изменений" in task_page.text

            edit_response = await client.post(
                f"/tasks/{task_id}/edit",
                data={
                    "csrf_token": csrf,
                    "title": "Изменённая HTML задача",
                    "description": "Новое описание",
                    "priority": "urgent",
                    "due_date": "",
                    "expected_task_version": "1",
                },
            )
            assert edit_response.status_code == 303
            assert edit_response.headers["location"] == f"/tasks/{task_id}?updated=1"
            task_after_edit = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert task_after_edit["title"] == "Изменённая HTML задача"
            assert task_after_edit["description"] == "Новое описание"
            assert task_after_edit["priority"] == "urgent"
            assert task_after_edit["due_date"] is None
            assert task_after_edit["version"] == 2

            assign_response = await client.post(
                f"/tasks/{task_id}/assign",
                data={
                    "csrf_token": csrf,
                    "assignee_member_id": "",
                    "expected_task_version": "2",
                },
            )
            assert assign_response.status_code == 303
            task_after_assign = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert task_after_assign["assignee_member_id"] is None
            assert task_after_assign["version"] == 3
            board = await support._get_board(client, project_id)
            move_response = await client.post(
                f"/tasks/{task_id}/move",
                data={
                    "csrf_token": csrf,
                    "target_column_id": str(progress_id),
                    "target_position": "0",
                    "expected_task_version": str(task_after_assign["version"]),
                    "expected_board_version": str(board["version"]),
                },
            )
            assert move_response.status_code == 303
            moved_task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert moved_task["column_id"] == str(progress_id)
            assert moved_task["version"] == 4

            archive_response = await client.post(
                f"/tasks/{task_id}/archive",
                data={
                    "csrf_token": csrf,
                    "expected_task_version": str(moved_task["version"]),
                },
            )
            assert archive_response.status_code == 303
            archived_task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert archived_task["archived_at"] is not None
            archived_page = await client.get(task_location)
            assert "в архиве" in archived_page.text
            restore_response = await client.post(
                f"/tasks/{task_id}/restore",
                data={
                    "csrf_token": csrf,
                    "expected_task_version": str(archived_task["version"]),
                },
            )
            assert restore_response.status_code == 303
            restored_task = (await client.get(f"/api/v1/tasks/{task_id}")).json()
            assert restored_task["archived_at"] is None

            current_version = restored_task["version"]
            for index in range(5):
                updated = await client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers=support._headers(csrf),
                    json={
                        "title": f"Изменение {index}",
                        "expected_task_version": current_version,
                    },
                )
                assert updated.status_code == 200
                current_version = updated.json()["version"]
            history_page_one = await client.get(f"/tasks/{task_id}")
            assert history_page_one.status_code == 200
            assert "Страница 1 из 2" in history_page_one.text
            assert f"/tasks/{task_id}?history_page=2" in history_page_one.text
            history_page_two = await client.get(f"/tasks/{task_id}?history_page=2")
            assert history_page_two.status_code == 200
            assert "Страница 2 из 2" in history_page_two.text
            assert "Создание задачи" in history_page_two.text

            delete_task_response = await client.post(
                f"/tasks/{task_id}/delete",
                data={
                    "csrf_token": csrf,
                    "confirm": "1",
                    "expected_task_version": str(current_version),
                },
            )
            assert delete_task_response.status_code == 303
            assert delete_task_response.headers["location"] == f"/projects/{project_id}"
            assert (await client.get(f"/api/v1/tasks/{task_id}")).status_code == 404

            remove_member_response = await client.post(
                f"/projects/{project_id}/members/{viewer_member.id}/remove",
                data={"csrf_token": csrf},
            )
            assert remove_member_response.status_code == 303
            members_after = await client.get(f"/api/v1/projects/{project_id}/members")
            assert members_after.status_code == 200
            assert all(
                item["company_member_id"] != str(viewer_member.id) for item in members_after.json()
            )

            edit_project_response = await client.post(
                f"/projects/{project_id}/edit",
                data={
                    "csrf_token": csrf,
                    "name": "Обновлённый HTML проект",
                    "description": "",
                    "visibility": "open",
                },
            )
            assert edit_project_response.status_code == 303
            company_page = await client.get(f"/companies/{company_id}")
            assert "Обновлённый HTML проект" in company_page.text
            archive_project_response = await client.post(
                f"/projects/{project_id}/archive",
                data={"csrf_token": csrf},
            )
            assert archive_project_response.status_code == 303
            archived_project_page = await client.get(f"/projects/{project_id}")
            assert archived_project_page.status_code == 200
            assert "Проект в архиве" in archived_project_page.text
            restore_project_response = await client.post(
                f"/projects/{project_id}/restore",
                data={"csrf_token": csrf},
            )
            assert restore_project_response.status_code == 303
            restored_project_page = await client.get(f"/projects/{project_id}")
            assert restored_project_page.status_code == 200

            wrong_delete = await client.post(
                f"/projects/{project_id}/delete",
                data={"csrf_token": csrf, "confirm_name": "Неверное название"},
            )
            assert wrong_delete.status_code == 400
            delete_project_response = await client.post(
                f"/projects/{project_id}/delete",
                data={"csrf_token": csrf, "confirm_name": "Обновлённый HTML проект"},
            )
            assert delete_project_response.status_code == 303
            assert delete_project_response.headers["location"] == f"/companies/{company_id}"
            assert (await client.get(f"/api/v1/projects/{project_id}")).status_code == 404
            assert viewer_user

    run_async(scenario())


def test_company_delete_cascades_projects_boards_columns_tasks_and_memberships(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "cascade-owner@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Каскадная компания")
            viewer_user, viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "cascade-viewer@example.com",
                "viewer",
            )
            public_project = await support._create_project(
                client, csrf, company_id, "Каскадный открытый"
            )
            private_project = await support._create_project(
                client,
                csrf,
                company_id,
                "Каскадный закрытый",
                visibility="private",
            )
            private_id = uuid.UUID(private_project["id"])
            public_id = uuid.UUID(public_project["id"])
            add_private = await client.post(
                f"/api/v1/projects/{private_id}/members",
                headers=support._headers(csrf),
                json={"company_member_id": str(viewer_member.id)},
            )
            assert add_private.status_code == 201
            public_board = await support._get_board(client, public_id)
            private_board = await support._get_board(client, private_id)
            created_public = await support._create_task(
                client,
                csrf,
                public_id,
                "Каскадная задача 1",
                column_id=public_board["columns"][0]["id"],
                assignee_member_id=str(viewer_member.id),
            )
            created_private = await support._create_task(
                client,
                csrf,
                private_id,
                "Каскадная задача 2",
                column_id=private_board["columns"][0]["id"],
                assignee_member_id=str(viewer_member.id),
            )
            assert created_public.status_code == created_private.status_code == 201
            task_ids = [
                uuid.UUID(created_public.json()["id"]),
                uuid.UUID(created_private.json()["id"]),
            ]
            board_ids = [
                uuid.UUID(public_board["id"]),
                uuid.UUID(private_board["id"]),
            ]
            delete_response = await client.post(
                f"/companies/{company_id}/delete",
                data={
                    "csrf_token": csrf,
                    "confirm_name": "Каскадная компания",
                    "password": support.PASSWORD,
                    "confirm": "1",
                },
            )
            assert delete_response.status_code == 303
            assert delete_response.headers["location"] == "/dashboard?company_deleted=1"

            async with support._db_session(project_database) as db:
                assert await db.get(Project, public_id) is None
                assert await db.get(Project, private_id) is None
                for board_id in board_ids:
                    assert await db.get(Board, board_id) is None
                for task_id in task_ids:
                    assert await db.get(Task, task_id) is None
                    event_ids = list(
                        (await db.execute(select(TaskEvent.id).where(TaskEvent.task_id == task_id)))
                        .scalars()
                        .all()
                    )
                    assert event_ids == []
                project_members = list(
                    (
                        await db.execute(
                            select(ProjectMember).where(ProjectMember.company_id == company_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert project_members == []
                assert await db.get(CompanyMember, viewer_member.id) is None
            assert viewer_user

    run_async(scenario())
