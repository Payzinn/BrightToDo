from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import APP_DEBUG, APP_NAME
from app.core.templating import templates
from app.db.session import dispose_engine
from app.modules.auth.dependencies import OptionalCurrentUser
from app.modules.auth.router import router as auth_router

BASE_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    yield
    await dispose_engine()


app = FastAPI(title=APP_NAME, debug=APP_DEBUG, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.include_router(auth_router)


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
