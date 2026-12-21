import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime
from math import ceil

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import (
    get_invitation_rate_limit_attempts,
    get_invitation_rate_limit_window_seconds,
    get_max_active_invitations_per_company,
    get_max_owned_companies,
)
from app.core.security import hash_password, verify_password
from app.core.text import pluralize_ru
from app.modules.auth.rate_limit import LoginRateLimiter
from app.modules.auth.service import EmailAlreadyRegisteredError, is_email_unique_violation
from app.modules.companies.exceptions import (
    CompanyError,
    CompanyNotFoundError,
    PermissionDeniedError,
    UnknownPermissionError,
)
from app.modules.companies.invitations import (
    INVITATION_TTL,
    generate_invitation_token,
    hash_invitation_token,
    invitation_status,
    mask_email,
)
from app.modules.companies.models import (
    Company,
    CompanyInvitation,
    CompanyMember,
    CompanyRole,
    CompanyRolePermission,
    utc_now,
)
from app.modules.companies.permissions import (
    ALL_PERMISSIONS,
    PERMISSION_LABELS,
    STANDARD_ROLE_NAMES,
    STANDARD_ROLE_PERMISSIONS,
    SYSTEM_ROLE_ORDER,
    Permission,
    has_permission,
    permissions_are_strict_subset,
    validate_permissions,
)
from app.modules.companies.schemas import (
    CompanyData,
    DeleteCompanyData,
    OwnershipTransferData,
    RoleCreateData,
    RoleIdData,
    RoleUpdateData,
)
from app.modules.realtime.notifications import publish_access_changed
from app.modules.users.models import User, normalize_email

DEFAULT_PAGE_SIZE = 20

invitation_rate_limiter = LoginRateLimiter()


@dataclass(frozen=True)
class CompanyAccess:
    company: Company
    member: CompanyMember
    role: CompanyRole
    permissions: frozenset[str]

    @property
    def is_owner(self) -> bool:
        return self.company.owner_id == self.member.user_id

    def can(self, permission: str) -> bool:
        return has_permission(self.permissions, permission)


@dataclass(frozen=True)
class Page:
    items: list[object]
    page: int
    page_size: int
    total: int

    @property
    def has_previous(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page * self.page_size < self.total

    @property
    def total_pages(self) -> int:
        return max(1, ceil(self.total / self.page_size)) if self.total else 1


@dataclass(frozen=True)
class UserCompanyView:
    id: uuid.UUID
    name: str
    role_name: str
    is_owner: bool


@dataclass(frozen=True)
class MemberView:
    id: uuid.UUID
    user_id: uuid.UUID
    display_label: str
    role_id: uuid.UUID
    role_name: str
    role_permissions: frozenset[str]
    joined_at: datetime
    is_owner: bool
    is_self: bool


@dataclass(frozen=True)
class MemberOption:
    id: uuid.UUID
    user_id: uuid.UUID
    display_label: str
    role_name: str = ""
    is_self: bool = False


@dataclass(frozen=True)
class RoleView:
    id: uuid.UUID
    name: str
    system_key: str | None
    permissions: frozenset[str]
    permission_labels: list[str]

    @property
    def is_system(self) -> bool:
        return self.system_key is not None


@dataclass(frozen=True)
class InvitationView:
    id: uuid.UUID
    role_name: str
    status: str
    created_at: datetime
    expires_at: datetime
    inviter_label: str


@dataclass(frozen=True)
class InvitationDetails:
    invitation_id: uuid.UUID
    company_id: uuid.UUID
    company_name: str
    company_description: str | None
    role_id: uuid.UUID
    role_name: str


def _normalize_page(page: int, total: int, page_size: int) -> int:
    if page < 1:
        page = 1
    if total == 0:
        return 1
    max_page = max(1, ceil(total / page_size))
    return min(page, max_page)


def _role_permission_labels(permissions: frozenset[str]) -> list[str]:
    return sorted({PERMISSION_LABELS[item] for item in permissions if item in PERMISSION_LABELS})


async def load_role_permissions(db: AsyncSession, role_id: uuid.UUID) -> frozenset[str]:
    result = await db.execute(
        select(CompanyRolePermission.permission).where(CompanyRolePermission.role_id == role_id)
    )
    return frozenset(
        permission for permission in result.scalars().all() if permission in ALL_PERMISSIONS
    )


async def load_permissions_for_roles(
    db: AsyncSession,
    role_ids: list[uuid.UUID],
) -> dict[uuid.UUID, frozenset[str]]:
    if not role_ids:
        return {}
    result = await db.execute(
        select(CompanyRolePermission.role_id, CompanyRolePermission.permission).where(
            CompanyRolePermission.role_id.in_(role_ids)
        )
    )
    grouped: dict[uuid.UUID, set[str]] = {role_id: set() for role_id in role_ids}
    for role_id, permission in result.all():
        if permission in ALL_PERMISSIONS:
            grouped[role_id].add(permission)
    return {role_id: frozenset(values) for role_id, values in grouped.items()}


async def load_company_role_permissions_map(
    db: AsyncSession,
    company_id: uuid.UUID,
) -> dict[uuid.UUID, frozenset[str]]:
    result = await db.execute(
        select(CompanyRolePermission.role_id, CompanyRolePermission.permission)
        .join(CompanyRole, CompanyRole.id == CompanyRolePermission.role_id)
        .where(CompanyRole.company_id == company_id)
    )
    grouped: dict[uuid.UUID, set[str]] = {}
    for role_id, permission in result.all():
        if permission in ALL_PERMISSIONS:
            grouped.setdefault(role_id, set()).add(permission)
    return {role_id: frozenset(values) for role_id, values in grouped.items()}


def effective_permissions(
    *,
    company_owner_id: uuid.UUID,
    user_id: uuid.UUID,
    role_system_key: str | None,
    role_permissions: frozenset[str],
) -> frozenset[str]:
    if company_owner_id == user_id:
        return ALL_PERMISSIONS
    if role_system_key == "owner":
        return frozenset()
    return role_permissions


async def _lock_company_for_update(db: AsyncSession, company_id: uuid.UUID) -> Company:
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


async def get_company_access(
    db: AsyncSession,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
) -> CompanyAccess | None:
    result = await db.execute(
        select(Company, CompanyMember, CompanyRole)
        .join(CompanyMember, CompanyMember.company_id == Company.id)
        .join(
            CompanyRole,
            and_(
                CompanyRole.id == CompanyMember.role_id,
                CompanyRole.company_id == Company.id,
            ),
        )
        .where(Company.id == company_id, CompanyMember.user_id == user_id)
    )
    row = result.one_or_none()
    if row is None:
        return None
    company, member, role = row
    role_permissions = (
        ALL_PERMISSIONS
        if company.owner_id == user_id
        else frozenset()
        if role.system_key == "owner"
        else await load_role_permissions(db, role.id)
    )
    return CompanyAccess(
        company=company,
        member=member,
        role=role,
        permissions=effective_permissions(
            company_owner_id=company.owner_id,
            user_id=user_id,
            role_system_key=role.system_key,
            role_permissions=role_permissions,
        ),
    )


async def _reload_company_access(
    db: AsyncSession,
    access: CompanyAccess,
    permission: str | None = None,
) -> CompanyAccess:
    fresh_access = await get_company_access(db, access.company.id, access.member.user_id)
    if fresh_access is None:
        raise CompanyNotFoundError()
    if permission is not None and not fresh_access.can(permission):
        raise PermissionDeniedError()
    return fresh_access


async def is_company_member(
    db: AsyncSession,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
) -> bool:
    result = await db.execute(
        select(CompanyMember.id).where(
            CompanyMember.company_id == company_id,
            CompanyMember.user_id == user_id,
        )
    )
    return result.scalar_one_or_none() is not None


async def list_user_companies(db: AsyncSession, user_id: uuid.UUID) -> list[UserCompanyView]:
    result = await db.execute(
        select(Company, CompanyRole)
        .join(CompanyMember, CompanyMember.company_id == Company.id)
        .join(
            CompanyRole,
            and_(
                CompanyRole.id == CompanyMember.role_id,
                CompanyRole.company_id == Company.id,
            ),
        )
        .where(CompanyMember.user_id == user_id)
        .order_by(func.lower(Company.name), Company.id)
    )
    return [
        UserCompanyView(
            id=company.id,
            name=company.name,
            role_name=role.name,
            is_owner=company.owner_id == user_id,
        )
        for company, role in result.all()
    ]


async def create_company(db: AsyncSession, *, owner: User, data: CompanyData) -> Company:
    now = utc_now()
    try:
        await db.execute(
            select(User)
            .where(User.id == owner.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        owned_companies = int(
            await db.scalar(
                select(func.count()).select_from(Company).where(Company.owner_id == owner.id)
            )
            or 0
        )
        max_owned_companies = get_max_owned_companies()
        if owned_companies >= max_owned_companies:
            companies_word = pluralize_ru(
                max_owned_companies,
                "собственная компания",
                "собственные компании",
                "собственных компаний",
            )
            raise CompanyError(
                f"У вас уже {max_owned_companies} {companies_word} — это максимальное "
                "количество. Удалите ненужную компанию или передайте её другому владельцу.",
                status_code=409,
                details={"code": "company_quota_exceeded"},
            )
        company = Company(
            name=data.name,
            description=data.description,
            owner_id=owner.id,
            created_at=now,
            updated_at=now,
        )
        db.add(company)
        await db.flush()

        roles: dict[str, CompanyRole] = {}
        for system_key in SYSTEM_ROLE_ORDER:
            role = CompanyRole(
                company_id=company.id,
                name=STANDARD_ROLE_NAMES[system_key],
                system_key=system_key,
                created_at=now,
            )
            db.add(role)
            roles[system_key] = role
        await db.flush()

        for system_key, role in roles.items():
            for permission in sorted(STANDARD_ROLE_PERMISSIONS[system_key]):
                db.add(CompanyRolePermission(role_id=role.id, permission=permission))

        db.add(
            CompanyMember(
                company_id=company.id,
                user_id=owner.id,
                role_id=roles["owner"].id,
                joined_at=now,
            )
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return company


async def update_company(
    db: AsyncSession,
    access: CompanyAccess,
    data: CompanyData,
) -> None:
    if not access.can(Permission.COMPANY_EDIT.value):
        raise PermissionDeniedError()
    company = await _lock_company_for_update(db, access.company.id)
    company.name = data.name
    company.description = data.description
    company.updated_at = utc_now()
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def list_company_members(
    db: AsyncSession,
    access: CompanyAccess,
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> Page:
    total = int(
        await db.scalar(
            select(func.count())
            .select_from(CompanyMember)
            .where(CompanyMember.company_id == access.company.id)
        )
        or 0
    )
    current_page = _normalize_page(page, total, page_size)
    result = await db.execute(
        select(CompanyMember, User, CompanyRole)
        .join(User, User.id == CompanyMember.user_id)
        .join(
            CompanyRole,
            and_(
                CompanyRole.id == CompanyMember.role_id,
                CompanyRole.company_id == CompanyMember.company_id,
            ),
        )
        .where(CompanyMember.company_id == access.company.id)
        .order_by(CompanyMember.joined_at, CompanyMember.id)
        .offset((current_page - 1) * page_size)
        .limit(page_size)
    )
    rows = result.all()
    permissions_map = await load_company_role_permissions_map(db, access.company.id)
    items = [
        MemberView(
            id=member.id,
            user_id=user.id,
            display_label=user.display_name or mask_email(user.email),
            role_id=role.id,
            role_name=role.name,
            role_permissions=permissions_map.get(role.id, frozenset()),
            joined_at=member.joined_at,
            is_owner=user.id == access.company.owner_id,
            is_self=user.id == access.member.user_id,
        )
        for member, user, role in rows
    ]
    return Page(items=items, page=current_page, page_size=page_size, total=total)


async def list_company_member_options(
    db: AsyncSession,
    access: CompanyAccess,
    *,
    member_ids: set[uuid.UUID] | None = None,
    user_ids: set[uuid.UUID] | None = None,
) -> list[MemberOption]:
    conditions = []
    if member_ids:
        conditions.append(CompanyMember.id.in_(member_ids))
    if user_ids:
        conditions.append(CompanyMember.user_id.in_(user_ids))
    if not conditions:
        return []
    result = await db.execute(
        select(CompanyMember, User)
        .join(User, User.id == CompanyMember.user_id)
        .where(
            CompanyMember.company_id == access.company.id,
            or_(*conditions),
        )
        .order_by(CompanyMember.joined_at, CompanyMember.id)
    )
    return [
        MemberOption(
            id=member.id,
            user_id=user.id,
            display_label=user.display_name or mask_email(user.email),
            is_self=user.id == access.member.user_id,
        )
        for member, user in result.all()
    ]


async def list_company_roles(db: AsyncSession, company_id: uuid.UUID) -> list[RoleView]:
    result = await db.execute(
        select(CompanyRole)
        .where(CompanyRole.company_id == company_id)
        .order_by(CompanyRole.created_at, CompanyRole.id)
    )
    roles = list(result.scalars().all())
    permissions_map = await load_company_role_permissions_map(db, company_id)
    system_order = {key: index for index, key in enumerate(SYSTEM_ROLE_ORDER)}
    roles.sort(
        key=lambda role: (
            system_order.get(role.system_key or "", len(system_order)),
            role.name.lower(),
        )
    )
    return [
        RoleView(
            id=role.id,
            name=role.name,
            system_key=role.system_key,
            permissions=permissions_map.get(role.id, frozenset()),
            permission_labels=_role_permission_labels(permissions_map.get(role.id, frozenset())),
        )
        for role in roles
    ]


async def get_role_view(
    db: AsyncSession,
    company_id: uuid.UUID,
    role_id: uuid.UUID,
) -> RoleView:
    result = await db.execute(
        select(CompanyRole).where(
            CompanyRole.id == role_id,
            CompanyRole.company_id == company_id,
        )
    )
    role = result.scalar_one_or_none()
    if role is None:
        raise CompanyError("Роль не найдена в этой компании", status_code=404)
    permissions = await load_role_permissions(db, role.id)
    return RoleView(
        id=role.id,
        name=role.name,
        system_key=role.system_key,
        permissions=permissions,
        permission_labels=_role_permission_labels(permissions),
    )


async def get_company_role(
    db: AsyncSession,
    company_id: uuid.UUID,
    role_id: uuid.UUID,
) -> tuple[CompanyRole, frozenset[str]]:
    result = await db.execute(
        select(CompanyRole).where(
            CompanyRole.id == role_id,
            CompanyRole.company_id == company_id,
        )
    )
    role = result.scalar_one_or_none()
    if role is None:
        raise CompanyError("Роль не найдена в этой компании", status_code=404)
    return role, await load_role_permissions(db, role.id)


def _check_role_grant_allowed(
    access: CompanyAccess,
    granted_permissions: frozenset[str],
    *,
    action: str,
) -> None:
    if access.is_owner:
        return
    if not granted_permissions <= access.permissions:
        raise PermissionDeniedError(f"Нельзя {action}: роль содержит права, которых нет у вас")
    if granted_permissions == access.permissions:
        raise PermissionDeniedError(f"Нельзя {action}: роль равнозначна вашей роли")


def _check_target_role_authority(
    access: CompanyAccess,
    target_permissions: frozenset[str],
    *,
    action: str,
) -> None:
    if access.is_owner:
        return
    if not permissions_are_strict_subset(target_permissions, access.permissions):
        raise PermissionDeniedError(f"Нельзя {action}: у участника равные или более широкие права")


async def _role_name_exists(
    db: AsyncSession,
    company_id: uuid.UUID,
    candidate_name: str,
    *,
    exclude_role_id: uuid.UUID | None = None,
) -> bool:
    candidate_key = candidate_name.casefold()
    result = await db.execute(
        select(CompanyRole.id, CompanyRole.name).where(CompanyRole.company_id == company_id)
    )
    for role_id, role_name in result.all():
        if exclude_role_id is not None and role_id == exclude_role_id:
            continue
        if role_name.casefold() == candidate_key:
            return True
    return False


async def create_role(
    db: AsyncSession,
    access: CompanyAccess,
    data: RoleCreateData,
) -> CompanyRole:
    if not access.can(Permission.ROLE_CREATE.value):
        raise PermissionDeniedError()
    try:
        permissions = validate_permissions(data.permissions)
    except UnknownPermissionError as exc:
        raise CompanyError("Указано неизвестное разрешение") from exc
    _check_role_grant_allowed(access, permissions, action="создать роль")
    await _lock_company_for_update(db, access.company.id)
    if await _role_name_exists(db, access.company.id, data.name):
        raise CompanyError("Роль с таким названием уже существует", status_code=409)
    now = utc_now()
    role = CompanyRole(
        company_id=access.company.id,
        name=data.name,
        system_key=None,
        created_at=now,
    )
    db.add(role)
    try:
        await db.flush()
        for permission in sorted(permissions):
            db.add(CompanyRolePermission(role_id=role.id, permission=permission))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError("Роль с таким названием уже существует", status_code=409) from exc
    except Exception:
        await db.rollback()
        raise
    return role


async def update_role(
    db: AsyncSession,
    access: CompanyAccess,
    role_id: uuid.UUID,
    data: RoleUpdateData,
) -> None:
    if not access.can(Permission.ROLE_EDIT.value):
        raise PermissionDeniedError()
    await _lock_company_for_update(db, access.company.id)
    access = await _reload_company_access(db, access, Permission.ROLE_EDIT.value)
    role, current_permissions = await get_company_role(db, access.company.id, role_id)
    if role.system_key == "owner":
        raise CompanyError("Роль владельца нельзя изменять", status_code=400)
    if role.id == access.role.id and not access.is_owner:
        raise PermissionDeniedError("Нельзя изменять собственную роль")
    _check_target_role_authority(access, current_permissions, action="изменить роль")

    try:
        new_permissions = validate_permissions(data.permissions)
    except UnknownPermissionError as exc:
        raise CompanyError("Указано неизвестное разрешение") from exc
    _check_role_grant_allowed(access, new_permissions, action="назначить права")

    new_name = role.name
    if data.name is not None and data.name != role.name:
        if role.system_key is not None:
            raise CompanyError("Системную роль нельзя переименовать", status_code=400)
        if await _role_name_exists(
            db,
            access.company.id,
            data.name,
            exclude_role_id=role.id,
        ):
            raise CompanyError("Роль с таким названием уже существует", status_code=409)
        new_name = data.name

    role.name = new_name
    permissions_changed = new_permissions != current_permissions
    affected_member_ids: list[uuid.UUID] = []
    if permissions_changed:
        from app.modules.tasks.service import lock_company_boards_for_update

        affected_member_ids = list(
            (
                await db.execute(
                    select(CompanyMember.id).where(
                        CompanyMember.company_id == access.company.id,
                        CompanyMember.role_id == role.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        await lock_company_boards_for_update(db, access.company.id)
    try:
        await db.execute(
            delete(CompanyRolePermission).where(CompanyRolePermission.role_id == role.id)
        )
        for permission in sorted(new_permissions):
            db.add(CompanyRolePermission(role_id=role.id, permission=permission))
        await db.flush()
        if permissions_changed and affected_member_ids:
            from app.modules.tasks.service import reconcile_assignments_for_members

            await reconcile_assignments_for_members(
                db,
                company_id=access.company.id,
                actor_id=access.member.user_id,
                member_ids=affected_member_ids,
            )
            await publish_access_changed(db, company_id=access.company.id)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError("Роль с таким названием уже существует", status_code=409) from exc
    except Exception:
        await db.rollback()
        raise


async def delete_role(
    db: AsyncSession,
    access: CompanyAccess,
    role_id: uuid.UUID,
) -> None:
    if not access.can(Permission.ROLE_DELETE.value):
        raise PermissionDeniedError()
    await _lock_company_for_update(db, access.company.id)
    role, current_permissions = await get_company_role(db, access.company.id, role_id)
    if role.system_key is not None:
        raise CompanyError("Системные роли нельзя удалять", status_code=400)
    _check_target_role_authority(access, current_permissions, action="удалить роль")
    assigned = int(
        await db.scalar(
            select(func.count()).select_from(CompanyMember).where(CompanyMember.role_id == role.id)
        )
        or 0
    )
    if assigned:
        raise CompanyError("Нельзя удалить роль, назначенную участникам", status_code=409)
    active_invitations = int(
        await db.scalar(
            select(func.count())
            .select_from(CompanyInvitation)
            .where(
                CompanyInvitation.role_id == role.id,
                CompanyInvitation.used_at.is_(None),
                CompanyInvitation.revoked_at.is_(None),
                CompanyInvitation.expires_at > utc_now(),
            )
        )
        or 0
    )
    if active_invitations:
        raise CompanyError(
            "Нельзя удалить роль с действующими приглашениями. Сначала отзовите приглашения",
            status_code=409,
        )
    try:
        await db.execute(
            delete(CompanyInvitation)
            .where(CompanyInvitation.role_id == role.id)
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            delete(CompanyRole)
            .where(CompanyRole.id == role.id)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError("Роль используется и не может быть удалена", status_code=409) from exc
    except Exception:
        await db.rollback()
        raise


async def assign_member_role(
    db: AsyncSession,
    access: CompanyAccess,
    member_id: uuid.UUID,
    role_id: uuid.UUID,
) -> None:
    if not access.can(Permission.MEMBER_ASSIGN_ROLE.value):
        raise PermissionDeniedError()
    await _lock_company_for_update(db, access.company.id)
    access = await _reload_company_access(db, access, Permission.MEMBER_ASSIGN_ROLE.value)
    result = await db.execute(
        select(CompanyMember)
        .where(
            CompanyMember.id == member_id,
            CompanyMember.company_id == access.company.id,
        )
        .with_for_update()
    )
    target_member = result.scalar_one_or_none()
    if target_member is None:
        raise CompanyError("Участник компании не найден", status_code=404)
    target_role = (
        await db.execute(
            select(CompanyRole).where(
                CompanyRole.id == role_id,
                CompanyRole.company_id == access.company.id,
            )
        )
    ).scalar_one_or_none()
    if target_role is None:
        raise CompanyError("Роль не найдена в этой компании", status_code=404)
    if target_member.user_id == access.company.owner_id:
        raise PermissionDeniedError("Нельзя изменить роль владельца")
    if target_member.user_id == access.member.user_id:
        raise PermissionDeniedError("Нельзя изменить собственную роль")
    if target_role.system_key == "owner":
        raise PermissionDeniedError("Роль владельца нельзя назначить")
    permissions_map = await load_permissions_for_roles(
        db,
        [target_member.role_id, target_role.id],
    )
    current_permissions = permissions_map.get(target_member.role_id, frozenset())
    new_permissions = permissions_map.get(target_role.id, frozenset())
    _check_target_role_authority(access, current_permissions, action="изменить роль участника")
    _check_role_grant_allowed(access, new_permissions, action="назначить роль")
    from app.modules.tasks.service import (
        lock_company_boards_for_update,
        reconcile_assignments_for_members,
    )

    await lock_company_boards_for_update(db, access.company.id)
    role_changed = target_member.role_id != target_role.id
    target_member.role_id = target_role.id
    try:
        await db.flush()
        await reconcile_assignments_for_members(
            db,
            company_id=access.company.id,
            actor_id=access.member.user_id,
            member_ids=[target_member.id],
        )
        if role_changed:
            await publish_access_changed(db, company_id=access.company.id)
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def _revoke_active_invitations_created_by(
    db: AsyncSession,
    company_id: uuid.UUID,
    user_id: uuid.UUID,
    now: datetime,
) -> None:
    await db.execute(
        update(CompanyInvitation)
        .where(
            CompanyInvitation.company_id == company_id,
            CompanyInvitation.created_by == user_id,
            CompanyInvitation.used_at.is_(None),
            CompanyInvitation.revoked_at.is_(None),
            CompanyInvitation.expires_at > now,
        )
        .values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )


async def remove_member(
    db: AsyncSession,
    access: CompanyAccess,
    member_id: uuid.UUID,
) -> None:
    if not access.can(Permission.MEMBER_REMOVE.value):
        raise PermissionDeniedError()
    await _lock_company_for_update(db, access.company.id)
    access = await _reload_company_access(db, access, Permission.MEMBER_REMOVE.value)
    target_member = (
        await db.execute(
            select(CompanyMember)
            .where(
                CompanyMember.id == member_id,
                CompanyMember.company_id == access.company.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if target_member is None:
        raise CompanyError("Участник компании не найден", status_code=404)
    if target_member.user_id == access.company.owner_id:
        raise PermissionDeniedError("Нельзя исключить владельца компании")
    if target_member.user_id == access.member.user_id:
        raise PermissionDeniedError("Для выхода из компании используйте отдельную кнопку")
    target_permissions = await load_role_permissions(db, target_member.role_id)
    _check_target_role_authority(access, target_permissions, action="исключить участника")
    now = utc_now()
    try:
        from app.modules.tasks.service import (
            clear_assignments_for_member,
            lock_company_boards_for_update,
        )

        await lock_company_boards_for_update(db, access.company.id)
        await clear_assignments_for_member(
            db,
            company_id=access.company.id,
            company_member_id=target_member.id,
            actor_id=access.member.user_id,
        )
        await db.execute(
            delete(CompanyMember)
            .where(CompanyMember.id == target_member.id)
            .execution_options(synchronize_session=False)
        )
        await _revoke_active_invitations_created_by(
            db, access.company.id, target_member.user_id, now
        )
        await publish_access_changed(db, company_id=access.company.id)
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def leave_company(db: AsyncSession, access: CompanyAccess) -> None:
    company = (
        await db.execute(
            select(Company)
            .where(Company.id == access.company.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if company is None:
        raise CompanyNotFoundError()
    access = await _reload_company_access(db, access)
    if company.owner_id == access.member.user_id:
        raise CompanyError(
            "Владелец не может покинуть компанию, пока не передаст владение или не удалит её",
            status_code=400,
        )
    now = utc_now()
    try:
        from app.modules.tasks.service import (
            clear_assignments_for_member,
            lock_company_boards_for_update,
        )

        await lock_company_boards_for_update(db, access.company.id)
        await clear_assignments_for_member(
            db,
            company_id=access.company.id,
            company_member_id=access.member.id,
            actor_id=access.member.user_id,
        )
        await db.execute(
            delete(CompanyMember)
            .where(CompanyMember.id == access.member.id)
            .execution_options(synchronize_session=False)
        )
        await _revoke_active_invitations_created_by(
            db, access.company.id, access.member.user_id, now
        )
        await publish_access_changed(db, company_id=access.company.id)
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def transfer_ownership(
    db: AsyncSession,
    access: CompanyAccess,
    actor: User,
    data: OwnershipTransferData,
) -> None:
    if not access.is_owner:
        raise PermissionDeniedError("Только владелец может передать владение компанией")
    if not await asyncio.to_thread(verify_password, data.password, actor.password_hash):
        raise CompanyError("Неверный пароль", status_code=400)
    company = (
        await db.execute(
            select(Company)
            .where(Company.id == access.company.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if company is None:
        raise CompanyNotFoundError()
    access = await _reload_company_access(db, access)
    if not access.is_owner or company.owner_id != actor.id:
        raise PermissionDeniedError("Владение компанией уже изменилось")
    target_member = (
        await db.execute(
            select(CompanyMember)
            .where(
                CompanyMember.id == data.member_id,
                CompanyMember.company_id == company.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if target_member is None:
        raise CompanyError("Участник компании не найден", status_code=400)
    if target_member.user_id == actor.id:
        raise CompanyError("Нельзя передать владение самому себе", status_code=400)
    actor_member = (
        await db.execute(
            select(CompanyMember)
            .where(
                CompanyMember.company_id == company.id,
                CompanyMember.user_id == actor.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if actor_member is None:
        raise PermissionDeniedError("Текущий владелец не состоит в компании")
    roles_result = await db.execute(
        select(CompanyRole).where(
            CompanyRole.company_id == company.id,
            CompanyRole.system_key.in_(("owner", "admin")),
        )
    )
    roles = {role.system_key: role for role in roles_result.scalars().all()}
    if "owner" not in roles or "admin" not in roles:
        raise CompanyError("Стандартные роли компании не найдены", status_code=500)
    now = utc_now()
    await db.execute(
        select(User)
        .where(User.id == target_member.user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    recipient_owned_companies = int(
        await db.scalar(
            select(func.count())
            .select_from(Company)
            .where(Company.owner_id == target_member.user_id)
        )
        or 0
    )
    max_owned_companies = get_max_owned_companies()
    if recipient_owned_companies >= max_owned_companies:
        companies_word = pluralize_ru(
            max_owned_companies,
            "собственная компания",
            "собственные компании",
            "собственных компаний",
        )
        raise CompanyError(
            "Нельзя передать владение: у участника уже "
            f"{max_owned_companies} {companies_word} — это максимальное количество.",
            status_code=409,
            details={"code": "company_quota_exceeded"},
        )
    company.owner_id = target_member.user_id
    company.updated_at = now
    target_member.role_id = roles["owner"].id
    actor_member.role_id = roles["admin"].id
    from app.modules.tasks.service import (
        lock_company_boards_for_update,
        reconcile_assignments_for_members,
    )

    await lock_company_boards_for_update(db, company.id)
    try:
        await db.flush()
        await reconcile_assignments_for_members(
            db,
            company_id=company.id,
            actor_id=actor.id,
            member_ids=[actor_member.id],
        )
        await publish_access_changed(db, company_id=company.id)
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def delete_company(
    db: AsyncSession,
    access: CompanyAccess,
    actor: User,
    data: DeleteCompanyData,
) -> None:
    if not access.is_owner:
        raise PermissionDeniedError("Только владелец может удалить компанию")
    if data.confirm_name != access.company.name:
        raise CompanyError("Название компании введено неверно", status_code=400)
    if not await asyncio.to_thread(verify_password, data.password, actor.password_hash):
        raise CompanyError("Неверный пароль", status_code=400)
    company = (
        await db.execute(
            select(Company)
            .where(Company.id == access.company.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if company is None:
        raise CompanyNotFoundError()
    access = await _reload_company_access(db, access)
    if not access.is_owner or company.owner_id != actor.id:
        raise PermissionDeniedError("Владение компанией уже изменилось")
    role_ids = select(CompanyRole.id).where(CompanyRole.company_id == company.id)
    try:
        await db.execute(
            delete(CompanyInvitation)
            .where(CompanyInvitation.company_id == company.id)
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            delete(CompanyRolePermission)
            .where(CompanyRolePermission.role_id.in_(role_ids))
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            delete(CompanyMember)
            .where(CompanyMember.company_id == company.id)
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            delete(CompanyRole)
            .where(CompanyRole.company_id == company.id)
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            delete(Company)
            .where(Company.id == company.id)
            .execution_options(synchronize_session=False)
        )
        await publish_access_changed(db, company_id=company.id)
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def create_invitation(
    db: AsyncSession,
    access: CompanyAccess,
    data: RoleIdData,
) -> tuple[CompanyInvitation, str]:
    if not access.can(Permission.MEMBER_INVITE.value):
        raise PermissionDeniedError()
    rate_limit_key = (str(access.member.user_id),)
    rate_limit_attempts = get_invitation_rate_limit_attempts()
    rate_limit_window = get_invitation_rate_limit_window_seconds()
    if not invitation_rate_limiter.is_allowed(
        rate_limit_key,
        max_attempts=rate_limit_attempts,
        window_seconds=rate_limit_window,
    ):
        retry_after = invitation_rate_limiter.retry_after_seconds(
            rate_limit_key,
            max_attempts=rate_limit_attempts,
            window_seconds=rate_limit_window,
        )
        raise CompanyError(
            "Слишком много попыток создания приглашений. Попробуйте позже.",
            status_code=429,
            details={"code": "invitation_rate_limited", "retry_after_seconds": retry_after},
            headers={"Retry-After": str(retry_after)},
        )
    invitation_rate_limiter.record_attempt(rate_limit_key, window_seconds=rate_limit_window)
    try:
        await _lock_company_for_update(db, access.company.id)
        role, role_permissions = await get_company_role(db, access.company.id, data.role_id)
        if role.system_key == "owner":
            raise PermissionDeniedError("Нельзя пригласить с ролью владельца")
        _check_role_grant_allowed(access, role_permissions, action="создать приглашение")
        now = utc_now()
        active_invitations = int(
            await db.scalar(
                select(func.count())
                .select_from(CompanyInvitation)
                .where(
                    CompanyInvitation.company_id == access.company.id,
                    CompanyInvitation.used_at.is_(None),
                    CompanyInvitation.revoked_at.is_(None),
                    CompanyInvitation.expires_at > now,
                )
            )
            or 0
        )
        max_active_invitations = get_max_active_invitations_per_company()
        if active_invitations >= max_active_invitations:
            invitations_word = pluralize_ru(
                max_active_invitations,
                "действующее приглашение",
                "действующих приглашения",
                "действующих приглашений",
            )
            raise CompanyError(
                f"В компании уже {max_active_invitations} {invitations_word}. "
                "Отзовите ненужные или дождитесь окончания их срока действия.",
                status_code=409,
                details={"code": "invitation_quota_exceeded"},
            )
        raw_token = generate_invitation_token()
        invitation = CompanyInvitation(
            company_id=access.company.id,
            created_by=access.member.user_id,
            role_id=role.id,
            token_hash=hash_invitation_token(raw_token),
            created_at=now,
            expires_at=now + INVITATION_TTL,
        )
        db.add(invitation)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError(
            "Роль больше недоступна для приглашения",
            status_code=409,
        ) from exc
    except Exception:
        await db.rollback()
        raise
    return invitation, raw_token


async def revoke_invitation(
    db: AsyncSession,
    access: CompanyAccess,
    invitation_id: uuid.UUID,
) -> None:
    if not access.can(Permission.MEMBER_INVITE.value):
        raise PermissionDeniedError()
    await _lock_company_for_update(db, access.company.id)
    invitation = (
        await db.execute(
            select(CompanyInvitation)
            .where(
                CompanyInvitation.id == invitation_id,
                CompanyInvitation.company_id == access.company.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if invitation is None:
        raise CompanyError("Приглашение не найдено", status_code=404)
    role_permissions = await load_role_permissions(db, invitation.role_id)
    _check_target_role_authority(
        access,
        role_permissions,
        action="отозвать приглашение",
    )
    if invitation.used_at is not None:
        raise CompanyError("Приглашение уже использовано", status_code=400)
    if invitation.revoked_at is not None:
        raise CompanyError("Приглашение уже отозвано", status_code=400)
    invitation.revoked_at = utc_now()
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def list_company_invitations(
    db: AsyncSession,
    company_id: uuid.UUID,
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> Page:
    total = int(
        await db.scalar(
            select(func.count())
            .select_from(CompanyInvitation)
            .where(CompanyInvitation.company_id == company_id)
        )
        or 0
    )
    current_page = _normalize_page(page, total, page_size)
    result = await db.execute(
        select(CompanyInvitation, CompanyRole, User)
        .join(
            CompanyRole,
            and_(
                CompanyRole.id == CompanyInvitation.role_id,
                CompanyRole.company_id == CompanyInvitation.company_id,
            ),
        )
        .join(User, User.id == CompanyInvitation.created_by)
        .where(CompanyInvitation.company_id == company_id)
        .order_by(CompanyInvitation.created_at.desc(), CompanyInvitation.id.desc())
        .offset((current_page - 1) * page_size)
        .limit(page_size)
    )
    items = [
        InvitationView(
            id=invitation.id,
            role_name=role.name,
            status=invitation_status(invitation),
            created_at=invitation.created_at,
            expires_at=invitation.expires_at,
            inviter_label=user.display_name or mask_email(user.email),
        )
        for invitation, role, user in result.all()
    ]
    return Page(items=items, page=current_page, page_size=page_size, total=total)


async def get_invitation_details(db: AsyncSession, raw_token: str) -> InvitationDetails:
    token = raw_token.strip()
    if not token or len(token) > 256:
        raise CompanyNotFoundError("Приглашение не найдено или недействительно")
    result = await db.execute(
        select(CompanyInvitation, Company, CompanyRole)
        .join(Company, Company.id == CompanyInvitation.company_id)
        .join(
            CompanyRole,
            and_(
                CompanyRole.id == CompanyInvitation.role_id,
                CompanyRole.company_id == CompanyInvitation.company_id,
            ),
        )
        .where(CompanyInvitation.token_hash == hash_invitation_token(token))
    )
    row = result.one_or_none()
    if row is None:
        raise CompanyNotFoundError("Приглашение не найдено или недействительно")
    invitation, company, role = row
    now = utc_now()
    if invitation.used_at is not None:
        raise CompanyError("Приглашение уже использовано", status_code=400)
    if invitation.revoked_at is not None:
        raise CompanyError("Приглашение отозвано", status_code=400)
    if invitation.expires_at <= now:
        raise CompanyError("Срок действия приглашения истёк", status_code=400)
    return InvitationDetails(
        invitation_id=invitation.id,
        company_id=company.id,
        company_name=company.name,
        company_description=company.description,
        role_id=role.id,
        role_name=role.name,
    )


async def _lock_invitation_for_acceptance(
    db: AsyncSession,
    raw_token: str,
) -> tuple[Company, CompanyInvitation, datetime]:
    token = raw_token.strip()
    if not token or len(token) > 256:
        raise CompanyNotFoundError("Приглашение не найдено или недействительно")
    initial = (
        await db.execute(
            select(CompanyInvitation).where(
                CompanyInvitation.token_hash == hash_invitation_token(token)
            )
        )
    ).scalar_one_or_none()
    if initial is None:
        raise CompanyNotFoundError("Приглашение не найдено или недействительно")

    company = (
        await db.execute(
            select(Company)
            .where(Company.id == initial.company_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if company is None:
        raise CompanyNotFoundError()

    invitation = (
        await db.execute(
            select(CompanyInvitation)
            .where(CompanyInvitation.id == initial.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if invitation is None:
        raise CompanyNotFoundError("Приглашение не найдено или недействительно")

    now = utc_now()
    if invitation.used_at is not None:
        raise CompanyError("Приглашение уже использовано", status_code=400)
    if invitation.revoked_at is not None:
        raise CompanyError("Приглашение отозвано", status_code=400)
    if invitation.expires_at <= now:
        raise CompanyError("Срок действия приглашения истёк", status_code=400)
    return company, invitation, now


async def _resolve_invitation_role_and_inviter(
    db: AsyncSession,
    company: Company,
    invitation: CompanyInvitation,
) -> CompanyRole:
    try:
        role, role_permissions = await get_company_role(
            db,
            invitation.company_id,
            invitation.role_id,
        )
    except CompanyError as exc:
        raise CompanyError(
            "Приглашение больше недействительно",
            status_code=400,
        ) from exc
    if role.system_key == "owner":
        raise PermissionDeniedError("Нельзя принять приглашение с ролью владельца")

    inviter_member = (
        await db.execute(
            select(CompanyMember).where(
                CompanyMember.company_id == invitation.company_id,
                CompanyMember.user_id == invitation.created_by,
            )
        )
    ).scalar_one_or_none()
    if inviter_member is None:
        raise CompanyError(
            "Приглашение больше недействительно: пригласивший не состоит в компании",
            status_code=400,
        )
    inviter_permissions = (
        ALL_PERMISSIONS
        if company.owner_id == invitation.created_by
        else await load_role_permissions(db, inviter_member.role_id)
    )
    if not has_permission(inviter_permissions, Permission.MEMBER_INVITE.value):
        raise CompanyError(
            "Приглашение больше недействительно: у пригласившего недостаточно прав",
            status_code=400,
        )
    if company.owner_id != invitation.created_by and not permissions_are_strict_subset(
        role_permissions, inviter_permissions
    ):
        raise CompanyError(
            "Приглашение больше недействительно: роль недоступна пригласившему",
            status_code=400,
        )
    return role


async def accept_invitation(
    db: AsyncSession,
    raw_token: str,
    user: User,
) -> CompanyMember:
    try:
        company, invitation, now = await _lock_invitation_for_acceptance(db, raw_token)
        existing = (
            await db.execute(
                select(CompanyMember).where(
                    CompanyMember.company_id == invitation.company_id,
                    CompanyMember.user_id == user.id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise CompanyError("Вы уже состоите в этой компании", status_code=409)

        role = await _resolve_invitation_role_and_inviter(db, company, invitation)
        member = CompanyMember(
            company_id=company.id,
            user_id=user.id,
            role_id=role.id,
            joined_at=now,
        )
        db.add(member)
        invitation.used_at = now
        invitation.accepted_by = user.id
        await db.commit()
    except CompanyError:
        await db.rollback()
        raise
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError("Вы уже состоите в этой компании", status_code=409) from exc
    except Exception:
        await db.rollback()
        raise
    return member


async def register_user_with_invitation(
    db: AsyncSession,
    *,
    email: str,
    password: str,
    display_name: str | None,
    raw_token: str,
) -> tuple[User, CompanyMember]:
    normalized_email = normalize_email(email)
    existing_user_id = await db.scalar(select(User.id).where(User.email == normalized_email))
    await db.rollback()
    if existing_user_id is not None:
        raise EmailAlreadyRegisteredError
    password_hash = await asyncio.to_thread(hash_password, password)
    try:
        company, invitation, now = await _lock_invitation_for_acceptance(db, raw_token)
        role = await _resolve_invitation_role_and_inviter(db, company, invitation)
        user = User(
            email=normalized_email,
            password_hash=password_hash,
            display_name=display_name,
        )
        db.add(user)
        await db.flush()
        member = CompanyMember(
            company_id=company.id,
            user_id=user.id,
            role_id=role.id,
            joined_at=now,
        )
        db.add(member)
        invitation.used_at = now
        invitation.accepted_by = user.id
        await db.commit()
    except EmailAlreadyRegisteredError:
        await db.rollback()
        raise
    except CompanyError:
        await db.rollback()
        raise
    except IntegrityError as exc:
        await db.rollback()
        if is_email_unique_violation(exc):
            raise EmailAlreadyRegisteredError from exc
        raise CompanyError(
            "Не удалось завершить регистрацию по приглашению. Попробуйте ещё раз.",
            status_code=409,
        ) from exc
    except Exception:
        await db.rollback()
        raise
    return user, member
