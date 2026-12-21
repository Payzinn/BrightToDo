import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_max_projects_per_company
from app.core.text import pluralize_ru
from app.modules.boards.models import Board, BoardColumn
from app.modules.companies.exceptions import (
    CompanyError,
    CompanyNotFoundError,
    PermissionDeniedError,
)
from app.modules.companies.invitations import mask_email
from app.modules.companies.models import Company, CompanyMember, CompanyRole
from app.modules.companies.permissions import Permission
from app.modules.companies.service import (
    CompanyAccess,
    MemberOption,
    get_company_access,
    list_company_member_options,
)
from app.modules.projects.dependencies import ProjectAccess, build_project_access
from app.modules.projects.models import Project, ProjectMember
from app.modules.projects.schemas import (
    ProjectCreate,
    ProjectMemberResponse,
    ProjectUpdate,
)
from app.modules.realtime.notifications import publish_access_changed
from app.modules.tasks.models import Task
from app.modules.users.models import User

DEFAULT_COLUMNS: tuple[tuple[str, bool], ...] = (
    ("Нужно сделать", False),
    ("В работе", False),
    ("На проверке", False),
    ("Готово", True),
)


def utc_now() -> datetime:
    return datetime.now(UTC)


async def list_accessible_projects(
    db: AsyncSession,
    access: CompanyAccess,
) -> list[Project]:
    if not access.can(Permission.PROJECT_VIEW.value):
        raise PermissionDeniedError()
    statement = select(Project).where(Project.company_id == access.company.id)
    if not access.is_owner:
        statement = statement.outerjoin(
            ProjectMember,
            and_(
                ProjectMember.project_id == Project.id,
                ProjectMember.company_member_id == access.member.id,
            ),
        ).where(
            or_(
                Project.visibility == "open",
                ProjectMember.project_id.is_not(None),
            )
        )
    statement = statement.order_by(
        Project.archived_at.is_not(None),
        func.lower(Project.name),
        Project.id,
    )
    result = await db.execute(statement)
    return list(result.scalars().all())


async def create_project(
    db: AsyncSession,
    access: CompanyAccess,
    data: ProjectCreate,
) -> Project:
    if not access.can(Permission.PROJECT_CREATE.value):
        raise PermissionDeniedError()
    now = utc_now()
    try:
        await _lock_company_exclusive(db, access.company.id)
        fresh_access = await get_company_access(db, access.company.id, access.member.user_id)
        if fresh_access is None:
            raise CompanyNotFoundError()
        if not fresh_access.can(Permission.PROJECT_CREATE.value):
            raise PermissionDeniedError()
        active_projects = await _count_active_projects(db, fresh_access.company.id)
        max_projects = get_max_projects_per_company()
        if active_projects >= max_projects:
            projects_word = pluralize_ru(
                max_projects, "активный проект", "активных проекта", "активных проектов"
            )
            raise CompanyError(
                f"В компании уже {max_projects} {projects_word} — это максимальное "
                "количество. Архивируйте или удалите проект, чтобы создать новый.",
                status_code=409,
                details={"code": "project_quota_exceeded"},
            )
        project = Project(
            company_id=fresh_access.company.id,
            name=data.name,
            description=data.description,
            visibility=data.visibility,
            created_by=fresh_access.member.user_id,
            created_at=now,
            updated_at=now,
        )
        db.add(project)
        await db.flush()

        board = Board(
            project_id=project.id,
            version=1,
            created_at=now,
            updated_at=now,
        )
        db.add(board)
        await db.flush()

        for position, (name, is_completed) in enumerate(DEFAULT_COLUMNS):
            db.add(
                BoardColumn(
                    board_id=board.id,
                    name=name,
                    position=position,
                    is_completed=is_completed,
                    created_at=now,
                    updated_at=now,
                )
            )
        if data.visibility == "private":
            db.add(
                ProjectMember(
                    project_id=project.id,
                    company_member_id=fresh_access.member.id,
                    company_id=fresh_access.company.id,
                    joined_at=now,
                )
            )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return project


async def _lock_project(
    db: AsyncSession,
    project_id: uuid.UUID,
) -> tuple[Project, Board | None]:
    project = (
        await db.execute(
            select(Project)
            .where(Project.id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if project is None:
        raise CompanyNotFoundError("Проект не найден")
    board = (
        await db.execute(select(Board).where(Board.project_id == project.id).with_for_update())
    ).scalar_one_or_none()
    return project, board


async def _lock_company_exclusive(db: AsyncSession, company_id: uuid.UUID) -> Company:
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


async def _count_active_projects(db: AsyncSession, company_id: uuid.UUID) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(Project)
            .where(Project.company_id == company_id, Project.archived_at.is_(None))
        )
        or 0
    )


async def update_project(
    db: AsyncSession,
    access: ProjectAccess,
    data: ProjectUpdate,
) -> Project:
    if not access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    await _lock_company_exclusive(db, access.project.company_id)
    project, _board = await _lock_project(db, access.project.id)
    fresh_access = await build_project_access(db, project, access.user_id)
    if not fresh_access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    if project.archived_at is not None:
        raise CompanyError(
            "Проект находится в архиве и доступен только для чтения",
            status_code=409,
        )
    fields = data.model_fields_set
    changes = False
    restrict_access = False
    if "name" in fields and data.name is not None and data.name != project.name:
        project.name = data.name
        changes = True
    if "description" in fields and data.description != project.description:
        project.description = data.description
        changes = True
    if (
        "visibility" in fields
        and data.visibility is not None
        and data.visibility != project.visibility
    ):
        old_visibility = project.visibility
        project.visibility = data.visibility
        changes = True
        if old_visibility == "open" and data.visibility == "private":
            restrict_access = True
            creator_membership = (
                await db.execute(
                    select(CompanyMember).where(
                        CompanyMember.company_id == project.company_id,
                        CompanyMember.user_id == project.created_by,
                    )
                )
            ).scalar_one_or_none()
            if creator_membership is not None:
                existing = (
                    await db.execute(
                        select(ProjectMember).where(
                            ProjectMember.project_id == project.id,
                            ProjectMember.company_member_id == creator_membership.id,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    db.add(
                        ProjectMember(
                            project_id=project.id,
                            company_member_id=creator_membership.id,
                            company_id=project.company_id,
                            joined_at=utc_now(),
                        )
                    )
    if changes:
        project.updated_at = utc_now()
        try:
            if restrict_access:
                await db.flush()
                from app.modules.tasks.service import reconcile_assignments_for_members

                await reconcile_assignments_for_members(
                    db,
                    company_id=project.company_id,
                    actor_id=fresh_access.user_id,
                    project_id=project.id,
                )
            await publish_access_changed(db, project_id=project.id)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return project


async def archive_project(db: AsyncSession, access: ProjectAccess) -> Project:
    if not access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    project, _board = await _lock_project(db, access.project.id)
    fresh_access = await build_project_access(db, project, access.user_id)
    if not fresh_access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    if project.archived_at is not None:
        raise CompanyError("Проект уже находится в архиве", status_code=409)
    now = utc_now()
    project.archived_at = now
    project.updated_at = now
    await publish_access_changed(db, project_id=project.id)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return project


async def restore_project(db: AsyncSession, access: ProjectAccess) -> Project:
    if not access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    await _lock_company_exclusive(db, access.project.company_id)
    project, _board = await _lock_project(db, access.project.id)
    fresh_access = await build_project_access(db, project, access.user_id)
    if not fresh_access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    if project.archived_at is None:
        raise CompanyError("Проект не находится в архиве", status_code=409)
    active_projects = await _count_active_projects(db, fresh_access.project.company_id)
    max_projects = get_max_projects_per_company()
    if active_projects >= max_projects:
        projects_word = pluralize_ru(
            max_projects, "активный проект", "активных проекта", "активных проектов"
        )
        raise CompanyError(
            "Нельзя восстановить проект: в компании уже "
            f"{max_projects} {projects_word}. Архивируйте или удалите другой проект.",
            status_code=409,
            details={"code": "project_quota_exceeded"},
        )
    project.archived_at = None
    project.updated_at = utc_now()
    await publish_access_changed(db, project_id=project.id)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return project


async def delete_project(
    db: AsyncSession,
    access: ProjectAccess,
    confirm_name: str,
) -> None:
    if not access.can(Permission.PROJECT_DELETE.value):
        raise PermissionDeniedError()
    project, _board = await _lock_project(db, access.project.id)
    fresh_access = await build_project_access(db, project, access.user_id)
    if not fresh_access.can(Permission.PROJECT_DELETE.value):
        raise PermissionDeniedError()
    if confirm_name.strip() != project.name:
        raise CompanyError("Название проекта введено неверно", status_code=400)
    try:
        await db.execute(
            delete(Project)
            .where(Project.id == project.id)
            .execution_options(synchronize_session=False)
        )
        await publish_access_changed(db, project_id=project.id)
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def list_project_members(
    db: AsyncSession,
    access: ProjectAccess,
) -> list[ProjectMemberResponse]:
    result = await db.execute(
        select(ProjectMember, CompanyMember, User, CompanyRole)
        .join(
            CompanyMember,
            and_(
                CompanyMember.id == ProjectMember.company_member_id,
                CompanyMember.company_id == ProjectMember.company_id,
            ),
        )
        .join(User, User.id == CompanyMember.user_id)
        .join(
            CompanyRole,
            and_(
                CompanyRole.id == CompanyMember.role_id,
                CompanyRole.company_id == CompanyMember.company_id,
            ),
        )
        .where(ProjectMember.project_id == access.project.id)
        .order_by(ProjectMember.joined_at, ProjectMember.company_member_id)
    )
    return [
        ProjectMemberResponse(
            project_id=project_member.project_id,
            company_member_id=project_member.company_member_id,
            user_id=member.user_id,
            display_label=user.display_name or mask_email(user.email),
            role_name=role.name,
            joined_at=project_member.joined_at,
        )
        for project_member, member, user, role in result.all()
    ]


async def list_project_participant_members(
    db: AsyncSession,
    access: ProjectAccess,
) -> list[MemberOption]:
    rows = (
        await db.execute(
            select(Task.assignee_member_id, Task.creator_id)
            .join(Board, Board.id == Task.board_id)
            .where(Board.project_id == access.project.id)
        )
    ).all()
    assignee_ids = {member_id for member_id, _ in rows if member_id is not None}
    creator_ids = {user_id for _, user_id in rows if user_id is not None}
    return await list_company_member_options(
        db,
        access.company_access,
        member_ids=assignee_ids,
        user_ids=creator_ids,
    )


async def add_project_member(
    db: AsyncSession,
    access: ProjectAccess,
    company_member_id: uuid.UUID,
) -> ProjectMember:
    if not access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    await _lock_company_exclusive(db, access.project.company_id)
    project, _board = await _lock_project(db, access.project.id)
    fresh_access = await build_project_access(db, project, access.user_id)
    if not fresh_access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    if project.archived_at is not None:
        raise CompanyError(
            "Проект находится в архиве и доступен только для чтения",
            status_code=409,
        )
    member = (
        await db.execute(
            select(CompanyMember).where(
                CompanyMember.id == company_member_id,
                CompanyMember.company_id == project.company_id,
            )
        )
    ).scalar_one_or_none()
    if member is None:
        raise CompanyError("Участник компании не найден", status_code=404)
    existing = (
        await db.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project.id,
                ProjectMember.company_member_id == company_member_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise CompanyError("Участник уже добавлен в проект", status_code=409)
    project_member = ProjectMember(
        project_id=project.id,
        company_member_id=company_member_id,
        company_id=project.company_id,
        joined_at=utc_now(),
    )
    db.add(project_member)
    try:
        await publish_access_changed(db, project_id=project.id)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CompanyError("Участник уже добавлен в проект", status_code=409) from exc
    except Exception:
        await db.rollback()
        raise
    return project_member


async def remove_project_member(
    db: AsyncSession,
    access: ProjectAccess,
    company_member_id: uuid.UUID,
) -> None:
    if not access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    await _lock_company_exclusive(db, access.project.company_id)
    project, _board = await _lock_project(db, access.project.id)
    fresh_access = await build_project_access(db, project, access.user_id)
    if not fresh_access.can(Permission.PROJECT_EDIT.value):
        raise PermissionDeniedError()
    if project.archived_at is not None:
        raise CompanyError(
            "Проект находится в архиве и доступен только для чтения",
            status_code=409,
        )
    project_member = (
        await db.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project.id,
                ProjectMember.company_member_id == company_member_id,
            )
        )
    ).scalar_one_or_none()
    if project_member is None:
        raise CompanyError("Участник не найден в проекте", status_code=404)
    from app.modules.tasks.service import reconcile_assignments_for_members

    try:
        await db.execute(
            delete(ProjectMember)
            .where(
                ProjectMember.project_id == project.id,
                ProjectMember.company_member_id == company_member_id,
            )
            .execution_options(synchronize_session=False)
        )
        await reconcile_assignments_for_members(
            db,
            company_id=project.company_id,
            actor_id=fresh_access.user_id,
            project_id=project.id,
        )
        await publish_access_changed(db, project_id=project.id)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
