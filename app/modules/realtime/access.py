import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import UserSession
from app.modules.boards.models import Board
from app.modules.companies.exceptions import CompanyError
from app.modules.companies.models import Company, CompanyMember, CompanyRole, CompanyRolePermission
from app.modules.companies.permissions import ALL_PERMISSIONS, Permission
from app.modules.projects.dependencies import ProjectAccess, build_project_access
from app.modules.projects.models import Project, ProjectMember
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


def _access_signature(
    project: Project,
    *,
    member_id: uuid.UUID,
    owner_id: uuid.UUID,
    is_owner: bool,
    permissions: frozenset[str],
    project_member_present: bool,
) -> tuple[object, ...]:
    return (
        member_id,
        owner_id,
        project.name,
        project.visibility,
        project.archived_at is not None,
        is_owner,
        tuple(sorted(permissions)),
        project_member_present,
    )


def _signature(project: Project, access: ProjectAccess) -> tuple[object, ...]:
    company_access = access.company_access
    return _access_signature(
        project,
        member_id=access.member_id,
        owner_id=company_access.company.owner_id,
        is_owner=company_access.is_owner,
        permissions=company_access.permissions,
        project_member_present=access.project_member is not None,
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


async def load_connection_contexts(
    db: AsyncSession,
    requests: Iterable[tuple[str, uuid.UUID]],
) -> dict[tuple[str, uuid.UUID], RealtimeConnectionContext | Exception]:
    """Пакетная проверка сессий и доступа для периодической ревалидации.

    Возвращает для каждого ключа (token_hash, project_id) контекст либо
    RealtimeAuthError/RealtimeAccessError. Число SQL-запросов не зависит от
    количества соединений.
    """
    keys = list(dict.fromkeys(requests))
    results: dict[tuple[str, uuid.UUID], RealtimeConnectionContext | Exception] = {}
    if not keys:
        return results

    token_hashes = {token_hash for token_hash, _ in keys}
    session_rows = (
        await db.execute(
            select(UserSession.token_hash, User.id)
            .join(User, User.id == UserSession.user_id)
            .where(
                UserSession.token_hash.in_(token_hashes),
                UserSession.expires_at > datetime.now(UTC),
            )
        )
    ).all()
    user_by_hash = {token_hash: user_id for token_hash, user_id in session_rows}

    valid_requests: list[tuple[str, uuid.UUID]] = []
    for key in keys:
        if key[0] not in user_by_hash:
            results[key] = RealtimeAuthError("Сессия недействительна")
        else:
            valid_requests.append(key)
    if not valid_requests:
        return results

    project_ids = {project_id for _, project_id in valid_requests}
    projects = {
        project.id: project
        for project in (
            await db.execute(select(Project).where(Project.id.in_(project_ids)))
        ).scalars()
    }
    valid_requests = [key for key in valid_requests if key[1] in projects]
    for key in keys:
        if key[0] in user_by_hash and key[1] not in projects:
            results[key] = RealtimeAccessError("Проект не найден")
    if not valid_requests:
        return results

    company_ids = {projects[project_id].company_id for _, project_id in valid_requests}
    companies = {
        company.id: company
        for company in (
            await db.execute(select(Company).where(Company.id.in_(company_ids)))
        ).scalars()
    }
    user_ids = {user_by_hash[token_hash] for token_hash, _ in valid_requests}
    membership_rows = (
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
                CompanyMember.company_id.in_(company_ids),
                CompanyMember.user_id.in_(user_ids),
            )
        )
    ).all()
    membership_by_key = {
        (member.company_id, member.user_id): (member, role) for member, role in membership_rows
    }
    role_ids = {role.id for _, role in membership_rows}
    role_permissions: dict[uuid.UUID, set[str]] = {role_id: set() for role_id in role_ids}
    if role_ids:
        permission_rows = (
            await db.execute(
                select(CompanyRolePermission.role_id, CompanyRolePermission.permission).where(
                    CompanyRolePermission.role_id.in_(role_ids)
                )
            )
        ).all()
        for role_id, permission in permission_rows:
            if permission in ALL_PERMISSIONS:
                role_permissions[role_id].add(permission)

    private_project_ids = {
        project_id
        for _, project_id in valid_requests
        if projects[project_id].visibility == "private"
    }
    project_member_pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()
    if private_project_ids:
        member_ids = {member.id for member, _ in membership_rows}
        if member_ids:
            project_member_rows = (
                await db.execute(
                    select(ProjectMember.project_id, ProjectMember.company_member_id).where(
                        ProjectMember.project_id.in_(private_project_ids),
                        ProjectMember.company_member_id.in_(member_ids),
                    )
                )
            ).all()
            project_member_pairs = set(project_member_rows)

    board_by_project = {
        project_id: board_id
        for project_id, board_id in (
            await db.execute(
                select(Board.project_id, Board.id).where(Board.project_id.in_(project_ids))
            )
        ).all()
    }

    for token_hash, project_id in valid_requests:
        project = projects[project_id]
        user_id = user_by_hash[token_hash]
        company = companies.get(project.company_id)
        membership = membership_by_key.get((project.company_id, user_id))
        if company is None or membership is None:
            results[(token_hash, project_id)] = RealtimeAccessError("Нет доступа к проекту")
            continue
        member, role = membership
        is_owner = company.owner_id == user_id
        permissions = (
            ALL_PERMISSIONS
            if is_owner
            else frozenset()
            if role.system_key == "owner"
            else frozenset(role_permissions.get(role.id, set()))
        )
        project_member_present = False
        if project.visibility == "private" and not is_owner:
            if (project.id, member.id) not in project_member_pairs:
                results[(token_hash, project_id)] = RealtimeAccessError("Нет доступа к проекту")
                continue
            project_member_present = True
        if Permission.PROJECT_VIEW.value not in permissions:
            results[(token_hash, project_id)] = RealtimeAccessError("Нет доступа к проекту")
            continue
        if Permission.TASK_VIEW.value not in permissions:
            results[(token_hash, project_id)] = RealtimeAccessError("Нет доступа к задачам")
            continue
        board_id = board_by_project.get(project.id)
        if board_id is None:
            results[(token_hash, project_id)] = RealtimeAccessError("Доска не найдена")
            continue
        results[(token_hash, project_id)] = RealtimeConnectionContext(
            user_id=user_id,
            member_id=member.id,
            company_id=project.company_id,
            project_id=project.id,
            board_id=board_id,
            signature=_access_signature(
                project,
                member_id=member.id,
                owner_id=company.owner_id,
                is_owner=is_owner,
                permissions=permissions,
                project_member_present=project_member_present,
            ),
        )
    return results
