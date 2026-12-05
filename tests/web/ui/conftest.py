"""Fixtures for the HTML interface tests: the real app on the migrated test database with
the demo course imported (fake reference data, see `tests/services/support.py`).
Submissions are finished by the runner's `Worker` driven by hand with a `ScriptedJudge`
(`support.process`). Nothing here can start a container."""

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio

from clern.sandbox.docker import DockerSandbox
from clern.web.app import create_app

from ...services.support import Seeded, seed_demo
from ..conftest import MakeSettings, Serve
from .support import Factory, Start


@pytest.fixture(autouse=True)
def no_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """The web process must never build a sandbox; fail loudly if anything tries."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the web process constructed a DockerSandbox")

    monkeypatch.setattr(DockerSandbox, "__init__", refuse)


@pytest_asyncio.fixture(loop_scope="session")
async def seeded(session_factory: Factory) -> Seeded:
    return await seed_demo(session_factory)


@pytest.fixture
def start(make_settings: MakeSettings, serve: Serve, app_database_url: str) -> Start:
    """`async with start(**settings) as client:` the app on the test database."""

    @contextlib.asynccontextmanager
    async def run(**overrides: Any) -> AsyncIterator[httpx.AsyncClient]:
        app = create_app(make_settings(database_url=app_database_url, **overrides))
        async with serve(app) as client:
            yield client

    return run


@pytest_asyncio.fixture(loop_scope="session")
async def client(start: Start, seeded: Seeded) -> AsyncIterator[httpx.AsyncClient]:
    async with start() as client:
        yield client
