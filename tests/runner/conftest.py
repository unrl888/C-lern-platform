"""Fixtures for the runner tests. Helpers live in tests/services/support.py."""

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..services.support import Seeded, seed_demo


@pytest_asyncio.fixture(loop_scope="session")
async def seeded(session_factory: async_sessionmaker[AsyncSession]) -> Seeded:
    """The demo course imported into the (emptied) test database."""
    return await seed_demo(session_factory)
