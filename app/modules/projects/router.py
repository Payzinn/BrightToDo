import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Request, Response, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.navigation import build_sidebar_context
from app.core.web import (
    form_string,
    read_form,
    redirect,
    render_page,
    require_form_csrf,
    validate_model,
)
from app.db.session import get_session
from app.modules.auth.dependencies import ApiCsrf, CurrentUser
from app.modules.boards.schemas import BoardResponse, BoardTaskSummary
from app.modules.boards.service import get_board_state
from app.modules.companies.dependencies import require_permission
from app.modules.companies.exceptions import PermissionDeniedError
from app.modules.companies.permissions import Permission
from app.modules.companies.service import CompanyAccess, list_company_members
from app.modules.projects.dependencies import ProjectAccess, ProjectAccessDep
from app.modules.projects.schemas import (
    ProjectCreate,
    ProjectDeleteRequest,
    ProjectMemberAdded,
    ProjectMemberCreate,
    ProjectMemberResponse,
    ProjectResponse,
    ProjectUpdate,
)
from app.modules.projects.service import (
    add_project_member,
    archive_project,
    create_project,
    delete_project,
    list_accessible_projects,
    list_project_members,
    remove_project_member,
    restore_project,
    update_project,
)

router = APIRouter()

PRIORITY_LABELS: dict[str, str] = {
    "low": "Низкий",
    "normal": "Обычный",
    "high": "Высокий",
    "urgent": "Срочный",
}


def _task_page_item(task: BoardTaskSummary) -> dict[str, object]:
    return {
        "id": str(task.id),
        "column_id": str(task.column_id),
        "title": task.title,
        "priority": task.priority,
        "due_date": task.due_date.isoformat() if task.due_date is not None else None,
        "assignee_member_id": (
            str(task.assignee_member_id) if task.assignee_member_id is not None else None
        ),
        "assignee_label": task.assignee_label,
        "position": task.position,
        "version": task.version,
        "completed_at": task.completed_at.isoformat() if task.completed_at is not None else None,
        "archived_at": None,
    }


def _project_page_data(
    project,
    access: ProjectAccess,
    board: BoardResponse | None,
    company_members,
) -> dict[str, object]:
    project_archived = project.archived_at is not None
    permissions = {
        "viewTasks": access.can(Permission.TASK_VIEW.value),
        "createTask": (
            board is not None and not project_archived and access.can(Permission.TASK_CREATE.value)
        ),
        "editTask": access.can(Permission.TASK_EDIT.value),
        "deleteTask": access.can(Permission.TASK_DELETE.value),
        "assignTask": access.can(Permission.TASK_ASSIGN.value),
        "moveAll": access.can(Permission.TASK_MOVE.value),
        "moveAssigned": access.can(Permission.TASK_MOVE_ASSIGNED.value),
        "manageColumns": not project_archived and access.can(Permission.PROJECT_EDIT.value),
    }
    columns: list[dict[str, object]] = []
    if board is not None:
        for column in board.columns:
            columns.append(
                {
                    "id": str(column.id),
                    "name": column.name,
                    "position": column.position,
                    "is_completed": column.is_completed,
                    "tasks": [_task_page_item(task) for task in column.tasks],
                }
            )
    return {
        "projectId": str(project.id),
        "companyId": str(project.company_id),
        "projectName": project.name,
        "boardId": str(board.id) if board is not None else None,
        "boardVersion": board.version if board is not None else None,
        "projectArchived": project_archived,
        "today": datetime.now(UTC).date().isoformat(),
        "currentMemberId": str(access.member_id),
        "permissions": permissions,
        "columns": columns,
        "members": [
            {
                "id": str(member.id),
                "userId": str(member.user_id),
                "label": member.display_label,
                "roleName": member.role_name,
                "isSelf": member.is_self,
            }
            for member in company_members
        ],
        "priorityLabels": PRIORITY_LABELS,
    }


@router.get(
    "/api/v1/companies/{company_id}/projects",
    response_model=list[ProjectResponse],
)
async def list_projects_api(
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.PROJECT_VIEW.value)),
    ],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[ProjectResponse]:
    projects = await list_accessible_projects(db, access)
    return [ProjectResponse.model_validate(project) for project in projects]


@router.post(
    "/api/v1/companies/{company_id}/projects",
    response_model=ProjectResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_project_api(
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.PROJECT_CREATE.value)),
    ],
    _csrf: ApiCsrf,
    payload: ProjectCreate,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProjectResponse:
    project = await create_project(db, access, payload)
    return ProjectResponse.model_validate(project)


@router.get("/api/v1/projects/{project_id}", response_model=ProjectResponse)
async def read_project_api(access: ProjectAccessDep) -> ProjectResponse:
    return ProjectResponse.model_validate(access.project)


@router.patch("/api/v1/projects/{project_id}", response_model=ProjectResponse)
async def update_project_api(
    access: ProjectAccessDep,
    _csrf: ApiCsrf,
    payload: ProjectUpdate,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProjectResponse:
    project = await update_project(db, access, payload)
    return ProjectResponse.model_validate(project)


@router.post("/api/v1/projects/{project_id}/archive", response_model=ProjectResponse)
async def archive_project_api(
    access: ProjectAccessDep,
    _csrf: ApiCsrf,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProjectResponse:
    project = await archive_project(db, access)
    return ProjectResponse.model_validate(project)


@router.post("/api/v1/projects/{project_id}/restore", response_model=ProjectResponse)
async def restore_project_api(
    access: ProjectAccessDep,
    _csrf: ApiCsrf,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProjectResponse:
    project = await restore_project(db, access)
    return ProjectResponse.model_validate(project)


@router.delete(
    "/api/v1/projects/{project_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_project_api(
    access: ProjectAccessDep,
    _csrf: ApiCsrf,
    db: Annotated[AsyncSession, Depends(get_session)],
    payload: Annotated[ProjectDeleteRequest | None, Body()] = None,
    confirm_name: Annotated[str | None, Query()] = None,
) -> Response:
    name_to_confirm = payload.confirm_name if payload is not None else (confirm_name or "")
    await delete_project(db, access, name_to_confirm)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/api/v1/projects/{project_id}/members",
    response_model=list[ProjectMemberResponse],
)
async def list_project_members_api(
    access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[ProjectMemberResponse]:
    return await list_project_members(db, access)


@router.post(
    "/api/v1/projects/{project_id}/members",
    response_model=ProjectMemberAdded,
    status_code=status.HTTP_201_CREATED,
)
async def add_project_member_api(
    access: ProjectAccessDep,
    _csrf: ApiCsrf,
    payload: ProjectMemberCreate,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProjectMemberAdded:
    project_member = await add_project_member(db, access, payload.company_member_id)
    return ProjectMemberAdded.model_validate(project_member)


@router.delete(
    "/api/v1/projects/{project_id}/members/{member_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_project_member_api(
    access: ProjectAccessDep,
    _csrf: ApiCsrf,
    member_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await remove_project_member(db, access, member_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/companies/{company_id}/projects/new",
    response_class=HTMLResponse,
)
async def project_new_page(
    request: Request,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.PROJECT_CREATE.value)),
    ],
) -> Response:
    nav_context = await build_sidebar_context(
        db,
        current_user,
        company_access=access,
        active="project-new",
    )
    return render_page(
        request,
        "project_new.html",
        context={
            "current_user": current_user,
            "company": access.company,
            **nav_context,
        },
    )


@router.post("/companies/{company_id}/projects")
async def project_create_form(
    request: Request,
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.PROJECT_CREATE.value)),
    ],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    data = validate_model(
        ProjectCreate,
        {
            "name": form_string(form, "name"),
            "description": form_string(form, "description"),
            "visibility": form_string(form, "visibility") or "open",
        },
    )
    project = await create_project(db, access, data)
    return redirect(f"/projects/{project.id}")


@router.get("/projects/{project_id}", response_class=HTMLResponse)
async def project_page(
    request: Request,
    current_user: CurrentUser,
    access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    if not access.can(Permission.PROJECT_VIEW.value):
        raise PermissionDeniedError()
    project = access.project
    board = await get_board_state(db, access) if access.can(Permission.TASK_VIEW.value) else None
    project_members = (
        await list_project_members(db, access) if access.project.visibility == "private" else []
    )
    members_page = await list_company_members(
        db,
        access.company_access,
        page=1,
        page_size=200,
    )
    nav_context = await build_sidebar_context(
        db,
        current_user,
        company_access=access.company_access,
        active="project",
        current_project_id=project.id,
    )
    return render_page(
        request,
        "project.html",
        context={
            "current_user": current_user,
            "access": access,
            "project": access.project,
            "board": board,
            "project_members": project_members,
            "company_members": members_page.items,
            "can_edit_project": access.can(Permission.PROJECT_EDIT.value),
            "can_delete_project": access.can(Permission.PROJECT_DELETE.value),
            "can_create_task": access.can(Permission.TASK_CREATE.value),
            "can_assign_task": access.can(Permission.TASK_ASSIGN.value),
            "can_manage_members": access.can(Permission.PROJECT_EDIT.value),
            "page_data": _project_page_data(project, access, board, members_page.items),
            "priority_labels": PRIORITY_LABELS,
            **nav_context,
        },
    )


@router.post("/projects/{project_id}/edit")
async def project_edit_form(
    request: Request,
    access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    data = validate_model(
        ProjectUpdate,
        {
            "name": form_string(form, "name"),
            "description": form_string(form, "description"),
            "visibility": form_string(form, "visibility") or None,
        },
    )
    await update_project(db, access, data)
    return redirect(f"/projects/{access.project.id}")


@router.post("/projects/{project_id}/archive")
async def project_archive_form(
    request: Request,
    access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    await archive_project(db, access)
    return redirect(f"/projects/{access.project.id}")


@router.post("/projects/{project_id}/restore")
async def project_restore_form(
    request: Request,
    access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    await restore_project(db, access)
    return redirect(f"/projects/{access.project.id}")


@router.post("/projects/{project_id}/delete")
async def project_delete_form(
    request: Request,
    access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    data = validate_model(
        ProjectDeleteRequest,
        {"confirm_name": form_string(form, "confirm_name")},
    )
    company_id = access.project.company_id
    await delete_project(db, access, data.confirm_name)
    return redirect(f"/companies/{company_id}")


@router.post("/projects/{project_id}/members")
async def project_member_add_form(
    request: Request,
    access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    data = validate_model(
        ProjectMemberCreate,
        {"company_member_id": form_string(form, "company_member_id")},
    )
    await add_project_member(db, access, data.company_member_id)
    return redirect(f"/projects/{access.project.id}")


@router.post("/projects/{project_id}/members/{member_id}/remove")
async def project_member_remove_form(
    request: Request,
    access: ProjectAccessDep,
    member_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    await remove_project_member(db, access, member_id)
    return redirect(f"/projects/{access.project.id}")
