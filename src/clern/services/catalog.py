"""Reading: courses, outlines, task views, submissions and history.

Every function runs in its own transaction on a session that is not in one already.
Archived lessons and tasks are left out of lists; an archived task stays reachable by id
while it has submissions, so that history keeps working. Which lessons are closed and which
one is current follows `clern.services.progress`.
"""

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from clern.content.stored import StoredTask, StoredTaskError, load_task_version
from clern.db import models as db
from clern.judge.verdicts import Verdict
from clern.log import get_logger
from clern.services.errors import Conflict, NotFound
from clern.services.events import EventKind, record
from clern.services.listen import CompletionWatcher
from clern.services.progress import current_lesson, lesson_closed, tasks_to_close
from clern.services.results import (
    SubmissionSummary,
    SubmissionView,
    build_submission_view,
    summary,
)
from clern.services.review import judged, review_note
from clern.services.state import TaskStatus, database_now, lock_state, read_state, task_status
from clern.services.views import RatingView, TaskView, build_rating_view, build_task_view

HISTORY_LIMIT: Final = 200
"""Most submissions returned by one `task_history` call."""
POLL_LISTENING_S: Final = 5.0
"""While waiting for a submission: re-read this often although notifications arrive."""
POLL_FALLBACK_S: Final = 1.0
"""... and this often when notifications are unavailable."""

log = get_logger(__name__)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CourseSummary(_Model):
    id: int
    slug: str
    title: str
    description: str | None
    std: str
    lessons: int
    tasks: int
    attempted: int
    """Tasks attempted but not solved."""
    solved: int
    lessons_closed: int
    """Lessons with at least `MASTERY_PERCENT` of their tasks solved."""
    current_lesson_id: int | None
    """The first lesson with tasks that is not closed; None when there is none."""


class TaskSummary(_Model):
    id: int
    slug: str
    position: int
    title: str
    type: str
    difficulty: int
    concepts: list[str]
    status: TaskStatus
    attempts: int
    solved_at: datetime | None
    first_try: bool
    """Solved, and no judged attempt before the one that solved it went wrong."""


class LessonOutline(_Model):
    id: int
    slug: str
    position: int
    title: str
    summary: str | None
    source_url: str | None
    tasks: list[TaskSummary]
    solved: int
    """Tasks of the lesson solved."""
    required: int
    """Solved tasks that close the lesson: `MASTERY_PERCENT` of its tasks, rounded up."""
    remaining: int
    """Solved tasks still missing to close the lesson; 0 once it is closed."""
    closed: bool
    """At least `required` tasks solved; never for a lesson without tasks."""


class CourseOutline(_Model):
    id: int
    slug: str
    title: str
    description: str | None
    std: str
    lessons: list[LessonOutline]
    current_lesson_id: int | None
    """The first lesson with tasks that is not closed; None when every one is closed.
    Nothing is locked by it: it only says where to go on."""


# --------------------------------------------------------------------------------------
# Loading a task
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LoadedTask:
    row: db.Task
    lesson: db.Lesson
    version: db.TaskVersion
    stored: StoredTask

    @property
    def archived(self) -> bool:
        return self.row.archived_at is not None or self.lesson.archived_at is not None


def _listed() -> list[ColumnElement[bool]]:
    """Conditions for a task to appear in lists."""
    return [
        db.Task.archived_at.is_(None),
        db.Lesson.archived_at.is_(None),
        db.Task.current_version_id.is_not(None),
    ]


async def _task_rows(session: AsyncSession, task_id: int) -> tuple[db.Task, db.Lesson]:
    """The task and its lesson; `NotFound` if missing, or archived without submissions."""
    found = (
        await session.execute(
            select(db.Task, db.Lesson)
            .join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
            .where(db.Task.id == task_id)
            .execution_options(populate_existing=True)
        )
    ).first()
    if found is None:
        raise NotFound("task", task_id)
    task, lesson = found
    if task.archived_at is not None or lesson.archived_at is not None:
        used = await session.scalar(select(exists().where(db.Submission.task_id == task_id)))
        if not used:
            raise NotFound("task", task_id)
    return task, lesson


async def load_task(session: AsyncSession, task_id: int) -> LoadedTask:
    """A reachable task with its current version, loaded strictly."""
    task, lesson = await _task_rows(session, task_id)
    if task.current_version_id is None:
        raise Conflict("no_current_version", task_id=task_id)
    version = await session.get_one(db.TaskVersion, task.current_version_id)
    return LoadedTask(task, lesson, version, load_task_version(version))


# --------------------------------------------------------------------------------------
# Courses
# --------------------------------------------------------------------------------------


@dataclass
class _Counts:
    tasks: int = 0
    attempted: int = 0
    """Attempted but not solved."""
    solved: int = 0


async def list_courses(session: AsyncSession) -> list[CourseSummary]:
    async with session.begin():
        courses = (await session.scalars(select(db.Course).order_by(db.Course.id))).all()
        lesson_rows = await session.execute(
            select(db.Lesson.course_id, db.Lesson.id)
            .where(db.Lesson.archived_at.is_(None))
            .order_by(db.Lesson.course_id, db.Lesson.position, db.Lesson.id)
        )
        lessons: dict[int, list[int]] = {}
        for course_id, lesson_id in lesson_rows:
            lessons.setdefault(course_id, []).append(lesson_id)
        rows = await session.execute(
            select(db.Lesson.course_id, db.Lesson.id, db.TaskState.solved_at, db.TaskState.attempts)
            .select_from(db.Task)
            .join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
            .outerjoin(db.TaskState, db.TaskState.task_id == db.Task.id)
            .where(*_listed())
        )
        by_course: dict[int, _Counts] = {}
        by_lesson: dict[int, _Counts] = {}
        for course_id, lesson_id, solved_at, attempts in rows:
            for counts in (
                by_course.setdefault(course_id, _Counts()),
                by_lesson.setdefault(lesson_id, _Counts()),
            ):
                counts.tasks += 1
                if solved_at is not None:
                    counts.solved += 1
                elif attempts:
                    counts.attempted += 1

    def progress(course_id: int) -> list[tuple[int, int, int]]:
        ids = lessons.get(course_id, [])
        found = [(lesson_id, by_lesson.get(lesson_id, _Counts())) for lesson_id in ids]
        return [(lesson_id, counts.solved, counts.tasks) for lesson_id, counts in found]

    summaries = []
    for course in courses:
        counts = by_course.get(course.id, _Counts())
        lesson_progress = progress(course.id)
        summaries.append(
            CourseSummary(
                id=course.id,
                slug=course.slug,
                title=course.title,
                description=course.description,
                std=course.std,
                lessons=len(lesson_progress),
                tasks=counts.tasks,
                attempted=counts.attempted,
                solved=counts.solved,
                lessons_closed=sum(
                    lesson_closed(solved, total) for _, solved, total in lesson_progress
                ),
                current_lesson_id=current_lesson(lesson_progress),
            )
        )
    return summaries


def _lesson_outline(lesson: db.Lesson, tasks: list[TaskSummary]) -> LessonOutline:
    solved = sum(task.status == "solved" for task in tasks)
    required = tasks_to_close(len(tasks))
    return LessonOutline(
        id=lesson.id,
        slug=lesson.slug,
        position=lesson.position,
        title=lesson.title,
        summary=lesson.summary,
        source_url=lesson.source_url,
        tasks=tasks,
        solved=solved,
        required=required,
        remaining=max(0, required - solved),
        closed=lesson_closed(solved, len(tasks)),
    )


async def course_outline(session: AsyncSession, course_id: int) -> CourseOutline:
    """The course's lessons and tasks in order, with the state of each task, which lessons
    are closed and which one is current."""
    async with session.begin():
        course = await session.get(db.Course, course_id)
        if course is None:
            raise NotFound("course", course_id)
        lessons = (
            await session.scalars(
                select(db.Lesson)
                .where(db.Lesson.course_id == course_id, db.Lesson.archived_at.is_(None))
                .order_by(db.Lesson.position, db.Lesson.id)
            )
        ).all()
        rows = await session.execute(
            select(db.Task, db.TaskState)
            .join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
            .outerjoin(db.TaskState, db.TaskState.task_id == db.Task.id)
            .where(db.Lesson.course_id == course_id, *_listed())
            .order_by(db.Task.position, db.Task.id)
            .execution_options(populate_existing=True)
        )
        stumbled = set(
            await session.scalars(
                select(db.Submission.task_id)
                .join(db.TaskState, db.TaskState.task_id == db.Submission.task_id)
                .join(db.Task, db.Task.id == db.Submission.task_id)
                .join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
                .where(
                    db.Lesson.course_id == course_id,
                    judged(),
                    db.Submission.verdict != Verdict.OK.value,
                    db.Submission.attempt < db.TaskState.solved_attempt,
                )
                .distinct()
            )
        )
        tasks: dict[int, list[TaskSummary]] = {}
        for task, state in rows:
            tasks.setdefault(task.lesson_id, []).append(
                TaskSummary(
                    id=task.id,
                    slug=task.slug,
                    position=task.position,
                    title=task.title,
                    type=task.type,
                    difficulty=task.difficulty,
                    concepts=list(task.concepts),
                    status=task_status(state),
                    attempts=state.attempts if state is not None else 0,
                    solved_at=state.solved_at if state is not None else None,
                    first_try=(
                        state is not None
                        and state.solved_attempt is not None
                        and task.id not in stumbled
                    ),
                )
            )
    outlines = [_lesson_outline(lesson, tasks.get(lesson.id, [])) for lesson in lessons]
    return CourseOutline(
        id=course.id,
        slug=course.slug,
        title=course.title,
        description=course.description,
        std=course.std,
        lessons=outlines,
        current_lesson_id=current_lesson(
            [(lesson.id, lesson.solved, len(lesson.tasks)) for lesson in outlines]
        ),
    )


# --------------------------------------------------------------------------------------
# Tasks
# --------------------------------------------------------------------------------------


async def read_rating(session: AsyncSession, task_id: int) -> RatingView | None:
    """The user's rating of the task, if any."""
    found = (
        await session.execute(
            select(db.TaskRating, db.TaskVersion.version)
            .join(db.TaskVersion, db.TaskRating.task_version_id == db.TaskVersion.id)
            .where(db.TaskRating.task_id == task_id)
            .execution_options(populate_existing=True)
        )
    ).first()
    if found is None:
        return None
    row, version = found
    return build_rating_view(row, version)


async def task_view(session: AsyncSession, task_id: int) -> TaskView:
    """The public view of a task, without recording anything."""
    async with session.begin():
        loaded = await load_task(session, task_id)
        state = await read_state(session, task_id)
        rating = await read_rating(session, task_id)
        return build_task_view(
            loaded.row, loaded.lesson, loaded.version, loaded.stored, state, rating
        )


async def open_task(session: AsyncSession, task_id: int) -> TaskView:
    """The public view of a task, recording that the user opened it."""
    async with session.begin():
        loaded = await load_task(session, task_id)
        now = await database_now(session)
        state = await lock_state(session, task_id)
        first = state.first_opened_at is None
        if first:
            state.first_opened_at = now
        state.last_opened_at = now
        record(
            session,
            EventKind.TASK_OPENED,
            {"type": loaded.stored.task.type, "version": loaded.version.version, "first": first},
            task_id=task_id,
        )
        await session.flush()
        rating = await read_rating(session, task_id)
        return build_task_view(
            loaded.row, loaded.lesson, loaded.version, loaded.stored, state, rating
        )


# --------------------------------------------------------------------------------------
# Submissions
# --------------------------------------------------------------------------------------


async def _submission_view(session: AsyncSession, submission_id: int) -> SubmissionView:
    found = (
        await session.execute(
            select(db.Submission, db.TaskVersion)
            .join(db.TaskVersion, db.Submission.task_version_id == db.TaskVersion.id)
            .where(db.Submission.id == submission_id)
            .execution_options(populate_existing=True)
        )
    ).first()
    if found is None:
        raise NotFound("submission", submission_id)
    submission, version = found
    stored: StoredTask | None
    try:
        stored = load_task_version(version)
    except StoredTaskError as error:
        log.warning(
            "submission's task version does not load", submission_id=submission_id, error=str(error)
        )
        stored = None
    note = await review_note(session, submission_id) if submission.status == "done" else None
    return build_submission_view(submission, version.version, stored, note)


async def get_submission(session: AsyncSession, submission_id: int) -> SubmissionView:
    async with session.begin():
        return await _submission_view(session, submission_id)


async def wait_for_submission(
    session: AsyncSession, watcher: CompletionWatcher, submission_id: int, timeout_s: float
) -> SubmissionView:
    """The submission as soon as it is finished, or as it is after `timeout_s`.

    Woken by the runner's notification; re-reads the table every few seconds in case a
    notification is lost, and every second when notifications are unavailable.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout_s)
    view = await get_submission(session, submission_id)
    if view.finished or timeout_s <= 0:
        return view
    listening = await watcher.ensure_listening()
    # Registered before every read below, so a notification cannot slip in between.
    with watcher.watch(submission_id) as finished:
        while True:
            finished.clear()
            view = await get_submission(session, submission_id)
            remaining = deadline - loop.time()
            if view.finished or remaining <= 0:
                return view
            poll = POLL_LISTENING_S if listening else POLL_FALLBACK_S
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(finished.wait(), min(remaining, poll))


async def task_history(
    session: AsyncSession,
    task_id: int,
    *,
    kind: str | None = None,
    limit: int = 50,
    before: int | None = None,
) -> list[SubmissionSummary]:
    """The task's submissions, newest first; `before` (a submission id) pages back."""
    limit = max(1, min(limit, HISTORY_LIMIT))
    async with session.begin():
        await _task_rows(session, task_id)
        query = (
            select(db.Submission, db.TaskVersion.version)
            .join(db.TaskVersion, db.Submission.task_version_id == db.TaskVersion.id)
            .where(db.Submission.task_id == task_id)
            .order_by(db.Submission.id.desc())
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        if kind is not None:
            query = query.where(db.Submission.kind == kind)
        if before is not None:
            query = query.where(db.Submission.id < before)
        rows = (await session.execute(query)).all()
    return [summary(submission, version) for submission, version in rows]
