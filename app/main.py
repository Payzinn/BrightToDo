from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import APP_DEBUG, APP_NAME
from app.core.logging import install_invitation_token_logging_filter
from app.core.templating import templates
from app.db.session import dispose_engine
from app.modules.auth.dependencies import OptionalCurrentUser
from app.modules.auth.router import router as auth_router
from app.modules.companies.exceptions import CompanyError
from app.modules.companies.router import router as companies_router

BASE_DIR = Path(__file__).resolve().parent

install_invitation_token_logging_filter()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    yield
    await dispose_engine()


app = FastAPI(title=APP_NAME, debug=APP_DEBUG, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.include_router(auth_router)
app.include_router(companies_router)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


@app.exception_handler(CompanyError)
async def company_error_handler(request: Request, exc: CompanyError) -> HTMLResponse:
    response = templates.TemplateResponse(
        request=request,
        name="error.html",
        context={"status_code": exc.status_code, "message": exc.message},
        status_code=exc.status_code,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(HTTPException)
async def http_exception_handler(
    request: Request,
    exc: HTTPException,
) -> JSONResponse | RedirectResponse:
    if exc.status_code == 401 and not request.url.path.startswith("/api/"):
        response = RedirectResponse(url="/login", status_code=303)
        response.headers["Cache-Control"] = "no-store"
        return response
    return JSONResponse(
        {"detail": exc.detail},
        status_code=exc.status_code,
        headers=exc.headers,
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, current_user: OptionalCurrentUser) -> HTMLResponse:
    response = templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"current_user": current_user},
    )
    response.headers["Cache-Control"] = "no-store"
    return response
