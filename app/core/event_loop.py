import asyncio


def create_event_loop() -> asyncio.AbstractEventLoop:
    return asyncio.SelectorEventLoop()
