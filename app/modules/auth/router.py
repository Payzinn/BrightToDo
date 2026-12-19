from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import FormData

from app.core.config import (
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
)
from app.modules.companies.invitations import INVITATION_COOKIE_NAME
from app.modules.companies.service import list_user_companies
from app.modules.users.models import User

router = APIRouter()

LOGIN_ERROR_MESSAGE = "Неверная почта или пароль"
REGISTER_SUCCESS_MESSAGE = "Регистрация завершена. Теперь войдите в аккаунт."
CSRF_ERROR_MESSAGE = "Недействительный CSRF-токен. Обновите страницу и попробуйте снова."
RATE_LIMIT_ERROR_MESSAGE = "Слишком много попыток входа. Попробуйте позже."
EMAIL_EXISTS_ERROR_MESSAGE = "Пользователь с такой почтой уже зарегистрирован"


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


def _validation_messages(error: ValidationError) -> list[str]:
    messages: list[str] = []
    for item in error.errors():
        message = str(item.get("msg", "Некорректные данные"))
        if message.startswith("Value error, "):
            message = message.removeprefix("Value error, ")
        if message not in messages:
            messages.append(message)
    return messages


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


def _csrf_forbidden_response() -> HTMLResponse:
    response = HTMLResponse(
        "<!DOCTYPE html>"
        '<html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Запрос отклонён — BrightToDo</title>"
        '<link rel="stylesheet" href="/static/css/style.css"></head>'
        '<body><div class="page"><main class="card">'
        "<h1>Запрос отклонён</h1>"
        "<p>Недействительный CSRF-токен. Обновите страницу и попробуйте снова.</p>"
        '<p><a href="/">Вернуться на главную</a></p>'
        "</main></div></body></html>",
        status_code=403,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/register", response_class=HTMLResponse)
async def register_page(request: Request, current_user: OptionalCurrentUser) -> Response:
    if current_user is not None:
        return _redirect("/dashboard")
    return _render_page(request, "register.html")


@router.post("/register")
async def register_submit(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await _read_form(request)
    if not is_valid_csrf_submission(request, form.get("csrf_token")):
        return _render_page(
            request,
            "register.html",
            context={"errors": [CSRF_ERROR_MESSAGE], "email": _display_email(form)},
            status_code=403,
            force_new_csrf=True,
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
        return _render_page(
            request,
            "register.html",
            context={
                "errors": _validation_messages(error),
                "email": _display_email(form),
                "display_name": _display_name_value(form),
            },
            status_code=400,
        )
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
        context["success_message"] = REGISTER_SUCCESS_MESSAGE
    if request.cookies.get(INVITATION_COOKIE_NAME):
        context["invitation_pending"] = True
    return _render_page(request, "login.html", context=context)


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
            context={"errors": [CSRF_ERROR_MESSAGE], "email": email_value},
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
    except LoginRateLimitedError:
        return _render_page(
            request,
            "login.html",
            context={"errors": [RATE_LIMIT_ERROR_MESSAGE], "email": email_value},
            status_code=429,
        )
    if result is None:
        return _render_page(
            request,
            "login.html",
            context={"errors": [LOGIN_ERROR_MESSAGE], "email": email_value},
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
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    form = await _read_form(request)
    if not is_valid_csrf_submission(request, form.get("csrf_token")):
        return _csrf_forbidden_response()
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
    errors: list[str] | None = None,
    status_code: int = 200,
    force_new_csrf: bool = False,
    display_name_value: str | None = None,
) -> Response:
    companies = await list_user_companies(db, current_user.id)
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
        companies=companies,
        active="dashboard",
        lazy_companies=True,
    )
    context: dict[str, object] = {
        "current_user": current_user,
        "companies": companies,
        "errors": errors or [],
        "success_message": success_message,
        "display_name_value": (
            current_user.display_name or "" if display_name_value is None else display_name_value
        ),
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
    return await _render_dashboard(request, current_user, db)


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
