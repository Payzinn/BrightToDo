import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import ceil

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.boards.models import Board, BoardColumn
from app.modules.companies.models import (
    Company,
    CompanyMember,
    CompanyRole,
    CompanyRolePermission,
)
from app.modules.companies.permissions import Permission
from app.modules.companies.service import effective_permissions
from app.modules.projects.models import Project, ProjectMember
from app.modules.tasks.models import Task
from app.modules.users.models import User

DASHBOARD_PAGE_SIZE = 10
PRIMARY_FILTER_KEYS: tuple[str, ...] = ("active", "today", "overdue", "upcoming", "completed")
DASHBOARD_FILTER_KEYS: tuple[str, ...] = (*PRIMARY_FILTER_KEYS, "week")
FILTER_LABELS: dict[str, str] = {
    "active": "Активные",
    "today": "На сегодня",
    "overdue": "Просроченные",
    "upcoming": "Предстоящие",
    "completed": "Завершённые",
    "week": "Выполнено за неделю",
}
FILTER_EMPTY_MESSAGES: dict[str, str] = {
    "active": "У вас пока нет назначенных задач.",
    "today": "На сегодня задач нет.",
    "overdue": "Просроченных задач нет.",
    "upcoming": "Предстоящих задач нет.",
    "completed": "Завершённых задач пока нет.",
    "week": "На этой неделе завершённых задач пока нет.",
}
PRIORITY_LABELS: dict[str, str] = {
    "low": "Низкий",
    "normal": "Обычный",
    "high": "Высокий",
    "urgent": "Срочный",
}
_WEEKDAYS: tuple[str, ...] = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)
_MONTHS_GENITIVE: tuple[str, ...] = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
_DASHBOARD_PERMISSIONS: tuple[str, ...] = (
    Permission.COMPANY_VIEW.value,
    Permission.PROJECT_VIEW.value,
    Permission.PROJECT_CREATE.value,
    Permission.TASK_VIEW.value,
    Permission.TASK_CREATE.value,
)
_PRIORITY_RANK = case(
    (Task.priority == "urgent", 4),
    (Task.priority == "high", 3),
    (Task.priority == "normal", 2),
    (Task.priority == "low", 1),
    else_=0,
)


@dataclass(frozen=True)
class DashboardCompany:
    id: uuid.UUID
    name: str
    role_name: str
    is_owner: bool
    permissions: frozenset[str]

    def can(self, permission: str) -> bool:
        return permission in self.permissions


@dataclass(frozen=True)
class DashboardProject:
    id: uuid.UUID
    name: str
    company_id: uuid.UUID
    company_name: str
    can_create_task: bool


@dataclass(frozen=True)
class DashboardCounts:
    active: int = 0
    today: int = 0
    overdue: int = 0
    upcoming: int = 0
    completed: int = 0
    week: int = 0

    def for_filter(self, filter_name: str) -> int:
        values = {
            "active": self.active,
            "today": self.today,
            "overdue": self.overdue,
            "upcoming": self.upcoming,
            "completed": self.completed,
            "week": self.week,
        }
        return values.get(filter_name, self.active)


@dataclass(frozen=True)
class DashboardTask:
    id: uuid.UUID
    title: str
    project_id: uuid.UUID
    project_name: str
    company_name: str
    priority: str
    priority_label: str
    due_date: date | None
    due_date_label: str
    due_state: str | None
    completed_at: datetime | None
    completed_at_label: str


@dataclass(frozen=True)
class DashboardTaskPage:
    items: list[DashboardTask]
    page: int
    page_size: int
    total: int

    @property
    def has_previous(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page * self.page_size < self.total

    @property
    def total_pages(self) -> int:
        return max(1, ceil(self.total / self.page_size)) if self.total else 1


@dataclass(frozen=True)
class DashboardFilter:
    key: str
    label: str
    href: str
    active: bool


@dataclass(frozen=True)
class DashboardData:
    today: date
    today_label: str
    filter_name: str
    filter_label: str
    filter_empty_message: str
    companies: list[DashboardCompany]
    projects: list[DashboardProject]
    task_projects: list[DashboardProject]
    counts: DashboardCounts
    task_page: DashboardTaskPage
    primary_filters: list[DashboardFilter]
    week_filter: DashboardFilter
    project_create_company: DashboardCompany | None
    company_fallback_url: str | None


def normalize_dashboard_filter(value: str | None) -> str:
    if value in DASHBOARD_FILTER_KEYS:
        return value
    return "active"


def parse_dashboard_page(value: str | None) -> int:
    try:
        page = int(value or "1")
    except (TypeError, ValueError):
        return 1
    return page if page >= 1 else 1


def format_dashboard_date(day: date) -> str:
    return f"{_WEEKDAYS[day.weekday()]}, {day.day} {_MONTHS_GENITIVE[day.month - 1]} {day.year}"


def week_bounds(day: date) -> tuple[datetime, datetime]:
    monday = day - timedelta(days=day.weekday())
    start = datetime.combine(monday, time.min, tzinfo=UTC)
    return start, start + timedelta(days=7)


def _filters(filter_name: str) -> tuple[list[DashboardFilter], DashboardFilter]:
    primary = [
        DashboardFilter(
            key=key,
            label=FILTER_LABELS[key],
            href=f"/dashboard?filter={key}",
            active=filter_name == key,
        )
        for key in PRIMARY_FILTER_KEYS
    ]
    week = DashboardFilter(
        key="week",
        label=FILTER_LABELS["week"],
        href="/dashboard?filter=week",
        active=filter_name == "week",
    )
    return primary, week


def _format_completed_at(value: datetime | None) -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%d.%m.%Y %H:%M UTC")


def _due_state(due_date: date | None, today: date) -> str | None:
    if due_date is None:
        return None
    if due_date < today:
        return "overdue"
    if due_date == today:
        return "today"
    return None


async def _load_companies(
    db: AsyncSession,
    user_id: uuid.UUID,
) -> list[DashboardCompany]:
    permission_columns = [
        func.coalesce(
            func.bool_or(CompanyRolePermission.permission == permission),
            False,
        ).label(f"perm_{index}")
        for index, permission in enumerate(_DASHBOARD_PERMISSIONS)
    ]
    statement = (
        select(
            Company.id,
            Company.name,
            Company.owner_id,
            CompanyMember.id.label("member_id"),
            CompanyRole.name.label("role_name"),
            CompanyRole.system_key,
            *permission_columns,
        )
        .select_from(CompanyMember)
        .join(Company, Company.id == CompanyMember.company_id)
        .join(
            CompanyRole,
            and_(
                CompanyRole.id == CompanyMember.role_id,
                CompanyRole.company_id == Company.id,
            ),
        )
        .outerjoin(
            CompanyRolePermission,
            CompanyRolePermission.role_id == CompanyRole.id,
        )
        .where(CompanyMember.user_id == user_id)
        .group_by(
            Company.id,
            Company.name,
            Company.owner_id,
            CompanyMember.id,
            CompanyRole.name,
            CompanyRole.system_key,
        )
        .order_by(func.lower(Company.name), Company.id)
    )
    rows = (await db.execute(statement)).mappings().all()
    companies: list[DashboardCompany] = []
    for row in rows:
        role_permissions = frozenset(
            permission
            for index, permission in enumerate(_DASHBOARD_PERMISSIONS)
            if bool(row[f"perm_{index}"])
        )
        permissions = effective_permissions(
            company_owner_id=row["owner_id"],
            user_id=user_id,
            role_system_key=row["system_key"],
            role_permissions=role_permissions,
        )
        companies.append(
            DashboardCompany(
                id=row["id"],
                name=row["name"],
                role_name=row["role_name"],
                is_owner=row["owner_id"] == user_id,
                permissions=permissions,
            )
        )
    return companies


async def _load_projects(
    db: AsyncSession,
    user_id: uuid.UUID,
    companies: list[DashboardCompany],
) -> list[DashboardProject]:
    viewable_ids = [
        company.id for company in companies if company.can(Permission.PROJECT_VIEW.value)
    ]
    owner_ids = [company.id for company in companies if company.is_owner]
    companies_by_id = {company.id: company for company in companies}
    statement = (
        select(Project.id, Project.name, Project.company_id)
        .join(
            CompanyMember,
            and_(
                CompanyMember.company_id == Project.company_id,
                CompanyMember.user_id == user_id,
            ),
        )
        .outerjoin(
            ProjectMember,
            and_(
                ProjectMember.project_id == Project.id,
                ProjectMember.company_member_id == CompanyMember.id,
            ),
        )
        .where(
            Project.archived_at.is_(None),
            Project.company_id.in_(viewable_ids),
            or_(
                Project.company_id.in_(owner_ids),
                Project.visibility == "open",
                ProjectMember.project_id.is_not(None),
            ),
        )
        .order_by(func.lower(Project.name), Project.id)
    )
    rows = (await db.execute(statement)).all()
    return [
        DashboardProject(
            id=row.id,
            name=row.name,
            company_id=row.company_id,
            company_name=companies_by_id[row.company_id].name,
            can_create_task=companies_by_id[row.company_id].can(Permission.TASK_CREATE.value),
        )
        for row in rows
    ]


def _task_scope_statement(
    columns: list[object],
    user_id: uuid.UUID,
    companies: list[DashboardCompany],
):
    viewable_ids = [
        company.id
        for company in companies
        if company.can(Permission.PROJECT_VIEW.value) and company.can(Permission.TASK_VIEW.value)
    ]
    owner_ids = [company.id for company in companies if company.is_owner]
    return (
        select(*columns)
        .select_from(Task)
        .join(Board, Board.id == Task.board_id)
        .join(Project, Project.id == Board.project_id)
        .join(
            BoardColumn,
            and_(BoardColumn.id == Task.column_id, BoardColumn.board_id == Board.id),
        )
        .join(
            CompanyMember,
            and_(
                CompanyMember.id == Task.assignee_member_id,
                CompanyMember.company_id == Project.company_id,
                CompanyMember.user_id == user_id,
            ),
        )
        .outerjoin(
            ProjectMember,
            and_(
                ProjectMember.project_id == Project.id,
                ProjectMember.company_member_id == CompanyMember.id,
            ),
        )
        .where(
            Task.archived_at.is_(None),
            Project.archived_at.is_(None),
            Project.company_id.in_(viewable_ids),
            or_(
                Project.company_id.in_(owner_ids),
                Project.visibility == "open",
                ProjectMember.project_id.is_not(None),
            ),
        )
    )


async def _load_counts(
    db: AsyncSession,
    user_id: uuid.UUID,
    companies: list[DashboardCompany],
    today: date,
) -> DashboardCounts:
    week_start, week_end = week_bounds(today)
    active = BoardColumn.is_completed.is_(False)
    completed = BoardColumn.is_completed.is_(True)
    statement = _task_scope_statement(
        [
            func.count().filter(active).label("active"),
            func.count().filter(and_(active, Task.due_date == today)).label("today"),
            func.count().filter(and_(active, Task.due_date < today)).label("overdue"),
            func.count().filter(and_(active, Task.due_date > today)).label("upcoming"),
            func.count().filter(completed).label("completed"),
            func.count()
            .filter(
                and_(
                    completed,
                    Task.completed_at.is_not(None),
                    Task.completed_at >= week_start,
                    Task.completed_at < week_end,
                )
            )
            .label("week"),
        ],
        user_id,
        companies,
    )
    row = (await db.execute(statement)).one()
    return DashboardCounts(
        active=int(row.active or 0),
        today=int(row.today or 0),
        overdue=int(row.overdue or 0),
        upcoming=int(row.upcoming or 0),
        completed=int(row.completed or 0),
        week=int(row.week or 0),
    )


def _task_filter_condition(
    filter_name: str,
    today: date,
) -> tuple[object, bool]:
    week_start, week_end = week_bounds(today)
    active = BoardColumn.is_completed.is_(False)
    completed = BoardColumn.is_completed.is_(True)
    if filter_name == "today":
        return and_(active, Task.due_date == today), False
    if filter_name == "overdue":
        return and_(active, Task.due_date < today), False
    if filter_name == "upcoming":
        return and_(active, Task.due_date > today), False
    if filter_name == "completed":
        return completed, True
    if filter_name == "week":
        return (
            and_(
                completed,
                Task.completed_at.is_not(None),
                Task.completed_at >= week_start,
                Task.completed_at < week_end,
            ),
            True,
        )
    return active, False


async def _load_task_page(
    db: AsyncSession,
    user_id: uuid.UUID,
    companies: list[DashboardCompany],
    *,
    filter_name: str,
    page: int,
    total: int,
    today: date,
) -> DashboardTaskPage:
    condition, completed_view = _task_filter_condition(filter_name, today)
    statement = _task_scope_statement(
        [
            Task.id,
            Task.title,
            Task.priority,
            Task.due_date,
            Task.completed_at,
            Project.id.label("project_id"),
            Project.name.label("project_name"),
            Project.company_id.label("company_id"),
        ],
        user_id,
        companies,
    ).where(condition)
    if completed_view:
        statement = statement.order_by(
            Task.completed_at.desc().nulls_last(),
            Task.id.asc(),
        )
    else:
        statement = statement.order_by(
            Task.due_date.asc().nulls_last(),
            _PRIORITY_RANK.desc(),
            Task.id.asc(),
        )
    rows = (
        await db.execute(
            statement.limit(DASHBOARD_PAGE_SIZE).offset((page - 1) * DASHBOARD_PAGE_SIZE)
        )
    ).all()
    company_names = {company.id: company.name for company in companies}
    items = [
        DashboardTask(
            id=row.id,
            title=row.title,
            project_id=row.project_id,
            project_name=row.project_name,
            company_name=company_names.get(row.company_id, ""),
            priority=row.priority,
            priority_label=PRIORITY_LABELS.get(row.priority, row.priority),
            due_date=row.due_date,
            due_date_label=(
                row.due_date.strftime("%d.%m.%Y") if row.due_date is not None else "Без срока"
            ),
            due_state=_due_state(row.due_date, today),
            completed_at=row.completed_at,
            completed_at_label=_format_completed_at(row.completed_at),
        )
        for row in rows
    ]
    return DashboardTaskPage(
        items=items,
        page=page,
        page_size=DASHBOARD_PAGE_SIZE,
        total=total,
    )


async def load_dashboard_data(
    db: AsyncSession,
    current_user: User,
    *,
    filter_name: str | None = None,
    page: int = 1,
    today: date | None = None,
) -> DashboardData:
    normalized_filter = normalize_dashboard_filter(filter_name)
    current_day = today or datetime.now(UTC).date()
    primary_filters, week_filter = _filters(normalized_filter)
    companies = await _load_companies(db, current_user.id)
    if not companies:
        return DashboardData(
            today=current_day,
            today_label=format_dashboard_date(current_day),
            filter_name=normalized_filter,
            filter_label=FILTER_LABELS[normalized_filter],
            filter_empty_message=FILTER_EMPTY_MESSAGES[normalized_filter],
            companies=[],
            projects=[],
            task_projects=[],
            counts=DashboardCounts(),
            task_page=DashboardTaskPage(items=[], page=1, page_size=DASHBOARD_PAGE_SIZE, total=0),
            primary_filters=primary_filters,
            week_filter=week_filter,
            project_create_company=None,
            company_fallback_url=None,
        )
    projects = await _load_projects(db, current_user.id, companies)
    counts = await _load_counts(db, current_user.id, companies, current_day)
    total = counts.for_filter(normalized_filter)
    total_pages = max(1, ceil(total / DASHBOARD_PAGE_SIZE)) if total else 1
    requested_page = page if isinstance(page, int) and page >= 1 else 1
    current_page = min(requested_page, total_pages)
    task_page = await _load_task_page(
        db,
        current_user.id,
        companies,
        filter_name=normalized_filter,
        page=current_page,
        total=total,
        today=current_day,
    )
    project_create_company = next(
        (company for company in companies if company.can(Permission.PROJECT_CREATE.value)),
        None,
    )
    company_fallback_url = next(
        (
            f"/companies/{company.id}"
            for company in companies
            if company.can(Permission.COMPANY_VIEW.value)
        ),
        None,
    )
    return DashboardData(
        today=current_day,
        today_label=format_dashboard_date(current_day),
        filter_name=normalized_filter,
        filter_label=FILTER_LABELS[normalized_filter],
        filter_empty_message=FILTER_EMPTY_MESSAGES[normalized_filter],
        companies=companies,
        projects=projects,
        task_projects=[project for project in projects if project.can_create_task],
        counts=counts,
        task_page=task_page,
        primary_filters=primary_filters,
        week_filter=week_filter,
        project_create_company=project_create_company,
        company_fallback_url=company_fallback_url,
    )
