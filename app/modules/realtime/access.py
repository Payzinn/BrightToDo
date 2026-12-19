import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import UserSession
from app.modules.boards.models import Board
from app.modules.companies.exceptions import CompanyError
from app.modules.companies.permissions import Permission
from app.modules.projects.dependencies import ProjectAccess, build_project_access
from app.modules.projects.models import Project
from app.modules.users.models import User


class RealtimeAuthError(Exception):
    pass


class RealtimeAccessError(Exception):
    pass


@dataclass(frozen=True)
class RealtimeConnectionContext:
    user_id: uuid.UUID
    member_id: uuid.UUID
    company_id: uuid.UUID
    project_id: uuid.UUID
    board_id: uuid.UUID
    signature: tuple[object, ...]


def _signature(project: Project, access: ProjectAccess) -> tuple[object, ...]:
    company_access = access.company_access
    return (
        access.member_id,
        company_access.company.owner_id,
        project.name,
        project.visibility,
        project.archived_at is not None,
        company_access.is_owner,
        tuple(sorted(company_access.permissions)),
        access.project_member is not None,
    )


async def load_connection_context(
    db: AsyncSession,
    *,
    project_id: uuid.UUID,
    session_token_hash: str,
) -> RealtimeConnectionContext:
    user = (
        await db.execute(
            select(User)
            .join(UserSession, UserSession.user_id == User.id)
            .where(
                UserSession.token_hash == session_token_hash,
                UserSession.expires_at > datetime.now(UTC),
            )
        )
    ).scalar_one_or_none()
    if user is None:
        raise RealtimeAuthError("Сессия недействительна")

    project = await db.get(Project, project_id)
    if project is None:
        raise RealtimeAccessError("Проект не найден")
    try:
        access = await build_project_access(db, project, user.id)
    except CompanyError as exc:
        raise RealtimeAccessError("Нет доступа к проекту") from exc
    if not access.can(Permission.TASK_VIEW.value):
        raise RealtimeAccessError("Нет права просмотра задач")

    board_id = await db.scalar(select(Board.id).where(Board.project_id == project.id))
    if board_id is None:
        raise RealtimeAccessError("Доска не найдена")

    return RealtimeConnectionContext(
        user_id=user.id,
        member_id=access.member_id,
        company_id=project.company_id,
        project_id=project.id,
        board_id=board_id,
        signature=_signature(project, access),
    )
