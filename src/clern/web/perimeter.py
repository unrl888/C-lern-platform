"""Who may talk to the application at all: a host allow-list and same-origin writes.

Listening on loopback does not keep other websites out, because the user's own browser can
reach the application on their behalf:

- DNS rebinding. A hostile page makes its own domain resolve to 127.0.0.1 and then talks to
  the application as if it were its own origin. Such requests name the attacker's domain in
  `Host`, so a request for a host that is not on the allow-list is refused.
- Cross-site requests. A hostile page submits a form or calls `fetch()` against
  `http://127.0.0.1:8765`. Browsers label where a request comes from (`Sec-Fetch-Site`, and
  `Origin` in older ones), so a state-changing request that a browser sent from another
  origin is refused.

A client that is not a browser (curl, a test) sends neither header and is let through: it
acts with its own authority, not with the user's.
"""

from collections.abc import Iterable
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Receive, Scope, Send

from clern.log import get_logger

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
OWN_FETCH_SITES = frozenset({"same-origin", "none"})
"""`Sec-Fetch-Site` values of our own pages and of the user typing an address."""
ANY_HOST = "*"

_LOGGED_VALUE_LIMIT = 200

log = get_logger(__name__)


def host_name(host: str) -> str:
    """A `Host` header value without its port, lower-cased."""
    host = host.strip().lower()
    if host.startswith("["):  # an IPv6 literal such as [::1]:8765
        end = host.find("]")
        return host[: end + 1] if end != -1 else host
    return host.rsplit(":", 1)[0]


def same_origin(origin: str, host: str) -> bool:
    """Whether the `Origin` header value names the server that `host` (the `Host` header)
    names. The scheme is not compared: behind a TLS proxy the application sees plain HTTP."""
    parts = urlsplit(origin.strip())
    return parts.scheme in ("http", "https") and parts.netloc.lower() == host.strip().lower()


def _header(scope: Scope, name: bytes) -> str | None:
    headers: list[tuple[bytes, bytes]] = scope["headers"]
    for key, value in headers:
        if key == name:
            return value.decode("latin-1")
    return None


class PerimeterMiddleware:
    """Refuse requests for unknown hosts (400) and cross-site writes (403)."""

    def __init__(self, app: ASGIApp, allowed_hosts: Iterable[str]) -> None:
        self.app = app
        hosts = {host.strip().lower() for host in allowed_hosts}
        self.any_host = ANY_HOST in hosts
        self.allowed_hosts = frozenset(hosts - {ANY_HOST})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        refusal = self._refusal(scope)
        if refusal is None:
            await self.app(scope, receive, send)
            return
        status, code = refusal
        log.warning(
            "request refused",
            reason=code,
            method=scope.get("method", "WEBSOCKET"),
            path=scope["path"],
            host=_clip(_header(scope, b"host")),
            origin=_clip(_header(scope, b"origin")),
            fetch_site=_clip(_header(scope, b"sec-fetch-site")),
        )
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await _send_refusal(send, status, code)

    def _refusal(self, scope: Scope) -> tuple[int, str] | None:
        host = _header(scope, b"host")
        if host is None or not (self.any_host or host_name(host) in self.allowed_hosts):
            return 400, "unknown_host"
        if scope["type"] == "http" and scope["method"] in SAFE_METHODS:
            return None
        site = _header(scope, b"sec-fetch-site")
        if site is not None:
            return None if site.strip().lower() in OWN_FETCH_SITES else (403, "cross_site_request")
        origin = _header(scope, b"origin")
        if origin is not None and not same_origin(origin, host):
            return 403, "cross_site_request"
        return None


def _clip(value: str | None) -> str | None:
    return value if value is None else value[:_LOGGED_VALUE_LIMIT]


async def _send_refusal(send: Send, status: int, code: str) -> None:
    body = b'{"detail":{"code":"' + code.encode("ascii") + b'"}}'
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("latin-1")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
