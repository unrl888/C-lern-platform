"""Templates: one Jinja2 environment with autoescaping on and undefined names as errors.

Templates get the wording and formatting helpers as globals, `markdown`/`code` filters
from `clern.web.ui.markup` (the only sources of unescaped markup), `static(path)` for
cache-busted URLs of static files, `picture()` for the address of the learner's picture
(`clern.web.ui.picture`), `backdrop()` and `backdrop_photo()` for the addresses of what
stands behind the pages and of the same photo sharp (`clern.web.ui.backdrops`; None for
the valley), `style_nonce()` for pages that mount the editor and
`htmx_request`: true when htmx asked for the page to swap a part of it in.
"""

import hashlib
from collections.abc import Mapping
from functools import cache, lru_cache
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import Response
from starlette.types import Scope

from clern.web.headers import style_nonce
from clern.web.ui import backdrops, markup, picture, present, results, wording

WEB_DIR: Final = Path(__file__).resolve().parent.parent
TEMPLATES_DIR: Final = WEB_DIR / "templates"
STATIC_DIR: Final = WEB_DIR / "static"

HTMX_CONFIG: Final = {
    "allowEval": False,
    "allowScriptTags": False,
    "selfRequestsOnly": True,
    "includeIndicatorStyles": False,
    "historyEnabled": False,
    "defaultSwapStyle": "innerHTML",
    # Refusals (4xx) carry a message fragment and are swapped in like a success; server
    # errors are not (static/js/app.js shows a message instead).
    "responseHandling": [
        {"code": "204", "swap": False},
        {"code": "[23]..", "swap": True},
        {"code": "4..", "swap": True, "error": True},
        {"code": "...", "swap": False, "error": True},
    ],
}

RUSSIAN_LETTERS: Final = "АБВГДЕЖЗИКЛМНОПРСТУФХЦЧШЭЮЯ"


@lru_cache(maxsize=256)
def _digest(path: str, modified: float) -> str:
    return hashlib.sha256((STATIC_DIR / path).read_bytes()).hexdigest()[:12]


def static_url(path: str) -> str:
    """`/static/<path>?v=<content hash>`: browsers may cache it, and fetch it anew when it
    changes."""
    file = STATIC_DIR / path
    if not file.resolve().is_relative_to(STATIC_DIR) or not file.is_file():
        raise FileNotFoundError(f"no static file {path!r}")
    return f"/static/{path}?v={_digest(path, file.stat().st_mtime)}"


class VersionedStaticFiles(StaticFiles):
    """The static files. One named without `?v=` (the pictures the stylesheet names) is
    asked about again each time it is used, and an unchanged one costs a 304: otherwise
    after an update the browser could keep an old picture next to a new stylesheet that
    places it differently."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if "v" not in parse_qs(scope.get("query_string", b"").decode("latin-1")):
            response.headers["Cache-Control"] = "no-cache"
        return response


def picture_url(request: Request) -> str | None:
    """The address of the learner's picture (`CLERN_PICTURE`), if there is one."""
    settings = getattr(request.app.state, "settings", None)
    found = picture.find_picture(settings.picture if settings is not None else None)
    return found.url if found is not None else None


def current_backdrop(request: Request) -> backdrops.Backdrop | None:
    """The photo behind the pages (`Settings.backdrops_dir`); None: the valley."""
    settings = getattr(request.app.state, "settings", None)
    return backdrops.current(settings.backdrops_dir) if settings is not None else None


def is_htmx(request: Request) -> bool:
    """Whether htmx sent the request, to swap the answer into a page."""
    return request.headers.get("hx-request") == "true"


def letter(index: int) -> str:
    """А, Б, В, ... for the items of a `match` task; numbers after the alphabet runs out."""
    return RUSSIAN_LETTERS[index] if index < len(RUSSIAN_LETTERS) else str(index + 1)


def _environment() -> Environment:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters.update(
        markdown=markup.markdown,
        markdown_inline=markup.markdown_inline,
        markdown_text=markup.markdown_text,
    )
    env.globals.update(
        W=wording,
        P=present,
        code_lines=markup.code_lines,
        marked_code=results.marked_code,
        problem_lines=results.problem_lines,
        judge_report=results.judge_report,
        output_diff=results.output_diff,
        static=static_url,
        letter=letter,
        htmx_config=HTMX_CONFIG,
    )
    return env


ENV: Final = _environment()


def render_text(request: Request, template: str, context: Mapping[str, Any]) -> str:
    @cache
    def behind() -> backdrops.Backdrop | None:
        return current_backdrop(request)

    def backdrop() -> str | None:
        found = behind()
        return found.url if found is not None else None

    def backdrop_photo() -> str | None:
        found = behind()
        return found.photo.url if found is not None else None

    return ENV.get_template(template).render(
        request=request,
        style_nonce=lambda: style_nonce(request),
        picture=lambda: picture_url(request),
        backdrop=backdrop,
        backdrop_photo=backdrop_photo,
        htmx_request=is_htmx(request),
        **context,
    )


def render(
    request: Request,
    template: str,
    context: Mapping[str, Any] | None = None,
    *,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HTMLResponse:
    return HTMLResponse(
        render_text(request, template, context or {}),
        status_code=status_code,
        headers=dict(headers or {}),
    )
