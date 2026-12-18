import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.modules.auth.dependencies import CurrentUser
from app.modules.companies.exceptions import CompanyNotFoundError, PermissionDeniedError
from app.modules.companies.permissions import Permission
from app.modules.companies.service import CompanyAccess, get_company_access
from app.modules.projects.models import Project, ProjectMember


@dataclass(frozen=True)
class ProjectAccess:
    project: Project
    company_access: CompanyAccess
    project_member: ProjectMember | None = None

    @property
    def is_owner(self) -> bool:
        return self.company_access.is_owner

    @property
    def member_id(self) -> uuid.UUID:
        return self.company_access.member.id

    @property
    def user_id(self) -> uuid.UUID:
        return self.company_access.member.user_id

    def can(self, permission: str) -> bool:
        return self.company_access.can(permission)


async def build_project_access(
    db: AsyncSession,
    project: Project,
    user_id: uuid.UUID,
) -> ProjectAccess:
    company_access = await get_company_access(db, project.company_id, user_id)
    if company_access is None:
        raise CompanyNotFoundError("Проект не найден")
    project_member: ProjectMember | None = None
    if project.visibility == "private" and not company_access.is_owner:
        project_member = (
            await db.execute(
                select(ProjectMember).where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.company_member_id == company_access.member.id,
                )
            )
        ).scalar_one_or_none()
        if project_member is None:
            raise CompanyNotFoundError("Проект не найден")
    if not company_access.can(Permission.PROJECT_VIEW.value):
        raise PermissionDeniedError()
    return ProjectAccess(
        project=project,
        company_access=company_access,
        project_member=project_member,
    )


async def get_project_access(
    db: AsyncSession,
    project_id: uuid.UUID,
    user_id: uuid.UUID,
) -> ProjectAccess:
    project = await db.get(Project, project_id)
    if project is None:
        raise CompanyNotFoundError("Проект не найден")
    return await build_project_access(db, project, user_id)


async def require_project_access(
    project_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProjectAccess:
    return await get_project_access(db, project_id, current_user.id)


ProjectAccessDep = Annotated[ProjectAccess, Depends(require_project_access)]


def require_project_permission(permission: str):
    async def dependency(access: ProjectAccessDep) -> ProjectAccess:
        if not access.can(permission):
            raise PermissionDeniedError()
        return access

    return dependency
