"""Alembic environment for async SQLAlchemy.

The URL comes from `clern.config.Settings`, never from alembic.ini. A caller that already
holds a connection (tests) can pass it as `config.attributes["connection"]`; it is used as is
and logging is left to the caller.
"""

import asyncio
from typing import Any

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

import clern.db.models  # noqa: F401  (registers every model on Base.metadata)
from clern.config import get_settings
from clern.db.base import Base
from clern.log import configure_logging

config = context.config
target_metadata = Base.metadata


def _configure(**kwargs: Any) -> None:
    # Shared by every mode, so `alembic check` compares exactly what autogenerate does.
    context.configure(
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        **kwargs,
    )


def run_migrations_offline() -> None:
    _configure(
        url=get_settings().database_url,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    _configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = create_async_engine(get_settings().database_url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    connection: Connection | None = config.attributes.get("connection")
    if connection is not None:
        do_run_migrations(connection)
        return
    settings = get_settings()
    configure_logging(level=settings.log_level, json=settings.log_json)
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
