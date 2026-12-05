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
database.
"""

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict

from clern.judge.verdicts import Verdict
from clern.services.days import Zone, streak, study_day
from clern.services.progress import lesson_closed

ACTIVITY_DAYS: Final = 12 * 7
"""The activity chart covers this many study days, today included."""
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
