"""Security headers on every response, as a plain ASGI middleware.

The Content Security Policy allows only the application's own scripts, styles, images,
fonts and connections: no inline script, no inline style, no other host. The one
exception is the code editor. CodeMirror mounts its stylesheet as a `<style>` element
(constructed style sheets are used only inside shadow roots), so a page with an editor
asks for a per-request nonce (`style_nonce`) and hands it to CodeMirror
(`EditorView.cspNonce`); only the response of such a page allows `'nonce-...'` in
`style-src`. Every other response carries the policy exactly as written below.
"""

import secrets
from typing import Final

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CONTENT_SECURITY_POLICY: Final = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)
SECURITY_HEADERS: Final = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}

_STATE_KEY: Final = "clern_style_nonce"


def content_security_policy(style_nonce: str | None = None) -> str:
    """The policy; with `style_nonce`, `<style nonce="...">` elements are allowed too."""
    if style_nonce is None:
        return CONTENT_SECURITY_POLICY
    return CONTENT_SECURITY_POLICY.replace(
        "style-src 'self';", f"style-src 'self' 'nonce-{style_nonce}';"
    )


class StyleNonce:
    """A nonce made for one request. The response allows it only if `value` was read."""

    def __init__(self) -> None:
        self._value = secrets.token_urlsafe(18)
        self.used = False

    @property
    def value(self) -> str:
        self.used = True
        return self._value


def style_nonce(request: Request) -> str:
    """This request's style nonce; reading it makes the response's policy allow it."""
    nonce = request.scope.get("state", {}).get(_STATE_KEY)
    if not isinstance(nonce, StyleNonce):
        raise RuntimeError("SecurityHeadersMiddleware is not installed")
    return nonce.value


class SecurityHeadersMiddleware:
    """Add the security headers (`SECURITY_HEADERS` and the CSP) to every HTTP response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        nonce = StyleNonce()
        scope.setdefault("state", {})[_STATE_KEY] = nonce

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = content_security_policy(
                    nonce.value if nonce.used else None
                )
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)
