import re
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta
from html import unescape

from sqlalchemy import delete, event, select

from app.db.session import get_engine
from app.modules.boards.models import BoardColumn
from app.modules.companies.models import (
    CompanyMember,
    CompanyRolePermission,
)
from app.modules.dashboard.service import (
    DASHBOARD_PAGE_SIZE,
    format_dashboard_date,
    load_dashboard_data,
    normalize_dashboard_filter,
    parse_dashboard_page,
    week_bounds,
)
from app.modules.projects.models import Project
from app.modules.tasks.models import Task
from app.modules.users.models import User
from tests import project_support as support

TASK_LINK_RE = re.compile(r'<a class="dashboard-task-link" href="/tasks/[^"]+">(.*?)</a>')
PROJECT_CATALOG_RE = re.compile(r"<template data-project-catalog>(.*?)</template>", re.DOTALL)
PROFILE_DIALOG_RE = re.compile(r'<dialog[^>]*id="profile"[^>]*>')


def _task_titles(html: str) -> list[str]:
    return [unescape(value) for value in TASK_LINK_RE.findall(html)]


def _stat_value(html: str, label: str) -> int:
    pattern = (
        r'<span class="dashboard-stat-value">(\d+)</span>\s*'
        rf'<span class="dashboard-stat-label">{re.escape(label)}</span>'
    )
    match = re.search(pattern, html)
    assert match is not None, f"stat {label!r} not found"
    return int(match.group(1))


def _profile_dialog_open(html: str) -> bool:
    match = PROFILE_DIALOG_RE.search(html)
    assert match is not None
    return re.search(r"\sopen(?=[\s>])", match.group(0)) is not None


def _csrf_from_html(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


@asynccontextmanager
async def _owner_client(
    database_url: str,
    *,
    email: str = "owner@example.com",
    display_name: str = "Владелец Тестов",
):
    user = await support._create_user(database_url, email, display_name=display_name)
    async with support._client() as client:
        csrf = await support._login_client(client, email)
        yield user, client, csrf


async def _member_for(
    database_url: str,
    company_id: uuid.UUID,
    email: str,
) -> CompanyMember:
    async with support._db_session(database_url) as db:
        return (
            await db.execute(
                select(CompanyMember)
                .join(User, User.id == CompanyMember.user_id)
                .where(
                    CompanyMember.company_id == company_id,
                    User.email == email,
                )
            )
        ).scalar_one()


async def _update_task(database_url: str, task_id: uuid.UUID, **values) -> None:
    async with support._db_session(database_url) as db:
        task = await db.get(Task, task_id)
        assert task is not None
        for key, value in values.items():
            setattr(task, key, value)
        await db.commit()


async def _update_project(database_url: str, project_id: uuid.UUID, **values) -> None:
    async with support._db_session(database_url) as db:
        project = await db.get(Project, project_id)
        assert project is not None
        for key, value in values.items():
            setattr(project, key, value)
        await db.commit()


async def _update_column_name(
    database_url: str,
    column_id: uuid.UUID,
    name: str,
) -> None:
    async with support._db_session(database_url) as db:
        column = await db.get(BoardColumn, column_id)
        assert column is not None
        column.name = name
        await db.commit()


async def _delete_role_permission(
    database_url: str,
    role_id: uuid.UUID,
    permission: str,
) -> None:
    async with support._db_session(database_url) as db:
        await db.execute(
            delete(CompanyRolePermission).where(
                CompanyRolePermission.role_id == role_id,
                CompanyRolePermission.permission == permission,
            )
        )
        await db.commit()


async def _add_role_permission(
    database_url: str,
    role_id: uuid.UUID,
    permission: str,
) -> None:
    async with support._db_session(database_url) as db:
        db.add(CompanyRolePermission(role_id=role_id, permission=permission))
        await db.commit()


async def _create_task(
    client,
    csrf: str,
    database_url: str,
    project_id: uuid.UUID,
    title: str,
    *,
    column_id: uuid.UUID | None = None,
    member_id: uuid.UUID | None = None,
    due_date: date | None = None,
    priority: str = "normal",
) -> uuid.UUID:
    board = await support._get_board(client, project_id)
    if column_id is None:
        column_id = uuid.UUID(board["columns"][0]["id"])
    payload: dict[str, object] = {
        "column_id": str(column_id),
        "priority": priority,
        "assignee_member_id": str(member_id) if member_id is not None else None,
    }
    if due_date is not None:
        payload["due_date"] = due_date.isoformat()
    response = await support._create_task(client, csrf, project_id, title, **payload)
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["id"])


def test_dashboard_empty_account_welcome_state(project_database: str, run_async) -> None:
    async def scenario() -> None:
        user = await support._create_user(
            project_database,
            "new-user@example.com",
            display_name="Новый Пользователь",
        )
        async with support._client() as client:
            await support._login_client(client, user.email)
            response = await client.get("/dashboard")
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            html = response.text
            assert "Добро пожаловать в BrightToDo!" in html
            assert "Компаний пока нет" in html
            assert 'href="/companies/new"' in html
            assert "Создать компанию" in html
            assert "data-dashboard-stats" not in html
            assert "dashboard-stat" not in html
            assert "dashboard-tasks" not in html
            assert "dashboard-company-list" not in html
            assert "data-recent-projects" not in html
            assert '<p class="eyebrow">Личный кабинет</p>' not in html
            assert f"Здравствуйте, {user.display_name}!" in html
            assert user.email in html
            assert "dashboard-profile" not in html
            assert _profile_dialog_open(html) is False
            assert 'id="profile"' in html
            assert "password_hash" not in html

            engine = get_engine()
            statements: list[str] = []

            def before_cursor_execute(
                _conn,
                _cursor,
                statement,
                _parameters,
                _context,
                _executemany,
            ) -> None:
                statements.append(statement)

            event.listen(
                engine.sync_engine,
                "before_cursor_execute",
                before_cursor_execute,
            )
            try:
                second = await client.get("/dashboard")
            finally:
                event.remove(
                    engine.sync_engine,
                    "before_cursor_execute",
                    before_cursor_execute,
                )
            assert second.status_code == 200
            assert len(statements) == 2
            joined = " ".join(statements).lower()
            assert "user_sessions" in joined
            assert "companies" in joined

    run_async(scenario())


def test_dashboard_counts_filters_sorting_and_empty_messages(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        today = datetime.now(UTC).date()
        week_start, _week_end = week_bounds(today)
        async with _owner_client(project_database) as (_owner, client, csrf):
            company_id = await support._create_company(client, csrf, "Компания задач")
            owner_member = await _member_for(project_database, company_id, "owner@example.com")
            project = await support._create_project(client, csrf, company_id, "Проект задач")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            done_id = uuid.UUID(board["columns"][3]["id"])
            _, other_member = await support._add_company_member(
                project_database,
                company_id,
                "other@example.com",
                "employee",
                "Другой Участник",
            )

            titles = {
                "overdue_a": "Просрочена давно",
                "overdue_b": "Просрочена вчера",
                "today_normal": "Сегодня обычная",
                "today_urgent": "Сегодня срочная",
                "tomorrow": "Завтра низкий",
                "soon": "Скоро высокий",
                "later": "Позже обычный",
                "stable_a": "Стабильная A",
                "stable_b": "Стабильная B",
                "no_due": "Без срока срочная",
            }
            ids: dict[str, uuid.UUID] = {}
            specs = {
                "overdue_a": (today - timedelta(days=2), "high"),
                "overdue_b": (today - timedelta(days=1), "low"),
                "today_normal": (today, "normal"),
                "today_urgent": (today, "urgent"),
                "tomorrow": (today + timedelta(days=1), "low"),
                "soon": (today + timedelta(days=3), "high"),
                "later": (today + timedelta(days=10), "normal"),
                "stable_a": (today + timedelta(days=5), "normal"),
                "stable_b": (today + timedelta(days=5), "normal"),
                "no_due": (None, "urgent"),
            }
            for key, (due_date, priority) in specs.items():
                ids[key] = await _create_task(
                    client,
                    csrf,
                    project_database,
                    project_id,
                    titles[key],
                    column_id=todo_id,
                    member_id=owner_member.id,
                    due_date=due_date,
                    priority=priority,
                )
            other_task = await _create_task(
                client,
                csrf,
                project_database,
                project_id,
                "Задача другого участника",
                column_id=todo_id,
                member_id=other_member.id,
                due_date=today,
                priority="urgent",
            )
            archived_task = await _create_task(
                client,
                csrf,
                project_database,
                project_id,
                "Архивная задача",
                column_id=todo_id,
                member_id=owner_member.id,
                due_date=today,
            )
            await _update_task(project_database, archived_task, archived_at=datetime.now(UTC))

            recent_completed = await _create_task(
                client,
                csrf,
                project_database,
                project_id,
                "Завершена на неделе",
                column_id=done_id,
                member_id=owner_member.id,
            )
            old_completed = await _create_task(
                client,
                csrf,
                project_database,
                project_id,
                "Завершена давно",
                column_id=done_id,
                member_id=owner_member.id,
            )
            legacy_completed = await _create_task(
                client,
                csrf,
                project_database,
                project_id,
                "Старая завершённая",
                column_id=done_id,
                member_id=owner_member.id,
            )
            recent_at = datetime.combine(today, time(12, 0), tzinfo=UTC)
            if recent_at < week_start:
                recent_at = week_start + timedelta(minutes=1)
            if recent_at >= week_start + timedelta(days=7):
                recent_at = week_start + timedelta(hours=12)
            await _update_task(project_database, recent_completed, completed_at=recent_at)
            await _update_task(
                project_database,
                old_completed,
                completed_at=week_start - timedelta(seconds=1),
                updated_at=datetime.now(UTC),
            )
            await _update_task(
                project_database,
                legacy_completed,
                completed_at=None,
                updated_at=datetime.now(UTC),
            )

            archived_project = await support._create_project(
                client,
                csrf,
                company_id,
                "Архивный проект",
            )
            archived_project_id = uuid.UUID(archived_project["id"])
            await _create_task(
                client,
                csrf,
                project_database,
                archived_project_id,
                "Задача архивного проекта",
                member_id=owner_member.id,
                due_date=today,
            )
            await _update_project(
                project_database,
                archived_project_id,
                archived_at=datetime.now(UTC),
            )

            response = await client.get("/dashboard")
            assert response.status_code == 200
            html = response.text
            assert _stat_value(html, "Мои задачи") == 10
            assert _stat_value(html, "На сегодня") == 2
            assert _stat_value(html, "Просрочено") == 2
            assert _stat_value(html, "Выполнено за неделю") == 1
            assert 'href="/dashboard?filter=active"' in html
            assert 'href="/dashboard?filter=today"' in html
            assert 'href="/dashboard?filter=overdue"' in html
            assert 'href="/dashboard?filter=week"' in html
            assert 'aria-current="page">Активные</a>' in html
            assert "Выполнено за неделю" in html

            expected_active = [
                "overdue_a",
                "overdue_b",
                "today_urgent",
                "today_normal",
                "tomorrow",
                "soon",
            ]
            stable = sorted(
                [("stable_a", ids["stable_a"]), ("stable_b", ids["stable_b"])],
                key=lambda item: str(item[1]),
            )
            expected_active.extend(key for key, _ in stable)
            expected_active.extend(["later", "no_due"])
            assert _task_titles(html) == [titles[key] for key in expected_active]
            assert titles["no_due"] in _task_titles(html)
            assert "Задача другого участника" not in html
            assert "Архивная задача" not in html
            assert "Задача архивного проекта" not in html
            assert "Завершена на неделе" not in html
            assert "Завершена давно" not in html
            assert "Старая завершённая" not in html
            assert other_task and archived_task

            today_html = (await client.get("/dashboard?filter=today")).text
            assert _task_titles(today_html) == [titles["today_urgent"], titles["today_normal"]]
            assert _stat_value(today_html, "Мои задачи") == 10

            overdue_html = (await client.get("/dashboard?filter=overdue")).text
            assert _task_titles(overdue_html) == [titles["overdue_a"], titles["overdue_b"]]

            upcoming_html = (await client.get("/dashboard?filter=upcoming")).text
            expected_upcoming = ["tomorrow", "soon", *[key for key, _ in stable], "later"]
            assert _task_titles(upcoming_html) == [titles[key] for key in expected_upcoming]

            completed_html = (await client.get("/dashboard?filter=completed")).text
            assert _task_titles(completed_html) == [
                "Завершена на неделе",
                "Завершена давно",
                "Старая завершённая",
            ]
            assert "—" in completed_html
            assert re.search(r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2} UTC", completed_html)

            week_html = (await client.get("/dashboard?filter=week")).text
            assert _task_titles(week_html) == ["Завершена на неделе"]
            assert 'aria-current="page">Выполнено за неделю</a>' in week_html
            assert "Старая завершённая" not in week_html

            sanitized = await client.get(
                f"/dashboard?filter=unknown&sort=title&order=desc&page=999"
                f"&user_id={_owner.id}&assignee_member_id={other_member.id}"
            )
            assert sanitized.status_code == 200
            sanitized_html = sanitized.text
            assert _task_titles(sanitized_html) == [titles[key] for key in expected_active]
            assert _stat_value(sanitized_html, "Мои задачи") == 10
            assert "Задача другого участника" not in sanitized_html

    run_async(scenario())


def test_dashboard_week_boundaries_and_timezone_rules(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        fixed_today = date(2027, 1, 1)
        assert fixed_today.weekday() == 4
        assert format_dashboard_date(fixed_today) == "Пятница, 1 января 2027"
        assert format_dashboard_date(date(2026, 1, 31)) == "Суббота, 31 января 2026"
        assert format_dashboard_date(date(2026, 2, 1)) == "Воскресенье, 1 февраля 2026"
        start, end = week_bounds(fixed_today)
        assert start == datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
        assert end == datetime(2027, 1, 4, 0, 0, tzinfo=UTC)
        assert week_bounds(date(2027, 1, 3)) == (start, end)
        assert week_bounds(date(2027, 1, 4)) == (
            datetime(2027, 1, 4, 0, 0, tzinfo=UTC),
            datetime(2027, 1, 11, 0, 0, tzinfo=UTC),
        )
        assert normalize_dashboard_filter(None) == "active"
        assert normalize_dashboard_filter("week") == "week"
        assert normalize_dashboard_filter("bad") == "active"
        assert parse_dashboard_page(None) == 1
        assert parse_dashboard_page("2") == 2
        assert parse_dashboard_page("abc") == 1
        assert parse_dashboard_page("-5") == 1
        assert parse_dashboard_page("0") == 1

        async with _owner_client(project_database) as (_owner, client, csrf):
            company_id = await support._create_company(client, csrf, "Границы")
            owner_member = await _member_for(project_database, company_id, "owner@example.com")
            project = await support._create_project(client, csrf, company_id, "Календарь")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            done_id = uuid.UUID(board["columns"][3]["id"])
            await _update_column_name(project_database, todo_id, "Готово")
            await _update_column_name(project_database, done_id, "В работе")

            async def task_in(title: str, column_id: uuid.UUID) -> uuid.UUID:
                return await _create_task(
                    client,
                    csrf,
                    project_database,
                    project_id,
                    title,
                    column_id=column_id,
                    member_id=owner_member.id,
                )

            due_overdue = await task_in("31 декабря", todo_id)
            due_today = await task_in("1 января", todo_id)
            due_upcoming = await task_in("2 января", todo_id)
            await _update_task(project_database, due_overdue, due_date=date(2026, 12, 31))
            await _update_task(project_database, due_today, due_date=date(2027, 1, 1))
            await _update_task(project_database, due_upcoming, due_date=date(2027, 1, 2))

            completed_cases = [
                ("До недели", datetime(2026, 12, 27, 23, 59, 59, 999999, tzinfo=UTC)),
                ("Начало недели", datetime(2026, 12, 28, 0, 0, 0, tzinfo=UTC)),
                ("Конец недели", datetime(2027, 1, 3, 23, 59, 59, 999999, tzinfo=UTC)),
                ("Следующая неделя", datetime(2027, 1, 4, 0, 0, 0, tzinfo=UTC)),
            ]
            completed_ids: dict[str, uuid.UUID] = {}
            for title, completed_at in completed_cases:
                task_id = await task_in(title, done_id)
                await _update_task(project_database, task_id, completed_at=completed_at)
                completed_ids[title] = task_id

            legacy = await task_in("Без даты завершения", done_id)
            await _update_task(
                project_database,
                legacy,
                completed_at=None,
                updated_at=datetime(2020, 1, 2, 3, 4, tzinfo=UTC),
            )

            async with support._db_session(project_database) as db:
                owner = (
                    await db.execute(select(User).where(User.email == "owner@example.com"))
                ).scalar_one()
                new_year = await load_dashboard_data(
                    db,
                    owner,
                    filter_name="active",
                    today=fixed_today,
                )
            assert new_year.counts.active == 3
            assert new_year.counts.today == 1
            assert new_year.counts.overdue == 1
            assert new_year.counts.upcoming == 1
            assert new_year.counts.completed == 5
            assert new_year.counts.week == 2
            assert [task.title for task in new_year.task_page.items] == [
                "31 декабря",
                "1 января",
                "2 января",
            ]
            assert new_year.task_page.items[0].due_state == "overdue"
            assert new_year.task_page.items[1].due_state == "today"
            assert new_year.task_page.items[2].due_state is None
            assert new_year.today_label == "Пятница, 1 января 2027"
            # Колонка с именем «Готово» не завершает задачу без флага is_completed.
            assert new_year.task_page.items[0].completed_at_label == "—"
            assert new_year.task_page.items[1].completed_at_label == "—"

            async with support._db_session(project_database) as db:
                sunday = await load_dashboard_data(
                    db,
                    owner,
                    filter_name="completed",
                    today=date(2027, 1, 3),
                )
            assert sunday.counts.week == 2
            assert sunday.counts.today == 0
            assert sunday.counts.overdue == 3
            assert sunday.counts.upcoming == 0
            assert [task.title for task in sunday.task_page.items] == [
                "Следующая неделя",
                "Конец недели",
                "Начало недели",
                "До недели",
                "Без даты завершения",
            ]
            assert sunday.task_page.items[-1].completed_at_label == "—"
            assert "02.01.2020" not in sunday.task_page.items[-1].completed_at_label

            async with support._db_session(project_database) as db:
                monday = await load_dashboard_data(
                    db,
                    owner,
                    filter_name="week",
                    today=date(2027, 1, 4),
                )
            assert monday.counts.week == 1
            assert [task.title for task in monday.task_page.items] == ["Следующая неделя"]
            assert monday.task_page.items[0].completed_at == datetime(
                2027,
                1,
                4,
                0,
                0,
                tzinfo=UTC,
            )
            assert completed_ids["Начало недели"] and due_overdue and due_today and due_upcoming

            legacy_html = (await client.get("/dashboard?filter=completed")).text
            assert "Без даты завершения" in legacy_html
            assert "02.01.2020" not in legacy_html
            assert "—" in legacy_html

    run_async(scenario())


def test_dashboard_move_reopen_complete_and_updated_at_not_used(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _owner_client(project_database) as (_owner, client, csrf):
            company_id = await support._create_company(client, csrf, "Переоткрытие")
            owner_member = await _member_for(project_database, company_id, "owner@example.com")
            project = await support._create_project(client, csrf, company_id, "Проект")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])
            done_id = uuid.UUID(board["columns"][3]["id"])
            created = await support._create_task(
                client,
                csrf,
                project_id,
                "Переоткрываемая задача",
                column_id=str(todo_id),
                assignee_member_id=str(owner_member.id),
            )
            assert created.status_code == 201
            payload = created.json()
            task_id = uuid.UUID(payload["id"])

            first_move = await support._move_task(
                client,
                csrf,
                task_id,
                column_id=done_id,
                position=0,
                task_version=payload["version"],
                board_version=payload["board_version"],
            )
            assert first_move.status_code == 200, first_move.text
            first_completed = datetime.fromisoformat(first_move.json()["completed_at"])
            assert first_completed.tzinfo is not None
            first_html = (await client.get("/dashboard")).text
            assert _stat_value(first_html, "Выполнено за неделю") == 1
            assert _stat_value(first_html, "Мои задачи") == 0

            reopen = await support._move_task(
                client,
                csrf,
                task_id,
                column_id=todo_id,
                position=0,
                task_version=first_move.json()["task_version"],
                board_version=first_move.json()["board_version"],
            )
            assert reopen.status_code == 200, reopen.text
            assert reopen.json()["completed_at"] is None
            reopened_html = (await client.get("/dashboard")).text
            assert _stat_value(reopened_html, "Выполнено за неделю") == 0
            assert _stat_value(reopened_html, "Мои задачи") == 1
            assert "—" not in _task_titles(reopened_html)

            complete_again = await support._move_task(
                client,
                csrf,
                task_id,
                column_id=done_id,
                position=0,
                task_version=reopen.json()["task_version"],
                board_version=reopen.json()["board_version"],
            )
            assert complete_again.status_code == 200, complete_again.text
            second_completed = datetime.fromisoformat(complete_again.json()["completed_at"])
            assert second_completed >= first_completed
            completed_html = (await client.get("/dashboard?filter=week")).text
            assert _stat_value(completed_html, "Выполнено за неделю") == 1
            assert _task_titles(completed_html) == ["Переоткрываемая задача"]

            old_time = datetime(2001, 1, 1, 0, 0, tzinfo=UTC)
            await _update_task(
                project_database,
                task_id,
                completed_at=old_time,
                updated_at=datetime.now(UTC),
            )
            old_week_html = (await client.get("/dashboard?filter=week")).text
            assert _stat_value(old_week_html, "Выполнено за неделю") == 0
            assert "Старой датой" not in old_week_html
            old_completed_html = (await client.get("/dashboard?filter=completed")).text
            assert _task_titles(old_completed_html) == ["Переоткрываемая задача"]
            assert "01.01.2001" in old_completed_html

    run_async(scenario())


def test_dashboard_pagination_filters_get_links_and_param_sanitizing(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        today = datetime.now(UTC).date()
        async with _owner_client(project_database) as (_owner, client, csrf):
            company_id = await support._create_company(client, csrf, "Пагинация")
            owner_member = await _member_for(project_database, company_id, "owner@example.com")
            project = await support._create_project(client, csrf, company_id, "Много задач")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = uuid.UUID(board["columns"][0]["id"])

            today_ids: dict[uuid.UUID, str] = {}
            no_due_ids: dict[uuid.UUID, str] = {}
            for index in range(1, 24):
                title = f"Задача {index:02d}"
                due = today if index <= 12 else None
                task_id = await _create_task(
                    client,
                    csrf,
                    project_database,
                    project_id,
                    title,
                    column_id=todo_id,
                    member_id=owner_member.id,
                    due_date=due,
                )
                target = today_ids if due is not None else no_due_ids
                target[task_id] = title
            expected_order = [
                title for _id, title in sorted(today_ids.items(), key=lambda item: str(item[0]))
            ] + [title for _id, title in sorted(no_due_ids.items(), key=lambda item: str(item[0]))]
            assert len(expected_order) == 23
            assert len(today_ids) == 12

            page1 = (await client.get("/dashboard")).text
            assert _task_titles(page1) == expected_order[:DASHBOARD_PAGE_SIZE]
            assert "Страница 1 из 3" in page1
            assert (
                'href="/dashboard?filter=active&amp;page=2#tasks"' in page1
                or 'href="/dashboard?filter=active&page=2#tasks"' in page1
            )
            assert "page=0" not in page1
            assert 'rel="prev"' not in page1

            page2 = (await client.get("/dashboard?filter=active&page=2")).text
            assert _task_titles(page2) == expected_order[10:20]
            assert "Страница 2 из 3" in page2
            assert 'rel="prev"' in page2
            assert 'rel="next"' in page2
            assert "filter=active" in page2

            page3 = (await client.get("/dashboard?filter=active&page=3")).text
            assert _task_titles(page3) == expected_order[20:]
            assert "Страница 3 из 3" in page3
            assert 'rel="next"' not in page3

            for bad_page in ("0", "-3", "abc", ""):
                html = (await client.get(f"/dashboard?page={bad_page}")).text
                assert _task_titles(html) == expected_order[:10]
                assert "Страница 1 из 3" in html
            clamped = (await client.get("/dashboard?page=999")).text
            assert _task_titles(clamped) == expected_order[20:]
            assert "Страница 3 из 3" in clamped

            today_page1 = (await client.get("/dashboard?filter=today")).text
            assert _task_titles(today_page1) == expected_order[:10]
            assert "filter=today&amp;page=2" in today_page1 or "filter=today&page=2" in today_page1
            today_page2 = (await client.get("/dashboard?filter=today&page=2")).text
            assert _task_titles(today_page2) == expected_order[10:12]
            assert "Страница 2 из 2" in today_page2
            assert "filter=today&amp;page=1" in today_page2 or "filter=today&page=1" in today_page2

            unknown = (await client.get("/dashboard?filter=drop;table&sort=title")).text
            assert _task_titles(unknown) == expected_order[:10]
            assert 'aria-current="page">Активные</a>' in unknown

    run_async(scenario())


def test_dashboard_permissions_private_projects_and_access_changes(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        today = datetime.now(UTC).date()
        async with _owner_client(project_database) as (owner, owner_client, owner_csrf):
            company_id = await support._create_company(
                owner_client, owner_csrf, "Закрытая компания"
            )
            owner_member = await _member_for(project_database, company_id, "owner@example.com")
            employee, employee_member = await support._add_company_member(
                project_database,
                company_id,
                "employee@example.com",
                "employee",
                "Сотрудник Тестов",
            )
            viewer, viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "viewer@example.com",
                "viewer",
                "Наблюдатель Тестов",
            )
            open_project = await support._create_project(
                owner_client, owner_csrf, company_id, "Открытый проект"
            )
            open_id = uuid.UUID(open_project["id"])
            private_project = await support._create_project(
                owner_client,
                owner_csrf,
                company_id,
                "Приватный проект",
                visibility="private",
            )
            private_id = uuid.UUID(private_project["id"])
            open_board = await support._get_board(owner_client, open_id)
            private_board = await support._get_board(owner_client, private_id)
            open_todo = uuid.UUID(open_board["columns"][0]["id"])
            private_todo = uuid.UUID(private_board["columns"][0]["id"])

            open_task = await _create_task(
                owner_client,
                owner_csrf,
                project_database,
                open_id,
                "Открытая задача сотрудника",
                column_id=open_todo,
                member_id=employee_member.id,
                due_date=today,
            )
            viewer_task = await _create_task(
                owner_client,
                owner_csrf,
                project_database,
                open_id,
                "Задача наблюдателя",
                column_id=open_todo,
                member_id=viewer_member.id,
                due_date=today,
            )
            add_member = await owner_client.post(
                f"/api/v1/projects/{private_id}/members",
                headers=support._headers(owner_csrf),
                json={"company_member_id": str(employee_member.id)},
            )
            assert add_member.status_code == 201, add_member.text
            private_task = await _create_task(
                owner_client,
                owner_csrf,
                project_database,
                private_id,
                "Секретная задача проекта",
                column_id=private_todo,
                member_id=employee_member.id,
                due_date=today,
            )

            async with support._client() as employee_client:
                await support._login_client(employee_client, employee.email)
                employee_html = (await employee_client.get("/dashboard")).text
                assert _stat_value(employee_html, "Мои задачи") == 2
                assert _stat_value(employee_html, "На сегодня") == 2
                assert "Открытая задача сотрудника" in employee_html
                assert "Секретная задача проекта" in employee_html
                assert "Приватный проект" in employee_html
                assert "Задача наблюдателя" not in employee_html
                assert "Закрытая компания" in employee_html
                assert employee_member.id != owner_member.id

                remove_member = await owner_client.delete(
                    f"/api/v1/projects/{private_id}/members/{employee_member.id}",
                    headers=support._headers(owner_csrf),
                )
                assert remove_member.status_code == 204, remove_member.text
                # Назначение исполнителем не даёт доступа к приватному проекту.
                await _update_task(
                    project_database,
                    private_task,
                    assignee_member_id=employee_member.id,
                )
                hidden_html = (await employee_client.get("/dashboard")).text
                assert _stat_value(hidden_html, "Мои задачи") == 1
                assert "Секретная задача проекта" not in hidden_html
                assert "Приватный проект" not in hidden_html
                assert "Открытая задача сотрудника" in hidden_html

                async with _owner_client(
                    project_database,
                    email="outsider@example.com",
                    display_name="Посторонний",
                ) as (outsider, outsider_client, outsider_csrf):
                    outsider_company = await support._create_company(
                        outsider_client, outsider_csrf, "Чужая компания"
                    )
                    outsider_member = await _member_for(
                        project_database, outsider_company, "outsider@example.com"
                    )
                    outsider_project = await support._create_project(
                        outsider_client,
                        outsider_csrf,
                        outsider_company,
                        "Чужой проект",
                    )
                    await _create_task(
                        outsider_client,
                        outsider_csrf,
                        project_database,
                        uuid.UUID(outsider_project["id"]),
                        "Чужой секрет",
                        member_id=outsider_member.id,
                    )
                    outsider_html = (
                        await outsider_client.get(
                            f"/dashboard?user_id={owner.id}&company_id={company_id}"
                        )
                    ).text
                    assert "Чужая компания" in outsider_html
                    assert "Чужой секрет" in outsider_html
                    assert "Закрытая компания" not in outsider_html
                    assert "Секретная задача проекта" not in outsider_html
                    assert "Открытая задача сотрудника" not in outsider_html
                    assert outsider.id != owner.id

            async with support._client() as viewer_client:
                await support._login_client(viewer_client, viewer.email)
                viewer_html = (await viewer_client.get("/dashboard")).text
                assert _stat_value(viewer_html, "Мои задачи") == 1
                assert "Задача наблюдателя" in viewer_html
                assert "dashboard-new-task" not in viewer_html
                assert "create_task=1" not in viewer_html
                assert "Приватный проект" not in viewer_html
                assert "Секретная задача проекта" not in viewer_html
                await _delete_role_permission(
                    project_database,
                    viewer_member.role_id,
                    "task.view",
                )
                viewer_denied = (await viewer_client.get("/dashboard")).text
                assert _stat_value(viewer_denied, "Мои задачи") == 0
                assert "Задача наблюдателя" not in viewer_denied
                assert "Открытый проект" in viewer_denied
                await _add_role_permission(
                    project_database,
                    viewer_member.role_id,
                    "task.view",
                )
                viewer_restored = (await viewer_client.get("/dashboard")).text
                assert _stat_value(viewer_restored, "Мои задачи") == 1
                assert "Задача наблюдателя" in viewer_restored

            custom_role = await support._create_custom_company_role(
                project_database,
                company_id,
                "Без проектов",
                ["company.view"],
            )
            no_projects_user, no_projects_member = await support._add_company_member_with_role(
                project_database,
                company_id,
                "custom@example.com",
                custom_role,
                "Без Проектов",
            )
            await _update_task(
                project_database,
                open_task,
                assignee_member_id=no_projects_member.id,
            )
            async with support._client() as custom_client:
                await support._login_client(custom_client, no_projects_user.email)
                custom_html = (await custom_client.get("/dashboard")).text
                assert "Открытая задача сотрудника" not in custom_html
                assert "Открытый проект" not in custom_html
                assert _stat_value(custom_html, "Мои задачи") == 0
                assert "пока нет доступных проектов" in custom_html
                assert "Перейти в компанию" in custom_html
                assert "Без проектов" in custom_html
            await _update_task(
                project_database,
                open_task,
                assignee_member_id=employee_member.id,
            )

            await _delete_role_permission(
                project_database,
                employee_member.role_id,
                "project.view",
            )
            async with support._client() as limited_employee_client:
                await support._login_client(limited_employee_client, employee.email)
                limited_html = (await limited_employee_client.get("/dashboard")).text
                assert "Открытая задача сотрудника" not in limited_html
                assert "Открытый проект" not in limited_html
                assert _stat_value(limited_html, "Мои задачи") == 0
            await _add_role_permission(
                project_database,
                employee_member.role_id,
                "project.view",
            )

            remove_company_member = await owner_client.post(
                f"/companies/{company_id}/members/{viewer_member.id}/remove",
                data={"csrf_token": owner_csrf},
            )
            assert remove_company_member.status_code == 303
            async with support._client() as removed_client:
                await support._login_client(removed_client, viewer.email)
                removed_html = (await removed_client.get("/dashboard")).text
                assert "Закрытая компания" not in removed_html
                assert "Задача наблюдателя" not in removed_html
                assert "Добро пожаловать в BrightToDo!" in removed_html

            archived_project = await support._create_project(
                owner_client, owner_csrf, company_id, "Архивируемый проект"
            )
            archived_project_id = uuid.UUID(archived_project["id"])
            archived_task = await _create_task(
                owner_client,
                owner_csrf,
                project_database,
                archived_project_id,
                "Архивируемая задача",
                member_id=owner_member.id,
                due_date=today,
            )
            await _update_project(
                project_database,
                archived_project_id,
                archived_at=datetime.now(UTC),
            )
            async with support._client() as owner_client_2:
                await support._login_client(owner_client_2, "owner@example.com")
                archived_html = (await owner_client_2.get("/dashboard")).text
                assert "Архивируемый проект" not in archived_html
                assert "Архивируемая задача" not in archived_html
                assert "Открытый проект" in archived_html
                assert viewer_task and open_task and private_task and archived_task

    run_async(scenario())


def test_dashboard_projects_new_task_links_and_company_list(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _owner_client(project_database) as (_owner, client, csrf):
            company_id = await support._create_company(client, csrf, "Компания без проектов")
            empty_html = (await client.get("/dashboard")).text
            assert "пока нет доступных проектов" in empty_html
            assert f'href="/companies/{company_id}/projects/new"' in empty_html
            assert "Создать проект" in empty_html
            assert "У вас пока нет назначенных задач." in empty_html
            assert 'href="/companies/new"' in empty_html
            assert "Мои компании" in empty_html
            assert "Владелец" in empty_html
            assert "dashboard-new-task" not in empty_html

            first = await support._create_project(client, csrf, company_id, "Первый проект")
            first_id = uuid.UUID(first["id"])
            one_html = (await client.get("/dashboard")).text
            assert f'href="/projects/{first_id}?create_task=1"' in one_html
            assert "dashboard-new-task" in one_html
            assert "dashboard-create-menu" not in one_html
            assert _profile_dialog_open(one_html) is False

            second = await support._create_project(client, csrf, company_id, "Второй проект")
            second_id = uuid.UUID(second["id"])
            two_html = (await client.get("/dashboard")).text
            assert "dashboard-create-menu" in two_html
            assert f'href="/projects/{first_id}?create_task=1"' in two_html
            assert f'href="/projects/{second_id}?create_task=1"' in two_html
            assert "Выберите проект" in two_html
            assert "<template data-project-catalog>" in two_html
            catalog = PROJECT_CATALOG_RE.search(two_html)
            assert catalog is not None
            assert "Первый проект" in catalog.group(1)
            assert "Второй проект" in catalog.group(1)
            assert "<noscript>" in two_html
            assert "Открывайте проекты — здесь появятся до пяти последних." in two_html

            manager_user, manager_member = await support._add_company_member(
                project_database,
                company_id,
                "manager@example.com",
                "manager",
                "Менеджер Тестов",
            )
            async with support._client() as manager_client:
                await support._login_client(manager_client, manager_user.email)
                manager_html = (await manager_client.get("/dashboard")).text
                assert "dashboard-create-menu" in manager_html
                assert f'href="/projects/{first_id}?create_task=1"' in manager_html

            viewer_user, _viewer_member = await support._add_company_member(
                project_database,
                company_id,
                "viewer-only@example.com",
                "viewer",
                "Наблюдатель Без Прав",
            )
            async with support._client() as viewer_client:
                await support._login_client(viewer_client, viewer_user.email)
                viewer_html = (await viewer_client.get("/dashboard")).text
                assert "dashboard-new-task" not in viewer_html
                assert "create_task=1" not in viewer_html
                assert "dashboard-create-project" not in viewer_html
                assert "У вас пока нет назначенных задач." in viewer_html
                assert "Первый проект" in viewer_html
                assert "Второй проект" in viewer_html
                assert manager_member.id != uuid.UUID(int=0)

            await _update_project(
                project_database,
                first_id,
                archived_at=datetime.now(UTC),
            )
            await _update_project(
                project_database,
                second_id,
                archived_at=datetime.now(UTC),
            )
            archived_html = (await client.get("/dashboard")).text
            assert "пока нет доступных проектов" in archived_html
            assert "Создать проект" in archived_html
            assert "Первый проект" not in archived_html
            assert "Второй проект" not in archived_html

            for index in range(2, 8):
                await support._create_company(client, csrf, f"Компания номер {index}")
            many_html = (await client.get("/dashboard")).text
            assert many_html.count('dashboard-company"') == 7
            assert "Ещё компаний: 2" in many_html
            assert "Компаний: 7" in many_html
            assert "Компания без проектов" in many_html
            assert "Компания номер 7" in many_html

            long_name = "Очень длинная компания <script>alert(1)</script> " * 2
            async with support._db_session(project_database) as db:
                from app.modules.companies.models import Company

                company = await db.get(Company, company_id)
                assert company is not None
                company.name = long_name[:100]
                await db.commit()
            escaped_html = (await client.get("/dashboard")).text
            assert "<script>alert(1)</script>" not in escaped_html
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in escaped_html

    run_async(scenario())


def test_dashboard_query_count_is_bounded(project_database: str, run_async) -> None:
    async def scenario() -> None:
        today = datetime.now(UTC).date()
        async with _owner_client(project_database) as (_owner, client, csrf):
            company_ids: list[uuid.UUID] = []
            for index in range(3):
                company_id = await support._create_company(
                    client, csrf, f"Компания запросов {index}"
                )
                company_ids.append(company_id)
                member = await _member_for(project_database, company_id, "owner@example.com")
                for project_index in range(2):
                    project = await support._create_project(
                        client,
                        csrf,
                        company_id,
                        f"Проект {index}-{project_index}",
                    )
                    if index == 0 and project_index == 0:
                        board = await support._get_board(client, uuid.UUID(project["id"]))
                        todo = uuid.UUID(board["columns"][0]["id"])
                        for task_index in range(4):
                            await _create_task(
                                client,
                                csrf,
                                project_database,
                                uuid.UUID(project["id"]),
                                f"Задача {task_index}",
                                column_id=todo,
                                member_id=member.id,
                                due_date=today,
                            )

            engine = get_engine()
            statements: list[str] = []

            def collect(
                _conn,
                _cursor,
                statement,
                _parameters,
                _context,
                _executemany,
            ) -> None:
                statements.append(statement)

            event.listen(engine.sync_engine, "before_cursor_execute", collect)
            try:
                response = await client.get("/dashboard?filter=active")
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", collect)
            assert response.status_code == 200
            assert len(statements) == 5, "\n---\n".join(statements)
            selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
            assert len(selects) == 5
            assert sum(" FILTER (" in statement.upper() for statement in selects) == 1
            assert any(" LIMIT " in statement.upper() for statement in selects)
            assert "COUNT(*) FILTER" in " ".join(statements).upper()
            assert "COUNT(*)" in " ".join(statements).upper()
            assert _stat_value(response.text, "Мои задачи") == 4
            assert len(company_ids) == 3

    run_async(scenario())


def test_dashboard_profile_dialog_and_server_validation(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _owner_client(project_database) as (owner, client, csrf):
            company_id = await support._create_company(client, csrf, "Компания профиля")
            html = (await client.get("/dashboard")).text
            assert "dashboard-profile" not in html
            assert "profile-summary" not in html
            assert 'class="modal profile-dialog"' in html
            assert _profile_dialog_open(html) is False
            assert "data-profile-edit-link" in html
            assert 'href="/dashboard?profile=1#profile"' in html
            assert owner.email in html
            assert owner.display_name in html
            assert 'action="/dashboard/profile"' in html
            assert 'name="csrf_token"' in html
            profile_section = html[html.index('<dialog class="modal profile-dialog"') :]
            assert "Сохранить" in profile_section
            assert "Отмена" in profile_section
            assert 'href="/dashboard"' in profile_section
            assert "avatar profile-avatar" in profile_section

            open_html = (await client.get("/dashboard?profile=1")).text
            assert _profile_dialog_open(open_html) is True

            bad_csrf = await client.post(
                "/dashboard/profile",
                data={"csrf_token": "invalid", "display_name": "Нельзя"},
            )
            assert bad_csrf.status_code == 403
            assert "CSRF" in bad_csrf.text
            assert _profile_dialog_open(bad_csrf.text) is True
            assert 'value="Нельзя"' in bad_csrf.text
            csrf = _csrf_from_html(bad_csrf.text)

            blank = await client.post(
                "/dashboard/profile",
                data={"csrf_token": csrf, "display_name": "   "},
            )
            assert blank.status_code == 400
            assert "Имя не может быть пустым" in blank.text
            assert 'role="alert"' in blank.text
            assert _profile_dialog_open(blank.text) is True
            assert 'aria-invalid="true"' in blank.text

            updated = await client.post(
                "/dashboard/profile",
                data={
                    "csrf_token": _csrf_from_html(blank.text),
                    "display_name": "  Обновлённое Имя  ",
                },
            )
            assert updated.status_code == 303
            assert updated.headers["location"] == "/dashboard?profile_updated=1"
            updated_html = (await client.get("/dashboard?profile_updated=1")).text
            assert "Обновлённое Имя" in updated_html
            assert "Здравствуйте, Обновлённое Имя!" in updated_html
            assert "Имя профиля обновлено." in updated_html
            assert owner.email in updated_html
            assert _profile_dialog_open(updated_html) is False

            company_html = (await client.get(f"/companies/{company_id}")).text
            assert owner.email not in company_html

    run_async(scenario())


def test_dashboard_no_js_project_create_fallback_markup(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        async with _owner_client(project_database) as (_owner, client, csrf):
            company_id = await support._create_company(client, csrf, "Без JS")
            project = await support._create_project(client, csrf, company_id, "Проект без JS")
            project_id = uuid.UUID(project["id"])
            dashboard_html = (await client.get("/dashboard")).text
            assert f'href="/projects/{project_id}?create_task=1"' in dashboard_html
            assert "<noscript>" in dashboard_html
            assert "Проект без JS" in dashboard_html
            catalog = PROJECT_CATALOG_RE.search(dashboard_html)
            assert catalog is not None
            assert "Проект без JS" in catalog.group(1)
            project_html = (await client.get(f"/projects/{project_id}?create_task=1")).text
            assert 'id="create-task"' in project_html
            assert 'class="card panel nojs-only"' in project_html
            assert f'action="/projects/{project_id}/tasks"' in project_html
            assert 'id="task-create-dialog"' in project_html

    run_async(scenario())
