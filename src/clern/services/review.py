"""Spaced repetition, the database side: evidence from finished attempts into
`concept_reviews`, and what an attempt did to the schedule. The rules are in
`clern.services.leitner`; days are study days (`clern.services.days`).

`record_attempt` runs inside the transaction that stores an attempt's outcome, after the
task's state is locked; it locks concept rows one by one in the order of their labels, so
two attempts finishing at once on tasks that share a concept wait for each other instead of
losing an update or deadlocking. Nothing in the schedule is backfilled from attempts made
before it existed.
"""

from datetime import date, datetime
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, exists, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from clern.db import models as db
from clern.judge.verdicts import Verdict
from clern.services import leitner
from clern.services.days import Zone, study_day
from clern.services.events import EventKind, record
from clern.services.leitner import RECENT, Action, Change, Schedule

ATTEMPT_KINDS: Final = ("submit", "answer")
HELP_EVENTS: Final = (EventKind.HINT_REVEALED.value, EventKind.SOLUTION_VIEWED.value)


# --------------------------------------------------------------------------------------
# Conditions
# --------------------------------------------------------------------------------------


def judged(submission: type[db.Submission] | Any = db.Submission) -> ColumnElement[bool]:
    """A judged attempt: a finished `submit` or `answer` whose verdict is not `CE`.
    `submission` may be an alias of `db.Submission`."""
    return and_(
        submission.kind.in_(ATTEMPT_KINDS),
        submission.status == "done",
        submission.verdict.is_not(None),
        submission.verdict != Verdict.CE.value,
    )


def is_judged(submission: db.Submission) -> bool:
    return (
        submission.kind in ATTEMPT_KINDS
        and submission.status == "done"
        and submission.verdict is not None
        and submission.verdict != Verdict.CE
    )


# --------------------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------------------


async def record_attempt(
    session: AsyncSession,
    submission: db.Submission,
    *,
    solved_at: datetime | None,
    first_solve: bool,
    finished_at: datetime,
    zone: Zone,
) -> list[Change]:
    """Apply what a finished `submission` says (`leitner.evidence`) to the concepts of its
    task, and write a `concept_reviewed` event for every change. `solved_at` is when the
    task was solved before this outcome was applied (None: not solved); `first_solve`
    whether this submission solved it first. Anything but a judged attempt changes nothing.
    """
    if not is_judged(submission):
        return []
    this = aliased(db.Submission)
    other = aliased(db.Submission)
    window_start = this.created_at - RECENT
    earlier = exists().where(
        other.task_id == this.task_id,
        judged(other),
        other.created_at >= window_start,
        tuple_(other.created_at, other.id) < tuple_(this.created_at, this.id),
    )
    helped = exists().where(
        db.Event.task_id == this.task_id,
        db.Event.kind.in_(HELP_EVENTS),
        db.Event.created_at >= window_start,
        db.Event.created_at < this.created_at,
    )
    found = (
        await session.execute(
            select(this.created_at, earlier, helped, db.Task.concepts, db.Lesson.course_id)
            .join(db.Task, db.Task.id == this.task_id)
            .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
            .where(this.id == submission.id)
        )
    ).one()
    created_at, was_earlier, was_helped, concepts, course_id = found
    given = leitner.evidence(
        fresh=not was_earlier,
        ok=submission.verdict == Verdict.OK,
        helped=bool(was_helped),
        solved_before=solved_at is not None and solved_at < created_at,
        first_solve=first_solve,
    )
    if given == leitner.Evidence.NONE:
        return []

    today = study_day(finished_at, zone)
    changes: list[Change] = []
    # One concept at a time, in a fixed order: the lock of a concept (its row, or the
    # unique key of a row being inserted) is always taken after those of the labels
    # before it, so concurrent attempts cannot wait for each other in a circle.
    for concept in sorted({str(label) for label in concepts}):
        change = await _apply(session, course_id, concept, given, today, finished_at)
        if change is None:
            continue
        changes.append(change)
        record(
            session,
            EventKind.CONCEPT_REVIEWED,
            {
                "course_id": course_id,
                "concept": concept,
                "action": change.action.value,
                "box_before": change.before.box if change.before is not None else None,
                "box_after": change.after.box,
                "due_on": change.after.due_on.isoformat(),
                "study_day": today.isoformat(),
            },
            task_id=submission.task_id,
            submission_id=submission.id,
        )
    return changes


async def _apply(
    session: AsyncSession,
    course_id: int,
    concept: str,
    given: leitner.Evidence,
    today: date,
    now: datetime,
) -> Change | None:
    if leitner.may_enter(given):
        entered = leitner.enter(today)
        inserted = await session.execute(
            insert(db.ConceptReview)
            .values(
                course_id=course_id,
                concept=concept,
                box=entered.box,
                due_on=entered.due_on,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[db.ConceptReview.course_id, db.ConceptReview.concept]
            )
            .returning(db.ConceptReview.concept)
        )
        if inserted.first() is not None:
            return Change(Action.ENTERED, None, entered)
    row = await session.scalar(
        select(db.ConceptReview)
        .where(db.ConceptReview.course_id == course_id, db.ConceptReview.concept == concept)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        return None
    change = leitner.transition(Schedule(row.box, row.due_on), given, today)
    if change is None:
        return None
    row.box = change.after.box
    row.due_on = change.after.due_on
    row.updated_at = now
    if change.action == Action.LAPSED:
        row.lapses += 1
    else:
        row.successes += 1
    return change


async def review_note(session: AsyncSession, submission_id: int) -> leitner.Note | None:
    """What the submission did to the review schedule, for the line under its result."""
    payloads = await session.scalars(
        select(db.Event.payload)
        .where(
            db.Event.submission_id == submission_id,
            db.Event.kind == EventKind.CONCEPT_REVIEWED.value,
        )
        .order_by(db.Event.id)
    )
    changes: list[tuple[Action, int]] = []
    for payload in payloads:
        try:
            action = Action(payload["action"])
            due_on = date.fromisoformat(payload["due_on"])
            day = date.fromisoformat(payload["study_day"])
        except (KeyError, TypeError, ValueError):
            continue
        changes.append((action, (due_on - day).days))
    return leitner.note(changes)
