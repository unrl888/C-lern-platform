import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from clern.db.models import Event
from clern.db.session import create_sessionmaker

pytestmark = pytest.mark.db


async def test_database_fills_in_id_timestamp_and_payload(engine: AsyncEngine) -> None:
    sessionmaker = create_sessionmaker(engine)
    async with sessionmaker() as session:
        session.add_all([Event(kind="task.opened"), Event(kind="run", payload={"ok": True})])
        await session.commit()

    async with sessionmaker() as session:
        opened, run = (await session.scalars(select(Event).order_by(Event.id))).all()
        now = await session.scalar(select(func.now()))

    assert opened.id < run.id
    assert opened.payload == {}
    assert run.payload == {"ok": True}
    assert opened.created_at.tzinfo is not None
    assert now is not None
    assert opened.created_at <= now
