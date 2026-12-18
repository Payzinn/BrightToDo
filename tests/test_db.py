import asyncio
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import httpx
import pytest
from alembic.config import Config
from fastapi import Depends, FastAPI
from sqlalchemy import String, inspect, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from alembic import command
from app.db.session import dispose_engine, get_engine, get_session
from app.modules.users.models import User
from tests.db_guard import reset_test_database_schema

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"


def make_alembic_config() -> Config:
    return Config(str(ALEMBIC_INI))


def run_async(coro):
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(coro)
    return asyncio.run(coro)


async def _select_one(database_url: str) -> int:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("SELECT 1"))
            return result.scalar_one()
    finally:
        await engine.dispose()


@pytest.fixture
def migrated_database(test_database_url: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    run_async(reset_test_database_schema(test_database_url))
    command.upgrade(make_alembic_config(), "head")
    return test_database_url


def test_database_connection(test_database_url: str) -> None:
    assert run_async(_select_one(test_database_url)) == 1


async def _create_and_get_user(
    database_url: str,
) -> tuple[uuid.UUID, str, str, datetime, datetime]:
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            user = User(email="  User@Example.COM  ", password_hash="hash-value")
            session.add(user)
            await session.commit()
            user_id = user.id
            original_created_at = user.created_at

        async with session_factory() as session:
            stored = await session.get(User, user_id)
            assert stored is not None
            return (
                stored.id,
                stored.email,
                stored.password_hash,
                stored.created_at,
                original_created_at,
            )
    finally:
        await engine.dispose()


def test_create_and_get_user(migrated_database: str) -> None:
    user_id, email, password_hash, created_at, original_created_at = run_async(
        _create_and_get_user(migrated_database)
    )

    assert isinstance(user_id, uuid.UUID)
    assert email == "user@example.com"
    assert password_hash == "hash-value"
    assert created_at.tzinfo is not None
    assert created_at == original_created_at
    assert created_at.astimezone(UTC).utcoffset().total_seconds() == 0


async def _insert_duplicate_email(database_url: str, variant: str) -> None:
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            session.add(User(email="duplicate@example.com", password_hash="hash-1"))
            await session.commit()

        async with session_factory() as session:
            session.add(User(email=variant, password_hash="hash-2"))
            await session.commit()
    finally:
        await engine.dispose()


async def _count_users(database_url: str) -> int:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("SELECT count(*) FROM users"))
            return int(result.scalar_one())
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "variant",
    [
        "duplicate@example.com",
        " DUPLICATE@Example.com ",
        "Duplicate@Example.COM",
        "\tduplicate@EXAMPLE.com\n",
    ],
)
def test_duplicate_email_rejected(migrated_database: str, variant: str) -> None:
    with pytest.raises(IntegrityError, match="uq_users_email"):
        run_async(_insert_duplicate_email(migrated_database, variant))

    assert run_async(_count_users(migrated_database)) == 1


async def _insert_then_fail(database_url: str) -> None:
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            async with session.begin():
                session.add(User(email="rollback@example.com", password_hash="hash-value"))
                await session.flush()
                raise RuntimeError("rollback-test-error")
    finally:
        await engine.dispose()


def test_transaction_rollback_on_error(migrated_database: str) -> None:
    with pytest.raises(RuntimeError, match="rollback-test-error"):
        run_async(_insert_then_fail(migrated_database))

    assert run_async(_count_users(migrated_database)) == 0


async def _check_fastapi_session_dependency() -> None:
    await dispose_engine()
    test_app = FastAPI()

    @test_app.get("/db-check")
    async def db_check(
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> dict[str, int]:
        result = await session.execute(text("SELECT 1"))
        return {"value": result.scalar_one()}

    transport = httpx.ASGITransport(app=test_app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/db-check")

        assert response.status_code == 200
        assert response.json() == {"value": 1}
        assert get_engine().pool.checkedout() == 0
    finally:
        await dispose_engine()


def test_get_session_dependency_and_resource_cleanup(
    migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated_database)

    run_async(_check_fastapi_session_dependency())


async def _inspect_schema(database_url: str) -> dict[str, object]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect_schema_sync)
    finally:
        await engine.dispose()


def _inspect_schema_sync(connection) -> dict[str, object]:
    inspector = inspect(connection)
    return {
        "tables": inspector.get_table_names(),
        "columns": {column["name"]: column for column in inspector.get_columns("users")},
        "primary_key": inspector.get_pk_constraint("users"),
        "unique_constraints": inspector.get_unique_constraints("users"),
    }


async def _users_table_exists(database_url: str) -> bool:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(
                lambda sync_connection: inspect(sync_connection).has_table("users")
            )
    finally:
        await engine.dispose()


def test_migration_upgrade_creates_users_table(
    test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    run_async(reset_test_database_schema(test_database_url))
    command.upgrade(make_alembic_config(), "head")

    schema = run_async(_inspect_schema(test_database_url))
    tables = schema["tables"]
    columns = schema["columns"]
    primary_key = schema["primary_key"]
    unique_constraints = schema["unique_constraints"]

    assert isinstance(tables, list)
    assert {"alembic_version", "users"}.issubset(tables)
    assert set(columns) == {"id", "email", "password_hash", "display_name", "created_at"}
    assert isinstance(columns["id"]["type"], UUID)
    assert columns["id"]["nullable"] is False
    assert isinstance(columns["email"]["type"], String)
    assert columns["email"]["type"].length == 320
    assert columns["email"]["nullable"] is False
    assert isinstance(columns["password_hash"]["type"], String)
    assert columns["password_hash"]["type"].length == 255
    assert columns["password_hash"]["nullable"] is False
    assert isinstance(columns["display_name"]["type"], String)
    assert columns["display_name"]["type"].length == 50
    assert columns["display_name"]["nullable"] is True
    assert columns["created_at"]["type"].timezone is True
    assert columns["created_at"]["nullable"] is False
    assert primary_key["constrained_columns"] == ["id"]
    assert any(
        constraint["name"] == "uq_users_email" and constraint["column_names"] == ["email"]
        for constraint in unique_constraints
    )


async def _inspect_user_sessions_schema(database_url: str) -> dict[str, object]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect_user_sessions_schema_sync)
    finally:
        await engine.dispose()


def _inspect_user_sessions_schema_sync(connection) -> dict[str, object]:
    inspector = inspect(connection)
    return {
        "tables": inspector.get_table_names(),
        "columns": {column["name"]: column for column in inspector.get_columns("user_sessions")},
        "primary_key": inspector.get_pk_constraint("user_sessions"),
        "unique_constraints": inspector.get_unique_constraints("user_sessions"),
        "foreign_keys": inspector.get_foreign_keys("user_sessions"),
        "indexes": inspector.get_indexes("user_sessions"),
    }


def test_user_sessions_migration_schema(migrated_database: str) -> None:
    schema = run_async(_inspect_user_sessions_schema(migrated_database))
    tables = schema["tables"]
    columns = schema["columns"]
    primary_key = schema["primary_key"]
    unique_constraints = schema["unique_constraints"]
    foreign_keys = schema["foreign_keys"]
    indexes = schema["indexes"]

    assert isinstance(tables, list)
    assert "user_sessions" in tables
    assert isinstance(columns, dict)
    assert set(columns) == {"id", "user_id", "token_hash", "created_at", "expires_at"}
    assert isinstance(columns["id"]["type"], UUID)
    assert columns["id"]["nullable"] is False
    assert isinstance(columns["user_id"]["type"], UUID)
    assert columns["user_id"]["nullable"] is False
    assert isinstance(columns["token_hash"]["type"], String)
    assert columns["token_hash"]["type"].length == 64
    assert columns["token_hash"]["nullable"] is False
    assert columns["created_at"]["type"].timezone is True
    assert columns["created_at"]["nullable"] is False
    assert columns["expires_at"]["type"].timezone is True
    assert columns["expires_at"]["nullable"] is False
    assert primary_key["constrained_columns"] == ["id"]
    assert any(
        constraint["name"] == "uq_user_sessions_token_hash"
        and constraint["column_names"] == ["token_hash"]
        for constraint in unique_constraints
    )
    assert isinstance(foreign_keys, list)
    assert len(foreign_keys) == 1
    foreign_key = foreign_keys[0]
    assert foreign_key["constrained_columns"] == ["user_id"]
    assert foreign_key["referred_table"] == "users"
    assert foreign_key["referred_columns"] == ["id"]
    assert foreign_key["options"].get("ondelete") == "CASCADE"
    assert isinstance(indexes, list)
    index_columns = {index["name"]: index["column_names"] for index in indexes}
    assert index_columns["ix_user_sessions_user_id"] == ["user_id"]
    assert index_columns["ix_user_sessions_expires_at"] == ["expires_at"]


async def _table_exists(database_url: str, table_name: str) -> bool:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(
                lambda sync_connection: inspect(sync_connection).has_table(table_name)
            )
    finally:
        await engine.dispose()


def test_user_sessions_downgrade_preserves_users(
    test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    run_async(reset_test_database_schema(test_database_url))
    config = make_alembic_config()
    command.upgrade(config, "head")
    created = run_async(_create_and_get_user(test_database_url))
    assert created[1] == "user@example.com"

    command.downgrade(config, "408b22f0251c")
    assert run_async(_table_exists(test_database_url, "user_sessions")) is False
    assert run_async(_table_exists(test_database_url, "users")) is True
    assert run_async(_count_users(test_database_url)) == 1

    command.upgrade(config, "head")
    assert run_async(_table_exists(test_database_url, "user_sessions")) is True
    assert run_async(_count_users(test_database_url)) == 1


def test_migration_downgrade_and_upgrade(
    test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    run_async(reset_test_database_schema(test_database_url))
    config = make_alembic_config()

    command.upgrade(config, "head")
    assert run_async(_users_table_exists(test_database_url)) is True

    command.downgrade(config, "base")
    assert run_async(_users_table_exists(test_database_url)) is False

    command.upgrade(config, "head")
    assert run_async(_users_table_exists(test_database_url)) is True


async def _count_sessions(database_url: str) -> int:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("SELECT count(*) FROM user_sessions"))
            return int(result.scalar_one())
    finally:
        await engine.dispose()


async def _has_display_name_column(database_url: str) -> bool:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'users' "
                    "AND column_name = 'display_name'"
                )
            )
            return int(result.scalar_one()) == 1
    finally:
        await engine.dispose()


async def _insert_session(database_url: str, user_id: uuid.UUID) -> None:
    from app.core.security import hash_session_token
    from app.modules.auth.models import UserSession

    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            now = datetime.now(UTC)
            session.add(
                UserSession(
                    user_id=user_id,
                    token_hash=hash_session_token("migration-session-token"),
                    created_at=now,
                    expires_at=now + timedelta(days=7),
                )
            )
            await session.commit()
    finally:
        await engine.dispose()


async def _insert_legacy_user(database_url: str) -> uuid.UUID:
    user_id = uuid.uuid4()
    engine = create_async_engine(database_url)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO users (id, email, password_hash, created_at) "
                    "VALUES (:id, :email, :password_hash, :created_at)"
                ),
                {
                    "id": user_id,
                    "email": "legacy@example.com",
                    "password_hash": "legacy-hash",
                    "created_at": datetime.now(UTC),
                },
            )
    finally:
        await engine.dispose()
    return user_id


def test_e03_migration_preserves_users_and_sessions(
    test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    run_async(reset_test_database_schema(test_database_url))
    config = make_alembic_config()
    command.upgrade(config, "b6dc8b62e6ae")
    user_id = run_async(_insert_legacy_user(test_database_url))
    run_async(_insert_session(test_database_url, user_id))
    assert run_async(_table_exists(test_database_url, "companies")) is False
    assert run_async(_count_users(test_database_url)) == 1
    assert run_async(_count_sessions(test_database_url)) == 1
    assert run_async(_has_display_name_column(test_database_url)) is False

    command.upgrade(config, "head")
    assert run_async(_table_exists(test_database_url, "companies")) is True
    assert run_async(_table_exists(test_database_url, "company_members")) is True
    assert run_async(_table_exists(test_database_url, "company_roles")) is True
    assert run_async(_table_exists(test_database_url, "company_role_permissions")) is True
    assert run_async(_table_exists(test_database_url, "company_invitations")) is True
    assert run_async(_has_display_name_column(test_database_url)) is True
    assert run_async(_count_users(test_database_url)) == 1
    assert run_async(_count_sessions(test_database_url)) == 1

    command.downgrade(config, "b6dc8b62e6ae")
    assert run_async(_table_exists(test_database_url, "companies")) is False
    assert run_async(_table_exists(test_database_url, "company_members")) is False
    assert run_async(_table_exists(test_database_url, "company_roles")) is False
    assert run_async(_table_exists(test_database_url, "company_role_permissions")) is False
    assert run_async(_table_exists(test_database_url, "company_invitations")) is False
    assert run_async(_has_display_name_column(test_database_url)) is False
    assert run_async(_count_users(test_database_url)) == 1
    assert run_async(_count_sessions(test_database_url)) == 1

    command.upgrade(config, "head")
    assert run_async(_table_exists(test_database_url, "companies")) is True
    assert run_async(_has_display_name_column(test_database_url)) is True
    assert run_async(_count_users(test_database_url)) == 1
    assert run_async(_count_sessions(test_database_url)) == 1


async def _inspect_e03_tables(database_url: str) -> dict[str, object]:
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(_inspect_e03_tables_sync)
    finally:
        await engine.dispose()


def _inspect_e03_tables_sync(connection) -> dict[str, object]:
    inspector = inspect(connection)
    tables = [
        "companies",
        "company_members",
        "company_roles",
        "company_role_permissions",
        "company_invitations",
    ]
    return {
        "table_names": inspector.get_table_names(),
        "columns": {
            table: {column["name"]: column for column in inspector.get_columns(table)}
            for table in tables
        },
        "foreign_keys": {table: inspector.get_foreign_keys(table) for table in tables},
        "unique_constraints": {table: inspector.get_unique_constraints(table) for table in tables},
        "primary_keys": {table: inspector.get_pk_constraint(table) for table in tables},
        "indexes": {table: inspector.get_indexes(table) for table in tables},
    }


def test_e03_migration_schema(migrated_database: str) -> None:
    schema = run_async(_inspect_e03_tables(migrated_database))
    table_names = schema["table_names"]
    columns = schema["columns"]
    foreign_keys = schema["foreign_keys"]
    unique_constraints = schema["unique_constraints"]
    primary_keys = schema["primary_keys"]
    indexes = schema["indexes"]

    assert isinstance(table_names, list)
    expected_tables = {
        "companies",
        "company_members",
        "company_roles",
        "company_role_permissions",
        "company_invitations",
    }
    assert expected_tables.issubset(table_names)
    assert set(columns["companies"]) == {
        "id",
        "name",
        "description",
        "owner_id",
        "created_at",
        "updated_at",
    }
    assert isinstance(columns["companies"]["id"]["type"], UUID)
    assert columns["companies"]["description"]["nullable"] is True
    assert columns["companies"]["name"]["type"].length == 100
    assert columns["companies"]["description"]["type"].length == 500
    assert columns["companies"]["created_at"]["type"].timezone is True
    assert columns["companies"]["updated_at"]["type"].timezone is True

    assert set(columns["company_members"]) == {
        "id",
        "company_id",
        "user_id",
        "role_id",
        "joined_at",
    }
    assert set(columns["company_roles"]) == {
        "id",
        "company_id",
        "name",
        "system_key",
        "created_at",
    }
    assert columns["company_roles"]["system_key"]["nullable"] is True
    assert set(columns["company_role_permissions"]) == {"role_id", "permission"}
    assert primary_keys["company_role_permissions"]["constrained_columns"] == [
        "role_id",
        "permission",
    ]
    assert set(columns["company_invitations"]) == {
        "id",
        "company_id",
        "created_by",
        "role_id",
        "token_hash",
        "created_at",
        "expires_at",
        "used_at",
        "revoked_at",
        "accepted_by",
    }
    assert columns["company_invitations"]["used_at"]["nullable"] is True
    assert columns["company_invitations"]["revoked_at"]["nullable"] is True
    assert columns["company_invitations"]["accepted_by"]["nullable"] is True
    assert columns["company_invitations"]["token_hash"]["type"].length == 64

    member_unique = unique_constraints["company_members"]
    assert any(
        constraint["column_names"] == ["company_id", "user_id"] for constraint in member_unique
    )
    invitation_unique = unique_constraints["company_invitations"]
    assert any(
        constraint["name"] == "uq_company_invitations_token_hash"
        and constraint["column_names"] == ["token_hash"]
        for constraint in invitation_unique
    )
    role_unique = unique_constraints["company_roles"]
    assert any(
        constraint["column_names"] == ["company_id", "system_key"] for constraint in role_unique
    )
    assert any(constraint["column_names"] == ["id", "company_id"] for constraint in role_unique)

    member_fks = foreign_keys["company_members"]
    assert any(
        fk["constrained_columns"] == ["role_id", "company_id"]
        and fk["referred_table"] == "company_roles"
        and fk["referred_columns"] == ["id", "company_id"]
        for fk in member_fks
    )
    invitation_fks = foreign_keys["company_invitations"]
    assert any(
        fk["constrained_columns"] == ["role_id", "company_id"]
        and fk["referred_table"] == "company_roles"
        and fk["referred_columns"] == ["id", "company_id"]
        for fk in invitation_fks
    )
    companies_fks = foreign_keys["companies"]
    assert any(
        fk["name"] == "fk_companies_owner_membership"
        and fk["constrained_columns"] == ["id", "owner_id"]
        and fk["referred_table"] == "company_members"
        for fk in companies_fks
    )
    role_index_names = {index["name"] for index in indexes["company_roles"]}
    assert "uq_company_roles_company_name_lower" in role_index_names
    member_index_names = {index["name"] for index in indexes["company_members"]}
    assert {
        "ix_company_members_user_id",
        "ix_company_members_role_id",
    }.issubset(member_index_names)
    invitation_index_names = {index["name"] for index in indexes["company_invitations"]}
    assert {
        "ix_company_invitations_company_id_created_at",
        "ix_company_invitations_role_id",
    }.issubset(invitation_index_names)
