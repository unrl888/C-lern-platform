"""Request id and access logging, as a plain ASGI middleware."""

import re
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from structlog.contextvars import bound_contextvars

from clern.log import get_logger

REQUEST_ID_HEADER = "X-Request-ID"

# An incoming id is reused only if it is short and plain: it ends up in logs and in a
# response header, so anything else (spaces, quotes, control characters) is replaced.
_SANE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_REQUEST_ID_HEADER_RAW = REQUEST_ID_HEADER.lower().encode("latin-1")

_access_log = get_logger("clern.web.access")


def _request_id(scope: Scope) -> str:
    headers: list[tuple[bytes, bytes]] = scope["headers"]
    for name, value in headers:
        if name == _REQUEST_ID_HEADER_RAW:
            candidate = value.decode("latin-1")
            if _SANE_REQUEST_ID.fullmatch(candidate):
                return candidate
            break
    return uuid.uuid4().hex


class RequestContextMiddleware:
    """Give every HTTP request an id and write one access-log line for it.

    The id is bound to structlog's context variables for the duration of the request, so every
    log line written while handling it carries `request_id`, and it is returned in the
    `X-Request-ID` response header. An unhandled exception is logged here and turned into a
    plain 500 that still carries the header.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _request_id(scope)
        status = 500
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                MutableHeaders(scope=message).append(REQUEST_ID_HEADER, request_id)
            await send(message)

        with bound_contextvars(request_id=request_id):
            started = time.perf_counter()
            try:
                await self.app(scope, receive, send_with_request_id)
            except Exception:
                _access_log.exception(
                    "request failed",
                    method=scope["method"],
                    path=scope["path"],
                    status=500,
                    duration_ms=_elapsed_ms(started),
                )
                if response_started:
                    # Too late to send an error response; let the server drop the connection.
                    raise
                await _send_internal_error(send, request_id)
                return
            _access_log.info(
                "request",
                method=scope["method"],
                path=scope["path"],
                status=status,
                duration_ms=_elapsed_ms(started),
            )


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


async def _send_internal_error(send: Send, request_id: str) -> None:
    body = b'{"detail":"Internal Server Error"}'
    await send(
        {
            "type": "http.response.start",
            "status": 500,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("latin-1")),
                (_REQUEST_ID_HEADER_RAW, request_id.encode("latin-1")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
