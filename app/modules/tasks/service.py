import uuid
from collections.abc import Iterable
from datetime import UTC, date, datetime

from sqlalchemy import and_, case, delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_max_active_tasks_per_board
from app.core.text import pluralize_ru
from app.modules.boards.models import Board, BoardColumn
from app.modules.companies.exceptions import (
    CompanyError,
    CompanyNotFoundError,
    PermissionDeniedError,
)
from app.modules.companies.invitations import mask_email
from app.modules.companies.models import Company, CompanyMember, CompanyRole
from app.modules.companies.permissions import Permission, has_permission
from app.modules.companies.service import load_role_permissions
from app.modules.projects.dependencies import ProjectAccess, build_project_access
from app.modules.projects.models import Project, ProjectMember
from app.modules.realtime.notifications import publish_board_changed
from app.modules.tasks.dependencies import TaskAccess
from app.modules.tasks.models import Task, TaskEvent
from app.modules.tasks.schemas import (
    ArchivedTaskListResponse,
    ArchivedTaskSummary,
    MovedTaskResult,
    TaskArchiveRequest,
    TaskAssignRequest,
    TaskCreate,
    TaskEventResponse,
    TaskHistoryResponse,
    TaskMoveRequest,
    TaskMoveResponse,
    TaskUpdate,
)
from app.modules.users.models import User

MAX_DB_INTEGER = 2_147_483_647
DEFAULT_EVENT_PAGE_SIZE = 20
MAX_EVENT_PAGE_SIZE = 100
MAX_EVENT_OFFSET = 1_000_000


def utc_now() -> datetime:
    return datetime.now(UTC)


def _serialize_value(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _changes_details(changes: dict[str, object]) -> dict[str, object]:
    return {key: _serialize_value(value) for key, value in changes.items()}


async def _lock_company(db: AsyncSession, company_id: uuid.UUID) -> Company:
    company = (
        await db.execute(
            select(Company)
            .where(Company.id == company_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if company is None:
        raise CompanyNotFoundError()
    return company


async def _lock_board_with_project(
    db: AsyncSession,
    board_id: uuid.UUID,
) -> tuple[Board, Project]:
    board = (
        await db.execute(
            select(Board)
            .where(Board.id == board_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if board is None:
        raise CompanyNotFoundError("Доска не найдена")
    project = (
        await db.execute(
            select(Project)
            .where(Project.id == board.project_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if project is None:
        raise CompanyNotFoundError("Проект не найден")
    return board, project


async def _lock_project_board_with_project(
    db: AsyncSession,
    project_id: uuid.UUID,
) -> tuple[Board, Project]:
    board = (
        await db.execute(
            select(Board)
            .where(Board.project_id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if board is None:
        raise CompanyNotFoundError("Доска не найдена")
    project = (
        await db.execute(
            select(Project)
            .where(Project.id == project_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if project is None:
        raise CompanyNotFoundError("Проект не найден")
    return board, project


async def _lock_task(db: AsyncSession, task_id: uuid.UUID) -> Task | None:
    return (
        await db.execute(
            select(Task)
            .where(Task.id == task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _ensure_project_writable(project: Project) -> None:
    if project.archived_at is not None:
        raise CompanyError(
            "Проект находится в архиве и доступен только для чтения",
            status_code=409,
        )


def _require_task_permission(access: ProjectAccess, permission: str) -> None:
    if not access.can(Permission.TASK_VIEW.value) or not access.can(permission):
        raise PermissionDeniedError()


def _check_task_version(task: Task, board: Board, expected: int) -> None:
    if expected is None:
        raise CompanyError("Укажите ожидаемую версию задачи", status_code=422)
    if task.version != expected:
        raise CompanyError(
            "Задача была изменена другим пользователем. Обновите задачу и повторите действие",
            status_code=409,
            details={
                "task_id": str(task.id),
                "task_version": task.version,
                "board_version": board.version,
                "column_id": str(task.column_id),
                "position": task.position,
            },
        )


def _check_board_version(board: Board, task: Task, expected: int) -> None:
    if expected is None:
        raise CompanyError("Укажите ожидаемую версию доски", status_code=422)
    if board.version != expected:
        raise CompanyError(
            "Версия доски устарела. Обновите состояние доски и повторите действие",
            status_code=409,
            details={
                "task_id": str(task.id),
                "task_version": task.version,
                "board_version": board.version,
                "column_id": str(task.column_id),
                "position": task.position,
            },
        )


async def _get_column(
    db: AsyncSession,
    column_id: uuid.UUID,
    board_id: uuid.UUID,
) -> BoardColumn | None:
    return (
        await db.execute(
            select(BoardColumn).where(
                BoardColumn.id == column_id,
                BoardColumn.board_id == board_id,
            )
        )
    ).scalar_one_or_none()


async def _validate_assignee(
    db: AsyncSession,
    project: Project,
    company_owner_id: uuid.UUID,
    assignee_member_id: uuid.UUID,
) -> CompanyMember:
    row = (
        await db.execute(
            select(CompanyMember, CompanyRole)
            .join(
                CompanyRole,
                and_(
                    CompanyRole.id == CompanyMember.role_id,
                    CompanyRole.company_id == CompanyMember.company_id,
                ),
            )
            .where(
                CompanyMember.id == assignee_member_id,
                CompanyMember.company_id == project.company_id,
            )
        )
    ).first()
    if row is None:
        raise CompanyError("Участник компании не найден", status_code=404)
    member, role = row
    if member.user_id == company_owner_id:
        permissions = frozenset(permission.value for permission in Permission)
    elif role.system_key == "owner":
        permissions = frozenset()
    else:
        permissions = await load_role_permissions(db, member.role_id)
    if not has_permission(permissions, Permission.PROJECT_VIEW.value) or not has_permission(
        permissions, Permission.TASK_VIEW.value
    ):
        raise CompanyError("Участник не имеет доступа к задаче", status_code=400)
    if project.visibility == "private" and member.user_id != company_owner_id:
        project_member = (
            await db.execute(
                select(ProjectMember).where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.company_member_id == member.id,
                )
            )
        ).scalar_one_or_none()
        if project_member is None:
            raise CompanyError("Участник не имеет доступа к проекту", status_code=400)
    return member


async def _column_position_summary(
    db: AsyncSession,
    column_ids: list[uuid.UUID],
) -> dict[uuid.UUID, tuple[int, int | None, int | None]]:
    unique_column_ids = list(dict.fromkeys(column_ids))
    summary: dict[uuid.UUID, tuple[int, int | None, int | None]] = {
        column_id: (0, None, None) for column_id in unique_column_ids
    }
    result = await db.execute(
        select(
            Task.column_id,
            func.count(),
            func.min(Task.position),
            func.max(Task.position),
        )
        .where(
            Task.column_id.in_(unique_column_ids),
            Task.archived_at.is_(None),
        )
        .group_by(Task.column_id)
    )
    for column_id, count, min_position, max_position in result.all():
        summary[column_id] = (int(count), min_position, max_position)
    return summary


def _is_compact(summary: tuple[int, int | None, int | None]) -> bool:
    count, min_position, max_position = summary
    if count == 0:
        return True
    return min_position == 0 and max_position == count - 1


async def _apply_task_position_mapping(
    db: AsyncSession,
    position_mapping: dict[uuid.UUID, int],
    *,
    now: datetime,
    moved_task_id: uuid.UUID | None = None,
    target_column_id: uuid.UUID | None = None,
    moved_completed_at: datetime | None = None,
    completed_changed: bool = False,
) -> None:
    if not position_mapping:
        return
    values: dict[str, object] = {
        "position": case(position_mapping, value=Task.id),
        "version": Task.version + 1,
        "updated_at": now,
    }
    if moved_task_id is not None and target_column_id is not None:
        values["column_id"] = case(
            {moved_task_id: target_column_id},
            value=Task.id,
            else_=Task.column_id,
        )
    if moved_task_id is not None and completed_changed:
        values["completed_at"] = case(
            {moved_task_id: moved_completed_at},
            value=Task.id,
            else_=Task.completed_at,
        )
    await db.execute(
        update(Task)
        .where(Task.id.in_(list(position_mapping.keys())))
        .values(**values)
        .execution_options(synchronize_session=False)
    )


async def _compact_column_after_position(
    db: AsyncSession,
    column_id: uuid.UUID,
    removed_position: int,
    now: datetime,
) -> None:
    await db.execute(
        update(Task)
        .where(
            Task.column_id == column_id,
            Task.archived_at.is_(None),
            Task.position > removed_position,
        )
        .values(
            position=Task.position - 1,
            version=Task.version + 1,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )


async def _append_column_position(
    db: AsyncSession,
    column_id: uuid.UUID,
    now: datetime,
) -> int:
    max_position = await db.scalar(
        select(func.max(Task.position)).where(
            Task.column_id == column_id,
            Task.archived_at.is_(None),
        )
    )
    if max_position is None:
        return 0
    next_position = int(max_position) + 1
    if next_position <= MAX_DB_INTEGER:
        return next_position
    rows = list(
        (
            await db.execute(
                select(Task.id, Task.position)
                .where(
                    Task.column_id == column_id,
                    Task.archived_at.is_(None),
                )
                .order_by(Task.position, Task.id)
            )
        ).all()
    )
    mapping = {row_id: index for index, (row_id, position) in enumerate(rows) if position != index}
    await _apply_task_position_mapping(db, mapping, now=now)
    return len(rows)


async def _add_event(
    db: AsyncSession,
    *,
    task_id: uuid.UUID,
    actor_id: uuid.UUID,
    event_type: str,
    changes: dict[str, object],
    now: datetime,
) -> None:
    db.add(
        TaskEvent(
            task_id=task_id,
            actor_id=actor_id,
            event_type=event_type,
            created_at=now,
            changes=_changes_details(changes),
        )
    )


async def create_task(
    db: AsyncSession,
    project_access: ProjectAccess,
    data: TaskCreate,
) -> tuple[Task, int]:
    if data.assignee_member_id is not None:
        await _lock_company(db, project_access.project.company_id)
    try:
        board, project = await _lock_project_board_with_project(db, project_access.project.id)
        fresh_access = await build_project_access(db, project, project_access.user_id)
        _require_task_permission(fresh_access, Permission.TASK_CREATE.value)
        if data.assignee_member_id is not None:
            if not fresh_access.can(Permission.TASK_ASSIGN.value):
                raise PermissionDeniedError("Для назначения исполнителя нужно право task.assign")
        _ensure_project_writable(project)
        active_tasks = int(
            await db.scalar(
                select(func.count())
                .select_from(Task)
                .where(Task.board_id == board.id, Task.archived_at.is_(None))
            )
            or 0
        )
        max_active_tasks = get_max_active_tasks_per_board()
        if active_tasks >= max_active_tasks:
            tasks_word = pluralize_ru(
                max_active_tasks, "активная задача", "активные задачи", "активных задач"
            )
            raise CompanyError(
                f"На доске уже {max_active_tasks} {tasks_word} — это максимальное количество. "
                "Архивируйте или удалите существующие задачи, чтобы добавить новую.",
                status_code=409,
                details={"code": "task_quota_exceeded"},
            )
        if data.column_id is not None:
            column = await _get_column(db, data.column_id, board.id)
            if column is None:
                raise CompanyNotFoundError("Колонка не найдена")
        else:
            column = (
                await db.execute(
                    select(BoardColumn)
                    .where(BoardColumn.board_id == board.id)
                    .order_by(BoardColumn.position, BoardColumn.id)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if column is None:
                raise CompanyError("На доске нет колонок", status_code=409)
        if data.assignee_member_id is not None:
            await _validate_assignee(
                db,
                project,
                fresh_access.company_access.company.owner_id,
                data.assignee_member_id,
            )
        now = utc_now()
        position = await _append_column_position(db, column.id, now)
        task = Task(
            board_id=board.id,
            column_id=column.id,
            title=data.title,
            description=data.description,
            creator_id=fresh_access.user_id,
            assignee_member_id=data.assignee_member_id,
            priority=data.priority,
            due_date=data.due_date,
            position=position,
            version=1,
            created_at=now,
            updated_at=now,
            completed_at=now if column.is_completed else None,
            archived_at=None,
        )
        db.add(task)
        await db.flush()
        event_changes: dict[str, object] = {
            "title": task.title,
            "column_id": task.column_id,
            "position": task.position,
            "priority": task.priority,
            "due_date": task.due_date,
            "assignee_member_id": task.assignee_member_id,
        }
        if task.description is not None:
            event_changes["description"] = task.description
        if task.completed_at is not None:
            event_changes["completed_at"] = task.completed_at
        await _add_event(
            db,
            task_id=task.id,
            actor_id=fresh_access.user_id,
            event_type="created",
            changes=event_changes,
            now=now,
        )
        board.version += 1
        board.updated_at = now
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return task, board.version


async def update_task(
    db: AsyncSession,
    task_access: TaskAccess,
    data: TaskUpdate,
) -> tuple[Task, int]:
    board, project = await _lock_board_with_project(db, task_access.board.id)
    fresh_access = await build_project_access(db, project, task_access.user_id)
    _require_task_permission(fresh_access, Permission.TASK_EDIT.value)
    _ensure_project_writable(project)
    task = await _lock_task(db, task_access.task.id)
    if task is None or task.board_id != board.id:
        raise CompanyNotFoundError("Задача не найдена")
    _check_task_version(task, board, data.expected_task_version)
    fields = data.model_fields_set
    changes: dict[str, object] = {}
    if "title" in fields and data.title is not None and data.title != task.title:
        changes["title"] = data.title
    if "description" in fields and data.description != task.description:
        changes["description"] = data.description
    if "priority" in fields and data.priority is not None and data.priority != task.priority:
        changes["priority"] = data.priority
    if "due_date" in fields and data.due_date != task.due_date:
        changes["due_date"] = data.due_date
    if not changes:
        return task, board.version
    now = utc_now()
    if "title" in changes:
        task.title = str(changes["title"])
    if "description" in changes:
        task.description = (
            changes["description"]
            if changes["description"] is None
            else str(changes["description"])
        )
    if "priority" in changes:
        task.priority = str(changes["priority"])
    if "due_date" in changes:
        task.due_date = changes["due_date"] if changes["due_date"] is None else changes["due_date"]
    task.version += 1
    task.updated_at = now
    board.version += 1
    board.updated_at = now
    try:
        await _add_event(
            db,
            task_id=task.id,
            actor_id=task_access.user_id,
            event_type="updated",
            changes=changes,
            now=now,
        )
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return task, board.version


async def assign_task(
    db: AsyncSession,
    task_access: TaskAccess,
    data: TaskAssignRequest,
) -> tuple[Task, int]:
    if data.assignee_member_id is not None:
        await _lock_company(db, task_access.project_access.project.company_id)
    try:
        board, project = await _lock_board_with_project(db, task_access.board.id)
        fresh_access = await build_project_access(db, project, task_access.user_id)
        _require_task_permission(fresh_access, Permission.TASK_ASSIGN.value)
        _ensure_project_writable(project)
        task = await _lock_task(db, task_access.task.id)
        if task is None or task.board_id != board.id:
            raise CompanyNotFoundError("Задача не найдена")
        _check_task_version(task, board, data.expected_task_version)
        if task.assignee_member_id == data.assignee_member_id:
            return task, board.version
        if data.assignee_member_id is not None:
            await _validate_assignee(
                db,
                project,
                fresh_access.company_access.company.owner_id,
                data.assignee_member_id,
            )
        now = utc_now()
        task.assignee_member_id = data.assignee_member_id
        task.version += 1
        task.updated_at = now
        board.version += 1
        board.updated_at = now
        await _add_event(
            db,
            task_id=task.id,
            actor_id=fresh_access.user_id,
            event_type="assignee_changed",
            changes={"assignee_member_id": data.assignee_member_id},
            now=now,
        )
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return task, board.version


async def archive_task(
    db: AsyncSession,
    task_access: TaskAccess,
    data: TaskArchiveRequest,
) -> tuple[Task, int]:
    board, project = await _lock_board_with_project(db, task_access.board.id)
    fresh_access = await build_project_access(db, project, task_access.user_id)
    _require_task_permission(fresh_access, Permission.TASK_EDIT.value)
    _ensure_project_writable(project)
    task = await _lock_task(db, task_access.task.id)
    if task is None or task.board_id != board.id:
        raise CompanyNotFoundError("Задача не найдена")
    _check_task_version(task, board, data.expected_task_version)
    if task.archived_at is not None:
        raise CompanyError("Задача уже находится в архиве", status_code=409)
    now = utc_now()
    column_id = task.column_id
    removed_position = task.position
    try:
        task.archived_at = now
        task.version += 1
        task.updated_at = now
        board.version += 1
        board.updated_at = now
        await db.flush()
        await _compact_column_after_position(db, column_id, removed_position, now)
        await _add_event(
            db,
            task_id=task.id,
            actor_id=fresh_access.user_id,
            event_type="archived",
            changes={"archived_at": now},
            now=now,
        )
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError(
            "Не удалось изменить порядок задач. Обновите доску и повторите действие",
            status_code=409,
        ) from exc
    except Exception:
        await db.rollback()
        raise
    return task, board.version


async def restore_task(
    db: AsyncSession,
    task_access: TaskAccess,
    data: TaskArchiveRequest,
) -> tuple[Task, int]:
    board, project = await _lock_board_with_project(db, task_access.board.id)
    fresh_access = await build_project_access(db, project, task_access.user_id)
    _require_task_permission(fresh_access, Permission.TASK_EDIT.value)
    _ensure_project_writable(project)
    task = await _lock_task(db, task_access.task.id)
    if task is None or task.board_id != board.id:
        raise CompanyNotFoundError("Задача не найдена")
    _check_task_version(task, board, data.expected_task_version)
    if task.archived_at is None:
        raise CompanyError("Задача не находится в архиве", status_code=409)
    active_tasks = int(
        await db.scalar(
            select(func.count())
            .select_from(Task)
            .where(Task.board_id == board.id, Task.archived_at.is_(None))
        )
        or 0
    )
    max_active_tasks = get_max_active_tasks_per_board()
    if active_tasks >= max_active_tasks:
        tasks_word = pluralize_ru(
            max_active_tasks, "активная задача", "активные задачи", "активных задач"
        )
        raise CompanyError(
            f"Нельзя восстановить задачу: на доске уже {max_active_tasks} {tasks_word}. "
            "Архивируйте или удалите другие задачи.",
            status_code=409,
            details={"code": "task_quota_exceeded"},
        )
    column = await _get_column(db, task.column_id, board.id)
    if column is None:
        raise CompanyNotFoundError("Колонка не найдена")
    now = utc_now()
    position = await _append_column_position(db, column.id, now)
    if column.is_completed:
        completed_at = task.completed_at if task.completed_at is not None else now
    else:
        completed_at = None
    changes: dict[str, object] = {"position": position}
    if completed_at != task.completed_at:
        changes["completed_at"] = completed_at
    try:
        task.archived_at = None
        task.position = position
        task.completed_at = completed_at
        task.version += 1
        task.updated_at = now
        board.version += 1
        board.updated_at = now
        await _add_event(
            db,
            task_id=task.id,
            actor_id=fresh_access.user_id,
            event_type="restored",
            changes=changes,
            now=now,
        )
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError(
            "Не удалось восстановить задачу. Обновите доску и повторите действие",
            status_code=409,
        ) from exc
    except Exception:
        await db.rollback()
        raise
    return task, board.version


async def delete_task(
    db: AsyncSession,
    task_access: TaskAccess,
    *,
    confirm: bool,
    confirm_title: str | None,
    expected_task_version: int,
) -> None:
    board, project = await _lock_board_with_project(db, task_access.board.id)
    fresh_access = await build_project_access(db, project, task_access.user_id)
    _require_task_permission(fresh_access, Permission.TASK_DELETE.value)
    _ensure_project_writable(project)
    task = await _lock_task(db, task_access.task.id)
    if task is None or task.board_id != board.id:
        raise CompanyNotFoundError("Задача не найдена")
    confirmed = confirm or (
        confirm_title is not None and confirm_title.strip() == task.title.strip()
    )
    if not confirmed:
        raise CompanyError("Подтвердите удаление задачи", status_code=400)
    _check_task_version(task, board, expected_task_version)
    now = utc_now()
    column_id = task.column_id
    removed_position = task.position
    was_active = task.archived_at is None
    try:
        await db.execute(
            delete(Task).where(Task.id == task.id).execution_options(synchronize_session=False)
        )
        if was_active:
            await _compact_column_after_position(db, column_id, removed_position, now)
        board.version += 1
        board.updated_at = now
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def _move_within_column(
    db: AsyncSession,
    board: Board,
    task: Task,
    data: TaskMoveRequest,
    *,
    project_id: uuid.UUID,
    access: ProjectAccess,
) -> TaskMoveResponse:
    source_column_id = task.column_id
    summary = await _column_position_summary(db, [source_column_id])
    count, _min_position, _max_position = summary[source_column_id]
    if data.target_position >= count:
        raise CompanyError(
            "Некорректная позиция задачи",
            status_code=422,
            details={"max_position": count - 1},
        )
    now = utc_now()
    if _is_compact(summary[source_column_id]):
        old_index = task.position
        new_index = data.target_position
        if old_index == new_index:
            return TaskMoveResponse(
                task_id=task.id,
                project_id=project_id,
                board_id=board.id,
                board_version=board.version,
                task_version=task.version,
                column_id=task.column_id,
                position=task.position,
                completed_at=task.completed_at,
            )
        low, high = sorted((old_index, new_index))
        rows = list(
            (
                await db.execute(
                    select(Task.id, Task.position, Task.version)
                    .where(
                        Task.column_id == source_column_id,
                        Task.archived_at.is_(None),
                        Task.position.between(low, high),
                    )
                    .order_by(Task.position, Task.id)
                )
            ).all()
        )
        mapping: dict[uuid.UUID, int] = {}
        old_versions = {row_id: version for row_id, _position, version in rows}
        for row_id, position, _version in rows:
            if row_id == task.id:
                mapping[row_id] = new_index
            elif old_index < new_index:
                mapping[row_id] = position - 1
            else:
                mapping[row_id] = position + 1
        affected_tasks = [
            MovedTaskResult(
                id=row_id,
                column_id=source_column_id,
                position=mapping[row_id],
                version=old_versions[row_id] + 1,
            )
            for row_id in mapping
        ]
        changes: dict[str, object] = {"position": new_index}
    else:
        rows = list(
            (
                await db.execute(
                    select(Task.id, Task.position, Task.version)
                    .where(
                        Task.column_id == source_column_id,
                        Task.archived_at.is_(None),
                    )
                    .order_by(Task.position, Task.id)
                )
            ).all()
        )
        ordered_ids = [row_id for row_id, _position, _version in rows]
        old_index = ordered_ids.index(task.id)
        new_index = data.target_position
        if old_index == new_index:
            return TaskMoveResponse(
                task_id=task.id,
                project_id=project_id,
                board_id=board.id,
                board_version=board.version,
                task_version=task.version,
                column_id=task.column_id,
                position=task.position,
                completed_at=task.completed_at,
            )
        ordered_ids.pop(old_index)
        ordered_ids.insert(new_index, task.id)
        old_positions = {row_id: position for row_id, position, _version in rows}
        old_versions = {row_id: version for row_id, _position, version in rows}
        mapping = {
            row_id: index
            for index, row_id in enumerate(ordered_ids)
            if row_id == task.id or old_positions[row_id] != index
        }
        affected_tasks = [
            MovedTaskResult(
                id=row_id,
                column_id=source_column_id,
                position=mapping[row_id],
                version=old_versions[row_id] + 1,
            )
            for row_id in mapping
        ]
        changes = {"position": new_index}
    try:
        await _apply_task_position_mapping(db, mapping, now=now)
        board.version += 1
        board.updated_at = now
        await _add_event(
            db,
            task_id=task.id,
            actor_id=access.user_id,
            event_type="moved",
            changes=changes,
            now=now,
        )
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError(
            "Не удалось переместить задачу. Обновите доску и повторите действие",
            status_code=409,
        ) from exc
    except Exception:
        await db.rollback()
        raise
    return TaskMoveResponse(
        task_id=task.id,
        project_id=project_id,
        board_id=board.id,
        board_version=board.version,
        task_version=task.version + 1,
        column_id=task.column_id,
        position=new_index,
        completed_at=task.completed_at,
        affected_tasks=affected_tasks,
    )


async def _move_between_columns(
    db: AsyncSession,
    board: Board,
    task: Task,
    data: TaskMoveRequest,
    *,
    project_id: uuid.UUID,
    access: ProjectAccess,
) -> TaskMoveResponse:
    source_column_id = task.column_id
    target_column = await _get_column(db, data.target_column_id, board.id)
    if target_column is None:
        raise CompanyNotFoundError("Колонка не найдена")
    summary = await _column_position_summary(db, [source_column_id, target_column.id])
    source_summary = summary[source_column_id]
    target_summary = summary[target_column.id]
    source_count = source_summary[0]
    target_count = target_summary[0]
    if data.target_position > target_count:
        raise CompanyError(
            "Некорректная позиция задачи",
            status_code=422,
            details={"max_position": target_count},
        )
    now = utc_now()
    if target_column.is_completed:
        new_completed_at = task.completed_at if task.completed_at is not None else now
    else:
        new_completed_at = None
    completed_changed = new_completed_at != task.completed_at
    if _is_compact(source_summary) and _is_compact(target_summary):
        old_index = task.position
        new_index = data.target_position
        conditions = []
        if source_count > old_index + 1:
            conditions.append(
                and_(
                    Task.column_id == source_column_id,
                    Task.position > old_index,
                )
            )
        if target_count > new_index:
            conditions.append(
                and_(
                    Task.column_id == target_column.id,
                    Task.position >= new_index,
                )
            )
        rows: list[tuple[uuid.UUID, uuid.UUID, int, int]] = []
        if conditions:
            rows = list(
                (
                    await db.execute(
                        select(Task.id, Task.column_id, Task.position, Task.version)
                        .where(
                            Task.archived_at.is_(None),
                            or_(*conditions),
                        )
                        .order_by(Task.column_id, Task.position, Task.id)
                    )
                ).all()
            )
        mapping: dict[uuid.UUID, int] = {task.id: new_index}
        old_columns = {task.id: source_column_id}
        old_versions = {task.id: task.version}
        for row_id, column_id, position, version in rows:
            old_columns[row_id] = column_id
            old_versions[row_id] = version
            if column_id == source_column_id:
                mapping[row_id] = position - 1
            else:
                mapping[row_id] = position + 1
    else:
        rows = list(
            (
                await db.execute(
                    select(Task.id, Task.column_id, Task.position, Task.version)
                    .where(
                        Task.column_id.in_([source_column_id, target_column.id]),
                        Task.archived_at.is_(None),
                    )
                    .order_by(Task.column_id, Task.position, Task.id)
                )
            ).all()
        )
        source_rows = [
            (row_id, position)
            for row_id, column_id, position, _version in rows
            if column_id == source_column_id
        ]
        target_rows = [
            (row_id, position)
            for row_id, column_id, position, _version in rows
            if column_id == target_column.id
        ]
        source_ids = [row_id for row_id, _position in source_rows]
        target_ids = [row_id for row_id, _position in target_rows]
        new_index = data.target_position
        old_positions = {row_id: position for row_id, _column_id, position, _version in rows}
        old_columns = {row_id: column_id for row_id, column_id, _position, _version in rows}
        old_versions = {row_id: version for row_id, _column_id, _position, version in rows}
        new_target_order = target_ids[:new_index] + [task.id] + target_ids[new_index:]
        source_remaining_ids = [row_id for row_id in source_ids if row_id != task.id]
        mapping = {task.id: new_index}
        old_columns[task.id] = target_column.id
        old_versions[task.id] = task.version
        for index, row_id in enumerate(new_target_order):
            if row_id == task.id:
                continue
            if old_positions[row_id] != index:
                mapping[row_id] = index
        for index, row_id in enumerate(source_remaining_ids):
            if old_positions[row_id] != index:
                mapping[row_id] = index
    affected_tasks = [
        MovedTaskResult(
            id=row_id,
            column_id=(target_column.id if row_id == task.id else old_columns[row_id]),
            position=mapping[row_id],
            version=old_versions[row_id] + 1,
        )
        for row_id in mapping
    ]
    changes: dict[str, object] = {
        "column_id": target_column.id,
        "position": new_index,
    }
    if completed_changed:
        changes["completed_at"] = new_completed_at
    try:
        await _apply_task_position_mapping(
            db,
            mapping,
            now=now,
            moved_task_id=task.id,
            target_column_id=target_column.id,
            moved_completed_at=new_completed_at,
            completed_changed=completed_changed,
        )
        board.version += 1
        board.updated_at = now
        await _add_event(
            db,
            task_id=task.id,
            actor_id=access.user_id,
            event_type="moved",
            changes=changes,
            now=now,
        )
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError(
            "Не удалось переместить задачу. Обновите доску и повторите действие",
            status_code=409,
        ) from exc
    except Exception:
        await db.rollback()
        raise
    response_completed_at = new_completed_at
    if response_completed_at is not None and task.created_at.tzinfo is not None:
        response_completed_at = response_completed_at.astimezone(task.created_at.tzinfo)
    return TaskMoveResponse(
        task_id=task.id,
        project_id=project_id,
        board_id=board.id,
        board_version=board.version,
        task_version=task.version + 1,
        column_id=target_column.id,
        position=new_index,
        completed_at=response_completed_at,
        affected_tasks=affected_tasks,
    )


def _move_order_conflict(board: Board, task: Task) -> CompanyError:
    return CompanyError(
        "Порядок карточек изменился. Обновите доску и повторите перемещение",
        status_code=409,
        details={
            "task_id": str(task.id),
            "task_version": task.version,
            "board_version": board.version,
            "column_id": str(task.column_id),
            "position": task.position,
        },
    )


async def _active_column_task_ids(
    db: AsyncSession,
    board_id: uuid.UUID,
    column_id: uuid.UUID,
    *,
    require_column: bool,
) -> list[uuid.UUID]:
    if require_column:
        rows = (
            await db.execute(
                select(BoardColumn.id, Task.id)
                .outerjoin(
                    Task,
                    and_(
                        Task.column_id == BoardColumn.id,
                        Task.board_id == board_id,
                        Task.archived_at.is_(None),
                    ),
                )
                .where(
                    BoardColumn.id == column_id,
                    BoardColumn.board_id == board_id,
                )
                .order_by(Task.position, Task.id)
            )
        ).all()
        if not rows:
            raise CompanyNotFoundError("Колонка не найдена")
        return [task_id for _column_id, task_id in rows if task_id is not None]
    return list(
        (
            await db.execute(
                select(Task.id)
                .where(
                    Task.column_id == column_id,
                    Task.board_id == board_id,
                    Task.archived_at.is_(None),
                )
                .order_by(Task.position, Task.id)
            )
        )
        .scalars()
        .all()
    )


def _anchor_target_position(
    ordered_task_ids: list[uuid.UUID],
    prev_task_id: uuid.UUID | None,
    next_task_id: uuid.UUID | None,
) -> int:
    if prev_task_id is None and next_task_id is None:
        if ordered_task_ids:
            raise ValueError("Колонка больше не пуста")
        return 0
    if prev_task_id is None:
        assert next_task_id is not None
        next_index = ordered_task_ids.index(next_task_id)
        if next_index != 0:
            raise ValueError("Перед соседней карточкой уже есть другие")
        return 0
    prev_index = ordered_task_ids.index(prev_task_id)
    if next_task_id is None:
        if prev_index != len(ordered_task_ids) - 1:
            raise ValueError("После соседней карточки уже есть другие")
        return len(ordered_task_ids)
    next_index = ordered_task_ids.index(next_task_id)
    if next_index != prev_index + 1:
        raise ValueError("Соседние карточки больше не стоят рядом")
    return next_index


async def _resolve_anchor_move_position(
    db: AsyncSession,
    board: Board,
    task: Task,
    data: TaskMoveRequest,
) -> int:
    same_column = data.target_column_id == task.column_id
    ordered_ids = await _active_column_task_ids(
        db,
        board.id,
        data.target_column_id,
        require_column=not same_column,
    )
    if same_column:
        try:
            ordered_ids.remove(task.id)
        except ValueError as exc:
            raise _move_order_conflict(board, task) from exc
    try:
        return _anchor_target_position(
            ordered_ids,
            data.target_prev_task_id,
            data.target_next_task_id,
        )
    except ValueError as exc:
        raise _move_order_conflict(board, task) from exc


async def move_task(
    db: AsyncSession,
    task_access: TaskAccess,
    data: TaskMoveRequest,
) -> TaskMoveResponse:
    board, project = await _lock_board_with_project(db, task_access.board.id)
    fresh_access = await build_project_access(db, project, task_access.user_id)
    task = await _lock_task(db, task_access.task.id)
    if task is None or task.board_id != board.id:
        raise CompanyNotFoundError("Задача не найдена")
    if not fresh_access.can(Permission.TASK_VIEW.value):
        raise PermissionDeniedError()
    can_move = fresh_access.can(Permission.TASK_MOVE.value)
    can_move_assigned = fresh_access.can(Permission.TASK_MOVE_ASSIGNED.value) and (
        task.assignee_member_id == fresh_access.member_id
    )
    if not (can_move or can_move_assigned):
        raise PermissionDeniedError("Недостаточно прав для перемещения задачи")
    _ensure_project_writable(project)
    if task.archived_at is not None:
        raise CompanyError("Нельзя перемещать архивную задачу", status_code=409)
    anchor_mode = "target_prev_task_id" in data.model_fields_set
    if not anchor_mode or data.expected_board_version > board.version:
        _check_board_version(board, task, data.expected_board_version)
    _check_task_version(task, board, data.expected_task_version)
    effective_data = data
    if anchor_mode:
        target_position = await _resolve_anchor_move_position(db, board, task, data)
        effective_data = data.model_copy(update={"target_position": target_position})
    if effective_data.target_column_id == task.column_id:
        return await _move_within_column(
            db,
            board,
            task,
            effective_data,
            project_id=fresh_access.project.id,
            access=fresh_access,
        )
    return await _move_between_columns(
        db,
        board,
        task,
        effective_data,
        project_id=fresh_access.project.id,
        access=fresh_access,
    )


async def list_task_history(
    db: AsyncSession,
    task_access: TaskAccess,
    *,
    limit: int = DEFAULT_EVENT_PAGE_SIZE,
    offset: int = 0,
) -> TaskHistoryResponse:
    if limit < 1 or limit > MAX_EVENT_PAGE_SIZE:
        raise CompanyError("Некорректный размер страницы", status_code=422)
    if offset < 0 or offset > MAX_EVENT_OFFSET:
        raise CompanyError("Некорректное смещение", status_code=422)
    total = int(
        await db.scalar(
            select(func.count())
            .select_from(TaskEvent)
            .where(TaskEvent.task_id == task_access.task.id)
        )
        or 0
    )
    result = await db.execute(
        select(TaskEvent, User.display_name, User.email)
        .outerjoin(User, User.id == TaskEvent.actor_id)
        .where(TaskEvent.task_id == task_access.task.id)
        .order_by(TaskEvent.created_at.desc(), TaskEvent.id.desc())
        .limit(limit)
        .offset(offset)
    )
    items: list[TaskEventResponse] = []
    for event, display_name, email in result.all():
        actor_label = None
        if event.actor_id is not None and email:
            actor_label = display_name or mask_email(email)
        items.append(
            TaskEventResponse(
                id=event.id,
                task_id=event.task_id,
                actor_id=event.actor_id,
                actor_label=actor_label,
                event_type=event.event_type,
                created_at=event.created_at,
                changes=event.changes,
            )
        )
    return TaskHistoryResponse(items=items, total=total, limit=limit, offset=offset)


async def lock_company_boards_for_update(
    db: AsyncSession,
    company_id: uuid.UUID,
) -> list[uuid.UUID]:
    result = await db.execute(
        select(Board.id)
        .join(Project, Project.id == Board.project_id)
        .where(Project.company_id == company_id)
        .order_by(Board.id)
        .with_for_update(of=Board)
    )
    return list(result.scalars().all())


async def _clear_assignment_rows(
    db: AsyncSession,
    rows: list[tuple[uuid.UUID, uuid.UUID]],
    *,
    actor_id: uuid.UUID,
) -> None:
    if not rows:
        return
    task_ids = sorted({task_id for task_id, _board_id in rows}, key=str)
    board_ids = sorted({board_id for _task_id, board_id in rows}, key=str)
    now = utc_now()
    await db.execute(
        update(Task)
        .where(Task.id.in_(task_ids))
        .values(
            assignee_member_id=None,
            version=Task.version + 1,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    board_update_result = await db.execute(
        update(Board)
        .where(Board.id.in_(board_ids))
        .values(version=Board.version + 1, updated_at=now)
        .returning(Board.id, Board.version)
        .execution_options(synchronize_session=False)
    )
    for board_id, board_version in board_update_result.all():
        await publish_board_changed(db, board_id, board_version)
    await db.execute(
        insert(TaskEvent),
        [
            {
                "id": uuid.uuid4(),
                "task_id": task_id,
                "actor_id": actor_id,
                "event_type": "assignee_removed",
                "created_at": now,
                "changes": {"assignee_member_id": None},
            }
            for task_id in task_ids
        ],
    )


async def clear_assignments_for_member(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    company_member_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
) -> None:
    statement = (
        select(Task.id, Task.board_id)
        .join(Board, Board.id == Task.board_id)
        .join(Project, Project.id == Board.project_id)
        .where(
            Project.company_id == company_id,
            Task.assignee_member_id == company_member_id,
        )
    )
    if project_id is not None:
        statement = statement.where(Project.id == project_id)
    rows = list((await db.execute(statement)).all())
    await _clear_assignment_rows(db, rows, actor_id=actor_id)


async def reconcile_assignments_for_members(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    actor_id: uuid.UUID,
    member_ids: Iterable[uuid.UUID] | None = None,
    project_id: uuid.UUID | None = None,
) -> None:
    company = (
        await db.execute(
            select(Company)
            .where(Company.id == company_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if company is None:
        return
    statement = (
        select(
            Task.id,
            Task.board_id,
            Task.assignee_member_id,
            Project.id,
            Project.visibility,
        )
        .join(Board, Board.id == Task.board_id)
        .join(Project, Project.id == Board.project_id)
        .where(
            Project.company_id == company_id,
            Task.assignee_member_id.is_not(None),
        )
    )
    selected_member_ids = list(member_ids) if member_ids is not None else None
    if selected_member_ids is not None:
        if not selected_member_ids:
            return
        statement = statement.where(Task.assignee_member_id.in_(selected_member_ids))
    if project_id is not None:
        statement = statement.where(Project.id == project_id)
    candidate_rows = list((await db.execute(statement)).all())
    if not candidate_rows:
        return

    candidate_member_ids = sorted(
        {row[2] for row in candidate_rows if row[2] is not None},
        key=str,
    )
    member_rows = (
        await db.execute(
            select(CompanyMember, CompanyRole)
            .join(
                CompanyRole,
                and_(
                    CompanyRole.id == CompanyMember.role_id,
                    CompanyRole.company_id == CompanyMember.company_id,
                ),
            )
            .where(
                CompanyMember.company_id == company_id,
                CompanyMember.id.in_(candidate_member_ids),
            )
        )
    ).all()
    members: dict[uuid.UUID, tuple[CompanyMember, CompanyRole]] = {
        member.id: (member, role) for member, role in member_rows
    }
    private_project_ids = sorted(
        {row[3] for row in candidate_rows if row[4] == "private"},
        key=str,
    )
    project_members: set[tuple[uuid.UUID, uuid.UUID]] = set()
    if private_project_ids:
        membership_rows = (
            await db.execute(
                select(ProjectMember.company_member_id, ProjectMember.project_id).where(
                    ProjectMember.company_id == company_id,
                    ProjectMember.company_member_id.in_(candidate_member_ids),
                    ProjectMember.project_id.in_(private_project_ids),
                )
            )
        ).all()
        project_members = {
            (member_id, row_project_id) for member_id, row_project_id in membership_rows
        }

    permissions_by_role: dict[uuid.UUID, frozenset[str]] = {}

    async def _effective_permissions(member: CompanyMember, role: CompanyRole) -> frozenset[str]:
        if member.user_id == company.owner_id:
            return frozenset(permission.value for permission in Permission)
        if role.system_key == "owner":
            return frozenset()
        if role.id not in permissions_by_role:
            permissions_by_role[role.id] = await load_role_permissions(db, role.id)
        return permissions_by_role[role.id]

    invalid_rows: list[tuple[uuid.UUID, uuid.UUID]] = []
    for task_id, board_id, assignee_member_id, row_project_id, visibility in candidate_rows:
        member_data = members.get(assignee_member_id)
        if member_data is None:
            invalid_rows.append((task_id, board_id))
            continue
        member, role = member_data
        permissions = await _effective_permissions(member, role)
        if not has_permission(permissions, Permission.PROJECT_VIEW.value) or not has_permission(
            permissions, Permission.TASK_VIEW.value
        ):
            invalid_rows.append((task_id, board_id))
            continue
        if (
            visibility == "private"
            and member.user_id != company.owner_id
            and (member.id, row_project_id) not in project_members
        ):
            invalid_rows.append((task_id, board_id))
    await _clear_assignment_rows(db, invalid_rows, actor_id=actor_id)


async def list_archived_tasks(
    db: AsyncSession,
    project_access: ProjectAccess,
    *,
    limit: int = DEFAULT_EVENT_PAGE_SIZE,
    offset: int = 0,
) -> ArchivedTaskListResponse:
    if not project_access.can(Permission.TASK_VIEW.value):
        raise PermissionDeniedError()
    if limit < 1 or limit > MAX_EVENT_PAGE_SIZE:
        raise CompanyError("Некорректный размер страницы", status_code=422)
    if offset < 0 or offset > MAX_EVENT_OFFSET:
        raise CompanyError("Некорректное смещение", status_code=422)
    base_filters = (
        Board.project_id == project_access.project.id,
        Task.archived_at.is_not(None),
    )
    total = int(
        await db.scalar(
            select(func.count())
            .select_from(Task)
            .join(Board, Board.id == Task.board_id)
            .where(*base_filters)
        )
        or 0
    )
    result = await db.execute(
        select(
            Task.id,
            Task.column_id,
            Task.title,
            Task.priority,
            Task.due_date,
            Task.assignee_member_id,
            Task.position,
            Task.version,
            Task.completed_at,
            Task.archived_at,
            User.display_name,
            User.email,
        )
        .join(Board, Board.id == Task.board_id)
        .outerjoin(CompanyMember, CompanyMember.id == Task.assignee_member_id)
        .outerjoin(User, User.id == CompanyMember.user_id)
        .where(*base_filters)
        .order_by(Task.archived_at.desc(), Task.id.desc())
        .limit(limit)
        .offset(offset)
    )
    items: list[ArchivedTaskSummary] = []
    for (
        task_id,
        column_id,
        title,
        priority,
        due_date,
        assignee_member_id,
        position,
        version,
        completed_at,
        archived_at,
        display_name,
        email,
    ) in result.all():
        assignee_label = None
        if assignee_member_id is not None and email:
            assignee_label = display_name or mask_email(email)
        items.append(
            ArchivedTaskSummary(
                id=task_id,
                column_id=column_id,
                title=title,
                priority=priority,
                due_date=due_date,
                assignee_member_id=assignee_member_id,
                assignee_label=assignee_label,
                position=position,
                version=version,
                completed_at=completed_at,
                archived_at=archived_at,
            )
        )
    return ArchivedTaskListResponse(items=items, total=total, limit=limit, offset=offset)


async def list_board_columns(
    db: AsyncSession,
    board_id: uuid.UUID,
) -> list[BoardColumn]:
    result = await db.execute(
        select(BoardColumn)
        .where(BoardColumn.board_id == board_id)
        .order_by(BoardColumn.position, BoardColumn.id)
    )
    return list(result.scalars().all())
