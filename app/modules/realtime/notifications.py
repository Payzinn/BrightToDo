import json
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

BOARD_CHANNEL = "brighttodo_board"
ACCESS_CHANNEL = "brighttodo_access"


async def _pg_notify(db: AsyncSession, channel: str, payload: dict[str, object]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    await db.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {"channel": channel, "payload": encoded},
    )


async def publish_board_changed(
    db: AsyncSession,
    board_id: uuid.UUID,
    board_version: int,
) -> None:
    await _pg_notify(
        db,
        BOARD_CHANNEL,
        {
            "type": "board.changed",
            "board_id": str(board_id),
            "board_version": int(board_version),
        },
    )


async def publish_access_changed(
    db: AsyncSession,
    *,
    company_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
) -> None:
    payload: dict[str, object] = {"type": "access.changed"}
    if company_id is not None:
        payload["company_id"] = str(company_id)
    if project_id is not None:
        payload["project_id"] = str(project_id)
    if user_id is not None:
        payload["user_id"] = str(user_id)
    if len(payload) == 1:
        raise ValueError("Не указана область изменения доступа")
    await _pg_notify(db, ACCESS_CHANNEL, payload)
