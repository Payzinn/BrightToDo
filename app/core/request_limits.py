from starlette.datastructures import Headers
from starlette.responses import HTMLResponse, JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_max_json_body_bytes

BODY_TOO_LARGE_MESSAGE = (
    "Слишком большой размер запроса. Уменьшите объём отправляемых данных и попробуйте снова."
)
_TOO_LARGE_HTML = (
    "<!DOCTYPE html>"
    '<html lang="ru"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    "<title>Запрос слишком большой — BrightToDo</title>"
    '<link rel="stylesheet" href="/static/css/style.css"></head>'
    '<body><div class="page"><main class="card">'
    "<h1>Запрос слишком большой</h1>"
    f"<p>{BODY_TOO_LARGE_MESSAGE}</p>"
    '<p><a href="/">Вернуться на главную</a></p>'
    "</main></div></body></html>"
)


class _BodyTooLargeError(Exception):
    pass


async def _send_too_large(scope: Scope, receive: Receive, send: Send) -> None:
    headers = {"Cache-Control": "no-store"}
    if str(scope.get("path", "")).startswith("/api/"):
        response = JSONResponse(
            {"detail": BODY_TOO_LARGE_MESSAGE},
            status_code=413,
            headers=headers,
        )
    else:
        response = HTMLResponse(
            _TOO_LARGE_HTML,
            status_code=413,
            headers=headers,
        )
    await response(scope, receive, send)


class RequestBodyLimitMiddleware:
    """Ограничивает размер входящего HTTP-тела до его разбора приложением.

    Проверяет Content-Length, если он передан, и считает фактически полученные
    байты порциями. Тело не буферизуется целиком; исходящие ответы и WebSocket
    не ограничиваются.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        max_body_bytes = get_max_json_body_bytes()
        headers = Headers(scope=scope)
        content_length_raw = headers.get("content-length")
        content_length: int | None = None
        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw)
            except ValueError:
                content_length = None
            if content_length is not None and content_length > max_body_bytes:
                await _send_too_large(scope, receive, send)
                return

        if content_length is None:
            # Длина не объявлена (например, chunked): дочитываем не более лимита
            # и только потом передаём тело приложению. Буфер ограничен лимитом.
            buffered_chunks: list[bytes] = []
            received_bytes = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                if message["type"] != "http.request":
                    continue
                chunk = message.get("body", b"")
                received_bytes += len(chunk)
                if received_bytes > max_body_bytes:
                    await _send_too_large(scope, receive, send)
                    return
                if chunk:
                    buffered_chunks.append(chunk)
                if not message.get("more_body", False):
                    break
            buffered_body = b"".join(buffered_chunks)
            replayed = False

            async def replay_receive() -> Message:
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {
                        "type": "http.request",
                        "body": buffered_body,
                        "more_body": False,
                    }
                return await receive()

            await self.app(scope, replay_receive, send)
            return

        received_bytes = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > max_body_bytes:
                    raise _BodyTooLargeError
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLargeError:
            if response_started:
                raise
            await _send_too_large(scope, receive, send)
