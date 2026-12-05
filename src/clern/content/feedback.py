"""What the learner's work says about a course: for whoever writes its next lessons.

For every listed task of the course (archived lessons and tasks are left out, like in the
interface): the learner's rating and comment, whether and on which attempt the task was
solved, the verdicts of the attempts, hints opened, whether the solution was viewed, and
the time from first opening the task to solving it. Each lesson adds whether it is closed
(`clern.services.progress`) and how its ratings add up.

The course is named by its directory or by its id. A directory is read for nothing but
the id (`course.yaml`'s `id`, else the directory name), so the report works while the
content on disk is half written; everything else comes from the database.
"""

import json
import unicodedata
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from clern.db import models as db
from clern.services.progress import lesson_closed, tasks_to_close
from clern.tasks.loader import COURSE_FILE, DIR_NAME_RE, LESSON_FILE, LESSONS_DIR
from clern.tasks.yamlfile import parse_yaml

ATTEMPT_KINDS: Final = ("submit", "answer")


class FeedbackError(Exception):
    """The report cannot be made; the message says why and what to do."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RatingFeedback(_Model):
    difficulty: str | None
    """`easy`, `normal` or `hard`."""
    usefulness: str | None
    """`low`, `normal` or `high`."""
    comment: str | None
    version: int
    """The task version the rating was last given for."""
    rated_at: datetime


class TaskFeedback(_Model):
    position: int
    id: str
    title: str
    type: str
    difficulty: int
    """As written in the task (1–5)."""
    version: int
    """The current version."""
    opened: bool
    attempts: int
    """`submit` and `answer` submissions; runs on one's own input are not attempts."""
    solved: bool
    solved_attempt: int | None
    """The attempt that first got `OK`."""
    verdicts: list[str]
    """Of every attempt in order; a status (`queued`, `running`, `error`) while there is no
    verdict."""
    runs: int
    """Runs on one's own input (code tasks)."""
    hints_revealed: int
    hints_total: int
    solution_viewed: bool
    solution_before_solving: bool
    """The solution was viewed and the task was not solved before that."""
    minutes_to_solve: float | None
    """From first opening the task to solving it."""
    rating: RatingFeedback | None


class LessonFeedback(_Model):
    position: int
    id: str
    title: str
    tasks_total: int
    solved: int
    required: int
    """Solved tasks that close the lesson."""
    closed: bool
    felt_difficulty: dict[str, int]
    """How many tasks were rated `easy`, `normal`, `hard`."""
    felt_usefulness: dict[str, int]
    """How many tasks were rated `low`, `normal`, `high`."""
    comments: int
    tasks: list[TaskFeedback]


class CourseFeedback(_Model):
    id: str
    title: str
    lessons: list[LessonFeedback]


# --------------------------------------------------------------------------------------
# Naming the course and the lesson
# --------------------------------------------------------------------------------------


def _yaml_id(path: Path) -> str | None:
    """The `id` of a YAML mapping file, if it has a readable one."""
    try:
        document, _ = parse_yaml(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    if document is None or not isinstance(document.data, dict):
        return None
    value = document.data.get("id")
    return value if isinstance(value, str) and value else None


def course_id(given: str) -> tuple[str, Path | None]:
    """The course id for `given`, a course directory or an id, and the directory if any."""
    path = Path(given)
    if path.is_dir():
        return _yaml_id(path / COURSE_FILE) or path.resolve().name, path
    return given, None


def lesson_ids(given: str, course_dir: Path | None) -> set[str]:
    """The ids `given` may mean: itself, the id in a lesson directory's name
    (`04-arrays` -> `arrays`), and the id in that directory's `lesson.yaml`."""
    ids = {given}
    if match := DIR_NAME_RE.fullmatch(given):
        ids.add(match[2])
    if course_dir is not None:
        lesson_dir = course_dir / LESSONS_DIR / given
        if lesson_dir.is_dir() and (written := _yaml_id(lesson_dir / LESSON_FILE)):
            ids.add(written)
    return ids


# --------------------------------------------------------------------------------------
# Reading the database
# --------------------------------------------------------------------------------------


def _minutes(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    return round((end - start).total_seconds() / 60, 1)


async def collect(
    session_factory: async_sessionmaker[AsyncSession],
    course: str,
    *,
    lesson: str | None = None,
    course_dir: Path | None = None,
) -> CourseFeedback:
    """The report for the course with id `course`; with `lesson`, for that lesson only
    (an id, a directory name or a position). `FeedbackError` when the course was never
    imported or has no such lesson."""
    async with session_factory() as session, session.begin():
        course_row = await session.scalar(select(db.Course).where(db.Course.slug == course))
        if course_row is None:
            raise FeedbackError(
                f"course {course!r} is not in the database: it was never imported"
                " (uv run python -m clern.content import COURSE_DIR)"
            )
        lessons = list(
            (
                await session.scalars(
                    select(db.Lesson)
                    .where(db.Lesson.course_id == course_row.id, db.Lesson.archived_at.is_(None))
                    .order_by(db.Lesson.position, db.Lesson.id)
                )
            ).all()
        )
        numbers = {row.id: number for number, row in enumerate(lessons, start=1)}
        if lesson is not None:
            wanted = lesson_ids(lesson, course_dir)
            chosen = [
                row
                for row in lessons
                # isdecimal, not isdigit: int() refuses digits such as a superscript two.
                if row.slug in wanted or (lesson.isdecimal() and numbers[row.id] == int(lesson))
            ]
            if not chosen:
                known = ", ".join(row.slug for row in lessons) or "none"
                raise FeedbackError(
                    f"course {course!r} has no lesson {lesson!r} (lessons: {known})"
                )
            lessons = chosen[:1]

        rated = aliased(db.TaskVersion)
        hints = func.coalesce(func.jsonb_array_length(db.TaskVersion.spec["hints"]), 0)
        task_rows = (
            await session.execute(
                select(db.Task, db.TaskVersion.version, hints, db.TaskState, db.TaskRating)
                .add_columns(rated.version)
                .join(db.TaskVersion, db.TaskVersion.id == db.Task.current_version_id)
                .outerjoin(db.TaskState, db.TaskState.task_id == db.Task.id)
                .outerjoin(db.TaskRating, db.TaskRating.task_id == db.Task.id)
                .outerjoin(rated, rated.id == db.TaskRating.task_version_id)
                .where(
                    db.Task.lesson_id.in_([row.id for row in lessons]),
                    db.Task.archived_at.is_(None),
                )
                .order_by(db.Task.position, db.Task.id)
            )
        ).all()
        submissions = (
            await session.execute(
                select(
                    db.Submission.task_id,
                    db.Submission.kind,
                    db.Submission.status,
                    db.Submission.verdict,
                )
                .where(db.Submission.task_id.in_([row[0].id for row in task_rows]))
                .order_by(db.Submission.task_id, db.Submission.attempt, db.Submission.id)
            )
        ).all()

    verdicts: dict[int, list[str]] = {}
    runs: Counter[int] = Counter()
    for task_id, kind, status, verdict in submissions:
        if kind in ATTEMPT_KINDS:
            verdicts.setdefault(task_id, []).append(verdict or status)
        else:
            runs[task_id] += 1

    by_lesson: dict[int, list[TaskFeedback]] = {}
    for task, version, hints_total, state, rating, rated_version in task_rows:
        by_lesson.setdefault(task.lesson_id, []).append(
            _task(task, version, hints_total, state, rating, rated_version, verdicts, runs)
        )
    return CourseFeedback(
        id=course_row.slug,
        title=course_row.title,
        lessons=[_lesson(row, numbers[row.id], by_lesson.get(row.id, [])) for row in lessons],
    )


def _task(
    task: db.Task,
    version: int,
    hints_total: int,
    state: db.TaskState | None,
    rating: db.TaskRating | None,
    rated_version: int | None,
    verdicts: dict[int, list[str]],
    runs: Counter[int],
) -> TaskFeedback:
    solved_at = state.solved_at if state is not None else None
    viewed_at = state.solution_viewed_at if state is not None else None
    return TaskFeedback(
        position=task.position,
        id=task.slug,
        title=task.title,
        type=task.type,
        difficulty=task.difficulty,
        version=version,
        opened=state is not None and state.first_opened_at is not None,
        attempts=state.attempts if state is not None else 0,
        solved=solved_at is not None,
        solved_attempt=state.solved_attempt if state is not None else None,
        verdicts=verdicts.get(task.id, []),
        runs=runs[task.id],
        hints_revealed=min(state.hints_revealed if state is not None else 0, hints_total),
        hints_total=hints_total,
        solution_viewed=viewed_at is not None,
        solution_before_solving=viewed_at is not None
        and (solved_at is None or viewed_at < solved_at),
        minutes_to_solve=_minutes(state.first_opened_at if state else None, solved_at),
        rating=RatingFeedback(
            difficulty=rating.difficulty,
            usefulness=rating.usefulness,
            comment=rating.comment,
            version=rated_version if rated_version is not None else version,
            rated_at=rating.updated_at,
        )
        if rating is not None
        else None,
    )


def _lesson(row: db.Lesson, number: int, tasks: list[TaskFeedback]) -> LessonFeedback:
    solved = sum(task.solved for task in tasks)
    ratings = [task.rating for task in tasks if task.rating is not None]
    return LessonFeedback(
        position=number,
        id=row.slug,
        title=row.title,
        tasks_total=len(tasks),
        solved=solved,
        required=tasks_to_close(len(tasks)),
        closed=lesson_closed(solved, len(tasks)),
        felt_difficulty=_tally([r.difficulty for r in ratings], db.RATING_DIFFICULTIES),
        felt_usefulness=_tally([r.usefulness for r in ratings], db.RATING_USEFULNESS),
        comments=sum(r.comment is not None for r in ratings),
        tasks=tasks,
    )


def _tally(values: Sequence[str | None], scale: Sequence[str]) -> dict[str, int]:
    counts = Counter(value for value in values if value is not None)
    return {value: counts[value] for value in scale}


# --------------------------------------------------------------------------------------
# Text
# --------------------------------------------------------------------------------------

COLUMNS: Final = (
    "#",
    "task",
    "type",
    "diff",
    "solved",
    "att",
    "verdicts",
    "hints",
    "sol",
    "time",
    "felt",
    "useful",
)


def squeeze(verdicts: Sequence[str]) -> str:
    """`WA WA WA OK` -> `WA*3 OK`."""
    parts = []
    for verdict, group in groupby(verdicts):
        times = len(list(group))
        parts.append(f"{verdict}*{times}" if times > 1 else verdict)
    return " ".join(parts) or "-"


def _escaped(char: str) -> str:
    return f"\\u{ord(char):04x}"


def terminal_safe(text: str) -> str:
    """`text` with control and format characters (escape sequences, bidi overrides) shown
    as `\\uXXXX`: a comment is typed in the browser and printed to a terminal."""
    return "".join(
        _escaped(char) if unicodedata.category(char) in ("Cc", "Cf") else char for char in text
    )


def render_json(report: CourseFeedback) -> str:
    """The report as JSON; control and format characters beyond ASCII are escaped too
    (`json` escapes only those below U+0020)."""
    text = json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2)
    return (
        "".join(
            _escaped(char)
            if ord(char) > 0x7E and unicodedata.category(char) in ("Cc", "Cf")
            else char
            for char in text
        )
        + "\n"
    )


def duration(minutes: float | None) -> str:
    if minutes is None:
        return "-"
    if minutes < 1:
        return "<1m"
    if minutes < 60:
        return f"{minutes:.0f}m"
    if minutes < 48 * 60:
        hours, rest = divmod(round(minutes), 60)
        return f"{hours}h{rest:02d}m"
    return f"{minutes / (24 * 60):.0f}d"


def _row(task: TaskFeedback) -> list[str]:
    solution = "-"
    if task.solution_viewed:
        solution = "before" if task.solution_before_solving else "after"
    rating = task.rating
    return [
        str(task.position),
        task.id,
        task.type,
        str(task.difficulty),
        f"#{task.solved_attempt}" if task.solved and task.solved_attempt else "no",
        str(task.attempts),
        squeeze(task.verdicts),
        f"{task.hints_revealed}/{task.hints_total}",
        solution,
        duration(task.minutes_to_solve),
        (rating.difficulty if rating else None) or "-",
        (rating.usefulness if rating else None) or "-",
    ]


def _table(rows: list[list[str]], indent: str) -> list[str]:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return [
        indent
        + "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def _tally_text(tally: dict[str, int]) -> str:
    return ", ".join(f"{value} {count}" for value, count in tally.items() if count) or "-"


def render_text(report: CourseFeedback) -> str:
    tasks = sum(len(lesson.tasks) for lesson in report.lessons)
    rated = sum(task.rating is not None for lesson in report.lessons for task in lesson.tasks)
    lines = [
        f"{report.id}: {report.title}",
        f"{len(report.lessons)} lesson(s), {tasks} task(s), {rated} rated",
    ]
    for lesson in report.lessons:
        state = "closed" if lesson.closed else f"open, {lesson.required} needed to close"
        lines += [
            "",
            f"{lesson.position}. {lesson.id}: {lesson.title}",
            f"   solved {lesson.solved}/{lesson.tasks_total} ({state});"
            f" felt: {_tally_text(lesson.felt_difficulty)};"
            f" useful: {_tally_text(lesson.felt_usefulness)};"
            f" comments: {lesson.comments}",
        ]
        if not lesson.tasks:
            lines.append("   no tasks")
            continue
        widths_from = [list(COLUMNS), *(_row(task) for task in lesson.tasks)]
        table = _table(widths_from, "   ")
        lines.append(table[0])
        for task, line in zip(lesson.tasks, table[1:], strict=True):
            lines.append(line)
            rating = task.rating
            if rating is not None and rating.version != task.version:
                lines.append(f"      rated version {rating.version}, now version {task.version}")
            if rating is not None and rating.comment is not None:
                first, *rest = [terminal_safe(part) for part in rating.comment.split("\n")]
                lines.append(f"      comment: {first}")
                lines.extend(f"               {line}" for line in rest)
    lines += [
        "",
        "diff: difficulty as written (1-5); solved: on which attempt; att: attempts;",
        "hints: opened/total; sol: solution viewed before or after solving;",
        "time: from first opening to solving; felt, useful: the learner's rating",
    ]
    return "\n".join(lines) + "\n"
