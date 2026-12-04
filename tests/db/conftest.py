from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parents[2]


def alembic_config() -> Config:
    return Config(REPO_ROOT / "alembic.ini")


async def run_alembic(
    database_url: str, operation: Callable[..., Any], *args: Any, **kwargs: Any
) -> None:
    """Run an `alembic.command` function against `database_url` through a shared connection."""
    config = alembic_config()

    def run(connection: Connection) -> None:
        config.attributes["connection"] = connection
        operation(config, *args, **kwargs)

    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(run)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(loop_scope="function")
async def empty_database(database_url: str) -> str:
    """The session's throwaway database with an empty `public` schema."""
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()
    return database_url


@pytest_asyncio.fixture(loop_scope="function")
async def migrated_database(empty_database: str) -> str:
    """The session's throwaway database, migrated to head from scratch."""
    await run_alembic(empty_database, command.upgrade, "head")
    return empty_database


@pytest_asyncio.fixture(loop_scope="function")
async def engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(migrated_database, poolclass=NullPool)
    yield engine
    await engine.dispose()
