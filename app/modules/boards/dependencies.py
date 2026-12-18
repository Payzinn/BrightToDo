import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.modules.auth.dependencies import CurrentUser
from app.modules.boards.models import Board, BoardColumn
from app.modules.companies.exceptions import CompanyNotFoundError
from app.modules.projects.dependencies import ProjectAccess, build_project_access
from app.modules.projects.models import Project


@dataclass(frozen=True)
class BoardAccess:
    board: Board
    project_access: ProjectAccess

    def can(self, permission: str) -> bool:
        return self.project_access.can(permission)


@dataclass(frozen=True)
class ColumnAccess:
    column: BoardColumn
    board: Board
    project_access: ProjectAccess

    def can(self, permission: str) -> bool:
        return self.project_access.can(permission)


async def require_board_access(
    board_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> BoardAccess:
    row = (
        await db.execute(
            select(Board, Project)
            .join(Project, Project.id == Board.project_id)
            .where(Board.id == board_id)
        )
    ).first()
    if row is None:
        raise CompanyNotFoundError("Доска не найдена")
    board, project = row
    project_access = await build_project_access(db, project, current_user.id)
    return BoardAccess(board=board, project_access=project_access)


async def require_column_access(
    column_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ColumnAccess:
    row = (
        await db.execute(
            select(BoardColumn, Board, Project)
            .join(Board, Board.id == BoardColumn.board_id)
            .join(Project, Project.id == Board.project_id)
            .where(BoardColumn.id == column_id)
        )
    ).first()
    if row is None:
        raise CompanyNotFoundError("Колонка не найдена")
    column, board, project = row
    project_access = await build_project_access(db, project, current_user.id)
    return ColumnAccess(column=column, board=board, project_access=project_access)


BoardAccessDep = Annotated[BoardAccess, Depends(require_board_access)]
ColumnAccessDep = Annotated[ColumnAccess, Depends(require_column_access)]
