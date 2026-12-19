import uuid
from datetime import UTC, datetime

import pytest
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from alembic import command
from app.modules.boards.models import BoardColumn
from app.modules.tasks.models import Task
from tests import project_support as support
from tests.db_guard import reset_test_database_schema


def test_e04_migration_downgrade_and_upgrade(
    test_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    run_async(reset_test_database_schema(test_database_url))
    config = Config(str(support.ALEMBIC_INI))
    e03_tables = {
        "alembic_version",
        "users",
        "user_sessions",
        "companies",
        "company_members",
        "company_roles",
        "company_role_permissions",
        "company_invitations",
    }
    e04_tables = {
        "projects",
        "project_members",
        "boards",
        "board_columns",
        "tasks",
        "task_events",
    }
    command.upgrade(config, "head")
    tables = run_async(support._table_names(test_database_url))
    assert e03_tables <= tables
    assert e04_tables <= tables
    command.check(config)

    command.downgrade(config, "c17ba3cdce12")
    tables = run_async(support._table_names(test_database_url))
    assert e03_tables <= tables
    assert e04_tables <= tables
    command.upgrade(config, "head")
    tables = run_async(support._table_names(test_database_url))
    assert e04_tables <= tables
    command.check(config)

    command.downgrade(config, "d91105109334")
    tables = run_async(support._table_names(test_database_url))
    assert e03_tables <= tables
    assert not (e04_tables & tables)

    command.upgrade(config, "head")
    tables = run_async(support._table_names(test_database_url))
    assert e04_tables <= tables
    command.check(config)


def test_e04_database_constraints(project_database: str, run_async) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "constraints@example.com")
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Ограничения БД")
            project_one = await support._create_project(client, csrf, company_id, "Первый БД")
            project_two = await support._create_project(client, csrf, company_id, "Второй БД")
            board_one = await support._board_by_project(
                project_database, uuid.UUID(project_one["id"])
            )
            board_two = await support._board_by_project(
                project_database, uuid.UUID(project_two["id"])
            )
            columns_one = await support._columns(project_database, board_one.id)
            now = datetime.now(UTC)

            def task_values(**overrides):
                values = {
                    "id": uuid.uuid4(),
                    "board_id": board_one.id,
                    "column_id": columns_one[0].id,
                    "title": "Задача БД",
                    "description": None,
                    "creator_id": owner.id,
                    "assignee_member_id": None,
                    "priority": "normal",
                    "due_date": None,
                    "position": 0,
                    "version": 1,
                    "created_at": now,
                    "updated_at": now,
                    "completed_at": None,
                    "archived_at": None,
                }
                values.update(overrides)
                return values

            async with support._db_session(project_database) as db:
                db.add(Task(**task_values()))
                await db.commit()

            with pytest.raises(IntegrityError, match="uq_tasks_column_position_active"):
                async with support._db_session(project_database) as db:
                    db.add(Task(**task_values()))
                    await db.commit()

            async with support._db_session(project_database) as db:
                db.add(Task(**task_values(archived_at=now)))
                await db.commit()

            with pytest.raises(IntegrityError, match="ck_tasks_title_not_blank"):
                async with support._db_session(project_database) as db:
                    db.add(Task(**task_values(position=1, title="   ")))
                    await db.commit()

            with pytest.raises(IntegrityError, match="fk_tasks_column_board"):
                async with support._db_session(project_database) as db:
                    db.add(
                        Task(
                            **task_values(
                                board_id=board_two.id,
                                column_id=columns_one[0].id,
                                position=2,
                            )
                        )
                    )
                    await db.commit()

            with pytest.raises(IntegrityError, match="uq_board_columns_board_position"):
                async with support._db_session(project_database) as db:
                    db.add(
                        BoardColumn(
                            board_id=board_one.id,
                            name="Дубль",
                            position=0,
                            is_completed=False,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    await db.commit()

            async with support._db_session(project_database) as db:
                tasks = list(
                    (await db.execute(select(Task).where(Task.column_id == columns_one[0].id)))
                    .scalars()
                    .all()
                )
                assert len(tasks) == 2
                assert {task.position for task in tasks} == {0}
            assert board_one.id != board_two.id

    run_async(scenario())
