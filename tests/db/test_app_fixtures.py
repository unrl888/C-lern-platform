"""The shared application-level database fixtures from tests/conftest.py."""

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern.db.models import Course, Event

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]


@pytest.mark.parametrize("round_number", [1, 2])
async def test_every_test_starts_with_empty_tables(
    session_factory: async_sessionmaker[AsyncSession], round_number: int
) -> None:
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Course)) == 0
        session.add(Course(slug="demo", title="Demo", std="c99"))
        session.add(Event(kind="test", payload={"round": round_number}))
        await session.commit()
        course = await session.scalar(select(Course))
        assert course is not None
        assert course.id == 1  # identities restart, too
