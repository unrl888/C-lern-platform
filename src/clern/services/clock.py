"""The database's clock: timestamps the services write come from it, like every
server-side default, so that one transaction sees one moment."""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def database_now(session: AsyncSession) -> datetime:
    """The transaction's timestamp, the same clock as every server-side default."""
    now = await session.scalar(select(func.now()))
    if not isinstance(now, datetime):
        raise TypeError(f"now() returned {now!r}")
    return now
