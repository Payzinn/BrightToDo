import asyncio
import hashlib
import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app.main import app
from app.modules.companies.models import Company, CompanyInvitation, CompanyMember
from app.modules.projects.models import Project
from app.modules.tasks.models import Task
from tests import project_support as support


def _client(ip: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(ip, 12345)),
        base_url="http://test",
    )


def _csrf(response: httpx.Response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match is not None, response.text
    return match.group(1)


def _cookie_header(response: httpx.Response, name: str) -> str | None:
    prefix = f"{name}="
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(prefix):
            return header
    return None


def _cookie_value(header: str) -> str:
    return header.split(";", 1)[0].split("=", 1)[1]


async def _create_company_raw(
    client: httpx.AsyncClient,
    csrf: str,
    name: str,
) -> httpx.Response:
    return await client.post(
        "/companies",
        data={"csrf_token": csrf, "name": name, "description": ""},
    )


async def _create_company(
    client: httpx.AsyncClient,
    csrf: str,
    name: str,
) -> uuid.UUID:
    response = await _create_company_raw(client, csrf, name)
    assert response.status_code == 303, response.text
    return uuid.UUID(response.headers["location"].rsplit("/", 1)[1])


async def _create_invitation_raw(
    owner_client: httpx.AsyncClient,
    owner_csrf: str,
    company_id: uuid.UUID,
    role_id: uuid.UUID,
) -> httpx.Response:
    return await owner_client.post(
        f"/companies/{company_id}/invitations",
        data={"csrf_token": owner_csrf, "role_id": str(role_id)},
    )


async def _create_invitation(
    owner_client: httpx.AsyncClient,
    owner_csrf: str,
    company_id: uuid.UUID,
    role_id: uuid.UUID,
) -> str:
    response = await _create_invitation_raw(owner_client, owner_csrf, company_id, role_id)
    assert response.status_code == 303, response.text
    header = _cookie_header(response, "brighttodo_created_invitation")
    assert header is not None
    return _cookie_value(header)


async def _invitations(database_url: str, company_id: uuid.UUID) -> list[CompanyInvitation]:
    async with support._db_session(database_url) as db:
        result = await db.execute(
            select(CompanyInvitation).where(CompanyInvitation.company_id == company_id)
        )
        return list(result.scalars().all())


async def _owned_companies(database_url: str, user_id: uuid.UUID) -> list[Company]:
    async with support._db_session(database_url) as db:
        result = await db.execute(select(Company).where(Company.owner_id == user_id))
        return list(result.scalars().all())


async def _count(database_url: str, model, *where) -> int:
    async with support._db_session(database_url) as db:
        statement = select(func.count()).select_from(model)
        for condition in where:
            statement = statement.where(condition)
        return int((await db.execute(statement)).scalar_one())


async def _member_id(
    database_url: str,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
) -> uuid.UUID:
    async with support._db_session(database_url) as db:
        return (
            await db.execute(
                select(CompanyMember.id).where(
                    CompanyMember.company_id == company_id,
                    CompanyMember.user_id == user_id,
                )
            )
        ).scalar_one()


def test_company_quota_owned_membership_acceptance_deletion_and_transfer(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_OWNED_COMPANIES", "2")

    async def scenario() -> None:
        owner_a = await support._create_user(project_database, "owner-a@example.com")
        owner_b = await support._create_user(project_database, "owner-b@example.com")
        user_c = await support._create_user(project_database, "member-c@example.com")
        async with _client() as client_a, _client() as client_b, _client() as client_c:
            csrf_a = await support._login_client(client_a, owner_a.email)
            csrf_b = await support._login_client(client_b, owner_b.email)
            csrf_c = await support._login_client(client_c, user_c.email)
            a_company_1 = await _create_company(client_a, csrf_a, "A One")
            a_company_2 = await _create_company(client_a, csrf_a, "A Two")
            third_a = await _create_company_raw(client_a, csrf_a, "A Three")
            assert third_a.status_code == 409
            assert "2 собственные компании" in third_a.text
            assert "MAX_OWNED_COMPANIES" not in third_a.text
            assert len(await _owned_companies(project_database, owner_a.id)) == 2

            # B приглашает C; C, будучи участником чужой компании, всё равно
            # может создать две собственные компании.
            b_company_1 = await _create_company(client_b, csrf_b, "B One")
            viewer_role_b = await support._role_by_key(project_database, b_company_1, "viewer")
            token_c = await _create_invitation(client_b, csrf_b, b_company_1, viewer_role_b.id)
            page = await client_c.get(f"/invitations/{token_c}")
            assert page.status_code == 200
            accepted_c = await client_c.post(
                "/invitations/accept",
                data={"csrf_token": csrf_c, "token": token_c},
            )
            assert accepted_c.status_code == 303, accepted_c.text
            c_company_1 = await _create_company(client_c, csrf_c, "C One")
            c_company_2 = await _create_company(client_c, csrf_c, "C Two")
            assert c_company_1 != c_company_2
            third_c = await _create_company_raw(client_c, csrf_c, "C Three")
            assert third_c.status_code == 409

            # Приём нового приглашения при достигнутом лимите собственных компаний разрешён.
            b_company_2 = await _create_company(client_b, csrf_b, "B Two")
            viewer_role_b2 = await support._role_by_key(project_database, b_company_2, "viewer")
            token_c2 = await _create_invitation(client_b, csrf_b, b_company_2, viewer_role_b2.id)
            page2 = await client_c.get(f"/invitations/{token_c2}")
            assert page2.status_code == 200
            accepted_c2 = await client_c.post(
                "/invitations/accept",
                data={"csrf_token": csrf_c, "token": token_c2},
            )
            assert accepted_c2.status_code == 303

            # Передача владения участнику, у которого уже 2 собственные компании, запрещена.
            token_a = await _create_invitation(client_b, csrf_b, b_company_1, viewer_role_b.id)
            page_a = await client_a.get(f"/invitations/{token_a}")
            assert page_a.status_code == 200
            accepted_a = await client_a.post(
                "/invitations/accept",
                data={"csrf_token": csrf_a, "token": token_a},
            )
            assert accepted_a.status_code == 303
            a_member_b = await _member_id(project_database, b_company_1, owner_a.id)
            blocked_transfer = await client_b.post(
                f"/companies/{b_company_1}/transfer",
                data={
                    "csrf_token": csrf_b,
                    "member_id": str(a_member_b),
                    "password": support.PASSWORD,
                    "confirm": "1",
                },
            )
            assert blocked_transfer.status_code == 409
            assert "Нельзя передать владение" in blocked_transfer.text
            async with support._db_session(project_database) as db:
                company_b1 = await db.get(Company, b_company_1)
                assert company_b1 is not None
                assert company_b1.owner_id == owner_b.id

            # После удаления одной собственной компании A передача владения разрешена.
            deleted = await client_a.post(
                f"/companies/{a_company_2}/delete",
                data={
                    "csrf_token": csrf_a,
                    "confirm_name": "A Two",
                    "password": support.PASSWORD,
                    "confirm": "1",
                },
            )
            assert deleted.status_code == 303, deleted.text
            assert len(await _owned_companies(project_database, owner_a.id)) == 1
            transferred = await client_b.post(
                f"/companies/{b_company_1}/transfer",
                data={
                    "csrf_token": csrf_b,
                    "member_id": str(a_member_b),
                    "password": support.PASSWORD,
                    "confirm": "1",
                },
            )
            assert transferred.status_code == 303, transferred.text
            async with support._db_session(project_database) as db:
                company_b1 = await db.get(Company, b_company_1)
                assert company_b1 is not None
                assert company_b1.owner_id == owner_a.id
            assert len(await _owned_companies(project_database, owner_a.id)) == 2
            # У прежнего владельца B освободилось место: он может создать третью компанию
            # в пределах лимита 2 (у него осталась только B Two).
            b_third = await _create_company(client_b, csrf_b, "B Three")
            assert b_third not in {b_company_1, b_company_2}
            assert len(await _owned_companies(project_database, owner_b.id)) == 2
            assert a_company_1

    run_async(scenario())


def test_concurrent_last_company_slot_has_single_winner(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_OWNED_COMPANIES", "1")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "race-company@example.com")
        async with _client() as first, _client() as second:
            csrf_first = await support._login_client(first, owner.email)
            csrf_second = await support._login_client(second, owner.email)
            responses = await asyncio.gather(
                _create_company_raw(first, csrf_first, "Race One"),
                _create_company_raw(second, csrf_second, "Race Two"),
            )
            statuses = sorted(response.status_code for response in responses)
            assert statuses == [303, 409], [response.text for response in responses]
        owned = await _owned_companies(project_database, owner.id)
        assert len(owned) == 1

    run_async(scenario())


def test_project_quota_archive_restore_edit_lowering_isolation_and_permissions(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_PROJECTS_PER_COMPANY", "2")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "project-owner@example.com")
        outsider = await support._create_user(project_database, "project-outsider@example.com")
        async with _client() as client, _client() as outsider_client:
            csrf = await support._login_client(client, owner.email)
            outsider_csrf = await support._login_client(outsider_client, outsider.email)
            company_id = await _create_company(client, csrf, "Project Quota Co")
            first = await support._create_project(client, csrf, company_id, "P1")
            second = await support._create_project(client, csrf, company_id, "P2")
            third = await client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers=support._headers(csrf),
                json={"name": "P3", "visibility": "open"},
            )
            assert third.status_code == 409
            payload = third.json()
            assert payload["code"] == "project_quota_exceeded"
            assert "2 активных проекта" in payload["detail"]
            assert "MAX_PROJECTS_PER_COMPANY" not in payload["detail"]

            # Чужая компания не раскрывает сведения о квоте.
            hidden = await outsider_client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers=support._headers(outsider_csrf),
                json={"name": "Outsider", "visibility": "open"},
            )
            assert hidden.status_code == 404

            edited = await client.patch(
                f"/api/v1/projects/{first['id']}",
                headers=support._headers(csrf),
                json={"name": "P1 edited"},
            )
            assert edited.status_code == 200
            archived = await client.post(
                f"/api/v1/projects/{first['id']}/archive",
                headers=support._headers(csrf),
            )
            assert archived.status_code == 200
            third_ok = await support._create_project(client, csrf, company_id, "P3")
            restore_blocked = await client.post(
                f"/api/v1/projects/{first['id']}/restore",
                headers=support._headers(csrf),
            )
            assert restore_blocked.status_code == 409
            assert restore_blocked.json()["code"] == "project_quota_exceeded"
            archived_second = await client.post(
                f"/api/v1/projects/{second['id']}/archive",
                headers=support._headers(csrf),
            )
            assert archived_second.status_code == 200
            restored = await client.post(
                f"/api/v1/projects/{first['id']}/restore",
                headers=support._headers(csrf),
            )
            assert restored.status_code == 200

            # Понижение квоты не удаляет существующие проекты и не блокирует
            # редактирование/архивирование, но мешает создавать новые.
            monkeypatch.setenv("MAX_PROJECTS_PER_COMPANY", "1")
            assert await _count(project_database, Project, Project.company_id == company_id) == 3
            edit_after_lower = await client.patch(
                f"/api/v1/projects/{third_ok['id']}",
                headers=support._headers(csrf),
                json={"name": "P3 edited"},
            )
            assert edit_after_lower.status_code == 200
            create_after_lower = await client.post(
                f"/api/v1/companies/{company_id}/projects",
                headers=support._headers(csrf),
                json={"name": "P4", "visibility": "open"},
            )
            assert create_after_lower.status_code == 409
            archive_after_lower = await client.post(
                f"/api/v1/projects/{third_ok['id']}/archive",
                headers=support._headers(csrf),
            )
            assert archive_after_lower.status_code == 200
            delete_after_lower = await client.request(
                "DELETE",
                f"/api/v1/projects/{third_ok['id']}",
                headers={
                    **support._headers(csrf),
                    "Content-Type": "application/json",
                },
                content='{"confirm_name": "P3 edited"}',
            )
            assert delete_after_lower.status_code == 204
            assert await _count(project_database, Project, Project.company_id == company_id) == 2

    run_async(scenario())


def test_concurrent_last_project_slot_has_single_winner(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_PROJECTS_PER_COMPANY", "1")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "race-project@example.com")
        async with _client() as first, _client() as second:
            csrf_first = await support._login_client(first, owner.email)
            company_id = await _create_company(first, csrf_first, "Race Projects")
            csrf_second = await support._login_client(second, owner.email)
            responses = await asyncio.gather(
                first.post(
                    f"/api/v1/companies/{company_id}/projects",
                    headers=support._headers(csrf_first),
                    json={"name": "Race One", "visibility": "open"},
                ),
                second.post(
                    f"/api/v1/companies/{company_id}/projects",
                    headers=support._headers(csrf_second),
                    json={"name": "Race Two", "visibility": "open"},
                ),
            )
            statuses = sorted(response.status_code for response in responses)
            assert statuses == [201, 409], [response.text for response in responses]
        assert await _count(project_database, Project) == 1

    run_async(scenario())


def test_task_quota_active_only_operations_restore_board_isolation_and_concurrency(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_ACTIVE_TASKS_PER_BOARD", "2")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "task-owner@example.com")
        async with _client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await _create_company(client, csrf, "Task Quota Co")
            project = await support._create_project(client, csrf, company_id, "Task Board")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo = board["columns"][0]["id"]
            progress = board["columns"][1]["id"]
            done = board["columns"][3]["id"]

            first = await support._create_task(client, csrf, project_id, "Task One", column_id=todo)
            assert first.status_code == 201
            first_payload = first.json()
            completed = await support._create_task(
                client, csrf, project_id, "Done Task", column_id=done
            )
            assert completed.status_code == 201
            completed_payload = completed.json()
            blocked = await support._create_task(
                client, csrf, project_id, "Task Three", column_id=todo
            )
            assert blocked.status_code == 409
            assert blocked.json()["code"] == "task_quota_exceeded"
            assert "2 активные задачи" in blocked.json()["detail"]
            assert "MAX_ACTIVE_TASKS_PER_BOARD" not in blocked.json()["detail"]
            assert (
                await _count(project_database, Task, Task.board_id == uuid.UUID(board["id"])) == 2
            )

            # Редактирование, перемещение и завершение работают при заполненной доске.
            edited = await client.patch(
                f"/api/v1/tasks/{first_payload['id']}",
                headers=support._headers(csrf),
                json={"title": "Task One edited", "expected_task_version": 1},
            )
            assert edited.status_code == 200
            moved_completed = await support._move_task(
                client,
                csrf,
                uuid.UUID(completed_payload["id"]),
                column_id=uuid.UUID(todo),
                position=1,
                task_version=1,
                board_version=edited.json()["board_version"],
            )
            assert moved_completed.status_code == 200, moved_completed.text
            moved_back = await support._move_task(
                client,
                csrf,
                uuid.UUID(first_payload["id"]),
                column_id=uuid.UUID(progress),
                position=0,
                task_version=2,
                board_version=moved_completed.json()["board_version"],
            )
            assert moved_back.status_code == 200, moved_back.text

            # Архив освобождает место; восстановление учитывает лимит.
            archived = await client.post(
                f"/api/v1/tasks/{first_payload['id']}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": 3},
            )
            assert archived.status_code == 200, archived.text
            third = await support._create_task(
                client, csrf, project_id, "Task Three", column_id=done
            )
            assert third.status_code == 201
            third_payload = third.json()
            restore_blocked = await client.post(
                f"/api/v1/tasks/{first_payload['id']}/restore",
                headers=support._headers(csrf),
                json={"expected_task_version": archived.json()["version"]},
            )
            assert restore_blocked.status_code == 409
            assert restore_blocked.json()["code"] == "task_quota_exceeded"
            deleted = await client.request(
                "DELETE",
                f"/api/v1/tasks/{third_payload['id']}",
                headers={
                    **support._headers(csrf),
                    "Content-Type": "application/json",
                },
                content=(
                    f'{{"confirm": true, "expected_task_version": {third_payload["version"]}}}'
                ),
            )
            assert deleted.status_code == 204
            restored = await client.post(
                f"/api/v1/tasks/{first_payload['id']}/restore",
                headers=support._headers(csrf),
                json={"expected_task_version": archived.json()["version"]},
            )
            assert restored.status_code == 200, restored.text

            # Другая доска имеет собственную квоту.
            other_project = await support._create_project(client, csrf, company_id, "Other Board")
            other_board = await support._get_board(client, uuid.UUID(other_project["id"]))
            for index in range(2):
                created = await support._create_task(
                    client,
                    csrf,
                    uuid.UUID(other_project["id"]),
                    f"Other {index}",
                    column_id=other_board["columns"][0]["id"],
                )
                assert created.status_code == 201

            # Понижение квоты ниже текущего числа активных задач блокирует только создание.
            monkeypatch.setenv("MAX_ACTIVE_TASKS_PER_BOARD", "1")
            task_current = await client.get(f"/api/v1/tasks/{completed_payload['id']}")
            assert task_current.status_code == 200
            edit_after_lower = await client.patch(
                f"/api/v1/tasks/{completed_payload['id']}",
                headers=support._headers(csrf),
                json={
                    "title": "Task completed edited",
                    "expected_task_version": task_current.json()["version"],
                },
            )
            assert edit_after_lower.status_code == 200
            create_after_lower = await support._create_task(
                client, csrf, project_id, "Blocked Lower", column_id=todo
            )
            assert create_after_lower.status_code == 409
            archive_after_lower = await client.post(
                f"/api/v1/tasks/{completed_payload['id']}/archive",
                headers=support._headers(csrf),
                json={"expected_task_version": edit_after_lower.json()["version"]},
            )
            assert archive_after_lower.status_code == 200

    run_async(scenario())


def test_concurrent_last_task_slot_has_single_winner(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_ACTIVE_TASKS_PER_BOARD", "1")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "race-task@example.com")
        async with _client() as first, _client() as second:
            csrf_first = await support._login_client(first, owner.email)
            company_id = await _create_company(first, csrf_first, "Race Tasks")
            project = await support._create_project(first, csrf_first, company_id, "Race Board")
            board = await support._get_board(first, uuid.UUID(project["id"]))
            todo = board["columns"][0]["id"]
            csrf_second = await support._login_client(second, owner.email)
            responses = await asyncio.gather(
                support._create_task(
                    first,
                    csrf_first,
                    uuid.UUID(project["id"]),
                    "Race Task One",
                    column_id=todo,
                ),
                support._create_task(
                    second,
                    csrf_second,
                    uuid.UUID(project["id"]),
                    "Race Task Two",
                    column_id=todo,
                ),
            )
            statuses = sorted(response.status_code for response in responses)
            assert statuses == [201, 409], [response.text for response in responses]
        assert await _count(project_database, Task) == 1

    run_async(scenario())


def test_invitation_quota_counts_only_active_and_allows_revoke_expire_use(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_ACTIVE_INVITATIONS_PER_COMPANY", "2")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "inv-quota@example.com")
        async with _client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await _create_company(client, csrf, "Invitation Quota Co")
            viewer_role = await support._role_by_key(project_database, company_id, "viewer")
            first = await _create_invitation(client, csrf, company_id, viewer_role.id)
            second = await _create_invitation(client, csrf, company_id, viewer_role.id)
            blocked = await _create_invitation_raw(client, csrf, company_id, viewer_role.id)
            assert blocked.status_code == 409
            assert "2 действующих приглашения" in blocked.text
            assert "MAX_ACTIVE_INVITATIONS_PER_COMPANY" not in blocked.text
            assert len(await _invitations(project_database, company_id)) == 2

            rows = await _invitations(project_database, company_id)
            by_hash = {row.token_hash: row for row in rows}

            first_row = by_hash[hashlib.sha256(first.encode()).hexdigest()]
            revoked = await client.post(
                f"/companies/{company_id}/invitations/{first_row.id}/revoke",
                data={"csrf_token": csrf},
            )
            assert revoked.status_code == 303
            after_revoke = await _create_invitation(client, csrf, company_id, viewer_role.id)
            assert after_revoke

            second_row = by_hash[hashlib.sha256(second.encode()).hexdigest()]
            async with support._db_session(project_database) as db:
                expired_row = await db.get(CompanyInvitation, second_row.id)
                assert expired_row is not None
                expired_row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                await db.commit()
            after_expire = await _create_invitation(client, csrf, company_id, viewer_role.id)
            assert after_expire

            # Использование приглашения (приём) разрешено и освобождает действующий слот.
            invitee = await support._create_user(project_database, "invited-quota@example.com")
            async with _client() as invitee_client:
                invitee_csrf = await support._login_client(invitee_client, invitee.email)
                page = await invitee_client.get(f"/invitations/{after_expire}")
                assert page.status_code == 200
                accepted = await invitee_client.post(
                    "/invitations/accept",
                    data={"csrf_token": invitee_csrf, "token": after_expire},
                )
                assert accepted.status_code == 303, accepted.text
            after_use = await _create_invitation(client, csrf, company_id, viewer_role.id)
            assert after_use
            active = [
                row
                for row in await _invitations(project_database, company_id)
                if row.used_at is None
                and row.revoked_at is None
                and row.expires_at > datetime.now(UTC)
            ]
            assert len(active) == 2

    run_async(scenario())


def test_invitation_rate_limit_per_user_retry_after_and_other_user_unaffected(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("INVITATION_RATE_LIMIT_ATTEMPTS", "2")
    monkeypatch.setenv("INVITATION_RATE_LIMIT_WINDOW_SECONDS", "600")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "inv-rate-owner@example.com")
        admin = await support._create_user(project_database, "inv-rate-admin@example.com")
        async with _client() as owner_client, _client() as admin_client:
            owner_csrf = await support._login_client(owner_client, owner.email)
            company_id = await _create_company(owner_client, owner_csrf, "Invite Rate Co")
            viewer_role = await support._role_by_key(project_database, company_id, "viewer")
            admin_role = await support._role_by_key(project_database, company_id, "admin")
            async with support._db_session(project_database) as db:
                db.add(
                    CompanyMember(
                        company_id=company_id,
                        user_id=admin.id,
                        role_id=admin_role.id,
                        joined_at=datetime.now(UTC),
                    )
                )
                await db.commit()
            admin_csrf = await support._login_client(admin_client, admin.email)

            # Неудачная попытка тоже учитывается в лимите пользователя.
            invalid = await _create_invitation_raw(
                owner_client, owner_csrf, company_id, uuid.uuid4()
            )
            assert invalid.status_code == 404
            created = await _create_invitation_raw(
                owner_client, owner_csrf, company_id, viewer_role.id
            )
            assert created.status_code == 303
            blocked = await _create_invitation_raw(
                owner_client, owner_csrf, company_id, viewer_role.id
            )
            assert blocked.status_code == 429
            assert "Слишком много попыток создания приглашений" in blocked.text
            assert "INVITATION_RATE_LIMIT" not in blocked.text
            retry_after = int(blocked.headers["Retry-After"])
            assert 1 <= retry_after <= 600
            assert len(await _invitations(project_database, company_id)) == 1

            # Лимит привязан к пользователю: другой приглашающий не заблокирован.
            other_created = await _create_invitation_raw(
                admin_client, admin_csrf, company_id, viewer_role.id
            )
            assert other_created.status_code == 303
            assert len(await _invitations(project_database, company_id)) == 2

    run_async(scenario())


def test_concurrent_last_invitation_slot_has_single_winner(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_ACTIVE_INVITATIONS_PER_COMPANY", "1")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "race-invite@example.com")
        async with _client() as first, _client() as second:
            csrf_first = await support._login_client(first, owner.email)
            company_id = await _create_company(first, csrf_first, "Race Invitations")
            viewer_role = await support._role_by_key(project_database, company_id, "viewer")
            csrf_second = await support._login_client(second, owner.email)
            responses = await asyncio.gather(
                _create_invitation_raw(first, csrf_first, company_id, viewer_role.id),
                _create_invitation_raw(second, csrf_second, company_id, viewer_role.id),
            )
            statuses = sorted(response.status_code for response in responses)
            assert statuses == [303, 409], [response.text for response in responses]
        assert len(await _invitations(project_database, company_id)) == 1

    run_async(scenario())
