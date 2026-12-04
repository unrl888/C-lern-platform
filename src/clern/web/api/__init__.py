"""The JSON API (`/api`). It never runs code: submissions are queued for the runner."""

from clern.web.api.routes import router

__all__ = ["router"]
