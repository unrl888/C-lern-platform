"""`import_course` on the real schema, with a fake judge."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern.content import (
    CODE_DATABASE_ERROR,
    CODE_JUDGE_ERROR,
    CODE_UNSTORABLE_TEXT,
    EVENT_KIND,
    ImportReport,
    TaskOutcome,
    TaskProblem,
    TaskResult,
    content_hash,
    course_for_judging,
    import_course,
    load_task_version,
    task_spec,
)
from clern.content import importer as importer_module
from clern.db import models as db
from clern.db.base import Base
from clern.tasks import CodeTaskBase, Course, PredictTask, ProgramTask, load_course

if TYPE_CHECKING:
    from conftest import FakeJudge, Tree

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

Factory = async_sessionmaker[AsyncSession]

INTEGER_DIVISION = "input-output/integer-division"
FORMAT = "input-output/format-specifier"
SECONDS = "input-output/seconds-to-time"
AVERAGE = "input-output/average"
SUM_TO_N = "conditions-and-loops/sum-to-n"
COUNTDOWN = "conditions-and-loops/countdown"
SUM_AND_MAX = "conditions-and-loops/sum-and-max"
RECURSIVE_SUM = "functions/recursive-sum"
BINARY = "functions/binary"
QUESTION_TASKS = frozenset(
    {FORMAT, "conditions-and-loops/true-conditions", "functions/function-terms", RECURSIVE_SUM}
)
FUNCTIONS = ["functions/function-terms", RECURSIVE_SUM, "functions/digit-sum", BINARY]


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def names(course: Course) -> list[str]:
    return [f"{lesson.id}/{task.id}" for lesson, task in course.tasks()]


def sandbox_names(course: Course) -> list[str]:
    return [
        f"{lesson.id}/{task.id}"
        for lesson, task in course.tasks()
        if isinstance(task, CodeTaskBase | PredictTask)
    ]


def by_name(report: ImportReport) -> dict[str, TaskResult]:
    results = {result.name: result for result in report.tasks}
    assert len(results) == len(report.tasks)
    return results


def outcomes(report: ImportReport) -> dict[str, tuple[TaskOutcome, int | None]]:
    return {result.name: (result.outcome, result.version) for result in report.tasks}


async def tasks_by_name(factory: Factory) -> dict[str, db.Task]:
    async with factory() as session:
        rows = await session.execute(
            select(db.Task, db.Lesson.slug).join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
        )
        return {f"{lesson}/{task.slug}": task for task, lesson in rows}


async def versions_by_name(factory: Factory) -> dict[str, list[db.TaskVersion]]:
    async with factory() as session:
        rows = await session.execute(
            select(db.TaskVersion, db.Task.slug, db.Lesson.slug)
            .join(db.Task, db.TaskVersion.task_id == db.Task.id)
            .join(db.Lesson, db.Task.lesson_id == db.Lesson.id)
            .order_by(db.TaskVersion.task_id, db.TaskVersion.version)
        )
        versions: dict[str, list[db.TaskVersion]] = {}
        for version, task, lesson in rows:
            versions.setdefault(f"{lesson}/{task}", []).append(version)
        return versions


async def lessons_by_slug(factory: Factory) -> dict[str, db.Lesson]:
    async with factory() as session:
        return {row.slug: row for row in await session.scalars(select(db.Lesson))}


async def events(factory: Factory) -> list[db.Event]:
    async with factory() as session:
        return list(await session.scalars(select(db.Event).order_by(db.Event.id)))


async def count(factory: Factory, model: type[Base]) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def snapshot(factory: Factory) -> list[Any]:
    """Every column of every content row."""
    async with factory() as session:
        result: list[Any] = []
        for model in (db.Course, db.Lesson, db.Task, db.TaskVersion):
            columns = model.__table__.columns
            rows = await session.execute(select(*columns).order_by(*model.__table__.primary_key))
            result.append([tuple(row) for row in rows])
        return result


# --------------------------------------------------------------------------------------
# First and repeated imports
# --------------------------------------------------------------------------------------


async def test_first_import(session_factory: Factory, fake_judge: FakeJudge, tree: Tree) -> None:
    report = await import_course(session_factory, fake_judge, tree.root)
    course = load_course(tree.root)

    assert report.ok
    assert (report.course, report.check_only, report.force) == ("demo", False, False)
    assert [(r.name, r.outcome, r.version) for r in report.tasks] == [
        (name, TaskOutcome.NEW, 1) for name in names(course)
    ]
    assert report.lessons_added == ("input-output", "conditions-and-loops", "functions")
    assert (report.lessons_restored, report.lessons_archived) == ((), ())

    # Sandbox-backed tasks were validated in course order, one at a time; questions were not.
    assert fake_judge.calls == sandbox_names(course)
    assert len(fake_judge.calls) == 8
    assert not QUESTION_TASKS & set(fake_judge.calls)

    async with session_factory() as session:
        (course_row,) = await session.scalars(select(db.Course))
    assert (course_row.slug, course_row.title, course_row.description, course_row.std) == (
        "demo",
        course.title,
        course.description,
        "c99",
    )

    lessons = await lessons_by_slug(session_factory)
    assert sorted((row.position, row.slug) for row in lessons.values()) == [
        (1, "input-output"),
        (2, "conditions-and-loops"),
        (3, "functions"),
    ]
    for lesson in course.lessons:
        lesson_row = lessons[lesson.id]
        assert lesson_row.course_id == course_row.id
        assert (lesson_row.title, lesson_row.summary, lesson_row.source_url) == (
            lesson.title,
            lesson.summary,
            lesson.source_url,
        )
        assert lesson_row.introduces == lesson.introduces.model_dump(mode="json")
        assert lesson_row.archived_at is None

    tasks = await tasks_by_name(session_factory)
    versions = await versions_by_name(session_factory)
    assert set(tasks) == set(versions) == set(names(course))
    for lesson in course.lessons:
        for position, task in enumerate(lesson.tasks, start=1):
            name = f"{lesson.id}/{task.id}"
            row = tasks[name]
            (version,) = versions[name]
            assert row.lesson_id == lessons[lesson.id].id
            assert (row.position, row.archived_at) == (position, None)
            assert (row.type, row.title, row.difficulty, row.concepts) == (
                task.type,
                task.title,
                task.difficulty,
                task.concepts,
            )
            assert row.current_version_id == version.id
            assert version.version == 1
            assert version.content_hash == content_hash(course, task)
            assert version.spec == task_spec(task)
            if isinstance(task, CodeTaskBase | PredictTask):
                assert version.reference == fake_judge.reference(task).model_dump(mode="json")
            else:
                assert version.reference is None

    # Question tasks have SQL NULL, not a JSON null.
    async with session_factory() as session:
        null_references = await session.scalar(
            select(func.count())
            .select_from(db.TaskVersion)
            .where(db.TaskVersion.reference.is_(None))
        )
    assert null_references == len(QUESTION_TASKS)

    (event,) = await events(session_factory)
    assert event.kind == EVENT_KIND
    assert event.payload == {
        "course": "demo",
        "force": False,
        "counts": {"new": 12},
        "failed": [],
        "lessons_added": ["input-output", "conditions-and-loops", "functions"],
        "lessons_restored": [],
        "lessons_archived": [],
    }


async def test_second_import_changes_nothing(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    await import_course(session_factory, fake_judge, tree.root)
    before = await snapshot(session_factory)
    fake_judge.calls.clear()

    report = await import_course(session_factory, fake_judge, tree.root)

    assert report.ok
    assert {(r.outcome, r.version, r.restored) for r in report.tasks} == {
        (TaskOutcome.UNCHANGED, 1, False)
    }
    assert report.lessons_added == ()
    assert fake_judge.calls == []
    assert await snapshot(session_factory) == before
    assert await count(session_factory, db.TaskVersion) == 12
    assert [event.payload["counts"] for event in await events(session_factory)] == [
        {"new": 12},
        {"unchanged": 12},
    ]


# --------------------------------------------------------------------------------------
# Edits, reverts, failures
# --------------------------------------------------------------------------------------


async def test_edit_creates_a_new_version_and_keeps_the_old_one(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    await import_course(session_factory, fake_judge, tree.root)
    average = (await tasks_by_name(session_factory))[AVERAGE]
    first_id = average.current_version_id
    assert first_id is not None
    (first,) = (await versions_by_name(session_factory))[AVERAGE]
    async with session_factory() as session:
        session.add(
            db.Submission(
                task_id=average.id,
                task_version_id=first_id,
                kind="submit",
                status="done",
                input={"source": "int main(void) { return 0; }"},
            )
        )
        await session.commit()

    tree.replace(
        tree.task_file(AVERAGE, "task.yaml"), "title: Среднее арифметическое", "title: Среднее трёх"
    )
    tree.append(tree.task_file(AVERAGE, "statement.md"), "\nУточнение.\n")
    fake_judge.calls.clear()
    fake_judge.mark = " edited"
    report = await import_course(session_factory, fake_judge, tree.root)

    assert outcomes(report) == {
        name: (TaskOutcome.UPDATED, 2) if name == AVERAGE else (TaskOutcome.UNCHANGED, 1)
        for name in outcomes(report)
    }
    assert fake_judge.calls == [AVERAGE]

    old, new = (await versions_by_name(session_factory))[AVERAGE]
    assert (old.id, old.version, old.spec, old.reference) == (
        first.id,
        1,
        first.spec,
        first.reference,
    )
    assert new.version == 2
    assert new.spec["title"] == "Среднее трёх"
    assert new.spec["statement"].endswith("Уточнение.\n")
    assert new.reference is not None
    assert first.reference is not None
    assert new.reference["expected"] != first.reference["expected"]  # validated again

    row = (await tasks_by_name(session_factory))[AVERAGE]
    assert (row.current_version_id, row.title) == (new.id, "Среднее трёх")
    async with session_factory() as session:
        submission = await session.scalar(select(db.Submission))
    assert submission is not None
    assert submission.task_version_id == first_id


async def test_reverting_an_edit_points_back_at_the_old_version(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    statement = tree.task_file(AVERAGE, "statement.md")
    original = tree.read(statement)
    await import_course(session_factory, fake_judge, tree.root)
    tree.append(statement, "\nУточнение.\n")
    await import_course(session_factory, fake_judge, tree.root)

    tree.write(statement, original)
    fake_judge.calls.clear()
    report = await import_course(session_factory, fake_judge, tree.root)

    assert by_name(report)[AVERAGE].outcome is TaskOutcome.REVERTED
    assert by_name(report)[AVERAGE].version == 1
    assert fake_judge.calls == []
    first, second = (await versions_by_name(session_factory))[AVERAGE]
    assert (await tasks_by_name(session_factory))[AVERAGE].current_version_id == first.id

    # And forward again, to the second version.
    tree.append(statement, "\nУточнение.\n")
    report = await import_course(session_factory, fake_judge, tree.root)
    assert (by_name(report)[AVERAGE].outcome, by_name(report)[AVERAGE].version) == (
        TaskOutcome.REVERTED,
        2,
    )
    assert (await tasks_by_name(session_factory))[AVERAGE].current_version_id == second.id
    assert await count(session_factory, db.TaskVersion) == 13


async def test_a_task_that_fails_validation_keeps_its_previous_version(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    await import_course(session_factory, fake_judge, tree.root)
    (first,) = (await versions_by_name(session_factory))[AVERAGE]
    tree.append(tree.task_file(AVERAGE, "statement.md"), "\nУточнение.\n")
    fake_judge.fail(AVERAGE, ("wrong_solution_passed", "wrong/integer-division.c passes"))

    report = await import_course(session_factory, fake_judge, tree.root)

    result = by_name(report)[AVERAGE]
    assert (result.outcome, result.version) == (TaskOutcome.FAILED, 1)
    assert result.problems == (
        TaskProblem(
            "wrong_solution_passed", "wrong/integer-division.c passes", tree.task_dir(AVERAGE)
        ),
    )
    assert not report.ok
    assert report.failed == (result,)
    assert {outcome for name, outcome in outcomes(report).items() if name != AVERAGE} == {
        (TaskOutcome.UNCHANGED, 1)
    }
    assert [v.id for v in (await versions_by_name(session_factory))[AVERAGE]] == [first.id]
    assert (await tasks_by_name(session_factory))[AVERAGE].current_version_id == first.id
    last = (await events(session_factory))[-1]
    assert last.payload["counts"] == {"unchanged": 11, "failed": 1}
    assert last.payload["failed"] == [AVERAGE]


async def test_a_new_task_that_fails_validation_gets_no_row(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    fake_judge.fail(BINARY, ("reference_rule_violation", "the reference uses a loop"))
    report = await import_course(session_factory, fake_judge, tree.root)

    assert (by_name(report)[BINARY].outcome, by_name(report)[BINARY].version) == (
        TaskOutcome.FAILED,
        None,
    )
    assert {outcome for name, outcome in outcomes(report).items() if name != BINARY} == {
        (TaskOutcome.NEW, 1)
    }
    tasks = await tasks_by_name(session_factory)
    assert BINARY not in tasks
    assert len(tasks) == 11

    fake_judge.script.clear()
    report = await import_course(session_factory, fake_judge, tree.root)
    assert outcomes(report)[BINARY] == (TaskOutcome.NEW, 1)
    assert (await tasks_by_name(session_factory))[BINARY].position == 4


async def test_an_exception_in_the_judge_fails_only_that_task(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    fake_judge.script[COUNTDOWN] = RuntimeError("the sandbox exploded")
    report = await import_course(session_factory, fake_judge, tree.root)

    result = by_name(report)[COUNTDOWN]
    assert result.outcome is TaskOutcome.FAILED
    (problem,) = result.problems
    assert problem.code == CODE_JUDGE_ERROR
    assert problem.detail == "RuntimeError: the sandbox exploded"
    assert problem.path == tree.task_dir(COUNTDOWN)
    assert len(await tasks_by_name(session_factory)) == 11
    assert {outcome for name, outcome in outcomes(report).items() if name != COUNTDOWN} == {
        (TaskOutcome.NEW, 1)
    }


async def test_a_database_error_fails_only_that_task(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Let a NUL through the importer's own check so that PostgreSQL rejects the row.
    monkeypatch.setattr(importer_module, "_unstorable_task", lambda task: ())
    tree.append(tree.task_file(SUM_TO_N, "statement.md"), "\x00")

    report = await import_course(session_factory, fake_judge, tree.root)

    result = by_name(report)[SUM_TO_N]
    assert result.outcome is TaskOutcome.FAILED
    assert [problem.code for problem in result.problems] == [CODE_DATABASE_ERROR]
    tasks = await tasks_by_name(session_factory)
    assert SUM_TO_N not in tasks
    assert len(tasks) == 11  # the tasks before and after it were stored


# --------------------------------------------------------------------------------------
# Archive
# --------------------------------------------------------------------------------------


async def test_a_removed_task_is_archived_and_restored(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree, tmp_path: Path
) -> None:
    await import_course(session_factory, fake_judge, tree.root)
    task_dir = tree.task_dir(FORMAT)
    stash = tmp_path / "stash"
    shutil.move(task_dir, stash)

    report = await import_course(session_factory, fake_judge, tree.root)

    assert report.ok
    assert report.tasks[-1] == TaskResult(
        "input-output", "format-specifier", "choice", TaskOutcome.ARCHIVED, 1
    )
    assert report.counts() == {"unchanged": 11, "archived": 1}
    tasks = await tasks_by_name(session_factory)
    assert tasks[FORMAT].archived_at is not None
    assert tasks[SECONDS].position == 2  # moved up
    assert len((await versions_by_name(session_factory))[FORMAT]) == 1

    report = await import_course(session_factory, fake_judge, tree.root)
    assert report.counts() == {"unchanged": 11}  # archived once only

    shutil.move(stash, task_dir)
    fake_judge.calls.clear()
    report = await import_course(session_factory, fake_judge, tree.root)

    result = by_name(report)[FORMAT]
    assert (result.outcome, result.version, result.restored) == (TaskOutcome.UNCHANGED, 1, True)
    assert report.counts() == {"unchanged": 12}
    assert fake_judge.calls == []
    tasks = await tasks_by_name(session_factory)
    assert tasks[FORMAT].archived_at is None
    assert (tasks[FORMAT].position, tasks[SECONDS].position) == (2, 3)
    assert await count(session_factory, db.TaskVersion) == 12


async def test_a_removed_lesson_is_archived_and_restored(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree, tmp_path: Path
) -> None:
    await import_course(session_factory, fake_judge, tree.root)
    lesson_dir = tree.path("lessons/03-functions")
    stash = tmp_path / "stash"
    shutil.move(lesson_dir, stash)

    report = await import_course(session_factory, fake_judge, tree.root)

    assert report.lessons_archived == ("functions",)
    assert [r.name for r in report.tasks if r.outcome is TaskOutcome.ARCHIVED] == FUNCTIONS
    assert (await lessons_by_slug(session_factory))["functions"].archived_at is not None
    tasks = await tasks_by_name(session_factory)
    assert all(tasks[name].archived_at is not None for name in FUNCTIONS)
    assert sum(row.archived_at is None for row in tasks.values()) == 8
    assert (await events(session_factory))[-1].payload["lessons_archived"] == ["functions"]

    shutil.move(stash, lesson_dir)
    report = await import_course(session_factory, fake_judge, tree.root)

    assert report.lessons_restored == ("functions",)
    assert {(r.outcome, r.restored) for r in report.tasks if r.name in FUNCTIONS} == {
        (TaskOutcome.UNCHANGED, True)
    }
    assert (await lessons_by_slug(session_factory))["functions"].archived_at is None
    tasks = await tasks_by_name(session_factory)
    assert all(row.archived_at is None for row in tasks.values())
    assert await count(session_factory, db.TaskVersion) == 12


# --------------------------------------------------------------------------------------
# Options
# --------------------------------------------------------------------------------------


async def test_check_only_writes_nothing(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    fake_judge.fail(BINARY, ("reference_slow", "too slow"))
    report = await import_course(session_factory, fake_judge, tree.root, check_only=True)

    assert report.check_only
    assert outcomes(report) == {
        name: (TaskOutcome.FAILED if name == BINARY else TaskOutcome.VALID, None)
        for name in names(load_course(tree.root))
    }
    assert fake_judge.calls == sandbox_names(load_course(tree.root))
    for model in (db.Course, db.Lesson, db.Task, db.TaskVersion, db.Event):
        assert await count(session_factory, model) == 0


async def test_force_refreshes_the_reference_in_place(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    await import_course(session_factory, fake_judge, tree.root)
    before = await versions_by_name(session_factory)
    fake_judge.calls.clear()
    fake_judge.mark = " new compiler"
    fake_judge.fail(BINARY, ("reference_time_limit", "too slow now"))

    report = await import_course(session_factory, fake_judge, tree.root, force=True)

    course = load_course(tree.root)
    sandbox = sandbox_names(course)
    assert fake_judge.calls == sandbox
    assert outcomes(report) == {
        name: (
            TaskOutcome.FAILED
            if name == BINARY
            else TaskOutcome.REFRESHED
            if name in sandbox
            else TaskOutcome.UNCHANGED,
            1,
        )
        for name in names(course)
    }
    after = await versions_by_name(session_factory)
    tasks = {f"{lesson.id}/{task.id}": task for lesson, task in course.tasks()}
    for name, versions in after.items():
        (old,), (new,) = before[name], versions
        assert (new.id, new.version, new.spec) == (old.id, 1, old.spec)
        task = tasks[name]
        if name in sandbox and name != BINARY:
            assert isinstance(task, CodeTaskBase | PredictTask)
            assert new.reference == fake_judge.reference(task).model_dump(mode="json")
        else:
            assert new.reference == old.reference
    assert (await events(session_factory))[-1].payload["force"] is True


async def test_question_tasks_never_reach_the_judge(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    await import_course(session_factory, fake_judge, tree.root)
    tree.replace(tree.task_file(FORMAT, "task.yaml"), "печатает один символ", "печатает символ")
    tree.replace(
        tree.task_file(RECURSIVE_SUM, "task.yaml"), 'accept: ["10"]', 'accept: ["10", "десять"]'
    )
    fake_judge.calls.clear()

    report = await import_course(session_factory, fake_judge, tree.root)
    assert outcomes(report)[FORMAT] == (TaskOutcome.UPDATED, 2)
    assert outcomes(report)[RECURSIVE_SUM] == (TaskOutcome.UPDATED, 2)
    assert fake_judge.calls == []

    await import_course(session_factory, fake_judge, tree.root, force=True)
    assert not QUESTION_TASKS & set(fake_judge.calls)


# --------------------------------------------------------------------------------------
# Reading back, and text the database cannot store
# --------------------------------------------------------------------------------------


async def test_every_stored_version_loads_back(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    # A test input with a NUL and invalid UTF-8: bytes survive as base64.
    binary_input = b"3\n1 2 3\n\x00\xff\xfe"
    tree.write(tree.task_file(SUM_AND_MAX, "tests/thousand.in"), binary_input)
    await import_course(session_factory, fake_judge, tree.root)
    course = load_course(tree.root)
    tasks = await tasks_by_name(session_factory)
    async with session_factory() as session:
        versions = {row.id: row for row in await session.scalars(select(db.TaskVersion))}
        course_row = await session.scalar(select(db.Course))

    for lesson, task in course.tasks():
        version_id = tasks[f"{lesson.id}/{task.id}"].current_version_id
        assert version_id is not None
        stored = load_task_version(versions[version_id])
        assert stored.task == task.model_copy(update={"source_dir": None})
        if isinstance(task, CodeTaskBase | PredictTask):
            assert stored.reference == fake_judge.reference(task)
        else:
            assert stored.reference is None

    sum_and_max = load_task_version(versions[tasks[SUM_AND_MAX].current_version_id or 0]).task
    assert isinstance(sum_and_max, ProgramTask)
    assert sum_and_max.tests[3].input == binary_input

    assert course_row is not None
    judging = course_for_judging(course_row)
    assert (judging.id, judging.title, judging.std) == ("demo", course.title, "c99")


async def test_text_the_database_cannot_store_is_rejected(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    tree.replace(tree.task_file(AVERAGE, "task.yaml"), "hints:\n", 'hints:\n  - "NUL \\0 here"\n')
    tree.append(tree.task_file(COUNTDOWN, "statement.md"), "\x00")
    tree.replace(tree.task_file(SUM_TO_N, "task.yaml"), 'stdin: "5\\n"', 'stdin: "5\\0\\n"')
    tree.replace(tree.task_file(BINARY, "task.yaml"), "hints:\n", 'hints:\n  - "\\ud800"\n')

    report = await import_course(session_factory, fake_judge, tree.root)

    results = by_name(report)
    failed = {AVERAGE, COUNTDOWN, SUM_TO_N, BINARY}
    assert {r.name for r in report.failed} == failed
    assert not failed & set(fake_judge.calls)
    for name in failed:
        (problem,) = results[name].problems
        assert problem.code == CODE_UNSTORABLE_TEXT

    (average,) = results[AVERAGE].problems
    assert average.path == tree.path(tree.task_file(AVERAGE, "task.yaml"))
    assert average.detail.startswith("hints[0]: contains a NUL character")
    (countdown,) = results[COUNTDOWN].problems
    assert countdown.path == tree.path(tree.task_file(COUNTDOWN, "statement.md"))
    (sum_to_n,) = results[SUM_TO_N].problems
    assert sum_to_n.detail.startswith("tests[0].stdin: contains a NUL character")
    assert "stdin_file" in sum_to_n.detail
    (binary,) = results[BINARY].problems
    assert "surrogate" in binary.detail

    assert set(await tasks_by_name(session_factory)) == {r.name for r in report.tasks} - failed


@pytest.mark.parametrize(
    ("file", "old", "new"),
    [
        ("course.yaml", 'title: "Демо-курс: первые шаги в C"', 'title: "Демо\\0курс"'),
        (
            "lessons/02-conditions-and-loops/lesson.yaml",
            "title: Условия и циклы",
            'title: "Условия\\0"',
        ),
    ],
)
async def test_course_and_lesson_text_the_database_cannot_store(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree, file: str, old: str, new: str
) -> None:
    tree.replace(file, old, new)

    report = await import_course(session_factory, fake_judge, tree.root)

    assert not report.loaded
    (problem,) = report.content_problems
    assert (problem.path, problem.key) == (tree.path(file), "title")
    assert "NUL" in problem.message
    assert report.tasks == ()
    assert fake_judge.calls == []
    for model in (db.Course, db.Lesson, db.Task, db.Event):
        assert await count(session_factory, model) == 0
