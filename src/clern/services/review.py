"""Spaced repetition, the database side: evidence from finished attempts into
`concept_reviews`, today's review queue, and whether a task is on review. The rules are in
`clern.services.leitner`; days are study days (`clern.services.days`).

`record_attempt` runs inside the transaction that stores an attempt's outcome, after the
task's state is locked; it locks concept rows one by one in the order of their labels, so
two attempts finishing at once on tasks that share a concept wait for each other instead of
losing an update or deadlocking. Nothing in the schedule is backfilled from attempts made
before it existed.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any, Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, and_, exists, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from clern.db import models as db
from clern.judge.verdicts import Verdict
from clern.services import leitner
from clern.services.clock import database_now
from clern.services.days import Zone, study_day
from clern.services.events import EventKind, record
from clern.services.leitner import RECENT, Action, Candidate, Change, DueConcept, Schedule

ATTEMPT_KINDS: Final = ("submit", "answer")
HELP_EVENTS: Final = (EventKind.HINT_REVEALED.value, EventKind.SOLUTION_VIEWED.value)
UPCOMING_DAYS: Final = 7
"""`ReviewQueue.week` looks this many days ahead."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReviewItem(_Model):
    """A task to re-solve today. No concept labels: what is reviewed is the task."""

    task_id: int
    title: str
    type: str
    difficulty: int
    course_id: int
    course_title: str
    lesson_id: int
    lesson_number: int
    """1-based, among the course's lessons in order."""
    lesson_title: str
    topics: int
    """How many due concepts the task covers."""
    stage: int
    """The lowest box among those concepts: the step of the ladder the task is asked at."""
    last_attempt_on: date | None
    """The study day of the task's latest judged attempt."""


class DueDay(_Model):
    day: date
    topics: int
    """Concepts that fall due on the day."""


class ReviewQueue(_Model):
    today: date
    """The current study day."""
    items: list[ReviewItem]
    """Today's tasks, the most overdue concept first."""
    due: int
    """Concepts due today, offered or not."""
    waiting: int
    """Due concepts not offered now: every task that carries them was attempted in the
    last hours, so an attempt would not count."""
    available_at: datetime | None
    """When the first of `waiting` can be offered again."""
    next_due_on: date | None
    """The nearest study day after today with a concept due."""
    tomorrow: int
    """Concepts that fall due tomorrow."""
    week: int
    """Concepts that fall due in the next `UPCOMING_DAYS` days, tomorrow included."""
    scheduled: int
    """Concepts in the schedule."""
    upcoming: list[DueDay]
    """Every study day after today with a concept due, in order."""


class TaskReview(_Model):
    on_review: bool
    """The task is solved, open for work, carries a concept due today and has no judged
    attempt in the last hours: solving it again now counts as a review."""
    today: date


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


def _listed() -> list[ColumnElement[bool]]:
    """Conditions for a task to appear in lists (as in `clern.services.catalog`)."""
    return [
        db.Task.archived_at.is_(None),
        db.Lesson.archived_at.is_(None),
        db.Task.current_version_id.is_not(None),
    ]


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


# --------------------------------------------------------------------------------------
# The queue
# --------------------------------------------------------------------------------------


def _last_attempt() -> Any:
    """The latest judged attempt on `db.Task`, as a correlated scalar subquery."""
    return (
        select(func.max(db.Submission.created_at))
        .where(db.Submission.task_id == db.Task.id, judged())
        .correlate(db.Task)
        .scalar_subquery()
    )


async def _candidates(session: AsyncSession, course_ids: set[int]) -> list[Candidate]:
    """Every listed, solved task of the courses, with its latest judged attempt."""
    rows = await session.execute(
        select(db.Task.id, db.Lesson.course_id, db.Task.concepts, _last_attempt())
        .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
        .join(db.TaskState, db.TaskState.task_id == db.Task.id)
        .where(db.Lesson.course_id.in_(course_ids), db.TaskState.solved_at.is_not(None), *_listed())
    )
    return [
        Candidate(task_id, course_id, frozenset(str(c) for c in concepts), last)
        for task_id, course_id, concepts, last in rows
    ]


async def _items(
    session: AsyncSession,
    planned: Sequence[leitner.Planned],
    *,
    boxes: Mapping[tuple[int, str], int],
    attempted: Mapping[int, datetime | None],
    zone: Zone,
) -> list[ReviewItem]:
    """The planned tasks as the queue shows them. `boxes` holds the box of every due
    concept by course and label, `attempted` the latest judged attempt of every candidate."""
    if not planned:
        return []
    ids = [item.task_id for item in planned]
    rows = await session.execute(
        select(db.Task, db.Lesson, db.Course)
        .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
        .join(db.Course, db.Course.id == db.Lesson.course_id)
        .where(db.Task.id.in_(ids))
    )
    found = {task.id: (task, lesson, course) for task, lesson, course in rows}
    numbers: dict[int, int] = {}
    lessons = await session.execute(
        select(db.Lesson.id, db.Lesson.course_id)
        .where(
            db.Lesson.course_id.in_({course.id for _, _, course in found.values()}),
            db.Lesson.archived_at.is_(None),
        )
        .order_by(db.Lesson.course_id, db.Lesson.position, db.Lesson.id)
    )
    counters: dict[int, int] = {}
    for lesson_id, course_id in lessons:
        counters[course_id] = counters.get(course_id, 0) + 1
        numbers[lesson_id] = counters[course_id]
    items = []
    for entry in planned:
        task, lesson, course = found[entry.task_id]
        last = attempted.get(task.id)
        items.append(
            ReviewItem(
                task_id=task.id,
                title=task.title,
                type=task.type,
                difficulty=task.difficulty,
                course_id=course.id,
                course_title=course.title,
                lesson_id=lesson.id,
                lesson_number=numbers.get(lesson.id, 0),
                lesson_title=lesson.title,
                topics=len(entry.concepts),
                stage=min(boxes[course.id, concept] for concept in entry.concepts),
                last_attempt_on=study_day(last, zone) if last is not None else None,
            )
        )
    return items


async def read_queue(session: AsyncSession, *, zone: Zone) -> ReviewQueue:
    """Today's review queue, in the session's current transaction."""
    now = await database_now(session)
    today = study_day(now, zone)
    rows = (await session.scalars(select(db.ConceptReview))).all()
    due = [
        DueConcept(row.course_id, row.concept, row.box, row.due_on)
        for row in rows
        if row.due_on <= today
    ]
    plan = leitner.Plan()
    candidates: list[Candidate] = []
    if due:
        candidates = await _candidates(session, {item.course_id for item in due})
        plan = leitner.plan_queue(due, candidates, now)
    later = sorted(row.due_on for row in rows if row.due_on > today)
    items = await _items(
        session,
        plan.items,
        boxes={(item.course_id, item.concept): item.box for item in due},
        attempted={item.task_id: item.last_attempt_at for item in candidates},
        zone=zone,
    )
    return ReviewQueue(
        today=today,
        items=items,
        due=len(due),
        waiting=len(plan.waiting),
        available_at=plan.available_at,
        next_due_on=later[0] if later else None,
        tomorrow=sum(day == today + timedelta(days=1) for day in later),
        week=sum(day <= today + timedelta(days=UPCOMING_DAYS) for day in later),
        scheduled=len(rows),
        upcoming=[DueDay(day=day, topics=topics) for day, topics in Counter(later).items()],
    )


async def review_queue(session: AsyncSession, *, zone: Zone) -> ReviewQueue:
    """Today's review queue (`leitner.plan_queue`)."""
    async with session.begin():
        return await read_queue(session, zone=zone)


async def task_review(session: AsyncSession, task_id: int, *, zone: Zone) -> TaskReview:
    """Whether solving the task now counts as a review (see `TaskReview.on_review`)."""
    async with session.begin():
        now = await database_now(session)
        today = study_day(now, zone)
        found = (
            await session.execute(
                select(db.Task.concepts, db.Lesson.course_id, db.TaskState.solved_at)
                .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
                .outerjoin(db.TaskState, db.TaskState.task_id == db.Task.id)
                .where(db.Task.id == task_id, *_listed())
            )
        ).first()
        if found is None or found.solved_at is None or not found.concepts:
            return TaskReview(on_review=False, today=today)
        due = await session.scalar(
            select(
                exists().where(
                    db.ConceptReview.course_id == found.course_id,
                    db.ConceptReview.concept.in_([str(c) for c in found.concepts]),
                    db.ConceptReview.due_on <= today,
                )
            )
        )
        recent = await session.scalar(
            select(
                exists().where(
                    db.Submission.task_id == task_id,
                    judged(),
                    db.Submission.created_at >= now - RECENT,
                )
            )
        )
        return TaskReview(on_review=bool(due) and not recent, today=today)
