import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import APP_DEBUG, APP_NAME, get_session_cookie_name, validate_runtime_config
from app.core.logging import install_invitation_token_logging_filter
from app.core.request_limits import RequestBodyLimitMiddleware
from app.core.templating import templates
from app.db.session import dispose_engine, get_session_factory
from app.modules.auth.dependencies import OptionalCurrentUser
from app.modules.auth.router import router as auth_router
from app.modules.auth.service import get_user_by_session_token
from app.modules.boards.router import router as boards_router
from app.modules.companies.exceptions import CompanyError
from app.modules.companies.router import router as companies_router
from app.modules.projects.router import router as projects_router
from app.modules.realtime.router import router as realtime_router
from app.modules.realtime.runtime import RealtimeRuntime
from app.modules.tasks.router import router as tasks_router
from app.modules.users.models import User

BASE_DIR = Path(__file__).resolve().parent

logger = logging.getLogger(__name__)

install_invitation_token_logging_filter()


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    validate_runtime_config()
    runtime = RealtimeRuntime()
    application.state.realtime_manager = runtime.manager
    await runtime.start()
    try:
        yield
    finally:
        await runtime.stop()
        application.state.realtime_manager = None
        await dispose_engine()


app = FastAPI(title=APP_NAME, debug=APP_DEBUG, lifespan=lifespan)
app.add_middleware(RequestBodyLimitMiddleware)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.include_router(auth_router)
app.include_router(companies_router)
app.include_router(projects_router)
app.include_router(boards_router)
app.include_router(tasks_router)
app.include_router(realtime_router)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


ERROR_TITLES: dict[int, str] = {
    400: "Не удалось выполнить действие",
    403: "Доступ ограничен",
    404: "Страница не найдена",
    405: "Действие недоступно",
    409: "Не удалось выполнить действие",
    429: "Слишком много попыток",
}

ERROR_MESSAGES: dict[int, str] = {
    400: "Проверьте введённые данные и попробуйте снова.",
    403: "Недостаточно прав для выполнения действия.",
    404: "Возможно, ссылка устарела или страница была удалена.",
    405: "Этот способ запроса недоступен.",
    409: "Действие не удалось выполнить. Обновите страницу и попробуйте снова.",
    429: "Попробуйте повторить действие позже.",
}


async def _error_current_user(request: Request) -> User | None:
    raw_token = request.cookies.get(get_session_cookie_name())
    if not raw_token:
        return None
    async with get_session_factory()() as db:
        return await get_user_by_session_token(db, raw_token)


def _error_html_response(
    request: Request,
    *,
    status_code: int,
    message: str,
    current_user: User | None,
    error_title: str | None = None,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    response = templates.TemplateResponse(
        request=request,
        name="error.html",
        context={
            "status_code": status_code,
            "error_title": error_title
            or ERROR_TITLES.get(status_code, "Не удалось выполнить действие"),
            "message": message,
            "current_user": current_user,
        },
        status_code=status_code,
        headers=headers,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(CompanyError)
async def company_error_handler(
    request: Request,
    exc: CompanyError,
) -> HTMLResponse | JSONResponse:
    headers = exc.headers or None
    if request.url.path.startswith("/api/"):
        content: dict[str, object] = {"detail": exc.message}
        content.update(exc.details)
        return JSONResponse(content=content, status_code=exc.status_code, headers=headers)
    current_user = await _error_current_user(request)
    response = _error_html_response(
        request,
        status_code=exc.status_code,
        message=exc.message,
        current_user=current_user,
        headers=headers,
    )
    if headers:
        response.headers.update(headers)
    return response


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request,
    exc: StarletteHTTPException,
) -> HTMLResponse | JSONResponse | RedirectResponse:
    headers = dict(exc.headers) if exc.headers else None
    if request.url.path.startswith("/api/") or request.url.path.startswith("/static/"):
        return JSONResponse(
            {"detail": exc.detail},
            status_code=exc.status_code,
            headers=headers,
        )
    if exc.status_code == 401:
        response = RedirectResponse(url="/login", status_code=303)
        response.headers["Cache-Control"] = "no-store"
        return response
    current_user = await _error_current_user(request)
    message = ERROR_MESSAGES.get(
        exc.status_code, "Не удалось выполнить действие. Попробуйте позже."
    )
    response = _error_html_response(
        request,
        status_code=exc.status_code,
        message=message,
        current_user=current_user,
        headers=headers,
    )
    if headers:
        response.headers.update(headers)
    return response


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready")
async def ready() -> JSONResponse:
    try:
        async with get_session_factory()() as db:
            await asyncio.wait_for(db.execute(text("SELECT 1")), timeout=2.0)
    except Exception:
        logger.warning("Readiness check failed")
        return JSONResponse(status_code=503, content={"status": "unavailable"})
    return JSONResponse(content={"status": "ready"})


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, current_user: OptionalCurrentUser) -> HTMLResponse:
    response = templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"current_user": current_user},
    )
    response.headers["Cache-Control"] = "no-store"
    return response
