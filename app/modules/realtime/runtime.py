import asyncio
import contextlib
import logging

from app.core.config import get_realtime_revalidate_seconds
from app.modules.realtime.listener import RealtimeListener
from app.modules.realtime.manager import RealtimeManager

logger = logging.getLogger(__name__)


class RealtimeRuntime:
    def __init__(self) -> None:
        self.manager = RealtimeManager()
        self.listener = RealtimeListener(self.manager)
        self._revalidate_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self.listener.start()
        self._revalidate_task = asyncio.create_task(
            self._revalidate_loop(), name="realtime-revalidate"
        )
        try:
            await asyncio.wait_for(self.listener.ready.wait(), timeout=5.0)
        except TimeoutError:
            logger.warning("Realtime listener is not ready yet; continuing reconnects")

    async def _revalidate_loop(self) -> None:
        interval = get_realtime_revalidate_seconds()
        while True:
            await asyncio.sleep(interval)
            try:
                await self.manager.revalidate_all()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Realtime revalidation failed: %s", type(exc).__name__)

    async def stop(self) -> None:
        task = self._revalidate_task
        self._revalidate_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.listener.stop()
        await self.manager.close_all()
