"""Reading: courses, outlines, task views, submissions and history.

Every function runs in its own transaction on a session that is not in one already.
Archived lessons and tasks are left out of lists; an archived task stays reachable by id
while it has submissions, so that history keeps working.
"""

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from clern.content.stored import StoredTask, StoredTaskError, load_task_version
from clern.db import models as db
from clern.log import get_logger
from clern.services.errors import Conflict, NotFound
from clern.services.events import EventKind, record
from clern.services.listen import CompletionWatcher
from clern.services.results import (
    SubmissionSummary,
    SubmissionView,
    build_submission_view,
    summary,
)
from clern.services.state import TaskStatus, database_now, lock_state, read_state, task_status
from clern.services.views import TaskView, build_task_view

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


class LessonOutline(_Model):
    id: int
    slug: str
    position: int
    title: str
    summary: str | None
    source_url: str | None
    tasks: list[TaskSummary]


class CourseOutline(_Model):
    id: int
    slug: str
    title: str
    description: str | None
    std: str
    lessons: list[LessonOutline]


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


async def list_courses(session: AsyncSession) -> list[CourseSummary]:
    async with session.begin():
        courses = (await session.scalars(select(db.Course).order_by(db.Course.id))).all()
        lesson_counts = await session.execute(
            select(db.Lesson.course_id, func.count())
            .where(db.Lesson.archived_at.is_(None))
            .group_by(db.Lesson.course_id)
        )
        lessons: dict[int, int] = {}
        for course_id, count in lesson_counts:
            lessons[course_id] = count
        rows = await session.execute(
            select(db.Lesson.course_id, db.TaskState.solved_at, db.TaskState.attempts)
            .select_from(db.Task)
            .join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
            .outerjoin(db.TaskState, db.TaskState.task_id == db.Task.id)
            .where(*_listed())
        )
        counts: dict[int, list[int]] = {}
        for course_id, solved_at, attempts in rows:
            total = counts.setdefault(course_id, [0, 0, 0])
            total[0] += 1
            if solved_at is not None:
                total[2] += 1
            elif attempts:
                total[1] += 1
    return [
        CourseSummary(
            id=course.id,
            slug=course.slug,
            title=course.title,
            description=course.description,
            std=course.std,
            lessons=lessons.get(course.id, 0),
            tasks=counts.get(course.id, [0, 0, 0])[0],
            attempted=counts.get(course.id, [0, 0, 0])[1],
            solved=counts.get(course.id, [0, 0, 0])[2],
        )
        for course in courses
    ]


async def course_outline(session: AsyncSession, course_id: int) -> CourseOutline:
    """The course's lessons and tasks in order, with the state of each task."""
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
                )
            )
    return CourseOutline(
        id=course.id,
        slug=course.slug,
        title=course.title,
        description=course.description,
        std=course.std,
        lessons=[
            LessonOutline(
                id=lesson.id,
                slug=lesson.slug,
                position=lesson.position,
                title=lesson.title,
                summary=lesson.summary,
                source_url=lesson.source_url,
                tasks=tasks.get(lesson.id, []),
            )
            for lesson in lessons
        ],
    )


# --------------------------------------------------------------------------------------
# Tasks
# --------------------------------------------------------------------------------------


async def task_view(session: AsyncSession, task_id: int) -> TaskView:
    """The public view of a task, without recording anything."""
    async with session.begin():
        loaded = await load_task(session, task_id)
        state = await read_state(session, task_id)
        return build_task_view(loaded.row, loaded.lesson, loaded.version, loaded.stored, state)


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
        return build_task_view(loaded.row, loaded.lesson, loaded.version, loaded.stored, state)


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
    return build_submission_view(submission, version.version, stored)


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
