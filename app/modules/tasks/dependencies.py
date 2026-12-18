import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.modules.auth.dependencies import CurrentUser
from app.modules.boards.models import Board
from app.modules.companies.exceptions import CompanyNotFoundError, PermissionDeniedError
from app.modules.projects.dependencies import ProjectAccess, build_project_access
from app.modules.projects.models import Project
from app.modules.tasks.models import Task


@dataclass(frozen=True)
class TaskAccess:
    task: Task
    board: Board
    project_access: ProjectAccess

    @property
    def member_id(self) -> uuid.UUID:
        return self.project_access.member_id

    @property
    def user_id(self) -> uuid.UUID:
        return self.project_access.user_id

    def can(self, permission: str) -> bool:
        return self.project_access.can(permission)


async def require_task_access(
    task_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TaskAccess:
    row = (
        await db.execute(
            select(Task, Board, Project)
            .join(Board, Board.id == Task.board_id)
            .join(Project, Project.id == Board.project_id)
            .where(Task.id == task_id)
        )
    ).first()
    if row is None:
        raise CompanyNotFoundError("Задача не найдена")
    task, board, project = row
    project_access = await build_project_access(db, project, current_user.id)
    return TaskAccess(task=task, board=board, project_access=project_access)


TaskAccessDep = Annotated[TaskAccess, Depends(require_task_access)]


def require_task_permission(permission: str):
    async def dependency(access: TaskAccessDep) -> TaskAccess:
        if not access.can(permission):
            raise PermissionDeniedError()
        return access

    return dependency
