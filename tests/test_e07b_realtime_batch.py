import uuid
from contextlib import AsyncExitStack

from sqlalchemy import delete, event
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_session_token
from app.db.session import get_engine, get_session_factory
from app.modules.auth.models import UserSession
from app.modules.companies.models import CompanyMember
from app.modules.companies.permissions import (
    ALL_PERMISSIONS,
    STANDARD_ROLE_PERMISSIONS,
)
from app.modules.projects.models import ProjectMember
from app.modules.realtime.access import (
    RealtimeAccessError,
    RealtimeAuthError,
    RealtimeConnectionContext,
    load_connection_context,
    load_connection_contexts,
)
from app.modules.realtime.manager import ConnectionState, RealtimeManager
from tests import project_support as support


def _raw_session_hash(client) -> str:
    raw = client.cookies.get("brighttodo_session")
    assert raw
    return hash_session_token(raw)


async def _context_single(
    db: AsyncSession,
    token_hash: str,
    project_id: uuid.UUID,
) -> RealtimeConnectionContext | Exception:
    try:
        return await load_connection_context(
            db,
            project_id=project_id,
            session_token_hash=token_hash,
        )
    except (RealtimeAuthError, RealtimeAccessError) as exc:
        return exc


def test_batch_connection_contexts_match_single_and_revalidation_is_bounded(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        suffix = uuid.uuid4().hex[:8]
        owner = await support._create_user(project_database, f"batch-owner-{suffix}@example.com")
        outsider = await support._create_user(
            project_database, f"batch-outsider-{suffix}@example.com"
        )
        async with AsyncExitStack() as stack:
            owner_client = await stack.enter_async_context(support._client())
            owner_csrf = await support._login_client(owner_client, owner.email)
            company_id = await support._create_company(owner_client, owner_csrf, "Batch company")
            manager, _manager_member = await support._add_company_member(
                project_database, company_id, f"batch-manager-{suffix}@example.com", "manager"
            )
            employee, employee_member = await support._add_company_member(
                project_database, company_id, f"batch-employee-{suffix}@example.com", "employee"
            )
            viewer, _viewer_member = await support._add_company_member(
                project_database, company_id, f"batch-viewer-{suffix}@example.com", "viewer"
            )
            expired_user, _expired_member = await support._add_company_member(
                project_database, company_id, f"batch-expired-{suffix}@example.com", "viewer"
            )
            clients = {}
            for key, email in (
                ("manager", manager.email),
                ("employee", employee.email),
                ("viewer", viewer.email),
                ("outsider", outsider.email),
                ("expired", expired_user.email),
            ):
                client = await stack.enter_async_context(support._client())
                await support._login_client(client, email)
                clients[key] = client

            open_projects = []
            for index in range(8):
                project = await support._create_project(
                    owner_client,
                    owner_csrf,
                    company_id,
                    f"Batch open {suffix} {index}",
                )
                open_projects.append(uuid.UUID(project["id"]))
            private_project = await support._create_project(
                owner_client,
                owner_csrf,
                company_id,
                f"Batch private {suffix}",
                visibility="private",
            )
            private_project_id = uuid.UUID(private_project["id"])
            added = await owner_client.post(
                f"/api/v1/projects/{private_project_id}/members",
                headers=support._headers(owner_csrf),
                json={"company_member_id": str(employee_member.id)},
            )
            assert added.status_code == 201, added.text

            async with support._db_session(project_database) as db:
                await db.execute(delete(UserSession).where(UserSession.user_id == expired_user.id))
                await db.commit()

            hashes = {key: _raw_session_hash(client) for key, client in clients.items()}
            hashes["owner"] = _raw_session_hash(owner_client)
            open_id = open_projects[0]
            keys = [
                (hashes["owner"], open_id),
                (hashes["manager"], open_id),
                (hashes["employee"], open_id),
                (hashes["viewer"], open_id),
                (hashes["employee"], private_project_id),
                (hashes["manager"], private_project_id),
                (hashes["owner"], private_project_id),
                (hashes["viewer"], private_project_id),
                (hashes["outsider"], open_id),
                (hashes["expired"], open_id),
            ]

            statements: list[str] = []
            counting = False

            def before_cursor_execute(conn, cursor, statement, *args) -> None:
                if counting:
                    statements.append(statement)

            sync_engine = get_engine().sync_engine
            event.listen(sync_engine, "before_cursor_execute", before_cursor_execute)
            try:
                async with get_session_factory()() as db:
                    single: dict[tuple[str, uuid.UUID], object] = {}
                    for token_hash, project_id in keys:
                        single[(token_hash, project_id)] = await _context_single(
                            db, token_hash, project_id
                        )
                    batch = await load_connection_contexts(db, keys)
                    assert set(batch) == set(keys)
                    for key in keys:
                        expected = single[key]
                        actual = batch[key]
                        if isinstance(expected, Exception):
                            assert type(actual) is type(expected), (key, expected, actual)
                        else:
                            assert actual == expected, key

                    assert isinstance(batch[(hashes["owner"], open_id)], RealtimeConnectionContext)
                    assert isinstance(
                        batch[(hashes["employee"], open_id)], RealtimeConnectionContext
                    )
                    assert isinstance(batch[(hashes["viewer"], open_id)], RealtimeConnectionContext)
                    private_employee = batch[(hashes["employee"], private_project_id)]
                    assert isinstance(private_employee, RealtimeConnectionContext)
                    assert private_employee.signature[-1] is True
                    assert isinstance(
                        batch[(hashes["manager"], private_project_id)], RealtimeAccessError
                    )
                    assert isinstance(
                        batch[(hashes["viewer"], private_project_id)], RealtimeAccessError
                    )
                    assert isinstance(batch[(hashes["outsider"], open_id)], RealtimeAccessError)
                    assert isinstance(batch[(hashes["expired"], open_id)], RealtimeAuthError)

                    # Число SQL-запросов пакетной проверки не зависит от числа соединений.
                    statements.clear()
                    counting = True
                    small = await load_connection_contexts(
                        db,
                        [(hashes["owner"], project_id) for project_id in open_projects[:2]],
                    )
                    counting = False
                    queries_small = len(statements)
                    assert len(small) == 2
                    statements.clear()
                    counting = True
                    large = await load_connection_contexts(
                        db,
                        [(hashes["owner"], project_id) for project_id in open_projects],
                    )
                    counting = False
                    assert len(large) == len(open_projects)
                    assert queries_small == len(statements)
                    assert len(statements) <= 7, statements
                    duplicate_result = await load_connection_contexts(
                        db,
                        [(hashes["owner"], open_id), (hashes["owner"], open_id)],
                    )
                    assert set(duplicate_result) == {(hashes["owner"], open_id)}
                    assert await load_connection_contexts(db, []) == {}

                    valid_manager = batch[(hashes["manager"], open_id)]
                    valid_employee = batch[(hashes["employee"], open_id)]
                    valid_viewer = batch[(hashes["viewer"], open_id)]
                    assert isinstance(valid_manager, RealtimeConnectionContext)
                    assert isinstance(valid_employee, RealtimeConnectionContext)
                    assert isinstance(valid_viewer, RealtimeConnectionContext)

                    def make_connection(
                        context: RealtimeConnectionContext,
                        *,
                        token_hash: str,
                        signature: tuple[object, ...] | None = None,
                    ) -> ConnectionState:
                        return ConnectionState(
                            websocket=object(),
                            board_id=context.board_id,
                            project_id=context.project_id,
                            company_id=context.company_id,
                            user_id=context.user_id,
                            session_token_hash=token_hash,
                            signature=signature if signature is not None else context.signature,
                        )

                    manager_conn = make_connection(valid_manager, token_hash=hashes["manager"])
                    employee_conn = make_connection(valid_employee, token_hash=hashes["employee"])
                    viewer_conn = make_connection(
                        valid_viewer,
                        token_hash=hashes["viewer"],
                        signature=("stale",),
                    )
                    expired_conn = ConnectionState(
                        websocket=object(),
                        board_id=valid_manager.board_id,
                        project_id=open_id,
                        company_id=company_id,
                        user_id=expired_user.id,
                        session_token_hash=hashes["expired"],
                        signature=valid_manager.signature,
                    )
                    manager_service = RealtimeManager()
                    statements.clear()
                    counting = True
                    await manager_service.revalidate_connections(
                        [manager_conn, employee_conn, viewer_conn, expired_conn]
                    )
                    counting = False
                    assert len(statements) <= 7, len(statements)
                    assert manager_conn.close_code is None
                    assert employee_conn.close_code is None
                    assert viewer_conn.close_code is None
                    assert viewer_conn.pending_reasons == {"access_changed"}
                    assert viewer_conn.signature == valid_viewer.signature
                    assert expired_conn.close_code == 4001

                # Отзыв участия в приватном проекте закрывает соединение с 4003.
                async with support._db_session(project_database) as db:
                    await db.execute(
                        delete(ProjectMember).where(
                            ProjectMember.project_id == private_project_id,
                            ProjectMember.company_member_id == employee_member.id,
                        )
                    )
                    await db.commit()
                private_conn = ConnectionState(
                    websocket=object(),
                    board_id=valid_manager.board_id,
                    project_id=private_project_id,
                    company_id=company_id,
                    user_id=employee.id,
                    session_token_hash=hashes["employee"],
                    signature=private_employee.signature,
                )
                second_manager_conn = ConnectionState(
                    websocket=object(),
                    board_id=valid_manager.board_id,
                    project_id=open_id,
                    company_id=company_id,
                    user_id=manager.id,
                    session_token_hash=hashes["manager"],
                    signature=valid_manager.signature,
                )
                second_owner_conn = ConnectionState(
                    websocket=object(),
                    board_id=valid_manager.board_id,
                    project_id=open_id,
                    company_id=company_id,
                    user_id=owner.id,
                    session_token_hash=hashes["owner"],
                    signature=valid_manager.signature,
                )
                await manager_service.revalidate_connections(
                    [private_conn, second_manager_conn, second_owner_conn]
                )
                assert private_conn.close_code == 4003
                assert second_manager_conn.close_code is None
                assert second_owner_conn.close_code is None
            finally:
                event.remove(sync_engine, "before_cursor_execute", before_cursor_execute)

    run_async(scenario())


def test_batch_contexts_mixed_companies_projects_sessions_roles_and_revocation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        suffix = uuid.uuid4().hex[:8]
        owner_a = await support._create_user(
            project_database, f"mixed-owner-a-{suffix}@example.com"
        )
        owner_b = await support._create_user(
            project_database, f"mixed-owner-b-{suffix}@example.com"
        )
        async with AsyncExitStack() as stack:
            clients: dict[str, object] = {}

            async def login_client(key: str, email: str):
                client = await stack.enter_async_context(support._client())
                csrf = await support._login_client(client, email)
                clients[key] = client
                return client, csrf

            owner_a_client, owner_a_csrf = await login_client("owner_a", owner_a.email)
            company_a = await support._create_company(
                owner_a_client, owner_a_csrf, "Mixed Company A"
            )
            owner_b_client, owner_b_csrf = await login_client("owner_b", owner_b.email)
            company_b = await support._create_company(
                owner_b_client, owner_b_csrf, "Mixed Company B"
            )

            manager, manager_member = await support._add_company_member(
                project_database, company_a, f"mixed-manager-{suffix}@example.com", "manager"
            )
            employee_user, _employee_member = await support._add_company_member(
                project_database, company_a, f"mixed-employee-{suffix}@example.com", "employee"
            )
            viewer_user, _viewer_member = await support._add_company_member(
                project_database, company_a, f"mixed-viewer-{suffix}@example.com", "viewer"
            )
            custom_role = await support._create_custom_company_role(
                project_database,
                company_a,
                "Только просмотр задач",
                ["project.view", "task.view"],
            )
            custom_user, _custom_member = await support._add_company_member_with_role(
                project_database,
                company_a,
                f"mixed-custom-{suffix}@example.com",
                custom_role,
            )
            expired_user, _expired_member = await support._add_company_member(
                project_database, company_a, f"mixed-expired-{suffix}@example.com", "viewer"
            )
            removed_user, removed_member = await support._add_company_member(
                project_database, company_a, f"mixed-removed-{suffix}@example.com", "viewer"
            )

            open_a1 = uuid.UUID(
                (
                    await support._create_project(
                        owner_a_client, owner_a_csrf, company_a, f"Mixed A1 {suffix}"
                    )
                )["id"]
            )
            open_a2 = uuid.UUID(
                (
                    await support._create_project(
                        owner_a_client, owner_a_csrf, company_a, f"Mixed A2 {suffix}"
                    )
                )["id"]
            )
            private_a = uuid.UUID(
                (
                    await support._create_project(
                        owner_a_client,
                        owner_a_csrf,
                        company_a,
                        f"Mixed AP {suffix}",
                        visibility="private",
                    )
                )["id"]
            )
            added = await owner_a_client.post(
                f"/api/v1/projects/{private_a}/members",
                headers=support._headers(owner_a_csrf),
                json={"company_member_id": str(manager_member.id)},
            )
            assert added.status_code == 201, added.text
            open_b1 = uuid.UUID(
                (
                    await support._create_project(
                        owner_b_client, owner_b_csrf, company_b, f"Mixed B1 {suffix}"
                    )
                )["id"]
            )
            private_b2 = uuid.UUID(
                (
                    await support._create_project(
                        owner_b_client,
                        owner_b_csrf,
                        company_b,
                        f"Mixed B2 {suffix}",
                        visibility="private",
                    )
                )["id"]
            )

            manager_client_one, _ = await login_client("manager1", manager.email)
            await login_client("manager2", manager.email)
            await login_client("employee", employee_user.email)
            viewer_client, _ = await login_client("viewer", viewer_user.email)
            await login_client("viewer_revoked", viewer_user.email)
            await login_client("custom", custom_user.email)
            await login_client("expired", expired_user.email)
            await login_client("removed", removed_user.email)
            # Второй вход в тот же аккаунт создаёт отдельную сессию.
            assert manager_client_one is not None and viewer_client is not None

            hashes = {key: _raw_session_hash(client) for key, client in clients.items()}
            async with support._db_session(project_database) as db:
                await db.execute(delete(UserSession).where(UserSession.user_id == expired_user.id))
                await db.execute(
                    delete(UserSession).where(UserSession.token_hash == hashes["viewer_revoked"])
                )
                await db.execute(
                    delete(ProjectMember).where(
                        ProjectMember.company_member_id == removed_member.id
                    )
                )
                await db.execute(delete(CompanyMember).where(CompanyMember.id == removed_member.id))
                await db.commit()

            keys = [
                (hashes["owner_a"], open_a1),
                (hashes["owner_a"], open_a2),
                (hashes["owner_a"], private_a),
                (hashes["owner_a"], open_b1),
                (hashes["owner_a"], private_b2),
                (hashes["owner_b"], open_b1),
                (hashes["owner_b"], private_b2),
                (hashes["owner_b"], open_a1),
                (hashes["manager1"], open_a1),
                (hashes["manager1"], open_a2),
                (hashes["manager1"], private_a),
                (hashes["manager1"], open_b1),
                (hashes["manager2"], open_a2),
                (hashes["manager2"], private_a),
                (hashes["employee"], open_a1),
                (hashes["employee"], open_a2),
                (hashes["employee"], private_a),
                (hashes["viewer"], open_a1),
                (hashes["viewer"], private_a),
                (hashes["viewer_revoked"], open_a1),
                (hashes["custom"], open_a1),
                (hashes["custom"], open_a2),
                (hashes["custom"], private_a),
                (hashes["expired"], open_a1),
                (hashes["removed"], open_a1),
            ]

            counted_queries = 0
            counting = False

            def before_cursor_execute(conn, cursor, statement, *args) -> None:
                nonlocal counted_queries
                if counting:
                    counted_queries += 1

            sync_engine = get_engine().sync_engine
            event.listen(sync_engine, "before_cursor_execute", before_cursor_execute)
            try:
                async with get_session_factory()() as db:
                    single: dict[tuple[str, uuid.UUID], object] = {}
                    for key in keys:
                        single[key] = await _context_single(db, key[0], key[1])
                    counting = True
                    try:
                        batch = await load_connection_contexts(db, keys)
                    finally:
                        counting = False
                    assert counted_queries <= 7, counted_queries
                    assert set(batch) == set(keys)
                    for key in keys:
                        expected = single[key]
                        actual = batch[key]
                        if isinstance(expected, Exception):
                            assert type(actual) is type(expected), (key, expected, actual)
                        else:
                            assert actual == expected, key

                    def context(key):
                        value = batch[key]
                        assert isinstance(value, RealtimeConnectionContext), (key, value)
                        return value

                    owner_a_a1 = context((hashes["owner_a"], open_a1))
                    owner_a_ap = context((hashes["owner_a"], private_a))
                    manager_a1 = context((hashes["manager1"], open_a1))
                    manager_a2 = context((hashes["manager1"], open_a2))
                    manager_ap = context((hashes["manager1"], private_a))
                    manager2_ap = context((hashes["manager2"], private_a))
                    employee_a1 = context((hashes["employee"], open_a1))
                    viewer_a1 = context((hashes["viewer"], open_a1))
                    custom_a1 = context((hashes["custom"], open_a1))
                    owner_b_b1 = context((hashes["owner_b"], open_b1))
                    owner_b_b2 = context((hashes["owner_b"], private_b2))

                    assert owner_a_a1.member_id != manager_a1.member_id != employee_a1.member_id
                    assert isinstance(batch[(hashes["owner_a"], open_b1)], RealtimeAccessError)
                    assert isinstance(batch[(hashes["owner_b"], open_a1)], RealtimeAccessError)
                    assert isinstance(batch[(hashes["employee"], private_a)], RealtimeAccessError)
                    assert isinstance(batch[(hashes["viewer"], private_a)], RealtimeAccessError)
                    assert isinstance(batch[(hashes["custom"], private_a)], RealtimeAccessError)
                    assert isinstance(batch[(hashes["viewer_revoked"], open_a1)], RealtimeAuthError)
                    assert isinstance(batch[(hashes["expired"], open_a1)], RealtimeAuthError)
                    assert isinstance(batch[(hashes["removed"], open_a1)], RealtimeAccessError)

                    assert owner_a_a1.signature[6] == tuple(sorted(ALL_PERMISSIONS))
                    assert manager_a1.signature[6] == tuple(
                        sorted(STANDARD_ROLE_PERMISSIONS["manager"])
                    )
                    assert employee_a1.signature[6] == tuple(
                        sorted(STANDARD_ROLE_PERMISSIONS["employee"])
                    )
                    assert viewer_a1.signature[6] == tuple(
                        sorted(STANDARD_ROLE_PERMISSIONS["viewer"])
                    )
                    assert custom_a1.signature[6] == tuple(sorted({"project.view", "task.view"}))
                    assert manager_a1.signature[-1] is False
                    assert owner_a_a1.signature[-1] is False
                    assert manager_ap.signature[-1] is True
                    assert owner_a_ap.signature[-1] is False
                    assert owner_b_b2.signature[-1] is False
                    assert manager_a1.project_id == open_a1
                    assert manager_a2.project_id == open_a2
                    assert manager_ap.project_id == private_a
                    assert manager2_ap == manager_ap
                    assert manager_ap.signature != manager_a1.signature
                    assert (
                        len({owner_a_a1.signature, manager_a1.signature, viewer_a1.signature}) == 3
                    )
                    assert manager_a1.user_id != employee_a1.user_id
                    assert viewer_a1.user_id != custom_a1.user_id
                    assert owner_b_b1.user_id != manager_ap.user_id
                    assert owner_b_b1.project_id == open_b1
                    assert owner_a_a1.company_id != owner_b_b1.company_id

                    # Одиночная проверка того же смешанного набора даёт другие классы ошибок
                    # только при несовпадении данных; права не смешиваются между ключами.
                    manager_again = await load_connection_contexts(
                        db,
                        [
                            (hashes["manager1"], open_a1),
                            (hashes["manager2"], private_a),
                            (hashes["viewer"], open_a1),
                            (hashes["removed"], open_a1),
                        ],
                    )
                    assert manager_again[(hashes["manager1"], open_a1)] == manager_a1
                    assert manager_again[(hashes["manager2"], private_a)] == manager_ap
                    assert manager_again[(hashes["viewer"], open_a1)] == viewer_a1
                    assert isinstance(
                        manager_again[(hashes["removed"], open_a1)], RealtimeAccessError
                    )
                    # Дубликаты ключей не увеличивают число SQL-запросов.
                    duplicated = await load_connection_contexts(db, keys + keys)
                    assert set(duplicated) == set(keys)
            finally:
                event.remove(sync_engine, "before_cursor_execute", before_cursor_execute)

    run_async(scenario())
