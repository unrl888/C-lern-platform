"""Statistics of one course: what the learner has solved, how, when, and which topics hold
up. One view model (`CourseStats`) for the statistics page.

Counting rules:

- An *attempt* is a finished `submit` or `answer`. Runs and platform failures are not
  attempts. The verdict counts take every attempt, compile errors included.
- A *judged attempt* (`clern.services.review.judged`) is an attempt whose verdict is not
  `CE`: a compile error is no attempt at solving. Everything else here counts judged
  attempts only: activity, study days, first tries, attempts until solved, the latest
  attempts.
- A task is solved *on the first try* when its first judged attempt is `OK`, help or no
  help. Shares are over solved tasks.
- Totals (tasks, lessons, topics, types) count what the course lists now: archived lessons
  and tasks are left out, as on the course page. What the learner did with a task archived
  since (activity, verdicts, latest attempts) still counts.
- Days are study days (`clern.services.days`) in the learner's zone.

The pure `build_*` functions take plain rows, so the arithmetic is tested without a
database; `course_stats` loads the rows.
"""

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from clern.db import models as db
from clern.judge.verdicts import Verdict
from clern.services.clock import database_now
from clern.services.days import Zone, streak, study_day
from clern.services.errors import NotFound
from clern.services.progress import lesson_closed
from clern.services.review import ATTEMPT_KINDS, judged, read_queue

ACTIVITY_DAYS: Final = 26 * 7
"""The activity charts cover this many study days, today included."""
RECENT_ATTEMPTS: Final = 15
"""Judged attempts listed under "latest"."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CourseChoice(_Model):
    id: int
    title: str


class Tiles(_Model):
    solved: int
    tasks: int
    lessons_closed: int
    lessons: int
    """Lessons with tasks: a lesson without tasks can never be closed."""
    first_try: int
    """Solved tasks solved on the first judged attempt."""
    study_days: int
    """Study days with at least one judged attempt."""
    streak: int
    """Consecutive study days with a judged attempt, up to today (or yesterday)."""
    review_due: int
    """Tasks of the course in today's review queue."""


class ActivityDay(_Model):
    day: date
    ok: int
    """Judged attempts with `OK` on the day."""
    not_ok: int
    """Other judged attempts on the day."""


class VerdictCount(_Model):
    verdict: str
    count: int


class LessonStats(_Model):
    id: int
    number: int
    """1-based, among the course's lessons in order."""
    title: str
    solved: int
    total: int
    closed: bool
    first_try: int
    attempts_to_solve: float | None
    """Judged attempts up to and including the first `OK`, averaged over solved tasks."""
    hints: int
    """Hints opened, over all tasks of the lesson."""
    solutions: int
    """Tasks whose reference solution was opened before the task was solved (or while it
    is still unsolved)."""
    felt_easy: int
    felt_normal: int
    felt_hard: int
    """Ratings of the lesson's tasks by how hard they felt."""


class TopicStats(_Model):
    concept: str
    solved: int
    total: int
    first_try: int
    box: int | None
    """The topic's review box (1-5); None while it is not in the schedule."""
    due_on: date | None
    lapses: int


class TypeStats(_Model):
    type: str
    solved: int
    total: int
    first_try: int


class RecentAttempt(_Model):
    submission_id: int
    attempt: int
    kind: str
    task_id: int
    task_title: str
    verdict: str
    created_at: datetime


class CourseStats(_Model):
    today: date
    course: CourseChoice | None
    """The course shown; None when there are no courses."""
    courses: list[CourseChoice]
    attempted: bool
    """Any attempt in the course at all; without one there is nothing to show."""
    started_on: date | None
    """The study day of the course's first judged attempt."""
    tiles: Tiles
    activity: list[ActivityDay]
    """`ACTIVITY_DAYS` study days, oldest first, ending today; days without attempts too."""
    verdicts: list[VerdictCount]
    """Every verdict of the course's attempts, most frequent first."""
    lessons: list[LessonStats]
    topics: list[TopicStats]
    """Weakest first: more lapses, then a lower share solved on the first try. Topics not
    yet solved anywhere come last."""
    types: list[TypeStats]
    """Task types of the course, most tasks first."""
    recent: list[RecentAttempt]
    """The latest `RECENT_ATTEMPTS` judged attempts, newest first."""


class StudyWeek(_Model):
    """The current week over every course: what the menu shows on each page."""

    today: date
    days: list[ActivityDay]
    """The seven days of the current week, Monday first; those still ahead are empty."""
    streak: int
    """Consecutive study days with a judged attempt, up to today (or yesterday)."""


# --------------------------------------------------------------------------------------
# Rows
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRow:
    """A task the course lists, with where the learner stands on it."""

    id: int
    lesson_id: int
    type: str
    concepts: tuple[str, ...]
    solved_at: datetime | None
    hints: int
    solution_viewed_at: datetime | None
    felt: str | None


@dataclass(frozen=True)
class AttemptRow:
    """A finished `submit` or `answer` of the course, archived tasks included."""

    id: int
    task_id: int
    task_title: str
    attempt: int
    kind: str
    verdict: str
    created_at: datetime

    @property
    def judged(self) -> bool:
        return self.verdict != Verdict.CE


@dataclass(frozen=True)
class LessonRow:
    id: int
    title: str


@dataclass(frozen=True)
class ScheduleRow:
    concept: str
    box: int
    due_on: date
    lapses: int


@dataclass(frozen=True)
class Solving:
    """How a task went, from its judged attempts in order."""

    first_try: bool
    attempts_to_solve: int | None
    """Judged attempts up to and including the first `OK`; None without one."""


def solving(attempts: Sequence[AttemptRow]) -> dict[int, Solving]:
    """By task id, from attempts in the order they were made."""
    verdicts: dict[int, list[str]] = {}
    for row in attempts:
        if row.judged:
            verdicts.setdefault(row.task_id, []).append(row.verdict)
    found = {}
    for task_id, given in verdicts.items():
        ok = given.index(Verdict.OK) + 1 if Verdict.OK in given else None
        found[task_id] = Solving(first_try=given[0] == Verdict.OK, attempts_to_solve=ok)
    return found


# --------------------------------------------------------------------------------------
# The arithmetic
# --------------------------------------------------------------------------------------


def build_activity(
    attempts: Iterable[AttemptRow], today: date, zone: Zone, days: int = ACTIVITY_DAYS
) -> list[ActivityDay]:
    first = today - timedelta(days=days - 1)
    ok: Counter[date] = Counter()
    not_ok: Counter[date] = Counter()
    for row in attempts:
        if not row.judged:
            continue
        day = study_day(row.created_at, zone)
        if first <= day <= today:
            (ok if row.verdict == Verdict.OK else not_ok)[day] += 1
    return [
        ActivityDay(day=day, ok=ok[day], not_ok=not_ok[day])
        for day in (first + timedelta(days=offset) for offset in range(days))
    ]


def build_week(attempts: Iterable[tuple[datetime, str]], today: date, zone: Zone) -> StudyWeek:
    """From judged attempts, each the moment it was made and its verdict."""
    monday = today - timedelta(days=today.weekday())
    ok: Counter[date] = Counter()
    not_ok: Counter[date] = Counter()
    for moment, verdict in attempts:
        (ok if verdict == Verdict.OK else not_ok)[study_day(moment, zone)] += 1
    return StudyWeek(
        today=today,
        days=[
            ActivityDay(day=day, ok=ok[day], not_ok=not_ok[day])
            for day in (monday + timedelta(days=offset) for offset in range(7))
        ],
        streak=streak(ok.keys() | not_ok.keys(), today),
    )


def build_verdicts(attempts: Iterable[AttemptRow]) -> list[VerdictCount]:
    counts = Counter(row.verdict for row in attempts)
    order = list(Verdict)
    return [
        VerdictCount(verdict=verdict, count=count)
        for verdict, count in sorted(
            counts.items(),
            key=lambda item: (
                -item[1],
                order.index(Verdict(item[0])) if item[0] in Verdict else len(order),
                item[0],
            ),
        )
    ]


def _solved_before(task: TaskRow) -> bool:
    """The reference solution was opened while the task was unsolved."""
    if task.solution_viewed_at is None:
        return False
    return task.solved_at is None or task.solution_viewed_at < task.solved_at


def build_lessons(
    lessons: Sequence[LessonRow], tasks: Sequence[TaskRow], solved: dict[int, Solving]
) -> list[LessonStats]:
    by_lesson: dict[int, list[TaskRow]] = {}
    for task in tasks:
        by_lesson.setdefault(task.lesson_id, []).append(task)
    found = []
    for number, lesson in enumerate(lessons, start=1):
        own = by_lesson.get(lesson.id, [])
        done = [task for task in own if task.solved_at is not None]
        counts = [
            count
            for task in done
            if task.id in solved and (count := solved[task.id].attempts_to_solve) is not None
        ]
        felt = Counter(task.felt for task in own)
        found.append(
            LessonStats(
                id=lesson.id,
                number=number,
                title=lesson.title,
                solved=len(done),
                total=len(own),
                closed=lesson_closed(len(done), len(own)),
                first_try=_first_tries(done, solved),
                attempts_to_solve=sum(counts) / len(counts) if counts else None,
                hints=sum(task.hints for task in own),
                solutions=sum(_solved_before(task) for task in own),
                felt_easy=felt["easy"],
                felt_normal=felt["normal"],
                felt_hard=felt["hard"],
            )
        )
    return found


def _first_tries(done: Iterable[TaskRow], solved: dict[int, Solving]) -> int:
    return sum(task.id in solved and solved[task.id].first_try for task in done)


def _share(part: int, whole: int) -> float:
    return part / whole if whole else 0.0


def build_topics(
    tasks: Sequence[TaskRow], solved: dict[int, Solving], schedule: Sequence[ScheduleRow]
) -> list[TopicStats]:
    by_concept: dict[str, list[TaskRow]] = {}
    for task in tasks:
        for concept in dict.fromkeys(task.concepts):
            by_concept.setdefault(concept, []).append(task)
    rows = {row.concept: row for row in schedule}
    found = []
    for concept, own in by_concept.items():
        done = [task for task in own if task.solved_at is not None]
        row = rows.get(concept)
        found.append(
            TopicStats(
                concept=concept,
                solved=len(done),
                total=len(own),
                first_try=_first_tries(done, solved),
                box=row.box if row is not None else None,
                due_on=row.due_on if row is not None else None,
                lapses=row.lapses if row is not None else 0,
            )
        )
    return sorted(
        found,
        key=lambda topic: (
            -topic.lapses,
            topic.solved == 0,
            _share(topic.first_try, topic.solved),
            topic.concept,
        ),
    )


def build_types(tasks: Sequence[TaskRow], solved: dict[int, Solving]) -> list[TypeStats]:
    by_type: dict[str, list[TaskRow]] = {}
    for task in tasks:
        by_type.setdefault(task.type, []).append(task)
    found = []
    for kind, own in by_type.items():
        done = [task for task in own if task.solved_at is not None]
        found.append(
            TypeStats(
                type=kind, solved=len(done), total=len(own), first_try=_first_tries(done, solved)
            )
        )
    return sorted(found, key=lambda item: (-item.total, item.type))


def build_recent(
    attempts: Sequence[AttemptRow], limit: int = RECENT_ATTEMPTS
) -> list[RecentAttempt]:
    judged = [row for row in attempts if row.judged]
    newest = sorted(judged, key=lambda row: (row.created_at, row.id), reverse=True)[:limit]
    return [
        RecentAttempt(
            submission_id=row.id,
            attempt=row.attempt,
            kind=row.kind,
            task_id=row.task_id,
            task_title=row.task_title,
            verdict=row.verdict,
            created_at=row.created_at,
        )
        for row in newest
    ]


def build_tiles(
    *,
    lessons: Sequence[LessonStats],
    tasks: Sequence[TaskRow],
    solved: dict[int, Solving],
    attempts: Iterable[AttemptRow],
    today: date,
    zone: Zone,
    review_due: int,
) -> Tiles:
    done = [task for task in tasks if task.solved_at is not None]
    days = {study_day(row.created_at, zone) for row in attempts if row.judged}
    with_tasks = [lesson for lesson in lessons if lesson.total]
    return Tiles(
        solved=len(done),
        tasks=len(tasks),
        lessons_closed=sum(lesson.closed for lesson in with_tasks),
        lessons=len(with_tasks),
        first_try=_first_tries(done, solved),
        study_days=len(days),
        streak=streak(days, today),
        review_due=review_due,
    )


# --------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------


async def _choose_course(
    session: AsyncSession, courses: Sequence[CourseChoice], requested: int | None
) -> CourseChoice | None:
    """The requested course; else the course of the latest attempt; else the first."""
    if requested is not None:
        for course in courses:
            if course.id == requested:
                return course
        raise NotFound("course", requested)
    latest = await session.scalar(
        select(db.Lesson.course_id)
        .select_from(db.Submission)
        .join(db.Task, db.Task.id == db.Submission.task_id)
        .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
        .where(db.Submission.kind.in_(ATTEMPT_KINDS))
        .order_by(db.Submission.created_at.desc(), db.Submission.id.desc())
        .limit(1)
    )
    for course in courses:
        if course.id == latest:
            return course
    return courses[0] if courses else None


async def _lessons(session: AsyncSession, course_id: int) -> list[LessonRow]:
    rows = await session.execute(
        select(db.Lesson.id, db.Lesson.title)
        .where(db.Lesson.course_id == course_id, db.Lesson.archived_at.is_(None))
        .order_by(db.Lesson.position, db.Lesson.id)
    )
    return [LessonRow(id=lesson_id, title=title) for lesson_id, title in rows]


async def _tasks(session: AsyncSession, course_id: int) -> list[TaskRow]:
    rows = await session.execute(
        select(
            db.Task.id,
            db.Task.lesson_id,
            db.Task.type,
            db.Task.concepts,
            db.TaskState.solved_at,
            db.TaskState.hints_revealed,
            db.TaskState.solution_viewed_at,
            db.TaskRating.difficulty,
        )
        .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
        .outerjoin(db.TaskState, db.TaskState.task_id == db.Task.id)
        .outerjoin(db.TaskRating, db.TaskRating.task_id == db.Task.id)
        .where(
            db.Lesson.course_id == course_id,
            db.Lesson.archived_at.is_(None),
            db.Task.archived_at.is_(None),
            db.Task.current_version_id.is_not(None),
        )
        .order_by(db.Lesson.position, db.Task.position, db.Task.id)
    )
    return [
        TaskRow(
            id=row.id,
            lesson_id=row.lesson_id,
            type=row.type,
            concepts=tuple(str(label) for label in row.concepts),
            solved_at=row.solved_at,
            hints=row.hints_revealed or 0,
            solution_viewed_at=row.solution_viewed_at,
            felt=row.difficulty,
        )
        for row in rows
    ]


async def _attempts(session: AsyncSession, course_id: int) -> list[AttemptRow]:
    rows = await session.execute(
        select(
            db.Submission.id,
            db.Submission.task_id,
            db.Task.title,
            db.Submission.attempt,
            db.Submission.kind,
            db.Submission.verdict,
            db.Submission.created_at,
        )
        .join(db.Task, db.Task.id == db.Submission.task_id)
        .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
        .where(
            db.Lesson.course_id == course_id,
            db.Submission.kind.in_(ATTEMPT_KINDS),
            db.Submission.status == "done",
            db.Submission.verdict.is_not(None),
        )
        .order_by(db.Submission.created_at, db.Submission.id)
    )
    return [
        AttemptRow(
            id=row.id,
            task_id=row.task_id,
            task_title=row.title,
            attempt=row.attempt or 0,
            kind=row.kind,
            verdict=str(row.verdict),
            created_at=row.created_at,
        )
        for row in rows
    ]


async def _schedule(session: AsyncSession, course_id: int) -> list[ScheduleRow]:
    rows = await session.scalars(
        select(db.ConceptReview).where(db.ConceptReview.course_id == course_id)
    )
    return [
        ScheduleRow(concept=row.concept, box=row.box, due_on=row.due_on, lapses=row.lapses)
        for row in rows
    ]


def _empty_tiles() -> Tiles:
    return Tiles(
        solved=0,
        tasks=0,
        lessons_closed=0,
        lessons=0,
        first_try=0,
        study_days=0,
        streak=0,
        review_due=0,
    )


async def course_stats(
    session: AsyncSession, course_id: int | None = None, *, zone: Zone
) -> CourseStats:
    """The statistics of `course_id` (`NotFound` if there is no such course); without one,
    of the course of the latest attempt, else of the first course."""
    async with session.begin():
        now = await database_now(session)
        today = study_day(now, zone)
        courses = [
            CourseChoice(id=row.id, title=row.title)
            for row in await session.execute(
                select(db.Course.id, db.Course.title).order_by(db.Course.id)
            )
        ]
        course = await _choose_course(session, courses, course_id)
        if course is None:
            return CourseStats(
                today=today,
                course=None,
                courses=[],
                attempted=False,
                started_on=None,
                tiles=_empty_tiles(),
                activity=[],
                verdicts=[],
                lessons=[],
                topics=[],
                types=[],
                recent=[],
            )
        lessons = await _lessons(session, course.id)
        tasks = await _tasks(session, course.id)
        attempts = await _attempts(session, course.id)
        schedule = await _schedule(session, course.id)
        queue = await read_queue(session, zone=zone)

    solved = solving(attempts)
    lesson_stats = build_lessons(lessons, tasks, solved)
    return CourseStats(
        today=today,
        course=course,
        courses=courses,
        attempted=bool(attempts),
        started_on=min(
            (study_day(row.created_at, zone) for row in attempts if row.judged), default=None
        ),
        tiles=build_tiles(
            lessons=lesson_stats,
            tasks=tasks,
            solved=solved,
            attempts=attempts,
            today=today,
            zone=zone,
            review_due=sum(item.course_id == course.id for item in queue.items),
        ),
        activity=build_activity(attempts, today, zone),
        verdicts=build_verdicts(attempts),
        lessons=lesson_stats,
        topics=build_topics(tasks, solved, schedule),
        types=build_types(tasks, solved),
        recent=build_recent(attempts),
    )


async def study_week(session: AsyncSession, *, zone: Zone) -> StudyWeek:
    """The current week of study days and the streak, over every course."""
    async with session.begin():
        today = study_day(await database_now(session), zone)
        rows = await session.execute(
            select(db.Submission.created_at, db.Submission.verdict).where(judged())
        )
        attempts = [(row.created_at, str(row.verdict)) for row in rows]
    return build_week(attempts, today, zone)
