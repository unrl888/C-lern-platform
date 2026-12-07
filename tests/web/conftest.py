from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from clern.config import Settings

# Nothing listens on port 1: connections are refused at once.
UNREACHABLE_DATABASE_URL = "postgresql+asyncpg://clern:clern@127.0.0.1:1/clern"

type MakeSettings = Callable[..., Settings]
type Serve = Callable[[FastAPI], AbstractAsyncContextManager[httpx.AsyncClient]]


@pytest.fixture
def make_settings(tmp_path: Path) -> MakeSettings:
    """Settings independent of the developer's .env; the database is unreachable by default,
    and the folder of photos behind the pages is an empty one of the test's own, never the
    developer's `local/backdrops`."""

    def make(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "env": "dev",
            "debug": False,
            "database_url": UNREACHABLE_DATABASE_URL,
            "log_level": "INFO",
            "log_json": False,
            # The name the in-process client below uses.
            "allowed_hosts": ("testserver",),
            "backdrops_dir": tmp_path / "backdrops",
        }
        values.update(overrides)
        return Settings(_env_file=None, **values)

    return make


@asynccontextmanager
async def _serve(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    # httpx's ASGI transport does not run the lifespan, so run it here.
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client


@pytest.fixture
def serve() -> Serve:
    """`async with serve(app) as client:` runs the app's lifespan and talks to it in-process."""
    return _serve
