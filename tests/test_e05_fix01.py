import re
import uuid

from tests import project_support as support


def test_company_sections_navigation_and_settings_actions(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(
            project_database, "sections-owner@example.com", display_name="Владелец Разделов"
        )
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_response = await owner_client.post(
                "/companies",
                data={
                    "csrf_token": csrf,
                    "name": "Компания разделов",
                    "description": "Описание разделов",
                },
            )
            assert company_response.status_code == 303
            company_id = uuid.UUID(company_response.headers["location"].rsplit("/", 1)[1])
            await support._create_project(owner_client, csrf, company_id, "Проект разделов")
            viewer_user, _ = await support._add_company_member(
                project_database,
                company_id,
                "sections-viewer@example.com",
                "viewer",
                "Наблюдатель Разделов",
            )
            manager_user, _ = await support._add_company_member(
                project_database,
                company_id,
                "sections-manager@example.com",
                "manager",
                "Менеджер Разделов",
            )
            employee_user, _ = await support._add_company_member(
                project_database,
                company_id,
                "sections-employee@example.com",
                "employee",
                "Сотрудник Разделов",
            )

            overview = await owner_client.get(f"/companies/{company_id}")
            assert overview.status_code == 200
            assert "Компания разделов" in overview.text
            assert "Описание разделов" in overview.text
            assert overview.text.count("Ваша роль:") == 1
            assert overview.text.count("Создать проект") == 1
            assert f"/companies/{company_id}/projects/new" in overview.text
            assert "Передача владения" not in overview.text
            assert "Удаление компании" not in overview.text
            for section in ("projects", "members", "roles", "invitations", "settings"):
                assert f"?section={section}" in overview.text

            projects_page = await owner_client.get(f"/companies/{company_id}?section=projects")
            assert projects_page.status_code == 200
            assert "Проект разделов" in projects_page.text
            assert "Создать проект" in projects_page.text
            assert projects_page.text.count("Создать проект") == 1
            assert 'aria-current="page"' in projects_page.text

            members_page = await owner_client.get(f"/companies/{company_id}?section=members")
            assert members_page.status_code == 200
            assert "Участники" in members_page.text
            assert "Всего: 4" in members_page.text
            assert "Наблюдатель Разделов" in members_page.text
            assert "Менеджер Разделов" in members_page.text
            assert f"/companies/{company_id}/members/" in members_page.text

            roles_page = await owner_client.get(f"/companies/{company_id}?section=roles")
            assert roles_page.status_code == 200
            assert "Роли и права" in roles_page.text
            assert "Владелец" in roles_page.text
            assert f"/companies/{company_id}/roles/new" in roles_page.text

            invitations_page = await owner_client.get(
                f"/companies/{company_id}?section=invitations"
            )
            assert invitations_page.status_code == 200
            assert "Приглашения" in invitations_page.text
            assert f'action="/companies/{company_id}/invitations"' in invitations_page.text

            settings_page = await owner_client.get(f"/companies/{company_id}?section=settings")
            assert settings_page.status_code == 200
            assert "Настройки компании" in settings_page.text
            assert "Передача владения" in settings_page.text
            assert "Удаление компании" in settings_page.text
            assert f'action="/companies/{company_id}/settings"' in settings_page.text
            assert f'action="/companies/{company_id}/transfer"' in settings_page.text
            assert f'action="/companies/{company_id}/delete"' in settings_page.text
            assert "danger-zone" in settings_page.text

        async with support._client() as manager_client:
            await support._login_client(manager_client, manager_user.email)
            manager_overview = await manager_client.get(f"/companies/{company_id}")
            assert manager_overview.status_code == 200
            assert "Участники" in manager_overview.text
            assert "Роли и права" not in manager_overview.text
            assert "Приглашения" not in manager_overview.text
            assert "Настройки компании" not in manager_overview.text
            manager_members = await manager_client.get(f"/companies/{company_id}?section=members")
            assert manager_members.status_code == 200
            assert "Наблюдатель Разделов" in manager_members.text
            for forbidden in ("roles", "invitations", "settings"):
                denied = await manager_client.get(f"/companies/{company_id}?section={forbidden}")
                assert denied.status_code == 403

        async with support._client() as employee_client:
            await support._login_client(employee_client, employee_user.email)
            employee_overview = await employee_client.get(f"/companies/{company_id}")
            assert employee_overview.status_code == 200
            assert "Участники" not in employee_overview.text
            assert "Настройки компании" not in employee_overview.text
            assert "Выйти из компании" in employee_overview.text
            assert (
                await employee_client.get(f"/companies/{company_id}?section=members")
            ).status_code == 403

        async with support._client() as viewer_client:
            await support._login_client(viewer_client, viewer_user.email)
            viewer_overview = await viewer_client.get(f"/companies/{company_id}")
            assert viewer_overview.status_code == 200
            assert "Участники" not in viewer_overview.text
            assert "Настройки компании" not in viewer_overview.text
            assert (
                await viewer_client.get(f"/companies/{company_id}?section=settings")
            ).status_code == 403

    run_async(scenario())


def test_project_page_compact_presentation_and_fallback_forms(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "compact-owner@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Компактная компания")
            project = await support._create_project(
                client,
                csrf,
                company_id,
                "Компактный проект",
                description="Описание компактного проекта",
                visibility="private",
            )
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = board["columns"][0]["id"]
            created = await support._create_task(
                client,
                csrf,
                project_id,
                "Компактная задача",
                description="Описание компактной задачи",
                column_id=todo_id,
                priority="high",
                due_date="2026-12-31",
            )
            assert created.status_code == 201
            task_id = created.json()["id"]

            page = await client.get(f"/projects/{project_id}")
            assert page.status_code == 200
            assert "Компактный проект" in page.text
            assert "Описание компактного проекта" in page.text
            assert "Компактная задача" in page.text
            assert "Нужно сделать" in page.text
            assert "Версия доски" not in page.text
            assert "Позиция:" not in page.text
            assert "Версия:" not in page.text
            assert "ПРОЕКТ ·" not in page.text
            assert "<h2>Доска задач</h2>" not in page.text
            assert "Подсказка:" not in page.text
            assert "task-card-footer" not in page.text
            assert "Действия проекта" in page.text
            assert "Действия задачи" in page.text
            assert "Информация о проекте" in page.text
            assert "Настройки проекта" in page.text
            assert "Участники проекта" in page.text
            assert "Удаление проекта" in page.text
            assert "Участники закрытого проекта" in page.text
            assert "data-task-move-form" in page.text
            assert "data-task-move-column" in page.text
            assert "data-task-move-position" in page.text
            assert "Переместить…" in page.text
            assert "Назначить исполнителя" in page.text
            assert "Редактировать" in page.text
            assert "В архив" in page.text
            assert 'aria-label="Открытый проект"' not in page.text
            assert 'aria-label="Закрытый проект"' in page.text
            assert "project-admin-fallback" in page.text
            assert f'action="/projects/{project_id}/tasks"' in page.text
            assert f'action="/projects/{project_id}/edit"' in page.text
            assert f'action="/projects/{project_id}/archive"' in page.text
            assert f'action="/projects/{project_id}/delete"' in page.text
            assert f'action="/projects/{project_id}/members"' in page.text

            task_page = await client.get(f"/tasks/{task_id}")
            assert task_page.status_code == 200
            assert "Компактная задача" in task_page.text
            assert "Описание компактной задачи" in task_page.text
            assert "Автор" in task_page.text
            assert "Версия:" not in task_page.text
            assert "Позиция:" not in task_page.text
            assert f'action="/tasks/{task_id}/move"' in task_page.text
            assert f'action="/tasks/{task_id}/edit"' in task_page.text

            archived = await client.post(
                f"/projects/{project_id}/archive",
                data={"csrf_token": csrf},
            )
            assert archived.status_code == 303
            archived_page = await client.get(f"/projects/{project_id}")
            assert archived_page.status_code == 200
            assert "Проект в архиве" in archived_page.text
            assert "Восстановление проекта" in archived_page.text
            assert f'action="/projects/{project_id}/restore"' in archived_page.text
            assert "data-open-create-task" not in archived_page.text

    run_async(scenario())


def test_project_actions_follow_server_permissions(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "actions-owner@example.com")
        async with support._client() as owner_client:
            csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, csrf, "Компания действий")
            project = await support._create_project(
                owner_client, csrf, company_id, "Проект действий"
            )
            project_id = project["id"]
            board = await support._get_board(owner_client, uuid.UUID(project_id))
            todo_id = board["columns"][0]["id"]
            created = await support._create_task(
                owner_client, csrf, uuid.UUID(project_id), "Общая задача", column_id=todo_id
            )
            assert created.status_code == 201
            viewer_user, _ = await support._add_company_member(
                project_database,
                company_id,
                "actions-viewer@example.com",
                "viewer",
                "Наблюдатель Действий",
            )

        async with support._client() as viewer_client:
            await support._login_client(viewer_client, viewer_user.email)
            page = await viewer_client.get(f"/projects/{project_id}")
            assert page.status_code == 200
            for forbidden in (
                "data-open-create-task",
                "data-open-column-create",
                "data-open-project-settings",
                "data-open-project-members",
            ):
                assert forbidden not in page.text, forbidden
            menu_match = re.search(
                r'<details class="menu project-menu">.*?</details>',
                page.text,
                re.DOTALL,
            )
            assert menu_match is not None
            assert "data-open-project-info" in menu_match.group(0)
            assert "Настройки проекта" not in menu_match.group(0)
            assert "Удаление проекта" not in menu_match.group(0)
            card_match = re.search(
                r'<article[^>]*class="task-card.*?</article>',
                page.text,
                re.DOTALL,
            )
            assert card_match is not None
            card_html = card_match.group(0)
            assert "data-card-menu-toggle" in card_html
            assert "data-drag-handle" not in card_html
            for forbidden in (
                "data-task-edit>",
                "data-task-move>",
                "data-task-assign>",
                "data-task-archive>",
                "data-task-edit-start",
                "data-task-delete",
            ):
                assert forbidden not in card_html, forbidden
            assert "data-task-edit-start" not in card_html, "data-task-edit-start"
            assert 'data-can-drag="false"' in page.text
            assert "data-open-archive" in page.text

    run_async(scenario())
