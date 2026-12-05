"""Importing a course from disk into the database.

`import_course` loads the course (`clern.tasks.load_course`), then:

1. upserts the course by slug and its lessons by slug, with `position` from their order
   (1-based), un-archiving lessons that are back on disk. One transaction.
2. For each task, in course order, one transaction (or none, when nothing changes):

   - content hash equal to the current version's: unchanged (with `force`, sandbox-backed
     tasks are re-validated and the current version's `reference` is replaced in place);
   - equal to an older version's: that version becomes current again;
   - otherwise new or changed: rejected if a text field cannot be stored, validated by the
     judge if sandbox-backed, then stored as the next version and made current.

   A task that fails is not touched at all: its previous version stays current, and a task
   that was never imported gets no row.
3. archives lessons and tasks that are gone from disk, and writes one `content_imported`
   event with the counts. One transaction.

Nothing is ever deleted. Validation runs outside any database transaction, one task at a
time.
"""

import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern.content.report import (
    CODE_DATABASE_ERROR,
    CODE_INVALID_REFERENCE,
    CODE_JUDGE_ERROR,
    CODE_UNSTORABLE_TEXT,
    ImportReport,
    TaskOutcome,
    TaskProblem,
    TaskResult,
    count_outcomes,
)
from clern.content.spec import (
    Location,
    content_hash,
    format_location,
    sandbox_task,
    task_spec,
    unstorable_strings,
)
from clern.db import models as db
from clern.judge.result import PredictReference, ReferenceData, TaskValidation
from clern.tasks.course import Course, Lesson
from clern.tasks.errors import ContentError, ContentProblem
from clern.tasks.loader import COURSE_FILE, LESSON_FILE, STATEMENT_FILE, TASK_FILE, load_course
from clern.tasks.models import CodeTask, PredictTask, Task

EVENT_KIND = "content_imported"

DETAIL_LIMIT = 2000
"""Error messages quoted in a problem are cut to this many characters."""

type Reference = ReferenceData | PredictReference
type OnTask = Callable[[TaskResult], None]


class TaskValidator(Protocol):
    """The part of `clern.judge.result.Judge` the importer uses."""

    async def validate(
        self, course: Course, lesson: Lesson, task: CodeTask | PredictTask
    ) -> TaskValidation: ...


async def import_course(
    session_factory: async_sessionmaker[AsyncSession] | None,
    judge: TaskValidator,
    course_dir: str | os.PathLike[str],
    *,
    check_only: bool = False,
    force: bool = False,
    on_task: OnTask | None = None,
    only: Sequence[str] = (),
) -> ImportReport:
    """Import the course in `course_dir`; see the module docstring.

    `check_only`: load and validate every task, write nothing; `session_factory` may be
    None. `force`: also re-validate unchanged sandbox-backed tasks and replace the
    reference data of their current version. `on_task` is called with each task's result
    as soon as it is known (for progress output). `only` (with `check_only`): validate
    just the lessons and tasks it names (see `select_tasks`); the whole course is still
    loaded, because whether a task is admissible depends on every earlier lesson.

    Problems with the content are reported, never raised. Database errors while writing a
    task fail that task only; any other database error propagates. A name in `only` that
    matches nothing raises `SelectionError`.
    """
    if only and not check_only:
        raise ValueError("only is supported with check_only: an import needs the whole course")
    path = Path(course_dir)
    try:
        course = load_course(path)
    except ContentError as error:
        return ImportReport(path, check_only, force, content_problems=error.problems)
    problems = _unstorable_structure(course, path)
    if problems:
        return ImportReport(path, check_only, force, course.id, content_problems=problems)
    if check_only:
        selected = select_tasks(course, only) if only else None
        return await _check(path, course, judge, force, on_task, selected, tuple(only))
    if session_factory is None:
        raise ValueError("a session factory is required unless check_only is set")
    return await _Importer(session_factory, judge, course, path, force, on_task).run()


# --------------------------------------------------------------------------------------
# Selecting lessons and tasks
# --------------------------------------------------------------------------------------


class SelectionError(ValueError):
    """Names of lessons or tasks that the course does not have; one problem per name."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems: tuple[str, ...] = tuple(problems)
        super().__init__("\n".join(self.problems))


def _directory_name(item: Lesson | Task) -> str:
    return item.source_dir.name if item.source_dir is not None else item.id


def _is_named(item: Lesson | Task, name: str) -> bool:
    return name in (item.id, _directory_name(item))


def select_tasks(course: Course, names: Iterable[str]) -> frozenset[tuple[str, str]]:
    """The (lesson id, task id) pairs of the tasks that `names` select.

    A name is `LESSON` (every task of the lesson) or `LESSON/TASK`, each part a directory
    name (`04-arrays`) or an id (`arrays`). Raises `SelectionError`, naming what the course
    has, when a name matches nothing.
    """
    selected: set[tuple[str, str]] = set()
    problems: list[str] = []
    for name in names:
        lesson_name, _, task_name = name.rstrip("/").partition("/")
        lesson = next((item for item in course.lessons if _is_named(item, lesson_name)), None)
        if lesson is None:
            listing = ", ".join(map(_directory_name, course.lessons))
            problems.append(f"no lesson {lesson_name!r} in the course; its lessons: {listing}")
            continue
        if not task_name:
            selected.update((lesson.id, task.id) for task in lesson.tasks)
            continue
        task = next((item for item in lesson.tasks if _is_named(item, task_name)), None)
        if task is None:
            listing = ", ".join(map(_directory_name, lesson.tasks))
            problems.append(
                f"no task {task_name!r} in lesson {_directory_name(lesson)}; its tasks: {listing}"
            )
            continue
        selected.add((lesson.id, task.id))
    if problems:
        raise SelectionError(problems)
    return frozenset(selected)


# --------------------------------------------------------------------------------------
# Shared steps
# --------------------------------------------------------------------------------------


def _unstorable_structure(course: Course, path: Path) -> tuple[ContentProblem, ...]:
    """Course and lesson fields that the database cannot store."""
    problems: list[ContentProblem] = []
    course_file = (course.source_dir or path) / COURSE_FILE
    data = course.model_dump(mode="json", include={"id", "title", "description"})
    for location, reason in unstorable_strings(data):
        problems.append(ContentProblem(course_file, reason, format_location(location)))
    for lesson in course.lessons:
        lesson_file = (lesson.source_dir or path) / LESSON_FILE
        data = lesson.model_dump(mode="json", exclude={"tasks", "source_dir"})
        for location, reason in unstorable_strings(data):
            problems.append(ContentProblem(lesson_file, reason, format_location(location)))
    return tuple(problems)


def _file_of(task: Task, location: Location) -> tuple[Path | None, Location]:
    """The file a spec location comes from, and the location inside it."""
    directory = task.source_dir
    if directory is None or not location:
        return directory, location
    head = location[0]
    files = {spec.field: spec.filename for spec in type(task).FILES}
    files["statement"] = STATEMENT_FILE
    if isinstance(head, str) and head in files:
        return directory / files[head], location[1:]
    if head == "wrong" and len(location) > 1:
        return directory / "wrong" / str(location[1]), location[2:]
    return directory / TASK_FILE, location


def _unstorable_task(task: Task) -> tuple[TaskProblem, ...]:
    problems: list[TaskProblem] = []
    for location, reason in unstorable_strings(task_spec(task)):
        file, inner = _file_of(task, location)
        detail = f"{format_location(inner)}: {reason}" if inner else reason
        if location[-1:] == ("stdin",):
            detail += "; put binary test input in a file under tests/ and use stdin_file"
        problems.append(TaskProblem(CODE_UNSTORABLE_TEXT, detail, file))
    return tuple(problems)


def _cut(text: str) -> str:
    return text if len(text) <= DETAIL_LIMIT else text[:DETAIL_LIMIT] + " [...]"


async def _validate(
    judge: TaskValidator, course: Course, lesson: Lesson, task: CodeTask | PredictTask
) -> tuple[Reference | None, tuple[TaskProblem, ...]]:
    """The reference data of a sandbox-backed task, or why it cannot be imported."""
    where = task.source_dir

    def problem(code: str, detail: str) -> tuple[None, tuple[TaskProblem, ...]]:
        return None, (TaskProblem(code, detail, where),)

    try:
        validation = await judge.validate(course, lesson, task)
    except Exception as error:
        return problem(CODE_JUDGE_ERROR, _cut(f"{type(error).__name__}: {error}"))
    if validation.problems:
        return None, tuple(TaskProblem(p.code, p.detail, where) for p in validation.problems)

    reference = validation.reference
    if isinstance(task, PredictTask):
        if not isinstance(reference, PredictReference):
            return problem(CODE_INVALID_REFERENCE, "the judge returned no predict reference")
        return reference, ()
    if not isinstance(reference, ReferenceData):
        return problem(CODE_INVALID_REFERENCE, "the judge returned no reference data")
    if len(reference.expected) != len(task.tests):
        return problem(
            CODE_INVALID_REFERENCE,
            f"the judge returned {len(reference.expected)} expected outputs"
            f" for {len(task.tests)} tests",
        )
    reasons = [
        f"{format_location(location)}: {reason}"
        for location, reason in unstorable_strings(reference.model_dump(mode="json"))
    ]
    if reasons:
        return problem(CODE_UNSTORABLE_TEXT, "reference data: " + "; ".join(reasons))
    return reference, ()


async def _check(
    path: Path,
    course: Course,
    judge: TaskValidator,
    force: bool,
    on_task: OnTask | None,
    selected: frozenset[tuple[str, str]] | None = None,
    only: tuple[str, ...] = (),
) -> ImportReport:
    results: list[TaskResult] = []
    for lesson, task in course.tasks():
        if selected is not None and (lesson.id, task.id) not in selected:
            continue
        problems = _unstorable_task(task)
        sandbox = sandbox_task(task)
        if not problems and sandbox is not None:
            _, problems = await _validate(judge, course, lesson, sandbox)
        result = TaskResult(
            lesson.id,
            task.id,
            task.type,
            TaskOutcome.FAILED if problems else TaskOutcome.VALID,
            path=task.source_dir,
            problems=problems,
            content_hash=content_hash(course, task),
        )
        results.append(result)
        if on_task is not None:
            on_task(result)
    return ImportReport(path, True, force, course.id, tasks=tuple(results), only=only)


# --------------------------------------------------------------------------------------
# Writing to the database
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Version:
    id: int
    number: int


@dataclass
class _StoredTask:
    """A task row as it was before this import."""

    id: int
    position: int
    archived: bool
    current: _Version | None = None
    by_hash: dict[str, _Version] = field(default_factory=dict)


@dataclass
class _Structure:
    course_id: int
    lesson_ids: dict[str, int]
    tasks: dict[tuple[str, str], _StoredTask]
    lessons_added: tuple[str, ...]
    lessons_restored: tuple[str, ...]


def _assign(row: object, values: dict[str, Any]) -> None:
    for name, value in values.items():
        if getattr(row, name) != value:
            setattr(row, name, value)


def _denormalised(task: Task) -> dict[str, Any]:
    return {
        "type": task.type,
        "title": task.title,
        "difficulty": task.difficulty,
        "concepts": list(task.concepts),
    }


class _Importer:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        judge: TaskValidator,
        course: Course,
        path: Path,
        force: bool,
        on_task: OnTask | None,
    ) -> None:
        self.session_factory = session_factory
        self.judge = judge
        self.course = course
        self.path = path
        self.force = force
        self.on_task = on_task
        self.results: list[TaskResult] = []

    def emit(self, result: TaskResult) -> None:
        self.results.append(result)
        if self.on_task is not None:
            self.on_task(result)

    async def run(self) -> ImportReport:
        structure = await self.sync_structure()
        for lesson in self.course.lessons:
            lesson_id = structure.lesson_ids[lesson.id]
            for position, task in enumerate(lesson.tasks, start=1):
                stored = structure.tasks.get((lesson.id, task.id))
                self.emit(await self.import_task(lesson, lesson_id, position, task, stored))
        lessons_archived = await self.finish(structure)
        return ImportReport(
            self.path,
            False,
            self.force,
            self.course.id,
            tasks=tuple(self.results),
            lessons_added=structure.lessons_added,
            lessons_restored=structure.lessons_restored,
            lessons_archived=lessons_archived,
        )

    # -- course and lessons ------------------------------------------------------------

    async def sync_structure(self) -> _Structure:
        course = self.course
        async with self.session_factory() as session, session.begin():
            values: dict[str, Any] = {
                "title": course.title,
                "description": course.description,
                "std": course.std,
            }
            course_row = await session.scalar(select(db.Course).where(db.Course.slug == course.id))
            if course_row is None:
                course_row = db.Course(slug=course.id, **values)
                session.add(course_row)
                await session.flush()
            else:
                _assign(course_row, values)

            rows = {
                row.slug: row
                for row in await session.scalars(
                    select(db.Lesson).where(db.Lesson.course_id == course_row.id)
                )
            }
            added: list[str] = []
            restored: list[str] = []
            for position, lesson in enumerate(course.lessons, start=1):
                values = {
                    "position": position,
                    "title": lesson.title,
                    "summary": lesson.summary,
                    "source_url": lesson.source_url,
                    "introduces": lesson.introduces.model_dump(mode="json"),
                }
                row = rows.get(lesson.id)
                if row is None:
                    rows[lesson.id] = db.Lesson(course_id=course_row.id, slug=lesson.id, **values)
                    session.add(rows[lesson.id])
                    added.append(lesson.id)
                else:
                    if row.archived_at is not None:
                        row.archived_at = None
                        restored.append(lesson.id)
                    _assign(row, values)
            await session.flush()

            return _Structure(
                course_id=course_row.id,
                lesson_ids={lesson.id: rows[lesson.id].id for lesson in course.lessons},
                tasks=await self.stored_tasks(session, course_row.id),
                lessons_added=tuple(added),
                lessons_restored=tuple(restored),
            )

    @staticmethod
    async def stored_tasks(
        session: AsyncSession, course_id: int
    ) -> dict[tuple[str, str], _StoredTask]:
        tasks: dict[tuple[str, str], _StoredTask] = {}
        by_id: dict[int, _StoredTask] = {}
        rows = await session.execute(
            select(db.Task, db.Lesson.slug)
            .join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
            .where(db.Lesson.course_id == course_id)
        )
        current_ids: dict[int, int | None] = {}
        for task_row, lesson_slug in rows:
            stored = _StoredTask(task_row.id, task_row.position, task_row.archived_at is not None)
            tasks[(lesson_slug, task_row.slug)] = by_id[task_row.id] = stored
            current_ids[task_row.id] = task_row.current_version_id
        versions = await session.execute(
            select(
                db.TaskVersion.id,
                db.TaskVersion.task_id,
                db.TaskVersion.version,
                db.TaskVersion.content_hash,
            )
            .join(db.Task, db.TaskVersion.task_id == db.Task.id)
            .join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
            .where(db.Lesson.course_id == course_id)
        )
        for version_id, task_id, number, digest in versions:
            stored = by_id[task_id]
            version = _Version(version_id, number)
            stored.by_hash[digest] = version
            if current_ids[task_id] == version_id:
                stored.current = version
        return tasks

    # -- one task ----------------------------------------------------------------------

    async def import_task(
        self,
        lesson: Lesson,
        lesson_id: int,
        position: int,
        task: Task,
        stored: _StoredTask | None,
    ) -> TaskResult:
        digest = content_hash(self.course, task)
        sandbox = sandbox_task(task)
        current = stored.current if stored is not None else None
        restored = stored is not None and stored.archived

        def result(
            outcome: TaskOutcome, version: int | None, problems: Iterable[TaskProblem] = ()
        ) -> TaskResult:
            return TaskResult(
                lesson.id,
                task.id,
                task.type,
                outcome,
                version,
                task.source_dir,
                tuple(problems),
                restored and outcome is not TaskOutcome.FAILED,
                digest,
            )

        def failed(problems: Iterable[TaskProblem]) -> TaskResult:
            return result(TaskOutcome.FAILED, current.number if current else None, problems)

        # Unchanged, or reverted to an older version.
        if stored is not None and digest in stored.by_hash:
            target = stored.by_hash[digest]
            reference: Reference | None = None
            if self.force and sandbox is not None:
                reference, problems = await _validate(self.judge, self.course, lesson, sandbox)
                if problems:
                    return failed(problems)
            if target == current:
                if reference is None and stored.position == position and not stored.archived:
                    return result(TaskOutcome.UNCHANGED, target.number)
                outcome = TaskOutcome.UNCHANGED if reference is None else TaskOutcome.REFRESHED
            else:
                outcome = TaskOutcome.REVERTED
            try:
                await self.point_to(stored.id, target, task, position, reference)
            except DBAPIError as error:
                return failed([_database_problem(error, task)])
            return result(outcome, target.number)

        # New or changed.
        problems = _unstorable_task(task)
        if problems:
            return failed(problems)
        reference = None
        if sandbox is not None:
            reference, problems = await _validate(self.judge, self.course, lesson, sandbox)
            if problems:
                return failed(problems)
        try:
            number = await self.add_version(lesson_id, position, task, stored, digest, reference)
        except DBAPIError as error:
            return failed([_database_problem(error, task)])
        new = stored is None or not stored.by_hash
        return result(TaskOutcome.NEW if new else TaskOutcome.UPDATED, number)

    async def add_version(
        self,
        lesson_id: int,
        position: int,
        task: Task,
        stored: _StoredTask | None,
        digest: str,
        reference: Reference | None,
    ) -> int:
        async with self.session_factory() as session, session.begin():
            if stored is None:
                row = db.Task(lesson_id=lesson_id, slug=task.id, position=position)
                _assign_task(row, task, position)
                session.add(row)
                await session.flush()
            else:
                row = await session.get_one(db.Task, stored.id)
            latest = await session.scalar(
                select(func.max(db.TaskVersion.version)).where(db.TaskVersion.task_id == row.id)
            )
            number = (latest or 0) + 1
            version = db.TaskVersion(
                task_id=row.id, version=number, content_hash=digest, spec=task_spec(task)
            )
            # Left unset rather than None: the ORM would store None as JSON `null`, and the
            # schema says question tasks have SQL NULL.
            if reference is not None:
                version.reference = reference.model_dump(mode="json")
            session.add(version)
            await session.flush()
            row.current_version_id = version.id
            _assign_task(row, task, position)
        return number

    async def point_to(
        self,
        task_id: int,
        version: _Version,
        task: Task,
        position: int,
        reference: Reference | None,
    ) -> None:
        """Make `version` current (it may be already), optionally replacing its reference."""
        async with self.session_factory() as session, session.begin():
            row = await session.get_one(db.Task, task_id)
            if reference is not None:
                await session.execute(
                    update(db.TaskVersion)
                    .where(db.TaskVersion.id == version.id)
                    .values(reference=reference.model_dump(mode="json"))
                    .execution_options(synchronize_session=False)
                )
            row.current_version_id = version.id
            _assign_task(row, task, position)

    # -- what is gone, and the event ---------------------------------------------------

    async def finish(self, structure: _Structure) -> tuple[str, ...]:
        """Archive lessons and tasks no longer on disk; write the event."""
        lessons_on_disk = {lesson.id for lesson in self.course.lessons}
        tasks_on_disk = {(lesson.id, task.id) for lesson, task in self.course.tasks()}
        async with self.session_factory() as session, session.begin():
            lessons = await session.execute(
                select(db.Lesson.id, db.Lesson.slug)
                .where(db.Lesson.course_id == structure.course_id, db.Lesson.archived_at.is_(None))
                .order_by(db.Lesson.position)
            )
            gone_lessons = [(id_, slug) for id_, slug in lessons if slug not in lessons_on_disk]
            if gone_lessons:
                await session.execute(
                    update(db.Lesson)
                    .where(db.Lesson.id.in_([id_ for id_, _ in gone_lessons]))
                    .values(archived_at=func.now())
                    .execution_options(synchronize_session=False)
                )

            tasks = await session.execute(
                select(
                    db.Task.id, db.Lesson.slug, db.Task.slug, db.Task.type, db.TaskVersion.version
                )
                .join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
                .outerjoin(db.TaskVersion, db.Task.current_version_id == db.TaskVersion.id)
                .where(db.Lesson.course_id == structure.course_id, db.Task.archived_at.is_(None))
                .order_by(db.Lesson.position, db.Task.position)
            )
            gone_tasks = [row for row in tasks if (row[1], row[2]) not in tasks_on_disk]
            if gone_tasks:
                await session.execute(
                    update(db.Task)
                    .where(db.Task.id.in_([row[0] for row in gone_tasks]))
                    .values(archived_at=func.now())
                    .execution_options(synchronize_session=False)
                )
            for _, lesson_slug, task_slug, task_type, number in gone_tasks:
                self.emit(
                    TaskResult(lesson_slug, task_slug, task_type, TaskOutcome.ARCHIVED, number)
                )

            lessons_archived = tuple(slug for _, slug in gone_lessons)
            session.add(
                db.Event(
                    kind=EVENT_KIND,
                    payload={
                        "course": self.course.id,
                        "force": self.force,
                        "counts": count_outcomes(self.results),
                        "failed": [r.name for r in self.results if r.outcome is TaskOutcome.FAILED],
                        "lessons_added": list(structure.lessons_added),
                        "lessons_restored": list(structure.lessons_restored),
                        "lessons_archived": list(lessons_archived),
                    },
                )
            )
        return lessons_archived


def _assign_task(row: db.Task, task: Task, position: int) -> None:
    _assign(row, {**_denormalised(task), "position": position, "archived_at": None})


def _database_problem(error: DBAPIError, task: Task) -> TaskProblem:
    # str(error) quotes the statement and its parameters (the whole spec); the driver's
    # own message is enough.
    original = error.orig if error.orig is not None else error
    return TaskProblem(
        CODE_DATABASE_ERROR, _cut(f"{type(original).__name__}: {original}"), task.source_dir
    )
