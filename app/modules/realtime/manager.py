import asyncio
import json
import logging
import uuid
from collections.abc import Iterable
from threading import Lock
from typing import Any

from fastapi import WebSocket
from starlette.websockets import WebSocketState

from app.core.config import (
    get_ws_max_connections_per_ip,
    get_ws_max_connections_per_user,
    get_ws_max_connections_total,
)
from app.db.session import get_session_factory
from app.modules.realtime.access import (
    RealtimeAccessError,
    RealtimeAuthError,
    load_connection_context,
    load_connection_contexts,
)

logger = logging.getLogger(__name__)

SEND_TIMEOUT_SECONDS = 5.0
MAX_SYSTEM_REASONS = 16
REASON_PRIORITY = (
    "access_changed",
    "listener_reconnected",
    "connected",
    "reconnected",
    "resume",
)


def _reason_rank(reason: str) -> int:
    try:
        return REASON_PRIORITY.index(reason)
    except ValueError:
        return len(REASON_PRIORITY)


class ConnectionState:
    def __init__(
        self,
        *,
        websocket: WebSocket,
        board_id: uuid.UUID,
        project_id: uuid.UUID,
        company_id: uuid.UUID,
        user_id: uuid.UUID,
        session_token_hash: str,
        signature: tuple[object, ...],
        client_ip: str = "unknown",
    ) -> None:
        self.websocket = websocket
        self.board_id = board_id
        self.project_id = project_id
        self.company_id = company_id
        self.user_id = user_id
        self.client_ip = client_ip
        self.session_token_hash = session_token_hash
        self.signature = signature
        self.pending_board_version: int | None = None
        self.pending_reasons: set[str] = set()
        self.close_code: int | None = None
        self.close_reason = ""
        self.closed = False
        self.wakeup = asyncio.Event()
        self.sender_task: asyncio.Task[None] | None = None

    def offer_board_version(self, version: int) -> None:
        if self.closed:
            return
        if self.pending_board_version is None or version > self.pending_board_version:
            self.pending_board_version = int(version)
            self.wakeup.set()

    def offer_sync(self, reason: str) -> None:
        if self.closed:
            return
        if len(self.pending_reasons) < MAX_SYSTEM_REASONS:
            self.pending_reasons.add(reason)
        else:
            self.pending_reasons = {"access_changed"}
        self.wakeup.set()

    def request_close(self, code: int, reason: str) -> None:
        if self.closed:
            return
        self.close_code = code
        self.close_reason = reason[:120]
        self.wakeup.set()

    def take_sync_reason(self) -> str | None:
        if not self.pending_reasons:
            return None
        reason = min(self.pending_reasons, key=_reason_rank)
        self.pending_reasons.clear()
        return reason

    async def run_sender(self) -> None:
        try:
            while not self.closed:
                await self.wakeup.wait()
                self.wakeup.clear()
                while True:
                    reason = self.take_sync_reason()
                    if reason is not None:
                        await asyncio.wait_for(
                            self.websocket.send_json({"type": "sync.required", "reason": reason}),
                            timeout=SEND_TIMEOUT_SECONDS,
                        )
                        continue
                    version = self.pending_board_version
                    if version is not None:
                        self.pending_board_version = None
                        await asyncio.wait_for(
                            self.websocket.send_json(
                                {
                                    "type": "board.changed",
                                    "board_id": str(self.board_id),
                                    "board_version": int(version),
                                }
                            ),
                            timeout=SEND_TIMEOUT_SECONDS,
                        )
                        continue
                    break
                if self.close_code is not None:
                    await self._close_websocket()
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.info("WebSocket send failed; connection will be closed")
            self.closed = True
            if self.close_code is None:
                self.close_code = 1011
            await self._close_websocket()

    async def _close_websocket(self) -> None:
        code = self.close_code if self.close_code is not None else 1000
        if self.websocket.application_state != WebSocketState.DISCONNECTED:
            try:
                await asyncio.wait_for(
                    self.websocket.close(code=code, reason=self.close_reason),
                    timeout=SEND_TIMEOUT_SECONDS,
                )
            except Exception:
                logger.info("WebSocket close did not complete cleanly")
        self.closed = True


class RealtimeManager:
    def __init__(self) -> None:
        self._connections: set[ConnectionState] = set()
        self._by_board: dict[uuid.UUID, set[ConnectionState]] = {}
        self._by_project: dict[uuid.UUID, set[ConnectionState]] = {}
        self._by_company: dict[uuid.UUID, set[ConnectionState]] = {}
        self._by_user: dict[uuid.UUID, set[ConnectionState]] = {}
        self._by_ip: dict[str, set[ConnectionState]] = {}
        self._stopping = False
        self._lock = Lock()

    @staticmethod
    def _add_index(index: dict[Any, set[ConnectionState]], key: Any, conn: ConnectionState) -> None:
        index.setdefault(key, set()).add(conn)

    @staticmethod
    def _remove_index(
        index: dict[Any, set[ConnectionState]], key: Any, conn: ConnectionState
    ) -> None:
        bucket = index.get(key)
        if bucket is None:
            return
        bucket.discard(conn)
        if not bucket:
            index.pop(key, None)

    def register(self, conn: ConnectionState) -> bool:
        stopping = False
        with self._lock:
            if conn in self._connections:
                return True
            if conn.closed:
                return False
            if self._stopping:
                stopping = True
                allowed = False
            elif len(self._connections) >= get_ws_max_connections_total():
                allowed = False
            elif len(self._by_user.get(conn.user_id, ())) >= get_ws_max_connections_per_user():
                allowed = False
            elif len(self._by_ip.get(conn.client_ip, ())) >= get_ws_max_connections_per_ip():
                allowed = False
            else:
                allowed = True
                self._connections.add(conn)
                self._add_index(self._by_board, conn.board_id, conn)
                self._add_index(self._by_project, conn.project_id, conn)
                self._add_index(self._by_company, conn.company_id, conn)
                self._add_index(self._by_user, conn.user_id, conn)
                self._add_index(self._by_ip, conn.client_ip, conn)
        if not allowed:
            if stopping:
                conn.request_close(1001, "server_shutdown")
            return False
        conn.sender_task = asyncio.create_task(conn.run_sender())
        return True

    def unregister(self, conn: ConnectionState) -> None:
        with self._lock:
            self._connections.discard(conn)
            self._remove_index(self._by_board, conn.board_id, conn)
            self._remove_index(self._by_project, conn.project_id, conn)
            self._remove_index(self._by_company, conn.company_id, conn)
            self._remove_index(self._by_user, conn.user_id, conn)
            self._remove_index(self._by_ip, conn.client_ip, conn)
            task = conn.sender_task
        conn.closed = True
        if task is not None and not task.done():
            task.cancel()

    def _snapshot(self, conns: Iterable[ConnectionState]) -> list[ConnectionState]:
        with self._lock:
            return [conn for conn in list(conns) if not conn.closed]

    def connection_count(self) -> int:
        with self._lock:
            return len(self._connections)

    def connection_counts(self) -> dict[str, int]:
        with self._lock:
            return {
                "total": len(self._connections),
                "by_user": sum(len(bucket) for bucket in self._by_user.values()),
                "by_ip": sum(len(bucket) for bucket in self._by_ip.values()),
            }

    def broadcast_board_changed(self, board_id: uuid.UUID, board_version: int) -> None:
        with self._lock:
            targets = [conn for conn in self._by_board.get(board_id, ()) if not conn.closed]
        for conn in targets:
            conn.offer_board_version(board_version)

    def broadcast_sync_required(self, reason: str) -> None:
        with self._lock:
            targets = [conn for conn in self._connections if not conn.closed]
        for conn in targets:
            conn.offer_sync(reason)

    def _affected_connections(self, event: dict[str, Any]) -> list[ConnectionState]:
        with self._lock:
            targets: set[ConnectionState] = set()
            for key, index in (
                ("board_id", self._by_board),
                ("project_id", self._by_project),
                ("company_id", self._by_company),
                ("user_id", self._by_user),
            ):
                raw = event.get(key)
                if not isinstance(raw, str):
                    continue
                try:
                    parsed = uuid.UUID(raw)
                except ValueError:
                    continue
                targets.update(conn for conn in index.get(parsed, ()) if not conn.closed)
        if not targets and "user_id" in event:
            return []
        return list(targets)

    async def revalidate_connections(self, connections: Iterable[ConnectionState]) -> None:
        snapshot = self._snapshot(connections)
        if not snapshot:
            return
        keys = list(dict.fromkeys((conn.session_token_hash, conn.project_id) for conn in snapshot))
        results: dict[tuple[str, uuid.UUID], object] = {}
        async with get_session_factory()() as db:
            if len(keys) <= 2:
                for token_hash, project_id in keys:
                    key = (token_hash, project_id)
                    try:
                        results[key] = await load_connection_context(
                            db,
                            project_id=project_id,
                            session_token_hash=token_hash,
                        )
                    except RealtimeAuthError as exc:
                        results[key] = exc
                    except RealtimeAccessError as exc:
                        results[key] = exc
            else:
                results = await load_connection_contexts(db, keys)
            for conn in snapshot:
                key = (conn.session_token_hash, conn.project_id)
                result = results[key]
                if isinstance(result, RealtimeAuthError):
                    conn.request_close(4001, "session_invalid")
                elif isinstance(result, RealtimeAccessError):
                    conn.request_close(4003, "access_lost")
                else:
                    if conn.closed:
                        continue
                    if result.signature != conn.signature:
                        conn.signature = result.signature
                        conn.offer_sync("access_changed")

    async def handle_access_event(self, event: dict[str, Any]) -> None:
        await self.revalidate_connections(self._affected_connections(event))

    async def revalidate_all(self) -> None:
        with self._lock:
            connections = list(self._connections)
        await self.revalidate_connections(connections)

    async def handle_board_event(self, payload: dict[str, Any]) -> None:
        board_id_raw = payload.get("board_id")
        version_raw = payload.get("board_version")
        if not isinstance(board_id_raw, str) or not isinstance(version_raw, int):
            return
        try:
            board_id = uuid.UUID(board_id_raw)
        except ValueError:
            return
        if version_raw <= 0:
            return
        self.broadcast_board_changed(board_id, version_raw)

    async def close_all(self) -> None:
        with self._lock:
            self._stopping = True
            connections = list(self._connections)
        for conn in connections:
            conn.closed = True
            if conn.sender_task is not None and not conn.sender_task.done():
                conn.sender_task.cancel()
        if connections:
            await asyncio.gather(
                *(
                    conn.websocket.close(code=1001, reason="server_shutdown")
                    for conn in connections
                    if getattr(conn.websocket, "application_state", None)
                    != WebSocketState.DISCONNECTED
                ),
                return_exceptions=True,
            )
        for conn in connections:
            self.unregister(conn)


def parse_notification_payload(raw: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload
