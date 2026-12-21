from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import FormData

from app.core.config import (
    get_register_rate_limit_attempts,
    get_register_rate_limit_window_seconds,
    get_registration_mode,
    get_session_cookie_name,
    get_session_cookie_secure,
    get_session_ttl_seconds,
)
from app.core.navigation import build_sidebar_context
from app.core.templating import templates
from app.db.session import get_session
from app.modules.auth.csrf import (
    create_csrf_value,
    create_session_csrf_value,
    get_request_csrf_scope,
    get_valid_csrf_value,
    is_valid_csrf_submission,
    set_csrf_cookie,
)
from app.modules.auth.dependencies import CurrentUser, OptionalCurrentUser
from app.modules.auth.schemas import (
    DisplayNameUpdate,
    LoginData,
    RegistrationData,
    UserResponse,
)
from app.modules.auth.service import (
    EmailAlreadyRegisteredError,
    LoginRateLimitedError,
    login_user,
    logout_user,
    register_user,
    registration_rate_limiter,
)
from app.modules.companies.exceptions import CompanyError
from app.modules.companies.invitations import INVITATION_COOKIE_NAME
from app.modules.companies.service import (
    InvitationDetails,
    get_invitation_details,
    register_user_with_invitation,
)
from app.modules.dashboard.service import (
    load_dashboard_data,
    normalize_dashboard_filter,
    parse_dashboard_page,
)
from app.modules.users.models import User

router = APIRouter()

LOGIN_ERROR_MESSAGE = "Неверная почта или пароль"
REGISTER_SUCCESS_MESSAGE = "Регистрация завершена. Теперь войдите в аккаунт."
REGISTER_INVITED_SUCCESS_MESSAGE = (
    "Регистрация завершена. Вы вступили в компанию. Теперь войдите в аккаунт."
)
CSRF_ERROR_MESSAGE = "Недействительный CSRF-токен. Обновите страницу и попробуйте снова."
RATE_LIMIT_ERROR_MESSAGE = "Слишком много попыток входа. Попробуйте позже."
REGISTER_RATE_LIMIT_ERROR_MESSAGE = "Слишком много попыток регистрации. Попробуйте позже."
EMAIL_EXISTS_ERROR_MESSAGE = "Пользователь с такой почтой уже зарегистрирован"
EMAIL_EXISTS_INVITATION_MESSAGE = (
    "Пользователь с такой почтой уже зарегистрирован. Войдите, чтобы принять приглашение."
)


async def _read_form(request: Request) -> FormData:
    return await request.form(max_files=0, max_fields=10, max_part_size=4096)


def _form_string(form: FormData, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def _display_email(form: FormData) -> str:
    email = _form_string(form, "email")
    return email if len(email) <= 320 else ""


def _display_name_value(form: FormData) -> str:
    display_name = _form_string(form, "display_name")
    return display_name if len(display_name) <= 50 else ""


async def _invitation_details_or_error(
    db: AsyncSession,
    token: str,
) -> tuple[InvitationDetails | None, CompanyError | None]:
    if not token:
        return None, None
    try:
        return await get_invitation_details(db, token), None
    except CompanyError as error:
        return None, error


def _clear_invitation_cookie(response: Response) -> None:
    response.delete_cookie(
        key=INVITATION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=get_session_cookie_secure(),
    )


def _validation_feedback(
    error: ValidationError,
) -> tuple[list[str], dict[str, list[str]]]:
    messages: list[str] = []
    field_errors: dict[str, list[str]] = {}
    field_names = {"email", "display_name", "password", "password_confirmation"}
    for item in error.errors():
        message = str(item.get("msg", "Некорректные данные"))
        if message.startswith("Value error, "):
            message = message.removeprefix("Value error, ")
        if message not in messages:
            messages.append(message)
        location = item.get("loc") or ()
        field = location[-1] if location else None
        if field not in field_names:
            if message == "Пароли не совпадают":
                field = "password_confirmation"
            elif "Парол" in message:
                field = "password"
            else:
                field = None
        if isinstance(field, str):
            bucket = field_errors.setdefault(field, [])
            if message not in bucket:
                bucket.append(message)
    return messages, field_errors


def _validation_messages(error: ValidationError) -> list[str]:
    return _validation_feedback(error)[0]


def _login_context(**extra: object) -> dict[str, object]:
    return {
        "registration_closed": get_registration_mode() == "invite_only",
        **extra,
    }


def _render_page(
    request: Request,
    template_name: str,
    *,
    context: dict[str, object] | None = None,
    status_code: int = 200,
    force_new_csrf: bool = False,
) -> Response:
    csrf_value = None if force_new_csrf else get_valid_csrf_value(request)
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


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=get_session_cookie_name(),
        value=token,
        max_age=get_session_ttl_seconds(),
        path="/",
        httponly=True,
        samesite="lax",
        secure=get_session_cookie_secure(),
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        key=get_session_cookie_name(),
        path="/",
        httponly=True,
        samesite="lax",
        secure=get_session_cookie_secure(),
    )


def _csrf_forbidden_response(
    request: Request,
    current_user: User | None = None,
) -> HTMLResponse:
    response = templates.TemplateResponse(
        request=request,
        name="error.html",
        context={
            "status_code": 403,
            "error_title": "Доступ ограничен",
            "message": CSRF_ERROR_MESSAGE,
            "current_user": current_user,
        },
        status_code=403,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/register", response_class=HTMLResponse)
async def register_page(
    request: Request,
    current_user: OptionalCurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    if current_user is not None:
        return _redirect("/dashboard")
    mode = get_registration_mode()
    if mode != "invite_only":
        return _render_page(request, "register.html")
    invitation_token = (request.cookies.get(INVITATION_COOKIE_NAME) or "").strip()
    if not invitation_token:
        return _render_page(
            request,
            "register.html",
            context={"registration_closed": True},
        )
    details, error = await _invitation_details_or_error(db, invitation_token)
    if error is not None or details is None:
        return _render_page(
            request,
            "register.html",
            context={
                "registration_closed": True,
                "errors": [error.message] if error is not None else [],
            },
            status_code=error.status_code if error is not None else 400,
        )
    return _render_page(
        request,
        "register.html",
        context={
            "invitation_details": details,
            "invitation_token": invitation_token,
        },
    )


@router.post("/register")
async def register_submit(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    mode = get_registration_mode()
    form = await _read_form(request)
    invitation_token = ""
    if mode == "invite_only":
        invitation_token = (
            _form_string(form, "invitation_token").strip()
            or (request.cookies.get(INVITATION_COOKIE_NAME) or "").strip()
        )
        if not invitation_token:
            return _render_page(
                request,
                "register.html",
                context={"registration_closed": True},
                status_code=403,
            )

    if not is_valid_csrf_submission(request, form.get("csrf_token")):
        context: dict[str, object] = {
            "errors": [CSRF_ERROR_MESSAGE],
            "email": _display_email(form),
        }
        if mode == "invite_only":
            details, error = await _invitation_details_or_error(db, invitation_token)
            if details is not None:
                context.update(
                    invitation_details=details,
                    invitation_token=invitation_token,
                )
            else:
                context["registration_closed"] = True
                if error is not None:
                    context["errors"] = [error.message]
        return _render_page(
            request,
            "register.html",
            context=context,
            status_code=403,
            force_new_csrf=True,
        )

    client_ip = request.client.host if request.client is not None else "unknown"
    rate_limit_key = (client_ip,)
    rate_limit_attempts = get_register_rate_limit_attempts()
    rate_limit_window = get_register_rate_limit_window_seconds()
    if not registration_rate_limiter.is_allowed(
        rate_limit_key,
        max_attempts=rate_limit_attempts,
        window_seconds=rate_limit_window,
    ):
        retry_after = registration_rate_limiter.retry_after_seconds(
            rate_limit_key,
            max_attempts=rate_limit_attempts,
            window_seconds=rate_limit_window,
        )
        context = {
            "errors": [REGISTER_RATE_LIMIT_ERROR_MESSAGE],
            "email": _display_email(form),
            "display_name": _display_name_value(form),
        }
        if mode == "invite_only":
            details, error = await _invitation_details_or_error(db, invitation_token)
            if details is not None:
                context.update(
                    invitation_details=details,
                    invitation_token=invitation_token,
                )
            else:
                context["registration_closed"] = True
                if error is not None:
                    context["errors"] = [error.message]
        response = _render_page(
            request,
            "register.html",
            context=context,
            status_code=429,
        )
        response.headers["Retry-After"] = str(retry_after)
        return response
    registration_rate_limiter.record_attempt(
        rate_limit_key,
        window_seconds=rate_limit_window,
    )

    invitation_details: InvitationDetails | None = None
    if mode == "invite_only":
        invitation_details, invitation_error = await _invitation_details_or_error(
            db, invitation_token
        )
        if invitation_error is not None or invitation_details is None:
            return _render_page(
                request,
                "register.html",
                context={
                    "registration_closed": True,
                    "errors": [invitation_error.message] if invitation_error else [],
                },
                status_code=invitation_error.status_code if invitation_error else 400,
            )

    try:
        data = RegistrationData.model_validate(
            {
                "email": _form_string(form, "email"),
                "password": _form_string(form, "password"),
                "password_confirmation": _form_string(form, "password_confirmation"),
                "display_name": _form_string(form, "display_name"),
            }
        )
    except ValidationError as error:
        messages, field_errors = _validation_feedback(error)
        context = {
            "errors": messages,
            "field_errors": field_errors,
            "email": _display_email(form),
            "display_name": _display_name_value(form),
        }
        if invitation_details is not None:
            context.update(
                invitation_details=invitation_details,
                invitation_token=invitation_token,
            )
        return _render_page(
            request,
            "register.html",
            context=context,
            status_code=400,
        )

    if mode == "invite_only":
        try:
            _user, _member = await register_user_with_invitation(
                db,
                email=data.email,
                password=data.password,
                display_name=data.display_name,
                raw_token=invitation_token,
            )
        except EmailAlreadyRegisteredError:
            return _render_page(
                request,
                "register.html",
                context={
                    "errors": [EMAIL_EXISTS_INVITATION_MESSAGE],
                    "field_errors": {"email": [EMAIL_EXISTS_INVITATION_MESSAGE]},
                    "email": data.email,
                    "display_name": _display_name_value(form),
                    "invitation_details": invitation_details,
                    "invitation_token": invitation_token,
                },
                status_code=409,
            )
        response = _redirect(
            "/login?registered=1&invited=1",
            csrf_value=create_csrf_value(),
        )
        _clear_invitation_cookie(response)
        return response

    try:
        await register_user(
            db,
            email=data.email,
            password=data.password,
            display_name=data.display_name,
        )
    except EmailAlreadyRegisteredError:
        return _render_page(
            request,
            "register.html",
            context={
                "errors": [EMAIL_EXISTS_ERROR_MESSAGE],
                "field_errors": {"email": [EMAIL_EXISTS_ERROR_MESSAGE]},
                "email": data.email,
                "display_name": _display_name_value(form),
            },
            status_code=409,
        )
    return _redirect("/login?registered=1", csrf_value=create_csrf_value())


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, current_user: OptionalCurrentUser) -> Response:
    if current_user is not None:
        return _redirect("/dashboard")
    context: dict[str, object] = {}
    if request.query_params.get("registered") == "1":
        if request.query_params.get("invited") == "1":
            context["success_message"] = REGISTER_INVITED_SUCCESS_MESSAGE
        else:
            context["success_message"] = REGISTER_SUCCESS_MESSAGE
    if request.cookies.get(INVITATION_COOKIE_NAME):
        context["invitation_pending"] = True
    return _render_page(request, "login.html", context=_login_context(**context))


@router.post("/login")
async def login_submit(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await _read_form(request)
    email_value = _display_email(form)
    if not is_valid_csrf_submission(request, form.get("csrf_token")):
        return _render_page(
            request,
            "login.html",
            context=_login_context(errors=[CSRF_ERROR_MESSAGE], email=email_value),
            status_code=403,
            force_new_csrf=True,
        )
    data = LoginData.model_validate(
        {
            "email": _form_string(form, "email"),
            "password": _form_string(form, "password"),
        }
    )
    client_ip = request.client.host if request.client is not None else "unknown"
    try:
        result = await login_user(
            db,
            email=data.email,
            password=data.password,
            client_ip=client_ip,
        )
    except LoginRateLimitedError as error:
        response = _render_page(
            request,
            "login.html",
            context=_login_context(errors=[RATE_LIMIT_ERROR_MESSAGE], email=email_value),
            status_code=429,
        )
        response.headers["Retry-After"] = str(error.retry_after_seconds)
        return response
    if result is None:
        return _render_page(
            request,
            "login.html",
            context=_login_context(errors=[LOGIN_ERROR_MESSAGE], email=email_value),
            status_code=401,
        )
    _user, token = result
    redirect_url = (
        "/invitations/accept" if request.cookies.get(INVITATION_COOKIE_NAME) else "/dashboard"
    )
    response = _redirect(redirect_url, csrf_value=create_session_csrf_value(token))
    _set_session_cookie(response, token)
    return response


@router.post("/logout")
async def logout_submit(
    request: Request,
    current_user: OptionalCurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await _read_form(request)
    if not is_valid_csrf_submission(request, form.get("csrf_token")):
        return _csrf_forbidden_response(request, current_user)
    raw_token = request.cookies.get(get_session_cookie_name())
    await logout_user(db, raw_token)
    response = _redirect("/login", csrf_value=create_csrf_value())
    _clear_session_cookie(response)
    return response


DASHBOARD_SUCCESS_MESSAGES: dict[str, str] = {
    "profile_updated": "Имя профиля обновлено.",
    "left_company": "Вы вышли из компании.",
    "company_deleted": "Компания удалена.",
}


async def _render_dashboard(
    request: Request,
    current_user: User,
    db: AsyncSession,
    *,
    filter_name: str | None = None,
    page: int = 1,
    errors: list[str] | None = None,
    status_code: int = 200,
    force_new_csrf: bool = False,
    display_name_value: str | None = None,
    profile_open: bool = False,
) -> Response:
    data = await load_dashboard_data(
        db,
        current_user,
        filter_name=filter_name,
        page=page,
    )
    success_message = next(
        (
            message
            for key, message in DASHBOARD_SUCCESS_MESSAGES.items()
            if request.query_params.get(key) == "1"
        ),
        None,
    )
    nav_context = await build_sidebar_context(
        db,
        current_user,
        companies=data.companies,
        active="dashboard",
        lazy_companies=True,
    )
    context: dict[str, object] = {
        "current_user": current_user,
        "companies": data.companies,
        "projects": data.projects,
        "task_projects": data.task_projects,
        "counts": data.counts,
        "task_page": data.task_page,
        "filter_name": data.filter_name,
        "filter_label": data.filter_label,
        "filter_empty_message": data.filter_empty_message,
        "primary_filters": data.primary_filters,
        "week_filter": data.week_filter,
        "project_create_company": data.project_create_company,
        "company_fallback_url": data.company_fallback_url,
        "today": data.today,
        "today_label": data.today_label,
        "errors": errors or [],
        "success_message": success_message,
        "display_name_value": (
            current_user.display_name or "" if display_name_value is None else display_name_value
        ),
        "profile_dialog_open": bool(profile_open or errors),
        **nav_context,
    }
    return _render_page(
        request,
        "dashboard.html",
        context=context,
        status_code=status_code,
        force_new_csrf=force_new_csrf,
    )


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(
    request: Request,
    current_user: OptionalCurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    if current_user is None:
        return _redirect("/login")
    return await _render_dashboard(
        request,
        current_user,
        db,
        filter_name=normalize_dashboard_filter(request.query_params.get("filter")),
        page=parse_dashboard_page(request.query_params.get("page")),
        profile_open=request.query_params.get("profile") == "1",
    )


@router.post("/dashboard/profile")
async def update_profile(
    request: Request,
    current_user: CurrentUser,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await _read_form(request)
    display_name_value = _display_name_value(form)
    if not is_valid_csrf_submission(request, form.get("csrf_token")):
        return await _render_dashboard(
            request,
            current_user,
            db,
            errors=[CSRF_ERROR_MESSAGE],
            status_code=403,
            force_new_csrf=True,
            display_name_value=display_name_value,
            profile_open=True,
        )
    try:
        data = DisplayNameUpdate.model_validate(
            {"display_name": _form_string(form, "display_name")}
        )
    except ValidationError as error:
        return await _render_dashboard(
            request,
            current_user,
            db,
            errors=_validation_messages(error),
            status_code=400,
            display_name_value=display_name_value,
            profile_open=True,
        )
    user = await db.get(User, current_user.id)
    if user is None:
        return _redirect("/login")
    user.display_name = data.display_name
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return _redirect("/dashboard?profile_updated=1")


@router.get("/api/v1/users/me", response_model=UserResponse)
async def read_current_user(current_user: CurrentUser) -> JSONResponse:
    body = UserResponse.model_validate(current_user).model_dump(mode="json")
    return JSONResponse(content=body, headers={"Cache-Control": "no-store"})
