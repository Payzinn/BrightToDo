from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.modules.auth.dependencies import ApiCsrf
from app.modules.boards.dependencies import BoardAccessDep, ColumnAccessDep
from app.modules.boards.schemas import (
    BoardResponse,
    ColumnCreate,
    ColumnMove,
    ColumnResponse,
    ColumnUpdate,
)
from app.modules.boards.service import (
    create_column,
    delete_column,
    get_board_state,
    move_column,
    update_column,
)
from app.modules.projects.dependencies import ProjectAccessDep

router = APIRouter()


def _column_response(column, board_version: int) -> ColumnResponse:
    return ColumnResponse.model_validate(column).model_copy(update={"board_version": board_version})


@router.get("/api/v1/projects/{project_id}/board", response_model=BoardResponse)
async def read_board(
    project_access: ProjectAccessDep,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> BoardResponse:
    return await get_board_state(db, project_access)


@router.post(
    "/api/v1/boards/{board_id}/columns",
    response_model=ColumnResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_board_column(
    board_access: BoardAccessDep,
    _csrf: ApiCsrf,
    payload: ColumnCreate,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ColumnResponse:
    column, board_version = await create_column(db, board_access, payload)
    return _column_response(column, board_version)


@router.patch("/api/v1/columns/{column_id}", response_model=ColumnResponse)
async def update_board_column(
    column_access: ColumnAccessDep,
    _csrf: ApiCsrf,
    payload: ColumnUpdate,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ColumnResponse:
    column, board_version = await update_column(db, column_access, payload)
    return _column_response(column, board_version)


@router.delete("/api/v1/columns/{column_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_board_column(
    column_access: ColumnAccessDep,
    _csrf: ApiCsrf,
    db: Annotated[AsyncSession, Depends(get_session)],
    expected_board_version: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    await delete_column(
        db,
        column_access,
        expected_board_version=expected_board_version,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/api/v1/columns/{column_id}/move", response_model=ColumnResponse)
async def move_board_column(
    column_access: ColumnAccessDep,
    _csrf: ApiCsrf,
    payload: ColumnMove,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ColumnResponse:
    column, board_version = await move_column(db, column_access, payload)
    return _column_response(column, board_version)
