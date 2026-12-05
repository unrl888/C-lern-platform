"""The runner's database side: claiming queued work, storing outcomes, recovering after a
crash. Each function is one short transaction; none is open while code is being judged.

Ownership of a `running` submission is shown by a session-level advisory lock that the
runner holds on its own dedicated connection while it judges (see
`clern.services.queue.RUNNING_LOCK_NAMESPACE`). The lock is taken before the claim commits
and released after the outcome is stored, so a `running` submission whose lock is free was
left behind by a runner that died: `recover` handles exactly those, and leaves the ones
another live runner is working on alone.

Recovery policy: a submission interrupted for the first time is queued again (the crash
was most likely not its fault, and the user keeps the attempt); interrupted a second time,
it fails with status `error`, so that a submission that kills the runner cannot do so in a
loop.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern.db import models as db
from clern.judge.result import CustomRunResult, JudgeResult
from clern.judge.verdicts import Verdict
from clern.log import get_logger
from clern.services.days import Zone
from clern.services.events import EventKind, record
from clern.services.queue import FINISHED_CHANNEL, QUEUE_KINDS, QUEUED_CHANNEL, notify
from clern.services.state import apply_outcome, database_now, lock_state
from clern.services.storage import clip, storable_json, storable_text

ERROR_LIMIT: Final = 4000
"""Error messages are cut to this many characters."""
INTERRUPTED: Final = "interrupted"
"""Error code of a submission failed by recovery."""

log = get_logger(__name__)

type Lock = Callable[[int], Awaitable[bool]]
type Unlock = Callable[[int], Awaitable[None]]


@dataclass(frozen=True)
class Claimed:
    """A submission this runner owns, with everything needed to judge it."""

    id: int
    kind: str
    task_id: int
    task_type: str
    attempt: int | None
    source: str
    stdin: bytes
    created_at: datetime
    started_at: datetime
    """Also the claim's token: the outcome is stored only if it is unchanged."""
    version: db.TaskVersion
    course: db.Course


@dataclass(frozen=True)
class Outcome:
    """What to store for a finished submission."""

    status: str
    """`done` or `error`."""
    verdict: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None
    failed_test: int | None = None
    cpu_time_ms: float | None = None
    max_rss_kb: int | None = None
    instructions: int | None = None
    event: dict[str, Any] = field(default_factory=dict)
    """Extra payload for the event."""


# --------------------------------------------------------------------------------------
# Outcomes
# --------------------------------------------------------------------------------------


def judged(result: JudgeResult) -> Outcome:
    """The outcome of a `submit` the judge returned a result for. `IE` means the platform
    failed: the submission gets status `error`, and the result is kept."""
    efficiency = result.efficiency
    debug = result.debug
    sanitizer = None
    if debug is not None and debug.failed_test is not None:
        failing = [test for test in debug.tests if test.index == debug.failed_test]
        if failing and failing[0].sanitizer is not None:
            sanitizer = failing[0].sanitizer.kind.value
    failed = result.verdict == Verdict.IE
    return Outcome(
        status="error" if failed else "done",
        verdict=result.verdict.value,
        result=result.model_dump(mode="json"),
        error=result.error if failed else None,
        error_code="judge_internal_error" if failed else None,
        failed_test=result.failed_test,
        cpu_time_ms=efficiency.cpu_time_ms if efficiency else None,
        max_rss_kb=efficiency.max_rss_kb if efficiency else None,
        instructions=efficiency.instructions if efficiency else None,
        event={
            "phase": result.phase.value if result.phase else None,
            "compile_ok": debug.compile.ok if debug is not None else None,
            "violations": [f"{v.kind.value}:{v.item}" for v in result.violations],
            "sanitizer": sanitizer,
            "duration_ms": result.duration_ms,
        },
    )


def ran(result: CustomRunResult) -> Outcome:
    """The outcome of a `run`. A platform failure (`error` set) gives status `error`."""
    failed = result.error is not None
    return Outcome(
        status="error" if failed else "done",
        result=result.model_dump(mode="json"),
        error=result.error,
        error_code="run_internal_error" if failed else None,
        cpu_time_ms=result.cpu_time_ms,
        max_rss_kb=result.max_rss_kb,
        event={
            "compile_ok": result.compile.ok if result.compile is not None else None,
            "run_status": result.status.value if result.status else None,
            "exit_code": result.exit_code,
            "signal": result.signal,
            "sanitizer": result.sanitizer.kind.value if result.sanitizer else None,
        },
    )


def failure(code: str, message: str) -> Outcome:
    """The platform could not process the submission."""
    return Outcome(status="error", error=f"{code}: {message}", error_code=code)


# --------------------------------------------------------------------------------------
# Claiming and storing
# --------------------------------------------------------------------------------------


async def claim_next(
    session_factory: async_sessionmaker[AsyncSession], lock: Lock, unlock: Unlock
) -> Claimed | None:
    """Mark the oldest queued submission `running` and return it, or None if the queue is
    empty. `lock` takes the ownership lock; it is released again if the claim fails."""
    locked: int | None = None
    try:
        async with session_factory() as session, session.begin():
            row = await session.scalar(
                select(db.Submission)
                .where(db.Submission.status == "queued", db.Submission.kind.in_(QUEUE_KINDS))
                .order_by(db.Submission.created_at, db.Submission.id)
                .limit(1)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
            if row is None:
                return None
            if not await lock(row.id):
                # Only possible if another runner's recovery is looking at it right now.
                log.warning("submission is locked by another runner", submission_id=row.id)
                return None
            locked = row.id
            now = await database_now(session)
            row.status = "running"
            row.started_at = now
            version = await session.get_one(db.TaskVersion, row.task_version_id)
            task = await session.get_one(db.Task, row.task_id)
            course = await session.scalar(
                select(db.Course)
                .join(db.Lesson, db.Lesson.course_id == db.Course.id)
                .where(db.Lesson.id == task.lesson_id)
            )
            assert course is not None
            stdin = row.input.get("stdin", "") if row.kind == "run" else ""
            claimed = Claimed(
                id=row.id,
                kind=row.kind,
                task_id=row.task_id,
                task_type=task.type,
                attempt=row.attempt,
                source=row.source or "",
                stdin=stdin.encode() if isinstance(stdin, str) else b"",
                created_at=row.created_at,
                started_at=now,
                version=version,
                course=course,
            )
    except BaseException:
        if locked is not None:
            await unlock(locked)
        raise
    return claimed


def _ms(start: datetime, end: datetime) -> float:
    return round((end - start).total_seconds() * 1000, 3)


async def finish(
    session_factory: async_sessionmaker[AsyncSession],
    claimed: Claimed,
    outcome: Outcome,
    *,
    zone: Zone = None,
) -> bool:
    """Store `outcome`, update the task state and the review schedule (study days in
    `zone`, None for the system's local zone), write the events and announce the finish.
    False (and nothing written) if the submission is no longer this claim's."""
    async with session_factory() as session, session.begin():
        row = await session.scalar(
            select(db.Submission)
            .where(db.Submission.id == claimed.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None or row.status != "running" or row.started_at != claimed.started_at:
            return False
        now = await database_now(session)
        row.status = outcome.status
        row.verdict = outcome.verdict
        row.result = storable_json(outcome.result) if outcome.result is not None else None
        row.error = storable_text(clip(outcome.error, ERROR_LIMIT)) if outcome.error else None
        row.finished_at = now
        row.failed_test = outcome.failed_test
        row.cpu_time_ms = outcome.cpu_time_ms
        row.max_rss_kb = outcome.max_rss_kb
        row.instructions = outcome.instructions
        await session.flush()

        payload: dict[str, Any] = {
            "type": claimed.task_type,
            "version": claimed.version.version,
            "status": outcome.status,
            "error": outcome.error_code,
            "queue_ms": _ms(claimed.created_at, claimed.started_at),
            "cpu_time_ms": outcome.cpu_time_ms,
            "max_rss_kb": outcome.max_rss_kb,
            **outcome.event,
        }
        if claimed.kind == "submit":
            state = await lock_state(session, claimed.task_id)
            change = await apply_outcome(session, state, row, now, zone=zone)
            payload.update(
                attempt=claimed.attempt,
                verdict=outcome.verdict,
                failed_test=outcome.failed_test,
                instructions=outcome.instructions,
                first_solve=change.first_solve,
                best=change.best,
            )
            kind = EventKind.SUBMISSION_JUDGED
        else:
            kind = EventKind.RUN_FINISHED
        record(session, kind, payload, task_id=claimed.task_id, submission_id=claimed.id)
        await notify(session, FINISHED_CHANNEL, claimed.id)
    return True


# --------------------------------------------------------------------------------------
# Recovery
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Recovery:
    requeued: list[int]
    failed: list[int]
    skipped: list[int]
    """Running submissions owned by a live runner."""


async def recover(
    session_factory: async_sessionmaker[AsyncSession], lock: Lock, unlock: Unlock
) -> Recovery:
    """Handle `running` submissions left behind by a runner that died (see the module)."""
    requeued: list[int] = []
    failed: list[int] = []
    skipped: list[int] = []
    locked: list[int] = []
    try:
        async with session_factory() as session, session.begin():
            rows = (
                await session.scalars(
                    select(db.Submission)
                    .where(db.Submission.status == "running")
                    .order_by(db.Submission.id)
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
            ).all()
            for row in rows:
                if not await lock(row.id):
                    skipped.append(row.id)
                    continue
                locked.append(row.id)
                await _recover_one(session, row, requeued, failed)
    finally:
        for submission_id in locked:
            await unlock(submission_id)
    for submission_id in requeued:
        log.warning(
            "requeued a submission interrupted by a runner crash", submission_id=submission_id
        )
    for submission_id in failed:
        log.error(
            "failed a submission interrupted by runner crashes twice", submission_id=submission_id
        )
    return Recovery(requeued, failed, skipped)


async def _recover_one(
    session: AsyncSession, row: db.Submission, requeued: list[int], failed: list[int]
) -> None:
    before = await session.scalar(
        select(func.count())
        .select_from(db.Event)
        .where(
            db.Event.kind == EventKind.SUBMISSION_REQUEUED.value,
            db.Event.submission_id == row.id,
        )
    )
    task = await session.get_one(db.Task, row.task_id)
    if not before:
        row.status = "queued"
        row.started_at = None
        record(
            session,
            EventKind.SUBMISSION_REQUEUED,
            {"kind": row.kind, "type": task.type, "reason": "runner_died"},
            task_id=row.task_id,
            submission_id=row.id,
        )
        await notify(session, QUEUED_CHANNEL, row.id)
        requeued.append(row.id)
        return

    now = await database_now(session)
    row.status = "error"
    row.error = f"{INTERRUPTED}: the runner stopped while processing it, twice"
    row.finished_at = now
    kind = EventKind.SUBMISSION_JUDGED if row.kind == "submit" else EventKind.RUN_FINISHED
    payload: dict[str, Any] = {"type": task.type, "status": "error", "error": INTERRUPTED}
    if row.kind == "submit":
        payload["attempt"] = row.attempt
    record(session, kind, payload, task_id=row.task_id, submission_id=row.id)
    await notify(session, FINISHED_CHANNEL, row.id)
    failed.append(row.id)
