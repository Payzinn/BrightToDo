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
from app.modules.companies.exceptions import CompanyError, PermissionDeniedError
from app.modules.companies.permissions import Permission
from app.modules.companies.service import (
    list_company_member_options,
    list_company_members,
)
from app.modules.projects.dependencies import ProjectAccessDep
from app.modules.tasks.dependencies import TaskAccessDep
from app.modules.tasks.schemas import (
    ArchivedTaskListResponse,
    TaskArchiveRequest,
    TaskAssignRequest,
    TaskCreate,
    TaskDeleteRequest,
    TaskHistoryResponse,
    TaskMoveRequest,
    TaskMoveResponse,
    TaskResponse,
    TaskUpdate,
)
from app.modules.tasks.service import (
    MAX_EVENT_OFFSET,
    archive_task,
    assign_task,
    create_task,
    delete_task,
    list_archived_tasks,
    list_board_columns,
    list_task_history,
    move_task,
    restore_task,
    update_task,
)

router = APIRouter()

EVENT_LABELS: dict[str, str] = {
    "created": "Создание задачи",
    "updated": "Изменение задачи",
    "assignee_changed": "Назначение исполнителя",
    "assignee_removed": "Снятие исполнителя",
    "moved": "Перемещение задачи",
    "completed": "Задача завершена",
    "reopened": "Задача возвращена в работу",
    "archived": "Задача в архиве",
    "restored": "Задача восстановлена",
}
CHANGE_LABELS: dict[str, str] = {
    "title": "Название",
    "description": "Описание",
    "column_id": "Колонка",
    "position": "Позиция",
    "priority": "Приоритет",
    "due_date": "Срок",
    "assignee_member_id": "Исполнитель",
    "completed_at": "Время завершения",
    "archived_at": "Время архивации",
}


PRIORITY_LABELS: dict[str, str] = {
    "low": "Низкий",
    "normal": "Обычный",
    "high": "Высокий",
    "urgent": "Срочный",
}


def _format_change_date(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    if len(value) == 10:
        return parsed.strftime("%d.%m.%Y")
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC)
    return parsed.strftime("%d.%m.%Y %H:%M UTC")


def _format_history_changes(
    changes: dict[str, object],
    columns_by_id: dict[str, str],
    members_by_id: dict[str, str],
) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for key, value in changes.items():
        if key == "position":
            continue
        label = CHANGE_LABELS.get(key, key)
        if key == "column_id":
            text = columns_by_id.get(str(value), "—")
        elif key == "assignee_member_id":
            text = "Не назначен" if value is None else members_by_id.get(str(value), "Участник")
        elif key == "priority":
            text = PRIORITY_LABELS.get(str(value), str(value))
        elif key == "due_date":
            text = _format_change_date(value)
        elif key in ("completed_at", "archived_at"):
            text = _format_change_date(value)
        elif key == "description":
            raw = str(value) if value is not None else "—"
            text = raw if len(raw) <= 80 else f"{raw[:77]}…"
        elif value is None or value == "":
            text = "—"
        else:
            text = str(value)
        rows.append((label, text))
    return rows


def _task_response(task, board_version: int) -> TaskResponse:
    return TaskResponse.model_validate(task).model_copy(update={"board_version": board_version})


def _optional_int(form, name: str) -> int | None:
    raw = form_string(form, name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise CompanyError("Некорректное числовое значение", status_code=400) from exc


@router.post(
    "/api/v1/projects/{project_id}/tasks",
    response_model=TaskResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_task_api(
    project_access: ProjectAccessDep,
    _csrf: ApiCsrf,
    payload: TaskCreate,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TaskResponse:
    task, board_version = await create_task(db, project_access, payload)
    return _task_response(task, board_version)


@router.get("/api/v1/tasks/{task_id}", response_model=TaskResponse)
async def read_task_api(task_access: TaskAccessDep) -> TaskResponse:
    if not task_access.can(Permission.TASK_VIEW.value):
        raise PermissionDeniedError()
    return _task_response(task_access.task, task_access.board.version)


@router.patch("/api/v1/tasks/{task_id}", response_model=TaskResponse)
async def update_task_api(
    task_access: TaskAccessDep,
    _csrf: ApiCsrf,
    payload: TaskUpdate,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TaskResponse:
    task, board_version = await update_task(db, task_access, payload)
    return _task_response(task, board_version)


@router.post("/api/v1/tasks/{task_id}/assign", response_model=TaskResponse)
async def assign_task_api(
    task_access: TaskAccessDep,
    _csrf: ApiCsrf,
    payload: TaskAssignRequest,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TaskResponse:
    task, board_version = await assign_task(db, task_access, payload)
    return _task_response(task, board_version)


@router.post("/api/v1/tasks/{task_id}/archive", response_model=TaskResponse)
async def archive_task_api(
    task_access: TaskAccessDep,
    _csrf: ApiCsrf,
    db: Annotated[AsyncSession, Depends(get_session)],
    payload: Annotated[TaskArchiveRequest | None, Body()] = None,
    expected_task_version: Annotated[int | None, Query(ge=1)] = None,
) -> TaskResponse:
    if payload is None:
        if expected_task_version is None:
            raise CompanyError("Укажите ожидаемую версию задачи", status_code=422)
        payload = TaskArchiveRequest(expected_task_version=expected_task_version)
    task, board_version = await archive_task(db, task_access, payload)
    return _task_response(task, board_version)


@router.post("/api/v1/tasks/{task_id}/restore", response_model=TaskResponse)
async def restore_task_api(
    task_access: TaskAccessDep,
    _csrf: ApiCsrf,
    db: Annotated[AsyncSession, Depends(get_session)],
    payload: Annotated[TaskArchiveRequest | None, Body()] = None,
    expected_task_version: Annotated[int | None, Query(ge=1)] = None,
) -> TaskResponse:
    if payload is None:
        if expected_task_version is None:
            raise CompanyError("Укажите ожидаемую версию задачи", status_code=422)
        payload = TaskArchiveRequest(expected_task_version=expected_task_version)
    task, board_version = await restore_task(db, task_access, payload)
    return _task_response(task, board_version)


@router.post("/api/v1/tasks/{task_id}/move", response_model=TaskMoveResponse)
async def move_task_api(
    task_access: TaskAccessDep,
    _csrf: ApiCsrf,
    payload: TaskMoveRequest,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TaskMoveResponse:
    return await move_task(db, task_access, payload)


@router.delete("/api/v1/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task_api(
    task_access: TaskAccessDep,
    _csrf: ApiCsrf,
    db: Annotated[AsyncSession, Depends(get_session)],
    payload: Annotated[TaskDeleteRequest | None, Body()] = None,
    confirm: Annotated[bool | None, Query()] = None,
    confirm_title: Annotated[str | None, Query()] = None,
    expected_task_version: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    if payload is None:
        if expected_task_version is None:
            raise CompanyError("Укажите ожидаемую версию задачи", status_code=422)
        payload = TaskDeleteRequest(
            confirm=bool(confirm),
            confirm_title=confirm_title,
            expected_task_version=expected_task_version,
        )
    await delete_task(
        db,
        task_access,
        confirm=payload.confirm,
        confirm_title=payload.confirm_title,
        expected_task_version=payload.expected_task_version,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/api/v1/projects/{project_id}/archive/tasks",
    response_model=ArchivedTaskListResponse,
)
async def archived_tasks_api(
    project_access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ArchivedTaskListResponse:
    return await list_archived_tasks(
        db,
        project_access,
        limit=limit,
        offset=offset,
    )


@router.get("/api/v1/tasks/{task_id}/history", response_model=TaskHistoryResponse)
async def task_history_api(
    task_access: TaskAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TaskHistoryResponse:
    if not task_access.can(Permission.TASK_VIEW.value):
        raise PermissionDeniedError()
    return await list_task_history(db, task_access, limit=limit, offset=offset)


@router.post("/projects/{project_id}/tasks")
async def create_task_form(
    request: Request,
    project_access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    column_id = form_string(form, "column_id") or None
    assignee_id = form_string(form, "assignee_member_id") or None
    due_date = form_string(form, "due_date") or None
    data = validate_model(
        TaskCreate,
        {
            "title": form_string(form, "title"),
            "description": form_string(form, "description"),
            "column_id": column_id,
            "assignee_member_id": assignee_id,
            "priority": form_string(form, "priority") or "normal",
            "due_date": due_date,
        },
    )
    task, _board_version = await create_task(db, project_access, data)
    return redirect(f"/tasks/{task.id}")


@router.get("/tasks/{task_id}", response_class=HTMLResponse)
async def task_page(
    request: Request,
    current_user: CurrentUser,
    task_access: TaskAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    if not task_access.can(Permission.TASK_VIEW.value):
        raise PermissionDeniedError()
    history_page_raw = request.query_params.get("history_page", "1")
    page_size = 10
    try:
        history_page = max(1, int(history_page_raw))
    except ValueError:
        history_page = 1
    history_page = min(history_page, MAX_EVENT_OFFSET // page_size + 1)
    history = await list_task_history(
        db,
        task_access,
        limit=page_size,
        offset=(history_page - 1) * page_size,
    )
    columns = await list_board_columns(db, task_access.board.id)
    current_column = next(
        (column for column in columns if column.id == task_access.task.column_id),
        None,
    )
    if task_access.can(Permission.MEMBER_VIEW.value) or task_access.can(
        Permission.TASK_ASSIGN.value
    ):
        members_page = await list_company_members(
            db,
            task_access.project_access.company_access,
            page=1,
            page_size=200,
        )
        members = members_page.items
    else:
        referenced_member_ids: set[uuid.UUID] = set()
        if task_access.task.assignee_member_id is not None:
            referenced_member_ids.add(task_access.task.assignee_member_id)
        for event in history.items:
            raw_value = event.changes.get("assignee_member_id")
            if raw_value:
                try:
                    referenced_member_ids.add(uuid.UUID(str(raw_value)))
                except ValueError:
                    continue
        members = await list_company_member_options(
            db,
            task_access.project_access.company_access,
            member_ids=referenced_member_ids,
            user_ids={task_access.task.creator_id},
        )
    assignee_label = next(
        (
            member.display_label
            for member in members
            if member.id == task_access.task.assignee_member_id
        ),
        None,
    )
    creator_label = next(
        (
            member.display_label
            for member in members
            if member.user_id == task_access.task.creator_id
        ),
        None,
    )
    can_move = task_access.can(Permission.TASK_MOVE.value) or (
        task_access.can(Permission.TASK_MOVE_ASSIGNED.value)
        and task_access.task.assignee_member_id == task_access.member_id
    )
    nav_context = await build_sidebar_context(
        db,
        current_user,
        company_access=task_access.project_access.company_access,
        active="task",
        current_project_id=task_access.project_access.project.id,
    )
    columns_by_id = {str(column.id): column.name for column in columns}
    members_by_id = {str(member.id): member.display_label for member in members}
    history_entries = [
        {
            "event": event,
            "changes": _format_history_changes(
                event.changes,
                columns_by_id,
                members_by_id,
            ),
        }
        for event in history.items
    ]
    return render_page(
        request,
        "task.html",
        context={
            "current_user": current_user,
            "access": task_access,
            "task": task_access.task,
            "assignee_label": assignee_label,
            "creator_label": creator_label,
            "success_message": (
                "Изменения сохранены." if request.query_params.get("updated") == "1" else None
            ),
            "board": task_access.board,
            "columns": columns,
            "current_column": current_column,
            "history": history,
            "history_entries": history_entries,
            "history_page": history_page,
            "history_total_pages": max(
                1,
                (history.total + page_size - 1) // page_size,
            ),
            "company_members": members,
            "can_edit": task_access.can(Permission.TASK_EDIT.value),
            "can_assign": task_access.can(Permission.TASK_ASSIGN.value),
            "can_delete": task_access.can(Permission.TASK_DELETE.value),
            "can_move": can_move,
            "project_archived": (task_access.project_access.project.archived_at is not None),
            "event_labels": EVENT_LABELS,
            "change_labels": CHANGE_LABELS,
            "priority_labels": PRIORITY_LABELS,
            **nav_context,
        },
    )


@router.post("/tasks/{task_id}/edit")
async def edit_task_form(
    request: Request,
    task_access: TaskAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    description = form_string(form, "description")
    data = validate_model(
        TaskUpdate,
        {
            "title": form_string(form, "title"),
            "description": description if description != "" else None,
            "priority": form_string(form, "priority") or "normal",
            "due_date": form_string(form, "due_date") or None,
            "expected_task_version": _optional_int(form, "expected_task_version"),
        },
    )
    await update_task(db, task_access, data)
    return redirect(f"/tasks/{task_access.task.id}?updated=1")


@router.post("/tasks/{task_id}/assign")
async def assign_task_form(
    request: Request,
    task_access: TaskAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    assignee = form_string(form, "assignee_member_id") or None
    data = validate_model(
        TaskAssignRequest,
        {
            "assignee_member_id": assignee,
            "expected_task_version": _optional_int(form, "expected_task_version"),
        },
    )
    await assign_task(db, task_access, data)
    return redirect(f"/tasks/{task_access.task.id}?updated=1")


@router.post("/tasks/{task_id}/move")
async def move_task_form(
    request: Request,
    task_access: TaskAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    try:
        target_position = int(form_string(form, "target_position"))
        expected_task_version = int(form_string(form, "expected_task_version"))
        expected_board_version = int(form_string(form, "expected_board_version"))
    except ValueError as exc:
        raise CompanyError("Некорректные данные перемещения", status_code=400) from exc
    data = validate_model(
        TaskMoveRequest,
        {
            "target_column_id": form_string(form, "target_column_id"),
            "target_position": target_position,
            "expected_task_version": expected_task_version,
            "expected_board_version": expected_board_version,
        },
    )
    await move_task(db, task_access, data)
    return redirect(f"/tasks/{task_access.task.id}?updated=1")


@router.post("/tasks/{task_id}/archive")
async def archive_task_form(
    request: Request,
    task_access: TaskAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    data = validate_model(
        TaskArchiveRequest,
        {"expected_task_version": _optional_int(form, "expected_task_version")},
    )
    await archive_task(db, task_access, data)
    return redirect(f"/tasks/{task_access.task.id}")


@router.post("/tasks/{task_id}/restore")
async def restore_task_form(
    request: Request,
    task_access: TaskAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    data = validate_model(
        TaskArchiveRequest,
        {"expected_task_version": _optional_int(form, "expected_task_version")},
    )
    await restore_task(db, task_access, data)
    return redirect(f"/tasks/{task_access.task.id}")


@router.post("/tasks/{task_id}/delete")
async def delete_task_form(
    request: Request,
    task_access: TaskAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await read_form(request)
    require_form_csrf(request, form)
    project_id = task_access.project_access.project.id
    data = validate_model(
        TaskDeleteRequest,
        {
            "confirm": form_string(form, "confirm") == "1",
            "confirm_title": form_string(form, "confirm_title") or None,
            "expected_task_version": _optional_int(form, "expected_task_version"),
        },
    )
    await delete_task(
        db,
        task_access,
        confirm=data.confirm,
        confirm_title=data.confirm_title,
        expected_task_version=data.expected_task_version,
    )
    return redirect(f"/projects/{project_id}")
