import asyncio
import uuid

import pytest
from sqlalchemy import select

from app.modules.companies.models import Company
from app.modules.companies.permissions import STANDARD_ROLE_PERMISSIONS
from app.modules.projects import service as projects_service
from app.modules.tasks import service as tasks_service
from tests import project_support as support


def test_concurrent_task_changes_and_moves(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf)
            project = await support._create_project(client, csrf, company_id, "Конкурентность")
            project_id = uuid.UUID(project["id"])
            board_data = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board_data["columns"][0]["id"])
            progress_id = uuid.UUID(board_data["columns"][1]["id"])
            first = (
                await support._create_task(
                    client, csrf, project_id, "Первая", column_id=str(todo_id)
                )
            ).json()
            second = (
                await support._create_task(
                    client, csrf, project_id, "Вторая", column_id=str(todo_id)
                )
            ).json()

        async with support._client() as client_one, support._client() as client_two:
            csrf_one = await support._login_client(client_one, owner.email)
            csrf_two = await support._login_client(client_two, owner.email)
            # Конкурентное изменение содержимого одной задачи.
            first_patch = await client_one.patch(
                f"/api/v1/tasks/{first['id']}",
                headers=support._headers(csrf_one),
                json={"title": "Первая (1)", "expected_task_version": first["version"]},
            )
            assert first_patch.status_code == 200
            second_patch = await client_two.patch(
                f"/api/v1/tasks/{first['id']}",
                headers=support._headers(csrf_two),
                json={"title": "Первая (2)", "expected_task_version": first["version"]},
            )
            assert second_patch.status_code == 409

            # Конкурентное перемещение разных задач с одинаковой ожидаемой версией доски.
            board_before = await support._get_board(client_one, project_id)
            task_one = next(
                task
                for column in board_before["columns"]
                for task in column["tasks"]
                if task["id"] == first["id"]
            )
            task_two = next(
                task
                for column in board_before["columns"]
                for task in column["tasks"]
                if task["id"] == second["id"]
            )
            response_one, response_two = await asyncio.gather(
                support._move_task(
                    client_one,
                    csrf_one,
                    uuid.UUID(task_one["id"]),
                    column_id=progress_id,
                    position=0,
                    task_version=task_one["version"],
                    board_version=board_before["version"],
                ),
                support._move_task(
                    client_two,
                    csrf_two,
                    uuid.UUID(task_two["id"]),
                    column_id=progress_id,
                    position=1,
                    task_version=task_two["version"],
                    board_version=board_before["version"],
                ),
            )
            assert sorted([response_one.status_code, response_two.status_code]) == [200, 409]
            board_after = await support._get_board(client_one, project_id)
            for column in board_after["columns"]:
                positions = [task["position"] for task in column["tasks"]]
                assert positions == list(range(len(positions)))

    run_async(scenario())


def _gate_after_lock(
    monkeypatch: pytest.MonkeyPatch,
    module,
    attribute: str,
) -> tuple[asyncio.Event, asyncio.Event]:
    original = getattr(module, attribute)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def wrapper(*args, **kwargs):
        result = await original(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(module, attribute, wrapper)
    return entered, release


async def _run_ordered(
    first,
    second,
    entered: asyncio.Event,
    release: asyncio.Event,
):
    first_task = asyncio.create_task(first)
    await asyncio.wait_for(entered.wait(), timeout=5)
    second_task = asyncio.create_task(second)
    await asyncio.sleep(0.05)
    release.set()
    return await asyncio.wait_for(
        asyncio.gather(first_task, second_task),
        timeout=10,
    )


async def _owner_clients(owner_email: str, count: int):
    clients = []
    for _ in range(count):
        client = support._client()
        await client.__aenter__()
        csrf = await support._login_client(client, owner_email)
        clients.append((client, csrf))
    return clients


async def _close_clients(clients) -> None:
    for client, _csrf in clients:
        await client.__aexit__(None, None, None)


def test_concurrent_move_and_remove_assignee_removal_first(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            remover_client, remover_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Перемещение и удаление")
            employee_user, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
            )
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача сотрудника",
                column_id=str(todo_id),
                assignee_member_id=str(employee_member.id),
            )
            assert created.status_code == 201
            task_id = uuid.UUID(created.json()["id"])
            board = await support._get_board(owner_client, project_id)

            entered, release = _gate_after_lock(
                monkeypatch,
                tasks_service,
                "lock_company_boards_for_update",
            )
            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                remove_request = remover_client.post(
                    f"/companies/{company_id}/members/{employee_member.id}/remove",
                    data={"csrf_token": remover_csrf},
                )
                move_request = support._move_task(
                    employee_client,
                    employee_csrf,
                    task_id,
                    column_id=progress_id,
                    position=0,
                    task_version=1,
                    board_version=board["version"],
                )
                remove_response, move_response = await _run_ordered(
                    remove_request,
                    move_request,
                    entered,
                    release,
                )
            assert remove_response.status_code == 303
            assert move_response.status_code == 404
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.assignee_member_id is None
            assert task_row.column_id == todo_id
            assert task_row.position == 0
            assert task_row.version == 2
            events = await support._events(project_database, task_id)
            assert [event.event_type for event in events] == ["created", "assignee_removed"]
            board_after = await support._get_board(owner_client, project_id)
            assert board_after["version"] == board["version"] + 1
            assert board_after["columns"][0]["tasks"][0]["assignee_member_id"] is None
            assert board_after["columns"][1]["tasks"] == []
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())


def test_concurrent_move_and_remove_assignee_move_first(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            remover_client, remover_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Сначала перенос")
            employee_user, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
            )
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача сотрудника",
                column_id=str(todo_id),
                assignee_member_id=str(employee_member.id),
            )
            assert created.status_code == 201
            task_id = uuid.UUID(created.json()["id"])
            board = await support._get_board(owner_client, project_id)

            entered, release = _gate_after_lock(
                monkeypatch,
                tasks_service,
                "_lock_board_with_project",
            )
            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                move_request = support._move_task(
                    employee_client,
                    employee_csrf,
                    task_id,
                    column_id=progress_id,
                    position=0,
                    task_version=1,
                    board_version=board["version"],
                )
                remove_request = remover_client.post(
                    f"/companies/{company_id}/members/{employee_member.id}/remove",
                    data={"csrf_token": remover_csrf},
                )
                move_response, remove_response = await _run_ordered(
                    move_request,
                    remove_request,
                    entered,
                    release,
                )
            assert move_response.status_code == 200
            assert remove_response.status_code == 303
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.assignee_member_id is None
            assert task_row.column_id == progress_id
            assert task_row.position == 0
            assert task_row.version == 3
            events = await support._events(project_database, task_id)
            assert [event.event_type for event in events] == [
                "created",
                "moved",
                "assignee_removed",
            ]
            board_after = await support._get_board(owner_client, project_id)
            assert board_after["version"] == board["version"] + 2
            assert len(board_after["columns"][1]["tasks"]) == 1
            assert board_after["columns"][1]["tasks"][0]["assignee_member_id"] is None
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())


def test_concurrent_assign_and_remove_member_assignment_first(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            assigner_client, assigner_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Назначение и удаление")
            _, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
            )
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача",
                column_id=board["columns"][0]["id"],
            )
            task_id = uuid.UUID(created.json()["id"])

            entered, release = _gate_after_lock(
                monkeypatch,
                tasks_service,
                "_lock_company",
            )
            assign_request = assigner_client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=support._headers(assigner_csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 1,
                },
            )
            remove_request = owner_client.post(
                f"/companies/{company_id}/members/{employee_member.id}/remove",
                data={"csrf_token": csrf},
            )
            assign_response, remove_response = await _run_ordered(
                assign_request,
                remove_request,
                entered,
                release,
            )
            assert assign_response.status_code == 200
            assert remove_response.status_code == 303
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.assignee_member_id is None
            assert task_row.version == 3
            events = await support._events(project_database, task_id)
            assert [event.event_type for event in events] == [
                "created",
                "assignee_changed",
                "assignee_removed",
            ]
            assert events[-1].actor_id == owner.id
            board_after = await support._get_board(owner_client, project_id)
            assert board_after["version"] == 4
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())


def test_concurrent_assign_and_remove_member_removal_first(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            assigner_client, assigner_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Сначала удаление")
            _, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
            )
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача",
                column_id=board["columns"][0]["id"],
            )
            task_id = uuid.UUID(created.json()["id"])
            board_version = created.json()["board_version"]

            entered, release = _gate_after_lock(
                monkeypatch,
                tasks_service,
                "lock_company_boards_for_update",
            )
            remove_request = owner_client.post(
                f"/companies/{company_id}/members/{employee_member.id}/remove",
                data={"csrf_token": csrf},
            )
            assign_request = assigner_client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=support._headers(assigner_csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 1,
                },
            )
            remove_response, assign_response = await _run_ordered(
                remove_request,
                assign_request,
                entered,
                release,
            )
            assert remove_response.status_code == 303
            assert assign_response.status_code == 404
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.assignee_member_id is None
            assert task_row.version == 1
            events = await support._events(project_database, task_id)
            assert [event.event_type for event in events] == ["created"]
            board_after = await support._get_board(owner_client, project_id)
            assert board_after["version"] == board_version
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())


def test_concurrent_move_and_revoke_task_move_revocation_first(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            role_client, role_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Отзыв move")
            employee_user, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
            )
            employee_role = await support._role_by_key(project_database, company_id, "employee")
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача сотрудника",
                column_id=str(todo_id),
                assignee_member_id=str(employee_member.id),
            )
            task_id = uuid.UUID(created.json()["id"])
            board = await support._get_board(owner_client, project_id)
            allowed_permissions = sorted(
                STANDARD_ROLE_PERMISSIONS["employee"] - {"task.move_assigned"}
            )
            entered, release = _gate_after_lock(
                monkeypatch,
                tasks_service,
                "lock_company_boards_for_update",
            )
            async with support._client() as employee_client:
                employee_csrf = await support._login_client(employee_client, employee_user.email)
                rollback_request = role_client.post(
                    f"/companies/{company_id}/roles/{employee_role.id}",
                    data={
                        "csrf_token": role_csrf,
                        "permissions": allowed_permissions,
                    },
                )
                move_request = support._move_task(
                    employee_client,
                    employee_csrf,
                    task_id,
                    column_id=progress_id,
                    position=0,
                    task_version=1,
                    board_version=board["version"],
                )
                rollback_response, move_response = await _run_ordered(
                    rollback_request,
                    move_request,
                    entered,
                    release,
                )
            assert rollback_response.status_code == 303
            assert move_response.status_code == 403
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.assignee_member_id == employee_member.id
            assert task_row.column_id == todo_id
            assert task_row.position == 0
            assert task_row.version == 1
            events = await support._events(project_database, task_id)
            assert [event.event_type for event in events] == ["created"]
            board_after = await support._get_board(owner_client, project_id)
            assert board_after["version"] == board["version"]
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())


def test_concurrent_edit_and_archive_project_archive_first(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            editor_client, editor_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Архив и правка")
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Исходная задача",
                column_id=board["columns"][0]["id"],
            )
            task_id = uuid.UUID(created.json()["id"])

            entered, release = _gate_after_lock(
                monkeypatch,
                projects_service,
                "_lock_project",
            )
            archive_request = owner_client.post(
                f"/api/v1/projects/{project_id}/archive",
                headers=support._headers(csrf),
            )
            edit_request = editor_client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=support._headers(editor_csrf),
                json={"title": "Нельзя", "expected_task_version": 1},
            )
            archive_response, edit_response = await _run_ordered(
                archive_request,
                edit_request,
                entered,
                release,
            )
            assert archive_response.status_code == 200
            assert archive_response.json()["archived_at"] is not None
            assert edit_response.status_code == 409
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.title == "Исходная задача"
            assert task_row.version == 1
            events = await support._events(project_database, task_id)
            assert [event.event_type for event in events] == ["created"]
            project_row = await owner_client.get(f"/api/v1/projects/{project_id}")
            assert project_row.status_code == 200
            assert project_row.json()["archived_at"] is not None
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())


def test_concurrent_create_task_and_delete_project_delete_first(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            creator_client, creator_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Удаление проекта")
            project = await support._create_project(
                owner_client, csrf, company_id, "Проект удаления"
            )
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = board["columns"][0]["id"]

            entered, release = _gate_after_lock(
                monkeypatch,
                projects_service,
                "_lock_project",
            )
            delete_request = support._delete_json(
                owner_client,
                f"/api/v1/projects/{project_id}",
                csrf,
                {"confirm_name": "Проект удаления"},
            )
            create_request = creator_client.post(
                f"/api/v1/projects/{project_id}/tasks",
                headers=support._headers(creator_csrf),
                json={"title": "Нельзя создать", "column_id": todo_id},
            )
            delete_response, create_response = await _run_ordered(
                delete_request,
                create_request,
                entered,
                release,
            )
            assert delete_response.status_code == 204
            assert create_response.status_code == 404
            assert (await owner_client.get(f"/api/v1/projects/{project_id}")).status_code == 404
            async with support._db_session(project_database) as db:
                tasks = (
                    (
                        await db.execute(
                            select(tasks_service.Task).where(
                                tasks_service.Task.board_id == uuid.UUID(board["id"])
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert list(tasks) == []
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())


def test_concurrent_project_visibility_and_assign_visibility_first(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            assigner_client, assigner_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Видимость и назначение")
            _, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
            )
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача",
                column_id=board["columns"][0]["id"],
            )
            task_id = uuid.UUID(created.json()["id"])
            board_version = created.json()["board_version"]

            entered, release = _gate_after_lock(
                monkeypatch,
                projects_service,
                "_lock_project",
            )
            visibility_request = owner_client.patch(
                f"/api/v1/projects/{project_id}",
                headers=support._headers(csrf),
                json={"visibility": "private"},
            )
            assign_request = assigner_client.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=support._headers(assigner_csrf),
                json={
                    "assignee_member_id": str(employee_member.id),
                    "expected_task_version": 1,
                },
            )
            visibility_response, assign_response = await _run_ordered(
                visibility_request,
                assign_request,
                entered,
                release,
            )
            assert visibility_response.status_code == 200
            assert visibility_response.json()["visibility"] == "private"
            assert assign_response.status_code == 400
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.assignee_member_id is None
            assert task_row.version == 1
            events = await support._events(project_database, task_id)
            assert [event.event_type for event in events] == ["created"]
            board_after = await support._get_board(owner_client, project_id)
            assert board_after["version"] == board_version
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())


def test_concurrent_edit_and_task_view_revocation(
    project_database: str,
    run_async,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            role_client, role_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Отзыв task.view")
            manager_user, manager_member = await support._add_company_member(
                project_database,
                company_id,
                "manager@example.com",
                "manager",
            )
            manager_role = await support._role_by_key(project_database, company_id, "manager")
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            created = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Задача для правки",
                column_id=board["columns"][0]["id"],
            )
            task_id = uuid.UUID(created.json()["id"])
            assigned = await support._create_task(
                owner_client,
                csrf,
                project_id,
                "Назначенная задача",
                column_id=board["columns"][0]["id"],
                assignee_member_id=str(manager_member.id),
            )
            assigned_id = uuid.UUID(assigned.json()["id"])
            allowed_permissions = sorted(STANDARD_ROLE_PERMISSIONS["manager"] - {"task.view"})
            entered, release = _gate_after_lock(
                monkeypatch,
                tasks_service,
                "lock_company_boards_for_update",
            )
            async with support._client() as manager_client:
                manager_csrf = await support._login_client(manager_client, manager_user.email)
                rollback_request = role_client.post(
                    f"/companies/{company_id}/roles/{manager_role.id}",
                    data={
                        "csrf_token": role_csrf,
                        "permissions": allowed_permissions,
                    },
                )
                edit_request = manager_client.patch(
                    f"/api/v1/tasks/{task_id}",
                    headers=support._headers(manager_csrf),
                    json={"title": "Нельзя", "expected_task_version": 1},
                )
                rollback_response, edit_response = await _run_ordered(
                    rollback_request,
                    edit_request,
                    entered,
                    release,
                )
            assert rollback_response.status_code == 303
            assert edit_response.status_code == 403
            task_row = await support._task_row(project_database, task_id)
            assert task_row is not None
            assert task_row.title == "Задача для правки"
            assert task_row.version == 1
            assert [
                event.event_type for event in await support._events(project_database, task_id)
            ] == ["created"]
            assigned_row = await support._task_row(project_database, assigned_id)
            assert assigned_row is not None
            assert assigned_row.assignee_member_id is None
            assert assigned_row.version == 2
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())


def test_move_task_does_not_lock_company_row(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Без блокировки компании")
            project = await support._create_project(client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            progress_id = uuid.UUID(board["columns"][1]["id"])
            created = await support._create_task(
                client,
                csrf,
                project_id,
                "Задача",
                column_id=str(todo_id),
            )
            task_id = uuid.UUID(created.json()["id"])
            board = await support._get_board(client, project_id)

            async with support._db_session(project_database) as control_db:
                locked_company = await control_db.scalar(
                    select(Company).where(Company.id == company_id).with_for_update()
                )
                assert locked_company is not None
                move_response = await asyncio.wait_for(
                    support._move_task(
                        client,
                        csrf,
                        task_id,
                        column_id=progress_id,
                        position=0,
                        task_version=1,
                        board_version=board["version"],
                    ),
                    timeout=5,
                )
                assert move_response.status_code == 200
                assert move_response.json()["column_id"] == str(progress_id)
                await control_db.rollback()

    run_async(scenario())


def test_concurrent_task_creation_serializes_positions(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "owner@example.com")
        owner_clients = await _owner_clients(owner.email, 2)
        try:
            owner_client, csrf = owner_clients[0]
            second_client, second_csrf = owner_clients[1]
            company_id = await support._create_company(owner_client, csrf, "Создание задач")
            project = await support._create_project(owner_client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(owner_client, project_id)
            todo_id = board["columns"][0]["id"]
            first_request, second_request = await asyncio.gather(
                owner_client.post(
                    f"/api/v1/projects/{project_id}/tasks",
                    headers=support._headers(csrf),
                    json={"title": "Задача 1", "column_id": todo_id},
                ),
                second_client.post(
                    f"/api/v1/projects/{project_id}/tasks",
                    headers=support._headers(second_csrf),
                    json={"title": "Задача 2", "column_id": todo_id},
                ),
            )
            assert first_request.status_code == second_request.status_code == 201
            board_after = await support._get_board(owner_client, project_id)
            tasks = board_after["columns"][0]["tasks"]
            assert sorted(task["title"] for task in tasks) == ["Задача 1", "Задача 2"]
            assert sorted(task["position"] for task in tasks) == [0, 1]
        finally:
            await _close_clients(owner_clients)

    run_async(scenario())
