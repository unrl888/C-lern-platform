"""The browser interface: server-rendered pages in Russian, enhanced with htmx and
CodeMirror. Templates live in `clern/web/templates`, static files in `clern/web/static`."""

from clern.web.ui.render import STATIC_DIR, VersionedStaticFiles
from clern.web.ui.routes import http_error_page, router

__all__ = ["STATIC_DIR", "VersionedStaticFiles", "http_error_page", "router"]
