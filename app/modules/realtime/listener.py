import asyncio
import logging
import random
import time

import psycopg
from sqlalchemy.engine import make_url

from app.core.config import get_database_url
from app.modules.realtime.manager import RealtimeManager, parse_notification_payload
from app.modules.realtime.notifications import ACCESS_CHANNEL, BOARD_CHANNEL

logger = logging.getLogger(__name__)

INITIAL_BACKOFF_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 30.0
PING_INTERVAL_SECONDS = 5.0


def _psycopg_conninfo(database_url: str) -> str:
    url = make_url(database_url)
    if url.drivername == "postgresql+psycopg":
        url = url.set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


class RealtimeListener:
    def __init__(self, manager: RealtimeManager) -> None:
        self.manager = manager
        self.ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="realtime-listener")

    async def stop(self) -> None:
        self._stop.set()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.ready.clear()

    async def _run(self) -> None:
        backoff = INITIAL_BACKOFF_SECONDS
        had_connection = False
        while not self._stop.is_set():
            conn: psycopg.AsyncConnection | None = None
            try:
                conn = await psycopg.AsyncConnection.connect(
                    _psycopg_conninfo(get_database_url()),
                    autocommit=True,
                    connect_timeout=5,
                    application_name="brighttodo_realtime_listener",
                )
                await conn.execute(f"LISTEN {BOARD_CHANNEL}")
                await conn.execute(f"LISTEN {ACCESS_CHANNEL}")
                await conn.execute("SELECT 1")
                self.ready.set()
                if had_connection:
                    self.manager.broadcast_sync_required("listener_reconnected")
                had_connection = True
                backoff = INITIAL_BACKOFF_SECONDS
                last_ping = time.monotonic()
                while not self._stop.is_set():
                    async for notification in conn.notifies(timeout=0.25):
                        if self._stop.is_set():
                            break
                        await self._dispatch(notification.channel, notification.payload)
                    if conn.broken:
                        raise psycopg.OperationalError("LISTEN connection is broken")
                    if time.monotonic() - last_ping >= PING_INTERVAL_SECONDS:
                        await asyncio.wait_for(conn.execute("SELECT 1"), timeout=4.0)
                        last_ping = time.monotonic()
            except asyncio.CancelledError:
                raise
            except (psycopg.Error, OSError, TimeoutError) as exc:
                self.ready.clear()
                logger.warning("Realtime listener disconnected: %s", type(exc).__name__)
                delay = min(backoff, MAX_BACKOFF_SECONDS) * (0.8 + random.random() * 0.4)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
            finally:
                if conn is not None:
                    try:
                        await conn.close()
                    except Exception:
                        logger.info("Realtime listener connection close failed")

    async def _dispatch(self, channel: str, raw_payload: str) -> None:
        payload = parse_notification_payload(raw_payload)
        if payload is None:
            return
        if channel == BOARD_CHANNEL and payload.get("type") == "board.changed":
            await self.manager.handle_board_event(payload)
        elif channel == ACCESS_CHANNEL and payload.get("type") == "access.changed":
            await self.manager.handle_access_event(payload)
