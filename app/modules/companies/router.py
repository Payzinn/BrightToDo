import uuid
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import FormData

from app.core.config import (
    get_session_cookie_secure,
)
from app.core.navigation import build_sidebar_context
from app.core.templating import templates
from app.db.session import get_session
from app.modules.auth.csrf import (
    create_csrf_value,
    get_request_csrf_scope,
    get_valid_csrf_value,
    is_valid_csrf_submission,
    set_csrf_cookie,
)
from app.modules.auth.dependencies import CurrentUser, OptionalCurrentUser
from app.modules.companies.dependencies import (
    CompanyAccessDep,
    CompanyOwnerDep,
    require_permission,
)
from app.modules.companies.exceptions import (
    CompanyError,
    CompanyNotFoundError,
    PermissionDeniedError,
)
from app.modules.companies.invitations import (
    CREATED_INVITATION_COOKIE_NAME,
    INVITATION_COOKIE_NAME,
    INVITATION_TTL,
)
from app.modules.companies.permissions import (
    PERMISSION_GROUPS,
    Permission,
    PermissionGroup,
    permissions_are_strict_subset,
)
from app.modules.companies.schemas import (
    CompanyData,
    DeleteCompanyData,
    OwnershipTransferData,
    RoleCreateData,
    RoleIdData,
    RoleUpdateData,
    UserCompanyResponse,
)
from app.modules.companies.service import (
    CompanyAccess,
    accept_invitation,
    assign_member_role,
    create_company,
    create_invitation,
    create_role,
    delete_company,
    delete_role,
    get_invitation_details,
    get_role_view,
    is_company_member,
    leave_company,
    list_company_invitations,
    list_company_members,
    list_company_roles,
    list_user_companies,
    remove_member,
    revoke_invitation,
    transfer_ownership,
    update_company,
    update_role,
)

router = APIRouter()

ModelT = TypeVar("ModelT", bound=BaseModel)
INVITATION_COOKIE_MAX_AGE = int(INVITATION_TTL.total_seconds())

_PERMISSION_DEFINITIONS = {
    definition.key: definition for group in PERMISSION_GROUPS for definition in group.permissions
}


def _build_permission_display_groups() -> tuple[PermissionGroup, ...]:
    keys_by_group = (
        (
            "company",
            "Компания",
            (
                Permission.COMPANY_VIEW,
                Permission.COMPANY_EDIT,
                Permission.ROLE_VIEW,
                Permission.ROLE_CREATE,
                Permission.ROLE_EDIT,
                Permission.ROLE_DELETE,
            ),
        ),
        (
            "members",
            "Участники",
            (
                Permission.MEMBER_VIEW,
                Permission.MEMBER_INVITE,
                Permission.MEMBER_REMOVE,
                Permission.MEMBER_ASSIGN_ROLE,
            ),
        ),
        (
            "projects",
            "Проекты",
            (
                Permission.PROJECT_VIEW,
                Permission.PROJECT_CREATE,
                Permission.PROJECT_EDIT,
                Permission.PROJECT_DELETE,
            ),
        ),
        (
            "tasks",
            "Задачи",
            (
                Permission.TASK_VIEW,
                Permission.TASK_CREATE,
                Permission.TASK_EDIT,
                Permission.TASK_DELETE,
                Permission.TASK_ASSIGN,
                Permission.TASK_MOVE,
                Permission.TASK_MOVE_ASSIGNED,
                Permission.TASK_COMMENT,
            ),
        ),
    )
    return tuple(
        PermissionGroup(
            key=key,
            title=title,
            permissions=tuple(_PERMISSION_DEFINITIONS[permission] for permission in permissions),
        )
        for key, title, permissions in keys_by_group
    )


PERMISSION_DISPLAY_GROUPS = _build_permission_display_groups()
CREATED_INVITATION_COOKIE_MAX_AGE = 120

COMPANY_SUCCESS_MESSAGES: dict[str, str] = {
    "updated": "Настройки компании сохранены.",
    "member_updated": "Роль участника изменена.",
    "member_removed": "Участник исключён из компании.",
    "role_created": "Роль создана.",
    "role_updated": "Роль обновлена.",
    "role_deleted": "Роль удалена.",
    "invitation_created": "Приглашение создано.",
    "invitation_revoked": "Приглашение отозвано.",
    "ownership_transferred": "Владение компанией передано.",
    "joined": "Вы вступили в компанию.",
}


async def _read_form(request: Request) -> FormData:
    return await request.form(max_files=0, max_fields=100, max_part_size=16384)


def _form_string(form: FormData, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def _form_string_list(form: FormData, name: str) -> list[str]:
    return [value for value in form.getlist(name) if isinstance(value, str)]


def _validation_message(error: ValidationError) -> str:
    item = error.errors()[0]
    message = str(item.get("msg", "Некорректные данные"))
    return message.removeprefix("Value error, ")


def _validate_model(model: type[ModelT], values: dict[str, object]) -> ModelT:
    try:
        return model.model_validate(values)
    except ValidationError as error:
        raise CompanyError(_validation_message(error), status_code=400) from error


def _render_page(
    request: Request,
    template_name: str,
    *,
    context: dict[str, object] | None = None,
    status_code: int = 200,
) -> Response:
    csrf_value = get_valid_csrf_value(request)
    is_new_csrf = csrf_value is None
    if csrf_value is None:
        csrf_value = create_csrf_value(get_request_csrf_scope(request))
    page_context: dict[str, object] = {"csrf_token": csrf_value}
    if context:
        page_context.update(context)
    response = templates.TemplateResponse(
        request=request,
        name=template_name,
        context=page_context,
        status_code=status_code,
    )
    if is_new_csrf:
        set_csrf_cookie(response, csrf_value)
    response.headers["Cache-Control"] = "no-store"
    return response


def _redirect(url: str, *, csrf_value: str | None = None) -> RedirectResponse:
    response = RedirectResponse(url=url, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    if csrf_value is not None:
        set_csrf_cookie(response, csrf_value)
    return response


def _require_csrf(request: Request, form: FormData) -> None:
    if not is_valid_csrf_submission(request, form.get("csrf_token")):
        raise PermissionDeniedError(
            "Недействительный CSRF-токен. Обновите страницу и попробуйте снова."
        )


def _set_cookie(
    response: Response,
    name: str,
    value: str,
    max_age: int,
) -> None:
    response.set_cookie(
        key=name,
        value=value,
        max_age=max_age,
        path="/",
        httponly=True,
        samesite="lax",
        secure=get_session_cookie_secure(),
    )


def _delete_cookie(response: Response, name: str) -> None:
    response.delete_cookie(
        key=name,
        path="/",
        httponly=True,
        samesite="lax",
        secure=get_session_cookie_secure(),
    )


def _role_assignable(
    access: CompanyAccess, role_view_permissions: frozenset[str], system_key: str | None
) -> bool:
    if system_key == "owner":
        return False
    if access.is_owner:
        return True
    return permissions_are_strict_subset(role_view_permissions, access.permissions)


def _can_manage_member(access: CompanyAccess, member) -> bool:
    if member.is_owner or member.is_self:
        return False
    if access.is_owner:
        return True
    return permissions_are_strict_subset(member.role_permissions, access.permissions)


@router.get("/api/v1/companies", response_model=list[UserCompanyResponse])
async def list_user_companies_api(
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[UserCompanyResponse]:
    companies = await list_user_companies(db, current_user.id)
    return [
        UserCompanyResponse(
            id=company.id,
            name=company.name,
            role_name=company.role_name,
            is_owner=company.is_owner,
        )
        for company in companies
    ]


@router.get("/companies")
async def companies_index() -> Response:
    return _redirect("/dashboard")


@router.get("/companies/new", response_class=HTMLResponse)
async def company_new_page(
    request: Request,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    nav_context = await build_sidebar_context(
        db,
        current_user,
        active="company-new",
    )
    return _render_page(
        request,
        "company_new.html",
        context={"current_user": current_user, **nav_context},
    )


@router.post("/companies")
async def company_create(
    request: Request,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    data = _validate_model(
        CompanyData,
        {
            "name": _form_string(form, "name"),
            "description": _form_string(form, "description"),
        },
    )
    company = await create_company(db, owner=current_user, data=data)
    return _redirect(f"/companies/{company.id}")


@router.get("/companies/{company_id}", response_class=HTMLResponse)
async def company_page(
    request: Request,
    company_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.COMPANY_VIEW.value)),
    ],
    members_page: int = 1,
    invitations_page: int = 1,
) -> Response:
    allowed_sections = {"overview", "projects", "members", "roles", "invitations", "settings"}
    section_raw = request.query_params.get("section")
    if section_raw in allowed_sections:
        section = section_raw
    elif any(request.query_params.get(key) == "1" for key in ("updated", "ownership_transferred")):
        section = "settings"
    elif any(request.query_params.get(key) == "1" for key in ("member_updated", "member_removed")):
        section = "members"
    elif any(
        request.query_params.get(key) == "1"
        for key in ("role_created", "role_updated", "role_deleted")
    ):
        section = "roles"
    elif any(
        request.query_params.get(key) == "1" for key in ("invitation_created", "invitation_revoked")
    ):
        section = "invitations"
    elif "members_page" in request.query_params and "invitations_page" not in request.query_params:
        section = "members"
    elif "invitations_page" in request.query_params and "members_page" not in request.query_params:
        section = "invitations"
    else:
        section = "overview"

    can_view_members = access.can(Permission.MEMBER_VIEW.value)
    can_assign_role = access.can(Permission.MEMBER_ASSIGN_ROLE.value)
    can_remove_member = access.can(Permission.MEMBER_REMOVE.value)
    can_view_roles = access.can(Permission.ROLE_VIEW.value)
    can_invite = access.can(Permission.MEMBER_INVITE.value)
    can_edit_company = access.can(Permission.COMPANY_EDIT.value)
    can_view_projects = access.can(Permission.PROJECT_VIEW.value)
    can_create_project = access.can(Permission.PROJECT_CREATE.value)

    if section == "members" and not can_view_members:
        raise PermissionDeniedError()
    if section == "roles" and not can_view_roles:
        raise PermissionDeniedError()
    if section == "invitations" and not can_invite:
        raise PermissionDeniedError()
    if section == "settings" and not can_edit_company:
        raise PermissionDeniedError()
    if section == "projects" and not (can_view_projects or can_create_project):
        raise PermissionDeniedError()

    needs_roles = (
        (section == "roles" and can_view_roles)
        or (section == "members" and can_assign_role)
        or (section == "invitations" and can_invite)
    )
    roles = await list_company_roles(db, access.company.id) if needs_roles else []
    members = (
        await list_company_members(db, access, page=members_page, page_size=20)
        if section == "members"
        else None
    )
    invitations = (
        await list_company_invitations(
            db,
            access.company.id,
            page=invitations_page,
        )
        if section == "invitations"
        else None
    )
    transfer_members: list[object] = []
    if section == "settings" and access.is_owner:
        transfer_page = await list_company_members(db, access, page=1, page_size=200)
        transfer_members = list(transfer_page.items)
    assignable_roles = [
        role for role in roles if _role_assignable(access, role.permissions, role.system_key)
    ]
    manageable_member_ids: set[uuid.UUID] = set()
    if members is not None and (can_assign_role or can_remove_member):
        manageable_member_ids = {
            member.id for member in members.items if _can_manage_member(access, member)
        }

    created_invitation_link: str | None = None
    created_token = request.cookies.get(CREATED_INVITATION_COOKIE_NAME)
    if section == "invitations" and created_token:
        try:
            details = await get_invitation_details(db, created_token)
        except CompanyError:
            details = None
        if details is not None and details.company_id == access.company.id:
            base_url = str(request.base_url).rstrip("/")
            created_invitation_link = f"{base_url}/invitations/{created_token}"

    success_message = next(
        (
            message
            for key, message in COMPANY_SUCCESS_MESSAGES.items()
            if request.query_params.get(key) == "1"
        ),
        None,
    )
    from app.modules.projects.service import list_accessible_projects

    projects = (
        await list_accessible_projects(db, access)
        if section in ("overview", "projects") and can_view_projects
        else []
    )
    if section in ("overview", "projects"):
        nav_projects = projects
    elif can_view_projects:
        nav_projects = await list_accessible_projects(db, access)
    else:
        nav_projects = []
    nav_context = await build_sidebar_context(
        db,
        current_user,
        company_access=access,
        projects=nav_projects,
        active=f"company-{section}",
    )
    response = _render_page(
        request,
        "company.html",
        context={
            "current_user": current_user,
            "access": access,
            "company": access.company,
            "section": section,
            "projects": projects,
            "can_view_projects": can_view_projects,
            "can_create_project": can_create_project,
            "roles": roles,
            "members_page": members,
            "invitations_page": invitations,
            "transfer_members": transfer_members,
            "assignable_roles": assignable_roles,
            "manageable_member_ids": manageable_member_ids,
            "can_view_members": can_view_members,
            "can_assign_role": can_assign_role,
            "can_remove_member": can_remove_member,
            "can_view_roles": can_view_roles,
            "permission_groups": PERMISSION_DISPLAY_GROUPS,
            "can_create_role": access.can(Permission.ROLE_CREATE.value),
            "can_edit_role": access.can(Permission.ROLE_EDIT.value),
            "can_delete_role": access.can(Permission.ROLE_DELETE.value),
            "can_edit_company": can_edit_company,
            "can_invite": can_invite,
            "success_message": success_message,
            "created_invitation_link": created_invitation_link,
            **nav_context,
        },
    )
    if created_token and section == "invitations":
        _delete_cookie(response, CREATED_INVITATION_COOKIE_NAME)
    return response


@router.post("/companies/{company_id}/settings")
async def company_update(
    request: Request,
    company_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.COMPANY_EDIT.value)),
    ],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    data = _validate_model(
        CompanyData,
        {
            "name": _form_string(form, "name"),
            "description": _form_string(form, "description"),
        },
    )
    await update_company(db, access, data)
    return _redirect(f"/companies/{company_id}?updated=1")


@router.post("/companies/{company_id}/members/{member_id}/role")
async def member_role_update(
    request: Request,
    company_id: uuid.UUID,
    member_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.MEMBER_ASSIGN_ROLE.value)),
    ],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    data = _validate_model(RoleIdData, {"role_id": _form_string(form, "role_id")})
    await assign_member_role(db, access, member_id, data.role_id)
    return _redirect(f"/companies/{company_id}?member_updated=1")


@router.post("/companies/{company_id}/members/{member_id}/remove")
async def member_remove(
    request: Request,
    company_id: uuid.UUID,
    member_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.MEMBER_REMOVE.value)),
    ],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    await remove_member(db, access, member_id)
    return _redirect(f"/companies/{company_id}?member_removed=1")


@router.post("/companies/{company_id}/leave")
async def company_leave(
    request: Request,
    company_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: CompanyAccessDep,
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    await leave_company(db, access)
    return _redirect("/dashboard?left_company=1")


@router.get("/companies/{company_id}/roles/new", response_class=HTMLResponse)
async def role_new_page(
    request: Request,
    company_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.ROLE_CREATE.value)),
    ],
) -> Response:
    nav_context = await build_sidebar_context(
        db,
        current_user,
        company_access=access,
        active="roles",
    )
    return _render_page(
        request,
        "role_form.html",
        context={
            "current_user": current_user,
            "company": access.company,
            "role": None,
            "selected_permissions": frozenset(),
            "permission_groups": PERMISSION_DISPLAY_GROUPS,
            "form_name": "",
            **nav_context,
        },
    )


@router.post("/companies/{company_id}/roles")
async def role_create(
    request: Request,
    company_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.ROLE_CREATE.value)),
    ],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    if _form_string(form, "system_key"):
        raise CompanyError("Нельзя задать системный идентификатор роли", status_code=400)
    data = _validate_model(
        RoleCreateData,
        {
            "name": _form_string(form, "name"),
            "permissions": _form_string_list(form, "permissions"),
        },
    )
    await create_role(db, access, data)
    return _redirect(f"/companies/{company_id}?role_created=1")


@router.get(
    "/companies/{company_id}/roles/{role_id}/edit",
    response_class=HTMLResponse,
)
async def role_edit_page(
    request: Request,
    company_id: uuid.UUID,
    role_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.ROLE_EDIT.value)),
    ],
) -> Response:
    role = await get_role_view(db, company_id, role_id)
    nav_context = await build_sidebar_context(
        db,
        current_user,
        company_access=access,
        active="roles",
    )
    return _render_page(
        request,
        "role_form.html",
        context={
            "current_user": current_user,
            "company": access.company,
            "role": role,
            "selected_permissions": role.permissions,
            "permission_groups": PERMISSION_DISPLAY_GROUPS,
            "form_name": role.name,
            **nav_context,
        },
    )


@router.post("/companies/{company_id}/roles/{role_id}")
async def role_update(
    request: Request,
    company_id: uuid.UUID,
    role_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.ROLE_EDIT.value)),
    ],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    if _form_string(form, "system_key"):
        raise CompanyError("Нельзя задать системный идентификатор роли", status_code=400)
    name_value = _form_string(form, "name") if "name" in form else None
    data = _validate_model(
        RoleUpdateData,
        {
            "name": name_value,
            "permissions": _form_string_list(form, "permissions"),
        },
    )
    await update_role(db, access, role_id, data)
    return _redirect(f"/companies/{company_id}?role_updated=1")


@router.post("/companies/{company_id}/roles/{role_id}/delete")
async def role_delete(
    request: Request,
    company_id: uuid.UUID,
    role_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.ROLE_DELETE.value)),
    ],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    await delete_role(db, access, role_id)
    return _redirect(f"/companies/{company_id}?role_deleted=1")


@router.post("/companies/{company_id}/invitations")
async def invitation_create(
    request: Request,
    company_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.MEMBER_INVITE.value)),
    ],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    data = _validate_model(RoleIdData, {"role_id": _form_string(form, "role_id")})
    _invitation, raw_token = await create_invitation(db, access, data)
    response = _redirect(f"/companies/{company_id}?invitation_created=1")
    _set_cookie(
        response,
        CREATED_INVITATION_COOKIE_NAME,
        raw_token,
        CREATED_INVITATION_COOKIE_MAX_AGE,
    )
    return response


@router.post("/companies/{company_id}/invitations/{invitation_id}/revoke")
async def invitation_revoke(
    request: Request,
    company_id: uuid.UUID,
    invitation_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: Annotated[
        CompanyAccess,
        Depends(require_permission(Permission.MEMBER_INVITE.value)),
    ],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    await revoke_invitation(db, access, invitation_id)
    return _redirect(f"/companies/{company_id}?invitation_revoked=1")


@router.get("/invitations/accept", response_class=HTMLResponse)
async def invitation_accept_page(
    request: Request,
    current_user: OptionalCurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    raw_token = request.cookies.get(INVITATION_COOKIE_NAME)
    if not raw_token:
        raise CompanyNotFoundError("Приглашение не найдено. Откройте ссылку-приглашение ещё раз.")
    details = await get_invitation_details(db, raw_token)
    is_member = current_user is not None and await is_company_member(
        db, details.company_id, current_user.id
    )
    return _render_page(
        request,
        "invitation.html",
        context={
            "current_user": current_user,
            "details": details,
            "invitation_token": raw_token,
            "is_member": is_member,
        },
    )


@router.post("/invitations/accept")
async def invitation_accept_submit(
    request: Request,
    current_user: OptionalCurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    if current_user is None:
        return _redirect("/login")
    raw_token = _form_string(form, "token") or request.cookies.get(INVITATION_COOKIE_NAME)
    if not raw_token:
        raise CompanyNotFoundError("Приглашение не найдено. Откройте ссылку-приглашение ещё раз.")
    member = await accept_invitation(db, raw_token, current_user)
    response = _redirect(f"/companies/{member.company_id}?joined=1")
    _delete_cookie(response, INVITATION_COOKIE_NAME)
    return response


@router.get("/invitations/{token}", response_class=HTMLResponse)
async def invitation_page(
    request: Request,
    token: str,
    current_user: OptionalCurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    details = await get_invitation_details(db, token)
    is_member = current_user is not None and await is_company_member(
        db, details.company_id, current_user.id
    )
    response = _render_page(
        request,
        "invitation.html",
        context={
            "current_user": current_user,
            "details": details,
            "invitation_token": token,
            "is_member": is_member,
        },
    )
    _set_cookie(
        response,
        INVITATION_COOKIE_NAME,
        token,
        INVITATION_COOKIE_MAX_AGE,
    )
    return response


@router.post("/companies/{company_id}/transfer")
async def company_transfer_ownership(
    request: Request,
    company_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: CompanyOwnerDep,
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    data = _validate_model(
        OwnershipTransferData,
        {
            "member_id": _form_string(form, "member_id"),
            "password": _form_string(form, "password"),
            "confirmed": _form_string(form, "confirm") == "1",
        },
    )
    await transfer_ownership(db, access, current_user, data)
    return _redirect(f"/companies/{company_id}?ownership_transferred=1")


@router.post("/companies/{company_id}/delete")
async def company_delete(
    request: Request,
    company_id: uuid.UUID,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
    access: CompanyOwnerDep,
) -> Response:
    form = await _read_form(request)
    _require_csrf(request, form)
    data = _validate_model(
        DeleteCompanyData,
        {
            "confirm_name": _form_string(form, "confirm_name"),
            "password": _form_string(form, "password"),
            "confirmed": _form_string(form, "confirm") == "1",
        },
    )
    await delete_company(db, access, current_user, data)
    return _redirect("/dashboard?company_deleted=1")
