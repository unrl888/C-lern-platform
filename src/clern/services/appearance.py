"""How the platform looks to the learner. The photos behind the pages and the choice
among them live in a folder, not in the database (`clern.web.ui.backdrops`); what is
recorded here is that the learner changed them."""

from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from clern.services.events import EventKind, record

type BackdropAction = Literal["uploaded", "chosen", "blurred", "deleted"]


async def backdrop_changed(
    session: AsyncSession, action: BackdropAction, photo: str | None, blur: int | None
) -> None:
    """Record a change of what stands behind the pages (`EventKind.BACKDROP_CHANGED`),
    in a transaction of its own."""
    async with session.begin():
        record(
            session,
            EventKind.BACKDROP_CHANGED,
            {"action": action, "photo": photo, "blur": blur},
        )
