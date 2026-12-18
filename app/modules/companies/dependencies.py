import uuid
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.modules.auth.dependencies import CurrentUser
from app.modules.companies.exceptions import CompanyNotFoundError, PermissionDeniedError
from app.modules.companies.service import CompanyAccess, get_company_access


async def require_company_access(
    company_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> CompanyAccess:
    access = await get_company_access(db, company_id, current_user.id)
    if access is None:
        raise CompanyNotFoundError()
    return access


CompanyAccessDep = Annotated[CompanyAccess, Depends(require_company_access)]


def require_permission(permission: str):
    async def dependency(access: CompanyAccessDep) -> CompanyAccess:
        if not access.can(permission):
            raise PermissionDeniedError()
        return access

    return dependency


async def require_company_owner(access: CompanyAccessDep) -> CompanyAccess:
    if not access.is_owner:
        raise PermissionDeniedError("Только владелец компании может выполнить это действие")
    return access


CompanyOwnerDep = Annotated[CompanyAccess, Depends(require_company_owner)]
