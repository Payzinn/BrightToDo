import uuid
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.config import get_allowed_origins, get_session_cookie_name
from app.core.security import hash_session_token
from app.db.session import get_session_factory
from app.modules.auth.service import MAX_SESSION_TOKEN_LENGTH
from app.modules.realtime.access import (
    RealtimeAccessError,
    RealtimeAuthError,
    load_connection_context,
)
from app.modules.realtime.manager import ConnectionState, RealtimeManager

router = APIRouter()

MAX_CLIENT_MESSAGE_LENGTH = 1024


def _normalize_origin(value: str) -> str | None:
    cleaned = value.strip().rstrip("/")
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path:
        return None
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def is_allowed_origin(
    *,
    origin: str | None,
    host: str | None,
    scheme: str,
    allowed_origins: tuple[str, ...] | None = None,
) -> bool:
    normalized_origin = _normalize_origin(origin or "")
    if normalized_origin is None:
        return False
    explicit = allowed_origins if allowed_origins is not None else get_allowed_origins()
    if normalized_origin in explicit:
        return True
    if not host:
        return False
    expected_scheme = "https" if scheme == "wss" else "http" if scheme == "ws" else None
    if expected_scheme is None:
        return False
    expected = f"{expected_scheme}://{host.strip()}".lower()
    return normalized_origin == expected


@router.websocket("/api/v1/projects/{project_id}/board/ws")
async def board_websocket(websocket: WebSocket, project_id: uuid.UUID) -> None:
    manager = getattr(websocket.app.state, "realtime_manager", None)
    if not isinstance(manager, RealtimeManager):
        await websocket.close(code=1011)
        return
    try:
        origin_allowed = is_allowed_origin(
            origin=websocket.headers.get("origin"),
            host=websocket.headers.get("host"),
            scheme=websocket.url.scheme,
        )
    except RuntimeError:
        origin_allowed = False
    if not origin_allowed:
        await websocket.close(code=1008)
        return

    raw_token = websocket.cookies.get(get_session_cookie_name())
    if not raw_token or len(raw_token) > MAX_SESSION_TOKEN_LENGTH:
        await websocket.close(code=4401)
        return
    token_hash = hash_session_token(raw_token)
    try:
        async with get_session_factory()() as db:
            context = await load_connection_context(
                db,
                project_id=project_id,
                session_token_hash=token_hash,
            )
    except RealtimeAuthError:
        await websocket.close(code=4401)
        return
    except RealtimeAccessError:
        await websocket.close(code=4403)
        return

    await websocket.accept()
    connection = ConnectionState(
        websocket=websocket,
        board_id=context.board_id,
        project_id=context.project_id,
        company_id=context.company_id,
        user_id=context.user_id,
        session_token_hash=token_hash,
        signature=context.signature,
        client_ip=websocket.client.host if websocket.client is not None else "unknown",
    )
    if not manager.register(connection):
        if connection.close_code is not None:
            await websocket.close(code=1001, reason="server_shutdown")
        else:
            await websocket.close(code=1013, reason="connection_limit")
        return
    try:
        connection.offer_sync("connected")
        while True:
            message = await websocket.receive()
            message_type = message.get("type")
            if message_type == "websocket.disconnect":
                break
            if message_type != "websocket.receive":
                continue
            text_payload = message.get("text")
            if text_payload is not None:
                if len(text_payload) > MAX_CLIENT_MESSAGE_LENGTH:
                    connection.request_close(1009, "message_too_big")
                    continue
                continue
            if message.get("bytes") is not None:
                connection.request_close(1003, "binary_not_supported")
                continue
    except WebSocketDisconnect:
        pass
    except RuntimeError:
        pass
    finally:
        manager.unregister(connection)
