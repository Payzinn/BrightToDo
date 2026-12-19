import uuid
from datetime import UTC, datetime

from sqlalchemy import case, delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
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
from app.modules.projects.dependencies import ProjectAccess, build_project_access
from app.modules.projects.models import Project
from app.modules.realtime.notifications import publish_board_changed
from app.modules.tasks.models import Task, TaskEvent
from app.modules.users.models import User

MAX_DB_INTEGER = 2_147_483_647


def utc_now() -> datetime:
    return datetime.now(UTC)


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


def _ensure_project_writable(project: Project) -> None:
    if project.archived_at is not None:
        raise CompanyError(
            "Проект находится в архиве и доступен только для чтения",
            status_code=409,
        )


async def _load_board_access(
    db: AsyncSession,
    board_id: uuid.UUID,
    user_id: uuid.UUID,
    permission: str = Permission.PROJECT_EDIT.value,
) -> tuple[Board, Project, ProjectAccess]:
    board, project = await _lock_board_with_project(db, board_id)
    project_access = await build_project_access(db, project, user_id)
    if not project_access.can(permission):
        raise PermissionDeniedError()
    _ensure_project_writable(project)
    return board, project, project_access


def _check_expected_board_version(
    board: Board,
    expected: int,
    column: BoardColumn | None = None,
) -> None:
    if expected is None:
        raise CompanyError("Укажите ожидаемую версию доски", status_code=422)
    if board.version != expected:
        details: dict[str, object] = {"board_version": board.version}
        if column is not None:
            details.update(
                {
                    "column_id": str(column.id),
                    "name": column.name,
                    "position": column.position,
                    "is_completed": column.is_completed,
                }
            )
        raise CompanyError(
            "Версия доски устарела. Обновите состояние доски и повторите действие",
            status_code=409,
            details=details,
        )


async def _apply_column_positions(
    db: AsyncSession,
    mapping: dict[uuid.UUID, int],
    *,
    now: datetime,
    moved_column_id: uuid.UUID | None = None,
) -> None:
    if not mapping:
        return
    values: dict[str, object] = {
        "position": case(mapping, value=BoardColumn.id),
    }
    if moved_column_id is not None:
        values["updated_at"] = case(
            {moved_column_id: now},
            value=BoardColumn.id,
            else_=BoardColumn.updated_at,
        )
    await db.execute(
        update(BoardColumn)
        .where(BoardColumn.id.in_(list(mapping.keys())))
        .values(**values)
        .execution_options(synchronize_session=False)
    )


async def _next_column_position(
    db: AsyncSession,
    board_id: uuid.UUID,
    now: datetime,
) -> int:
    max_position = await db.scalar(
        select(func.max(BoardColumn.position)).where(BoardColumn.board_id == board_id)
    )
    if max_position is None:
        return 0
    next_position = int(max_position) + 1
    if next_position <= MAX_DB_INTEGER:
        return next_position
    rows = list(
        (
            await db.execute(
                select(BoardColumn.id, BoardColumn.position)
                .where(BoardColumn.board_id == board_id)
                .order_by(BoardColumn.position, BoardColumn.id)
            )
        ).all()
    )
    mapping = {
        column_id: index for index, (column_id, position) in enumerate(rows) if position != index
    }
    await _apply_column_positions(db, mapping, now=now)
    return len(rows)


async def create_column(
    db: AsyncSession,
    access: BoardAccess,
    data: ColumnCreate,
) -> tuple[BoardColumn, int]:
    board, _project, _project_access = await _load_board_access(
        db,
        access.board.id,
        access.project_access.user_id,
    )
    _check_expected_board_version(board, data.expected_board_version)
    now = utc_now()
    position = await _next_column_position(db, board.id, now)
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
    await publish_board_changed(db, board.id, board.version)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError(
            "Не удалось добавить колонку. Обновите доску и повторите действие",
            status_code=409,
        ) from exc
    except Exception:
        await db.rollback()
        raise
    return column, board.version


async def update_column(
    db: AsyncSession,
    access: ColumnAccess,
    data: ColumnUpdate,
) -> tuple[BoardColumn, int]:
    board, _project, _project_access = await _load_board_access(
        db,
        access.board.id,
        access.project_access.user_id,
    )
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
    _check_expected_board_version(board, data.expected_board_version, column)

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
    await publish_board_changed(db, board.id, board.version)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return column, board.version


async def move_column(
    db: AsyncSession,
    access: ColumnAccess,
    data: ColumnMove,
) -> tuple[BoardColumn, int]:
    board, _project, _project_access = await _load_board_access(
        db,
        access.board.id,
        access.project_access.user_id,
    )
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
    _check_expected_board_version(board, data.expected_board_version, column)
    count, min_position, max_position = (
        await db.execute(
            select(
                func.count(),
                func.min(BoardColumn.position),
                func.max(BoardColumn.position),
            ).where(BoardColumn.board_id == board.id)
        )
    ).one()
    total = int(count)
    if data.position >= total:
        raise CompanyError("Некорректная позиция колонки", status_code=422)
    now = utc_now()
    is_compact = total == 0 or (min_position == 0 and max_position == total - 1)
    if is_compact:
        old_index = column.position
        new_index = data.position
        if old_index == new_index:
            return column, board.version
        low, high = sorted((old_index, new_index))
        rows = list(
            (
                await db.execute(
                    select(BoardColumn.id, BoardColumn.position)
                    .where(
                        BoardColumn.board_id == board.id,
                        BoardColumn.position.between(low, high),
                    )
                    .order_by(BoardColumn.position, BoardColumn.id)
                )
            ).all()
        )
        mapping = {}
        for row_id, position in rows:
            if row_id == column.id:
                mapping[row_id] = new_index
            elif old_index < new_index:
                mapping[row_id] = position - 1
            else:
                mapping[row_id] = position + 1
    else:
        rows = list(
            (
                await db.execute(
                    select(BoardColumn.id, BoardColumn.position)
                    .where(BoardColumn.board_id == board.id)
                    .order_by(BoardColumn.position, BoardColumn.id)
                )
            ).all()
        )
        ordered_ids = [row_id for row_id, _position in rows]
        old_index = ordered_ids.index(column.id)
        new_index = data.position
        if old_index == new_index:
            return column, board.version
        old_positions = {row_id: position for row_id, position in rows}
        ordered_ids.pop(old_index)
        ordered_ids.insert(new_index, column.id)
        mapping = {
            row_id: index
            for index, row_id in enumerate(ordered_ids)
            if row_id == column.id or old_positions[row_id] != index
        }
    try:
        await _apply_column_positions(
            db,
            mapping,
            now=now,
            moved_column_id=column.id,
        )
        board.version += 1
        board.updated_at = now
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError(
            "Не удалось переместить колонку. Обновите доску и повторите действие",
            status_code=409,
        ) from exc
    except Exception:
        await db.rollback()
        raise
    await db.refresh(column)
    return column, board.version


async def delete_column(
    db: AsyncSession,
    access: ColumnAccess,
    *,
    expected_board_version: int,
) -> None:
    board, _project, _project_access = await _load_board_access(
        db,
        access.board.id,
        access.project_access.user_id,
    )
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
    _check_expected_board_version(board, expected_board_version, column)
    columns_count = int(
        await db.scalar(
            select(func.count()).select_from(BoardColumn).where(BoardColumn.board_id == board.id)
        )
        or 0
    )
    if columns_count <= 1:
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
    removed_position = column.position
    try:
        await db.execute(
            delete(BoardColumn)
            .where(BoardColumn.id == column.id)
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            update(BoardColumn)
            .where(
                BoardColumn.board_id == board.id,
                BoardColumn.position > removed_position,
            )
            .values(position=BoardColumn.position - 1)
            .execution_options(synchronize_session=False)
        )
        board.version += 1
        board.updated_at = now
        await publish_board_changed(db, board.id, board.version)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError(
            "Не удалось удалить колонку. Обновите доску и повторите действие",
            status_code=409,
        ) from exc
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
            User.display_name,
            User.email,
        )
        .outerjoin(CompanyMember, CompanyMember.id == Task.assignee_member_id)
        .outerjoin(User, User.id == CompanyMember.user_id)
        .where(
            Task.board_id == board.id,
            Task.archived_at.is_(None),
        )
        .order_by(Task.column_id, Task.position, Task.id)
    )
    tasks_by_column: dict[uuid.UUID, list[BoardTaskSummary]] = {column.id: [] for column in columns}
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
        display_name,
        email,
    ) in result.all():
        if column_id not in tasks_by_column:
            continue
        assignee_label = None
        if assignee_member_id is not None and email:
            assignee_label = display_name or mask_email(email)
        tasks_by_column[column_id].append(
            BoardTaskSummary(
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
            )
        )
    project = project_access.project
    project_archived = project.archived_at is not None
    permissions = {
        "viewTasks": project_access.can(Permission.TASK_VIEW.value),
        "createTask": not project_archived and project_access.can(Permission.TASK_CREATE.value),
        "editTask": project_access.can(Permission.TASK_EDIT.value),
        "deleteTask": project_access.can(Permission.TASK_DELETE.value),
        "assignTask": project_access.can(Permission.TASK_ASSIGN.value),
        "moveAll": project_access.can(Permission.TASK_MOVE.value),
        "moveAssigned": project_access.can(Permission.TASK_MOVE_ASSIGNED.value),
        "manageColumns": not project_archived and project_access.can(Permission.PROJECT_EDIT.value),
        "editProject": project_access.can(Permission.PROJECT_EDIT.value),
        "deleteProject": project_access.can(Permission.PROJECT_DELETE.value),
    }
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
        project_name=project.name,
        project_visibility=project.visibility,
        project_archived=project_archived,
        today=datetime.now(UTC).date(),
        permissions=permissions,
    )
