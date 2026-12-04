"""The submission queue's shared vocabulary: notification channels, advisory lock keys and
the limit on queued work.

The queue is the `submissions` table itself (`status = 'queued'`, oldest first). The web
process enqueues and announces new work on `QUEUED_CHANNEL`; the runner claims it with
`FOR UPDATE SKIP LOCKED` and announces finished work on `FINISHED_CHANNEL`. A NOTIFY is
transactional: it is delivered only if, and when, the transaction that sent it commits.
"""

from typing import Final

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from clern.db import models as db

QUEUED_CHANNEL: Final = "clern_submission_queued"
"""Payload: the id of a submission that was just queued."""
FINISHED_CHANNEL: Final = "clern_submission_finished"
"""Payload: the id of a submission that just became `done` or `error`."""

QUEUE_KINDS: Final = ("submit", "run")
"""Submission kinds that go through the runner."""
BUSY_STATUSES: Final = ("queued", "running")
FINISHED_STATUSES: Final = frozenset({"done", "error"})

# Advisory lock keys are (namespace, key) pairs of int4.
QUEUE_LIMIT_LOCK: Final = (0x636C6E01, 0)
"""Serialises the limit check and insert of new queued work (transaction-level)."""
RUNNING_LOCK_NAMESPACE: Final = 0x636C6E02
"""Session-level lock held by a runner for each submission it is judging; its key is
`running_lock_key(id)`. A `running` submission whose lock is free was left by a runner
that died."""


def running_lock_key(submission_id: int) -> int:
    return submission_id & 0x7FFFFFFF


async def notify(session: AsyncSession, channel: str, submission_id: int) -> None:
    """Announce `submission_id` on `channel` when the session's transaction commits."""
    await session.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {"channel": channel, "payload": str(submission_id)},
    )


async def busy_count(session: AsyncSession) -> int:
    """Submissions and runs queued or running right now."""
    count = await session.scalar(
        select(func.count())
        .select_from(db.Submission)
        .where(db.Submission.status.in_(BUSY_STATUSES), db.Submission.kind.in_(QUEUE_KINDS))
    )
    return count or 0


async def lock_queue_limit(session: AsyncSession) -> None:
    """Take the queue-limit lock until the end of the transaction, so that two requests
    cannot both see room for one more."""
    namespace, key = QUEUE_LIMIT_LOCK
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :key)"),
        {"namespace": namespace, "key": key},
    )
