import uuid
from datetime import UTC, date, datetime

from sqlalchemy import and_, case, delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.boards.models import Board, BoardColumn
from app.modules.companies.exceptions import (
    CompanyError,
    CompanyNotFoundError,
    PermissionDeniedError,
)
from app.modules.companies.invitations import mask_email
from app.modules.companies.models import (
    Company,
    CompanyMember,
    CompanyRole,
)
from app.modules.companies.permissions import Permission, has_permission
from app.modules.companies.service import load_role_permissions
from app.modules.projects.dependencies import ProjectAccess
from app.modules.projects.models import Project, ProjectMember
from app.modules.tasks.dependencies import TaskAccess
from app.modules.tasks.models import Task, TaskEvent
from app.modules.tasks.schemas import (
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

TEMP_POSITION_OFFSET = 1_000_000
MOVED_TEMP_POSITION = 2_000_000
DEFAULT_EVENT_PAGE_SIZE = 20
MAX_EVENT_PAGE_SIZE = 100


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


async def _lock_board(db: AsyncSession, board_id: uuid.UUID) -> Board:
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
    return board


async def _lock_task(db: AsyncSession, task_id: uuid.UUID) -> Task | None:
    return (
        await db.execute(
            select(Task)
            .where(Task.id == task_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _ensure_project_active(db: AsyncSession, project_id: uuid.UUID) -> None:
    row = (
        await db.execute(select(Project.archived_at).where(Project.id == project_id))
    ).one_or_none()
    if row is None:
        raise CompanyNotFoundError("Проект не найден")
    if row[0] is not None:
        raise CompanyError(
            "Проект находится в архиве и доступен только для чтения",
            status_code=409,
        )


def _check_task_version(task: Task, board: Board, expected: int | None) -> None:
    if expected is not None and task.version != expected:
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


async def _update_task_positions(
    db: AsyncSession,
    mapping: dict[uuid.UUID, int],
    *,
    now: datetime,
    increment_version: bool = True,
) -> None:
    if not mapping:
        return
    ids = list(mapping.keys())
    await db.execute(
        update(Task)
        .where(Task.id.in_(ids))
        .values(position=Task.position + TEMP_POSITION_OFFSET)
        .execution_options(synchronize_session=False)
    )
    values: dict[str, object] = {"position": case(mapping, value=Task.id)}
    if increment_version:
        values["version"] = Task.version + 1
        values["updated_at"] = now
    await db.execute(
        update(Task)
        .where(Task.id.in_(ids))
        .values(**values)
        .execution_options(synchronize_session=False)
    )


async def _finalize_task_positions(
    db: AsyncSession,
    final_mapping: dict[uuid.UUID, int],
    changed_ids: set[uuid.UUID],
    *,
    now: datetime,
) -> None:
    if final_mapping:
        await db.execute(
            update(Task)
            .where(Task.id.in_(list(final_mapping.keys())))
            .values(position=case(final_mapping, value=Task.id))
            .execution_options(synchronize_session=False)
        )
    if changed_ids:
        await db.execute(
            update(Task)
            .where(Task.id.in_(list(changed_ids)))
            .values(version=Task.version + 1, updated_at=now)
            .execution_options(synchronize_session=False)
        )


async def _compact_active_column(
    db: AsyncSession,
    column_id: uuid.UUID,
    now: datetime,
    *,
    exclude_task_id: uuid.UUID | None = None,
) -> None:
    rows = list(
        (
            await db.execute(
                select(Task.id, Task.position).where(
                    Task.column_id == column_id,
                    Task.archived_at.is_(None),
                )
            )
        ).all()
    )
    rows.sort(key=lambda row: (row[1], str(row[0])))
    mapping = {
        task_id: index
        for index, (task_id, position) in enumerate(rows)
        if task_id != exclude_task_id and position != index
    }
    await _update_task_positions(db, mapping, now=now)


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
    if not project_access.can(Permission.TASK_CREATE.value):
        raise PermissionDeniedError()
    if data.assignee_member_id is not None and not project_access.can(Permission.TASK_ASSIGN.value):
        raise PermissionDeniedError("Для назначения исполнителя нужно право task.assign")
    if data.assignee_member_id is not None:
        await _lock_company(db, project_access.project.company_id)
    try:
        board = (
            await db.execute(
                select(Board)
                .where(Board.project_id == project_access.project.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if board is None:
            raise CompanyNotFoundError("Доска не найдена")
        await _ensure_project_active(db, project_access.project.id)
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
                project_access.project,
                project_access.company_access.company.owner_id,
                data.assignee_member_id,
            )
        max_position = await db.scalar(
            select(func.coalesce(func.max(Task.position) + 1, 0)).where(
                Task.column_id == column.id,
                Task.archived_at.is_(None),
            )
        )
        position = int(max_position or 0)
        now = utc_now()
        task = Task(
            board_id=board.id,
            column_id=column.id,
            title=data.title,
            description=data.description,
            creator_id=project_access.user_id,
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
            actor_id=project_access.user_id,
            event_type="created",
            changes=event_changes,
            now=now,
        )
        board.version += 1
        board.updated_at = now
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
    if not task_access.can(Permission.TASK_EDIT.value):
        raise PermissionDeniedError()
    board = await _lock_board(db, task_access.board.id)
    await _ensure_project_active(db, board.project_id)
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
    if not task_access.can(Permission.TASK_ASSIGN.value):
        raise PermissionDeniedError()
    if data.assignee_member_id is not None:
        await _lock_company(db, task_access.project_access.project.company_id)
    try:
        board = await _lock_board(db, task_access.board.id)
        await _ensure_project_active(db, board.project_id)
        task = await _lock_task(db, task_access.task.id)
        if task is None or task.board_id != board.id:
            raise CompanyNotFoundError("Задача не найдена")
        _check_task_version(task, board, data.expected_task_version)
        if task.assignee_member_id == data.assignee_member_id:
            return task, board.version
        if data.assignee_member_id is not None:
            await _validate_assignee(
                db,
                task_access.project_access.project,
                task_access.project_access.company_access.company.owner_id,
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
            actor_id=task_access.user_id,
            event_type="assignee_changed",
            changes={"assignee_member_id": data.assignee_member_id},
            now=now,
        )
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
    if not task_access.can(Permission.TASK_EDIT.value):
        raise PermissionDeniedError()
    board = await _lock_board(db, task_access.board.id)
    await _ensure_project_active(db, board.project_id)
    task = await _lock_task(db, task_access.task.id)
    if task is None or task.board_id != board.id:
        raise CompanyNotFoundError("Задача не найдена")
    _check_task_version(task, board, data.expected_task_version)
    if task.archived_at is not None:
        raise CompanyError("Задача уже находится в архиве", status_code=409)
    now = utc_now()
    column_id = task.column_id
    try:
        task.archived_at = now
        task.version += 1
        task.updated_at = now
        board.version += 1
        board.updated_at = now
        await _compact_active_column(db, column_id, now)
        await _add_event(
            db,
            task_id=task.id,
            actor_id=task_access.user_id,
            event_type="archived",
            changes={"archived_at": now},
            now=now,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await db.refresh(task)
    return task, board.version


async def restore_task(
    db: AsyncSession,
    task_access: TaskAccess,
    data: TaskArchiveRequest,
) -> tuple[Task, int]:
    if not task_access.can(Permission.TASK_EDIT.value):
        raise PermissionDeniedError()
    board = await _lock_board(db, task_access.board.id)
    await _ensure_project_active(db, board.project_id)
    task = await _lock_task(db, task_access.task.id)
    if task is None or task.board_id != board.id:
        raise CompanyNotFoundError("Задача не найдена")
    _check_task_version(task, board, data.expected_task_version)
    if task.archived_at is None:
        raise CompanyError("Задача не находится в архиве", status_code=409)
    column = await _get_column(db, task.column_id, board.id)
    if column is None:
        raise CompanyNotFoundError("Колонка не найдена")
    max_position = await db.scalar(
        select(func.coalesce(func.max(Task.position) + 1, 0)).where(
            Task.column_id == column.id,
            Task.archived_at.is_(None),
        )
    )
    position = int(max_position or 0)
    now = utc_now()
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
            actor_id=task_access.user_id,
            event_type="restored",
            changes=changes,
            now=now,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await db.refresh(task)
    return task, board.version


async def delete_task(
    db: AsyncSession,
    task_access: TaskAccess,
    *,
    confirm: bool,
    confirm_title: str | None,
    expected_task_version: int | None,
) -> None:
    if not task_access.can(Permission.TASK_DELETE.value):
        raise PermissionDeniedError()
    board = await _lock_board(db, task_access.board.id)
    await _ensure_project_active(db, board.project_id)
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
    was_active = task.archived_at is None
    try:
        await db.execute(
            delete(Task).where(Task.id == task.id).execution_options(synchronize_session=False)
        )
        if was_active:
            await _compact_active_column(db, column_id, now)
        board.version += 1
        board.updated_at = now
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def move_task(
    db: AsyncSession,
    task_access: TaskAccess,
    data: TaskMoveRequest,
) -> TaskMoveResponse:
    access = task_access.project_access
    board = await _lock_board(db, task_access.board.id)
    await _ensure_project_active(db, board.project_id)
    task = await _lock_task(db, task_access.task.id)
    if task is None or task.board_id != board.id:
        raise CompanyNotFoundError("Задача не найдена")
    can_move = access.can(Permission.TASK_MOVE.value)
    can_move_assigned = access.can(Permission.TASK_MOVE_ASSIGNED.value) and (
        task.assignee_member_id == access.member_id
    )
    if not (can_move or can_move_assigned):
        raise PermissionDeniedError("Недостаточно прав для перемещения задачи")
    if task.archived_at is not None:
        raise CompanyError("Нельзя перемещать архивную задачу", status_code=409)
    _check_board_version(board, task, data.expected_board_version)
    _check_task_version(task, board, data.expected_task_version)
    target_column = await _get_column(db, data.target_column_id, board.id)
    if target_column is None:
        raise CompanyNotFoundError("Колонка не найдена")
    source_column_id = task.column_id
    column_ids = list({source_column_id, target_column.id})
    rows = list(
        (
            await db.execute(
                select(Task.id, Task.column_id, Task.position)
                .where(
                    Task.board_id == board.id,
                    Task.archived_at.is_(None),
                    Task.column_id.in_(column_ids),
                )
                .order_by(Task.column_id, Task.position, Task.id)
            )
        ).all()
    )
    source_rows = sorted(
        [row for row in rows if row.column_id == source_column_id],
        key=lambda row: (row.position, str(row.id)),
    )
    target_rows = sorted(
        [row for row in rows if row.column_id == target_column.id],
        key=lambda row: (row.position, str(row.id)),
    )
    old_positions = {row.id: row.position for row in rows}
    source_ids = [row.id for row in source_rows]
    target_ids = [row.id for row in target_rows]
    if source_column_id == target_column.id:
        old_index = source_ids.index(task.id)
        remaining_ids = [row_id for row_id in source_ids if row_id != task.id]
        if data.target_position > len(remaining_ids):
            raise CompanyError(
                "Некорректная позиция задачи",
                status_code=422,
                details={"max_position": len(remaining_ids)},
            )
        if data.target_position == old_index:
            return TaskMoveResponse(
                task_id=task.id,
                project_id=access.project.id,
                board_id=board.id,
                board_version=board.version,
                task_version=task.version,
                column_id=task.column_id,
                position=task.position,
                completed_at=task.completed_at,
            )
        new_order_ids = (
            remaining_ids[: data.target_position]
            + [task.id]
            + remaining_ids[data.target_position :]
        )
        final_mapping = {
            row_id: index for index, row_id in enumerate(new_order_ids) if row_id != task.id
        }
        changed_ids = {
            row_id
            for row_id, position in final_mapping.items()
            if old_positions[row_id] != position
        }
        now = utc_now()
        changes: dict[str, object] = {"position": data.target_position}
        try:
            await db.execute(
                update(Task)
                .where(Task.id.in_(source_ids))
                .values(position=Task.position + TEMP_POSITION_OFFSET)
                .execution_options(synchronize_session=False)
            )
            await _finalize_task_positions(
                db,
                final_mapping,
                changed_ids,
                now=now,
            )
            await db.execute(
                update(Task)
                .where(Task.id == task.id)
                .values(
                    position=data.target_position,
                    version=Task.version + 1,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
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
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    else:
        if data.target_position > len(target_ids):
            raise CompanyError(
                "Некорректная позиция задачи",
                status_code=422,
                details={"max_position": len(target_ids)},
            )
        target_new_order = (
            target_ids[: data.target_position] + [task.id] + target_ids[data.target_position :]
        )
        source_remaining_ids = [row_id for row_id in source_ids if row_id != task.id]
        now = utc_now()
        if target_column.is_completed:
            new_completed_at = task.completed_at if task.completed_at is not None else now
        else:
            new_completed_at = None
        completed_changed = new_completed_at != task.completed_at
        final_mapping: dict[uuid.UUID, int] = {}
        changed_ids: set[uuid.UUID] = set()
        for index, row_id in enumerate(target_new_order):
            if row_id == task.id:
                continue
            final_mapping[row_id] = index
            if old_positions[row_id] != index:
                changed_ids.add(row_id)
        for index, row_id in enumerate(source_remaining_ids):
            final_mapping[row_id] = index
            if old_positions[row_id] != index:
                changed_ids.add(row_id)
        changes = {"column_id": target_column.id, "position": data.target_position}
        if completed_changed:
            changes["completed_at"] = new_completed_at
        try:
            all_ids = [row.id for row in rows]
            await db.execute(
                update(Task)
                .where(Task.id.in_(all_ids))
                .values(position=Task.position + TEMP_POSITION_OFFSET)
                .execution_options(synchronize_session=False)
            )
            await db.execute(
                update(Task)
                .where(Task.id == task.id)
                .values(
                    column_id=target_column.id,
                    position=MOVED_TEMP_POSITION,
                    completed_at=new_completed_at,
                    version=Task.version + 1,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            await _finalize_task_positions(
                db,
                final_mapping,
                changed_ids,
                now=now,
            )
            await db.execute(
                update(Task)
                .where(Task.id == task.id)
                .values(position=data.target_position)
                .execution_options(synchronize_session=False)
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
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    await db.refresh(task)
    return TaskMoveResponse(
        task_id=task.id,
        project_id=access.project.id,
        board_id=board.id,
        board_version=board.version,
        task_version=task.version,
        column_id=task.column_id,
        position=task.position,
        completed_at=task.completed_at,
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
    if offset < 0:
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


async def clear_assignments_for_member(
    db: AsyncSession,
    *,
    company_id: uuid.UUID,
    company_member_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
) -> None:
    candidate_statement = (
        select(Task.board_id)
        .join(Board, Board.id == Task.board_id)
        .join(Project, Project.id == Board.project_id)
        .where(
            Project.company_id == company_id,
            Task.assignee_member_id == company_member_id,
        )
        .distinct()
    )
    if project_id is not None:
        candidate_statement = candidate_statement.where(Project.id == project_id)
    board_ids = sorted(
        (await db.execute(candidate_statement)).scalars().all(),
        key=lambda value: str(value),
    )
    if board_ids:
        await db.execute(
            select(Board).where(Board.id.in_(board_ids)).order_by(Board.id).with_for_update()
        )
    task_statement = (
        select(Task.id, Task.board_id)
        .join(Board, Board.id == Task.board_id)
        .join(Project, Project.id == Board.project_id)
        .where(
            Project.company_id == company_id,
            Task.assignee_member_id == company_member_id,
        )
    )
    if project_id is not None:
        task_statement = task_statement.where(Project.id == project_id)
    affected = list((await db.execute(task_statement)).all())
    now = utc_now()
    if affected:
        task_ids = [task_id for task_id, _board_id in affected]
        affected_board_ids = sorted(
            {board_id for _task_id, board_id in affected},
            key=lambda value: str(value),
        )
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
        await db.execute(
            update(Board)
            .where(Board.id.in_(affected_board_ids))
            .values(version=Board.version + 1, updated_at=now)
            .execution_options(synchronize_session=False)
        )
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
    delete_statement = delete(ProjectMember).where(
        ProjectMember.company_id == company_id,
        ProjectMember.company_member_id == company_member_id,
    )
    if project_id is not None:
        delete_statement = delete_statement.where(ProjectMember.project_id == project_id)
    await db.execute(delete_statement.execution_options(synchronize_session=False))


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
