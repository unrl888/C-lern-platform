"""Fixtures shared across test areas. Area-specific ones live in tests/<area>/conftest.py."""

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, make_url, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from clern.config import Settings
from clern.db.base import Base

REPO_ROOT = Path(__file__).resolve().parents[1]


async def _throwaway_database(prefix: str) -> AsyncIterator[str]:
    server = make_url(Settings().database_url)
    admin = create_async_engine(
        server.set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        connect_args={"timeout": 3},
    )
    name = f"{prefix}_{uuid.uuid4().hex[:12]}"
    try:
        async with admin.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception as exc:
        await admin.dispose()
        pytest.skip(
            f"PostgreSQL is unreachable at {server.host}:{server.port} "
            f"({type(exc).__name__}); start it with `docker compose up -d`"
        )

    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield server.set(database=name).render_as_string(hide_password=False)
    finally:
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def database_url() -> AsyncIterator[str]:
    """URL of a throwaway database, created for this test session and dropped afterwards.

    It lives on the server `CLERN_DATABASE_URL` points at (by default the compose database);
    the configured database itself is never used. Skips when the server is unreachable.
    The migration tests in tests/db drop and recreate its schema at will.
    """
    async for url in _throwaway_database("clern_test"):
        yield url


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def app_database_url() -> AsyncIterator[str]:
    """URL of a second throwaway database, migrated to head once per test session.

    For tests of code that works with the real schema. Use it through `db_engine` or
    `session_factory`, which give every test empty tables.
    """
    async for url in _throwaway_database("clern_test_app"):
        config = Config(REPO_ROOT / "alembic.ini")

        def upgrade(connection: Connection, config: Config = config) -> None:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")

        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(upgrade)
        finally:
            await engine.dispose()
        yield url


@pytest_asyncio.fixture(loop_scope="session")
async def db_engine(app_database_url: str) -> AsyncIterator[AsyncEngine]:
    """An engine on the migrated test database, with every table emptied first."""
    engine = create_async_engine(app_database_url, poolclass=NullPool)
    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Sessions on the migrated test database; tables are empty at the start of the test."""
    return async_sessionmaker(db_engine, expire_on_commit=False)
