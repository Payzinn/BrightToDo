import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.companies.permissions import Permission
from app.modules.companies.service import (
    CompanyAccess,
    UserCompanyView,
    list_user_companies,
)
from app.modules.projects.models import Project
from app.modules.projects.service import list_accessible_projects
from app.modules.users.models import User


async def build_sidebar_context(
    db: AsyncSession,
    current_user: User,
    *,
    companies: list[UserCompanyView] | None = None,
    company_access: CompanyAccess | None = None,
    projects: list[Project] | None = None,
    active: str = "",
    current_project_id: uuid.UUID | None = None,
    lazy_companies: bool = False,
) -> dict[str, object]:
    if companies is None:
        companies = await list_user_companies(db, current_user.id)
    if (
        company_access is not None
        and projects is None
        and company_access.can(Permission.PROJECT_VIEW.value)
    ):
        projects = await list_accessible_projects(db, company_access)
    nav_permissions = {
        "members": bool(company_access and company_access.can(Permission.MEMBER_VIEW.value)),
        "roles": bool(company_access and company_access.can(Permission.ROLE_VIEW.value)),
        "invitations": bool(company_access and company_access.can(Permission.MEMBER_INVITE.value)),
        "company_settings": bool(
            company_access and company_access.can(Permission.COMPANY_EDIT.value)
        ),
        "projects_view": bool(company_access and company_access.can(Permission.PROJECT_VIEW.value)),
        "project_create": bool(
            company_access and company_access.can(Permission.PROJECT_CREATE.value)
        ),
    }
    return {
        "show_sidebar": True,
        "nav_companies": companies,
        "nav_company": company_access.company if company_access is not None else None,
        "nav_projects": projects or [],
        "nav_permissions": nav_permissions,
        "nav_active": active,
        "nav_current_project_id": current_project_id,
        "nav_lazy_companies": lazy_companies,
        "page_name": active,
    }
