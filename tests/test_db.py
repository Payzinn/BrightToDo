import asyncio
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import httpx
import pytest
from alembic.config import Config
from fastapi import Depends, FastAPI
from sqlalchemy import String, inspect, select, text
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
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            result = await session.execute(select(User))
            return len(result.scalars().all())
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
    assert set(columns) == {"id", "email", "password_hash", "created_at"}
    assert isinstance(columns["id"]["type"], UUID)
    assert columns["id"]["nullable"] is False
    assert isinstance(columns["email"]["type"], String)
    assert columns["email"]["type"].length == 320
    assert columns["email"]["nullable"] is False
    assert isinstance(columns["password_hash"]["type"], String)
    assert columns["password_hash"]["type"].length == 255
    assert columns["password_hash"]["nullable"] is False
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
