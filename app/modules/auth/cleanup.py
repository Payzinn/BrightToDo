import asyncio
import sys

from app.core.event_loop import create_event_loop
from app.db.session import dispose_engine, get_session_factory
from app.modules.auth.service import delete_expired_sessions


async def _cleanup_expired_sessions() -> int:
    try:
        session_factory = get_session_factory()
        async with session_factory() as db:
            return await delete_expired_sessions(db)
    finally:
        await dispose_engine()


def main() -> None:
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=create_event_loop) as runner:
            deleted = runner.run(_cleanup_expired_sessions())
    else:
        deleted = asyncio.run(_cleanup_expired_sessions())
    print(f"Удалено просроченных сессий: {deleted}")


if __name__ == "__main__":
    main()
