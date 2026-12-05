"""`TaskState`: where the user stands on a task, and how outcomes change it."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from clern.db import models as db
from clern.judge.verdicts import Verdict
from clern.services.clock import database_now
from clern.services.days import Zone
from clern.services.leitner import Change
from clern.services.review import record_attempt

__all__ = [
    "OutcomeChange",
    "TaskStatus",
    "apply_outcome",
    "can_rate",
    "database_now",
    "lock_state",
    "read_state",
    "task_status",
]

type TaskStatus = Literal["untouched", "attempted", "solved"]


def task_status(state: db.TaskState | None) -> TaskStatus:
    """`solved` after a first `OK`, `attempted` after any submission or answer."""
    if state is None:
        return "untouched"
    if state.solved_at is not None:
        return "solved"
    return "attempted" if state.attempts > 0 else "untouched"


def can_rate(state: db.TaskState | None) -> bool:
    """A task can be rated once the user has worked on it: after an attempt, or after
    viewing the solution (a task given up on is the most useful one to hear about)."""
    return state is not None and (state.attempts > 0 or state.solution_viewed_at is not None)


async def read_state(session: AsyncSession, task_id: int) -> db.TaskState | None:
    return await session.scalar(
        select(db.TaskState)
        .where(db.TaskState.task_id == task_id)
        .execution_options(populate_existing=True)
    )


async def lock_state(session: AsyncSession, task_id: int) -> db.TaskState:
    """The task's state row, created if missing and locked until the end of the transaction.
    Every change of a state goes through this lock, so attempts are numbered without gaps
    or duplicates."""
    await session.execute(
        insert(db.TaskState)
        .values(task_id=task_id)
        .on_conflict_do_nothing(index_elements=[db.TaskState.task_id])
    )
    state = await session.scalar(
        select(db.TaskState)
        .where(db.TaskState.task_id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert state is not None
    return state


@dataclass(frozen=True)
class OutcomeChange:
    first_solve: bool
    """This submission solved the task for the first time."""
    best: bool
    """This submission became `best_submission_id`."""
    reviewed: tuple[Change, ...] = field(default=())
    """What it did to the review schedule of the task's concepts."""


async def apply_outcome(
    session: AsyncSession,
    state: db.TaskState,
    submission: db.Submission,
    finished_at: datetime,
    *,
    zone: Zone = None,
) -> OutcomeChange:
    """Update a locked `state` for a finished `submission` (a `submit` or an `answer`), and
    the review schedule of the task's concepts (`clern.services.review.record_attempt`;
    `zone` gives the study day, None the system's local zone).

    - the first `OK` sets `solved_at` and `solved_attempt` (should an earlier attempt finish
      `OK` later, `solved_attempt` moves to it);
    - `best_submission_id` is the `OK` submission with the fewest instructions; a submission
      without a count never replaces one, and among equals the earlier one stays.

    Both the web process (answers) and the runner (code) come through here, with the task's
    state locked: concept rows are locked after it, in a fixed order.
    """
    solved_at = state.solved_at
    first_solve, best = await _solve(session, state, submission, finished_at)
    reviewed = await record_attempt(
        session,
        submission,
        solved_at=solved_at,
        first_solve=first_solve,
        finished_at=finished_at,
        zone=zone,
    )
    return OutcomeChange(first_solve=first_solve, best=best, reviewed=tuple(reviewed))


async def _solve(
    session: AsyncSession, state: db.TaskState, submission: db.Submission, finished_at: datetime
) -> tuple[bool, bool]:
    """Whether `submission` solved the task first and became the best submission."""
    if submission.verdict != Verdict.OK:
        return False, False

    first_solve = state.solved_at is None
    if state.solved_at is None or finished_at < state.solved_at:
        state.solved_at = finished_at
    if submission.attempt is not None and (
        state.solved_attempt is None or submission.attempt < state.solved_attempt
    ):
        state.solved_attempt = submission.attempt

    best = False
    if state.best_submission_id is None:
        best = True
    elif submission.instructions is not None:
        current = await session.scalar(
            select(db.Submission.instructions).where(db.Submission.id == state.best_submission_id)
        )
        best = current is None or submission.instructions < current
    if best:
        state.best_submission_id = submission.id
    return first_solve, best
