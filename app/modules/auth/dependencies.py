from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_session_cookie_name
from app.db.session import get_session
from app.modules.auth.csrf import is_valid_csrf_submission
from app.modules.auth.service import get_user_by_session_token
from app.modules.companies.exceptions import PermissionDeniedError
from app.modules.users.models import User


async def get_optional_current_user(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> User | None:
    raw_token = request.cookies.get(get_session_cookie_name())
    if not raw_token:
        return None
    return await get_user_by_session_token(db, raw_token)


async def get_required_current_user(
    current_user: Annotated[User | None, Depends(get_optional_current_user)],
) -> User:
    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Требуется авторизация",
        )
    return current_user


OptionalCurrentUser = Annotated[User | None, Depends(get_optional_current_user)]
CurrentUser = Annotated[User, Depends(get_required_current_user)]


async def require_api_csrf(request: Request, _current_user: CurrentUser) -> None:
    token = request.headers.get("X-CSRF-Token")
    if not is_valid_csrf_submission(request, token):
        raise PermissionDeniedError(
            "Недействительный CSRF-токен. Обновите страницу и попробуйте снова."
        )


ApiCsrf = Annotated[None, Depends(require_api_csrf)]
