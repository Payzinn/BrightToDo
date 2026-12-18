import uuid
from datetime import UTC, datetime

from sqlalchemy import case, delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.boards.dependencies import BoardAccess, ColumnAccess
from app.modules.boards.models import Board, BoardColumn
from app.modules.boards.schemas import (
    BoardColumnResponse,
    BoardResponse,
    BoardTaskSummary,
    ColumnCreate,
    ColumnMove,
    ColumnUpdate,
)
from app.modules.companies.exceptions import (
    CompanyError,
    CompanyNotFoundError,
    PermissionDeniedError,
)
from app.modules.companies.invitations import mask_email
from app.modules.companies.models import CompanyMember
from app.modules.companies.permissions import Permission
from app.modules.projects.dependencies import ProjectAccess
from app.modules.projects.models import Project
from app.modules.tasks.models import Task, TaskEvent
from app.modules.users.models import User

TEMP_POSITION_OFFSET = 1_000_000


def utc_now() -> datetime:
    return datetime.now(UTC)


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


def _check_expected_board_version(board: Board, expected: int | None) -> None:
    if expected is not None and board.version != expected:
        raise CompanyError(
            "Версия доски устарела. Обновите состояние доски и повторите действие",
            status_code=409,
            details={"board_version": board.version},
        )


async def _update_column_positions(
    db: AsyncSession,
    mapping: dict[uuid.UUID, int],
) -> None:
    if not mapping:
        return
    ids = list(mapping.keys())
    await db.execute(
        update(BoardColumn)
        .where(BoardColumn.id.in_(ids))
        .values(position=BoardColumn.position + TEMP_POSITION_OFFSET)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(BoardColumn)
        .where(BoardColumn.id.in_(ids))
        .values(position=case(mapping, value=BoardColumn.id))
        .execution_options(synchronize_session=False)
    )


async def create_column(
    db: AsyncSession,
    access: BoardAccess,
    data: ColumnCreate,
) -> tuple[BoardColumn, int]:
    if not access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    board = await _lock_board(db, access.board.id)
    await _ensure_project_active(db, board.project_id)
    _check_expected_board_version(board, data.expected_board_version)
    max_position = await db.scalar(
        select(func.coalesce(func.max(BoardColumn.position) + 1, 0)).where(
            BoardColumn.board_id == board.id
        )
    )
    position = int(max_position or 0)
    now = utc_now()
    column = BoardColumn(
        board_id=board.id,
        name=data.name,
        position=position,
        is_completed=data.is_completed,
        created_at=now,
        updated_at=now,
    )
    db.add(column)
    board.version += 1
    board.updated_at = now
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return column, board.version


async def update_column(
    db: AsyncSession,
    access: ColumnAccess,
    data: ColumnUpdate,
) -> tuple[BoardColumn, int]:
    if not access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    board = await _lock_board(db, access.board.id)
    await _ensure_project_active(db, board.project_id)
    _check_expected_board_version(board, data.expected_board_version)
    column = (
        await db.execute(
            select(BoardColumn)
            .where(
                BoardColumn.id == access.column.id,
                BoardColumn.board_id == board.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if column is None:
        raise CompanyNotFoundError("Колонка не найдена")

    fields = data.model_fields_set
    new_name = data.name if "name" in fields and data.name is not None else column.name
    new_is_completed = (
        data.is_completed
        if "is_completed" in fields and data.is_completed is not None
        else column.is_completed
    )
    if new_name == column.name and new_is_completed == column.is_completed:
        return column, board.version

    now = utc_now()
    if new_is_completed != column.is_completed:
        if new_is_completed:
            affected_ids = list(
                (
                    await db.execute(
                        select(Task.id).where(
                            Task.column_id == column.id,
                            Task.completed_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if affected_ids:
                await db.execute(
                    update(Task)
                    .where(Task.id.in_(affected_ids))
                    .values(
                        completed_at=now,
                        version=Task.version + 1,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                await db.execute(
                    insert(TaskEvent),
                    [
                        {
                            "id": uuid.uuid4(),
                            "task_id": task_id,
                            "actor_id": access.project_access.user_id,
                            "event_type": "completed",
                            "created_at": now,
                            "changes": {"completed_at": now.isoformat()},
                        }
                        for task_id in affected_ids
                    ],
                )
        else:
            affected_ids = list(
                (
                    await db.execute(
                        select(Task.id).where(
                            Task.column_id == column.id,
                            Task.completed_at.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            if affected_ids:
                await db.execute(
                    update(Task)
                    .where(Task.id.in_(affected_ids))
                    .values(
                        completed_at=None,
                        version=Task.version + 1,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                await db.execute(
                    insert(TaskEvent),
                    [
                        {
                            "id": uuid.uuid4(),
                            "task_id": task_id,
                            "actor_id": access.project_access.user_id,
                            "event_type": "reopened",
                            "created_at": now,
                            "changes": {"completed_at": None},
                        }
                        for task_id in affected_ids
                    ],
                )
        column.is_completed = new_is_completed
    column.name = new_name
    column.updated_at = now
    board.version += 1
    board.updated_at = now
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await db.refresh(column)
    return column, board.version


async def move_column(
    db: AsyncSession,
    access: ColumnAccess,
    data: ColumnMove,
) -> tuple[BoardColumn, int]:
    if not access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    board = await _lock_board(db, access.board.id)
    await _ensure_project_active(db, board.project_id)
    _check_expected_board_version(board, data.expected_board_version)
    columns = list(
        (
            await db.execute(
                select(BoardColumn)
                .where(BoardColumn.board_id == board.id)
                .order_by(BoardColumn.position, BoardColumn.id)
            )
        )
        .scalars()
        .all()
    )
    column = next((item for item in columns if item.id == access.column.id), None)
    if column is None:
        raise CompanyNotFoundError("Колонка не найдена")
    if data.position >= len(columns):
        raise CompanyError("Некорректная позиция колонки", status_code=422)
    current_index = columns.index(column)
    if current_index == data.position:
        return column, board.version
    columns.pop(current_index)
    columns.insert(data.position, column)
    mapping = {item.id: index for index, item in enumerate(columns)}
    now = utc_now()
    try:
        await _update_column_positions(db, mapping)
        await db.execute(
            update(BoardColumn)
            .where(BoardColumn.id == column.id)
            .values(updated_at=now)
            .execution_options(synchronize_session=False)
        )
        board.version += 1
        board.updated_at = now
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await db.refresh(column)
    return column, board.version


async def delete_column(
    db: AsyncSession,
    access: ColumnAccess,
    *,
    expected_board_version: int | None = None,
) -> None:
    if not access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    board = await _lock_board(db, access.board.id)
    await _ensure_project_active(db, board.project_id)
    _check_expected_board_version(board, expected_board_version)
    column = (
        await db.execute(
            select(BoardColumn)
            .where(
                BoardColumn.id == access.column.id,
                BoardColumn.board_id == board.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if column is None:
        raise CompanyNotFoundError("Колонка не найдена")
    columns = list(
        (
            await db.execute(
                select(BoardColumn)
                .where(BoardColumn.board_id == board.id)
                .order_by(BoardColumn.position, BoardColumn.id)
            )
        )
        .scalars()
        .all()
    )
    if len(columns) <= 1:
        raise CompanyError(
            "На доске должна остаться хотя бы одна колонка",
            status_code=409,
        )
    tasks_count = int(
        await db.scalar(select(func.count()).select_from(Task).where(Task.column_id == column.id))
        or 0
    )
    if tasks_count:
        raise CompanyError(
            "Нельзя удалить колонку с задачами. Сначала перенесите задачи",
            status_code=409,
        )
    now = utc_now()
    try:
        await db.execute(
            delete(BoardColumn)
            .where(BoardColumn.id == column.id)
            .execution_options(synchronize_session=False)
        )
        remaining = [item for item in columns if item.id != column.id]
        mapping = {item.id: index for index, item in enumerate(remaining) if item.position != index}
        await _update_column_positions(db, mapping)
        board.version += 1
        board.updated_at = now
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def get_board_state(
    db: AsyncSession,
    project_access: ProjectAccess,
) -> BoardResponse:
    if not project_access.can(Permission.TASK_VIEW.value):
        raise PermissionDeniedError()
    board = (
        await db.execute(select(Board).where(Board.project_id == project_access.project.id))
    ).scalar_one_or_none()
    if board is None:
        raise CompanyNotFoundError("Доска не найдена")
    columns = list(
        (
            await db.execute(
                select(BoardColumn)
                .where(BoardColumn.board_id == board.id)
                .order_by(BoardColumn.position, BoardColumn.id)
            )
        )
        .scalars()
        .all()
    )
    result = await db.execute(
        select(Task, User.display_name, User.email)
        .outerjoin(CompanyMember, CompanyMember.id == Task.assignee_member_id)
        .outerjoin(User, User.id == CompanyMember.user_id)
        .where(
            Task.board_id == board.id,
            Task.archived_at.is_(None),
        )
        .order_by(Task.column_id, Task.position, Task.id)
    )
    tasks_by_column: dict[uuid.UUID, list[BoardTaskSummary]] = {column.id: [] for column in columns}
    for task, display_name, email in result.all():
        if task.column_id not in tasks_by_column:
            continue
        assignee_label = None
        if task.assignee_member_id is not None and email:
            assignee_label = display_name or mask_email(email)
        tasks_by_column[task.column_id].append(
            BoardTaskSummary(
                id=task.id,
                column_id=task.column_id,
                title=task.title,
                priority=task.priority,
                due_date=task.due_date,
                assignee_member_id=task.assignee_member_id,
                assignee_label=assignee_label,
                position=task.position,
                version=task.version,
                completed_at=task.completed_at,
            )
        )
    return BoardResponse(
        id=board.id,
        project_id=board.project_id,
        version=board.version,
        updated_at=board.updated_at,
        columns=[
            BoardColumnResponse(
                id=column.id,
                name=column.name,
                position=column.position,
                is_completed=column.is_completed,
                tasks=tasks_by_column.get(column.id, []),
            )
            for column in columns
        ],
    )
