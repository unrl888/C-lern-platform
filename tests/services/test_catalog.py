"""Reading on the real schema: courses, outlines (with closed and current lessons), task
views, submissions, history."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern import services
from clern.db import models as db
from clern.judge.questions import ChoiceAnswer, ShortAnswer
from clern.judge.result import JudgeResult, SanitizerFinding, SanitizerKind
from clern.judge.verdicts import Verdict
from clern.services import CodeInput, NotFound
from clern.services.listen import CompletionWatcher
from clern.services.queue import FINISHED_CHANNEL, notify
from clern.services.results import PublicJudgeResult
from clern.services.storage import storable_json

from .support import (
    AVERAGE,
    BINARY,
    DIGIT_SUM,
    FORMAT,
    INTEGER_DIVISION,
    RECURSIVE_SUM,
    SECONDS,
    SUM_TO_N,
    Seeded,
    demo_tasks,
    expected_output,
    wrong_on_every_test,
)

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

Factory = async_sessionmaker[AsyncSession]
TASKS = demo_tasks()
SOURCE = "int main(void) { return 0; }\n"


async def submit(factory: Factory, task_id: int) -> services.SubmissionView:
    async with factory() as session:
        return await services.submit(session, task_id, CodeInput(source=SOURCE), queue_limit=100)


async def answer(factory: Factory, task_id: int, given: object) -> services.SubmissionView:
    async with factory() as session:
        return await services.answer(session, task_id, given)  # type: ignore[arg-type]


async def archive_task(factory: Factory, task_id: int) -> None:
    async with factory() as session, session.begin():
        await session.execute(
            update(db.Task).where(db.Task.id == task_id).values(archived_at=func.now())
        )


async def finish_with(factory: Factory, submission_id: int, result: JudgeResult) -> None:
    """Store a judged result as the runner would, and announce it."""
    async with factory() as session, session.begin():
        await session.execute(
            update(db.Submission)
            .where(db.Submission.id == submission_id)
            .values(
                status="done",
                verdict=result.verdict.value,
                result=storable_json(result.model_dump(mode="json")),
                started_at=func.now(),
                finished_at=func.now(),
            )
        )
        await notify(session, FINISHED_CHANNEL, submission_id)


# --------------------------------------------------------------------------------------
# Courses and outlines
# --------------------------------------------------------------------------------------


async def mark_solved(factory: Factory, *task_ids: int) -> None:
    async with factory() as session, session.begin():
        for task_id in task_ids:
            session.add(
                db.TaskState(task_id=task_id, attempts=1, solved_at=func.now(), solved_attempt=1)
            )


async def test_list_courses_counts_progress(session_factory: Factory, seeded: Seeded) -> None:
    async with session_factory() as session:
        (course,) = await services.list_courses(session)
    assert (course.id, course.slug, course.std) == (seeded.course_id, "demo", "c99")
    assert (course.lessons, course.tasks, course.attempted, course.solved) == (3, 12, 0, 0)
    async with session_factory() as session:
        first_lesson = (await services.course_outline(session, course.id)).lessons[0].id
    assert (course.lessons_closed, course.current_lesson_id) == (0, first_lesson)

    await answer(session_factory, seeded[FORMAT], ChoiceAnswer(option=0))
    await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="1"))
    await submit(session_factory, seeded[AVERAGE])
    async with session_factory() as session:
        (course,) = await services.list_courses(session)
    assert (course.attempted, course.solved) == (2, 1)


async def test_no_courses(session_factory: Factory) -> None:
    async with session_factory() as session:
        assert await services.list_courses(session) == []


async def test_outline(session_factory: Factory, seeded: Seeded) -> None:
    await answer(session_factory, seeded[FORMAT], ChoiceAnswer(option=0))
    await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="1"))
    async with session_factory() as session:
        outline = await services.course_outline(session, seeded.course_id)

    assert [lesson.slug for lesson in outline.lessons] == [
        "input-output",
        "conditions-and-loops",
        "functions",
    ]
    assert [lesson.position for lesson in outline.lessons] == [1, 2, 3]
    names = [f"{lesson.slug}/{task.slug}" for lesson in outline.lessons for task in lesson.tasks]
    assert names == list(TASKS)
    statuses = {
        f"{lesson.slug}/{task.slug}": (task.status, task.attempts)
        for lesson in outline.lessons
        for task in lesson.tasks
    }
    assert statuses[FORMAT] == ("solved", 1)
    assert statuses[RECURSIVE_SUM] == ("attempted", 1)
    assert statuses[AVERAGE] == ("untouched", 0)
    first = outline.lessons[0].tasks[1]
    assert (first.type, first.title, first.difficulty) == ("choice", TASKS[FORMAT].title, 1)


async def test_outline_tells_tasks_solved_on_the_first_try(
    session_factory: Factory, seeded: Seeded
) -> None:
    await answer(session_factory, seeded[FORMAT], ChoiceAnswer(option=0))
    # A wrong answer once the task is solved takes nothing back.
    await answer(session_factory, seeded[FORMAT], ChoiceAnswer(option=1))
    await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="1"))
    await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="10"))
    async with session_factory() as session:
        outline = await services.course_outline(session, seeded.course_id)
    found = {
        f"{lesson.slug}/{task.slug}": (task.status, task.first_try)
        for lesson in outline.lessons
        for task in lesson.tasks
    }
    assert found[FORMAT] == ("solved", True)
    assert found[RECURSIVE_SUM] == ("solved", False)
    assert found[AVERAGE] == ("untouched", False)


async def test_outline_hides_archived_lessons_and_tasks(
    session_factory: Factory, seeded: Seeded
) -> None:
    await archive_task(session_factory, seeded[AVERAGE])
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Lesson).where(db.Lesson.slug == "functions").values(archived_at=func.now())
        )
    async with session_factory() as session:
        outline = await services.course_outline(session, seeded.course_id)
        (course,) = await services.list_courses(session)
    assert [lesson.slug for lesson in outline.lessons] == ["input-output", "conditions-and-loops"]
    assert "average" not in [task.slug for task in outline.lessons[0].tasks]
    assert (course.lessons, course.tasks) == (2, 7)


async def test_a_lesson_closes_at_80_percent(session_factory: Factory, seeded: Seeded) -> None:
    async def outline() -> services.CourseOutline:
        async with session_factory() as session:
            return await services.course_outline(session, seeded.course_id)

    def progress(lesson: services.LessonOutline) -> tuple[int, int, int, bool]:
        return (lesson.solved, lesson.required, lesson.remaining, lesson.closed)

    found = await outline()
    first, second, _ = found.lessons
    # 80 % of 4 tasks, rounded up: all 4.
    assert progress(first) == (0, 4, 4, False)
    assert found.current_lesson_id == first.id

    await mark_solved(session_factory, seeded[INTEGER_DIVISION], seeded[FORMAT], seeded[SECONDS])
    found = await outline()
    assert progress(found.lessons[0]) == (3, 4, 1, False)  # 75 %
    assert found.current_lesson_id == first.id

    # Solving in a later lesson does not move the current one.
    await mark_solved(session_factory, seeded[BINARY])
    assert (await outline()).current_lesson_id == first.id

    await mark_solved(session_factory, seeded[AVERAGE])
    found = await outline()
    assert progress(found.lessons[0]) == (4, 4, 0, True)
    assert found.current_lesson_id == second.id
    assert progress(found.lessons[2]) == (1, 4, 3, False)
    async with session_factory() as session:
        (course,) = await services.list_courses(session)
    assert (course.lessons_closed, course.current_lesson_id) == (1, second.id)


async def test_archived_tasks_do_not_count_and_empty_lessons_are_skipped(
    session_factory: Factory, seeded: Seeded
) -> None:
    # Lesson 1 without `average`: 3 tasks, all 3 needed; `average` solved does not count.
    await archive_task(session_factory, seeded[AVERAGE])
    await mark_solved(
        session_factory, seeded[AVERAGE], seeded[INTEGER_DIVISION], seeded[FORMAT], seeded[SECONDS]
    )
    # Lesson 2 without tasks at all.
    async with session_factory() as session, session.begin():
        lesson_id = await session.scalar(
            select(db.Lesson.id).where(db.Lesson.slug == "conditions-and-loops")
        )
        await session.execute(
            update(db.Task).where(db.Task.lesson_id == lesson_id).values(archived_at=func.now())
        )
    async with session_factory() as session:
        outline = await services.course_outline(session, seeded.course_id)
        (course,) = await services.list_courses(session)
    first, empty, third = outline.lessons
    assert (len(first.tasks), first.solved, first.required, first.closed) == (3, 3, 3, True)
    assert (empty.tasks, empty.required, empty.closed) == ([], 0, False)
    assert outline.current_lesson_id == third.id
    assert (course.lessons_closed, course.current_lesson_id) == (1, third.id)

    await mark_solved(session_factory, *(seeded[name] for name in TASKS if "functions/" in name))
    async with session_factory() as session:
        outline = await services.course_outline(session, seeded.course_id)
        (course,) = await services.list_courses(session)
    assert outline.current_lesson_id is None
    assert (course.lessons_closed, course.current_lesson_id) == (2, None)


async def test_unknown_course(session_factory: Factory) -> None:
    with pytest.raises(NotFound):
        async with session_factory() as session:
            await services.course_outline(session, 42)


# --------------------------------------------------------------------------------------
# Opening a task
# --------------------------------------------------------------------------------------


async def test_open_task_records_it(session_factory: Factory, seeded: Seeded) -> None:
    async with session_factory() as session:
        first = await services.open_task(session, seeded[BINARY])
    async with session_factory() as session:
        second = await services.open_task(session, seeded[BINARY])

    assert first.progress.first_opened_at == first.progress.last_opened_at
    assert second.progress.first_opened_at == first.progress.first_opened_at
    assert second.progress.last_opened_at is not None
    assert first.progress.last_opened_at is not None
    assert second.progress.last_opened_at > first.progress.last_opened_at
    assert first.progress.status == "untouched"
    async with session_factory() as session:
        opened = (
            await session.scalars(select(db.Event).where(db.Event.kind == "task_opened"))
        ).all()
    assert [event.payload for event in opened] == [
        {"type": "program", "version": 1, "first": True},
        {"type": "program", "version": 1, "first": False},
    ]
    assert {event.task_id for event in opened} == {seeded[BINARY]}


async def test_task_view_records_nothing(session_factory: Factory, seeded: Seeded) -> None:
    async with session_factory() as session:
        view = await services.task_view(session, seeded[BINARY])
    assert view.progress.first_opened_at is None
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(db.Event)) == 1  # import


async def test_unknown_task(session_factory: Factory, seeded: Seeded) -> None:
    for call in (services.open_task, services.task_view, services.reveal_hint):
        with pytest.raises(NotFound):
            async with session_factory() as session:
                await call(session, 123_456)


async def test_archived_task_is_reachable_only_with_submissions(
    session_factory: Factory, seeded: Seeded
) -> None:
    await submit(session_factory, seeded[SUM_TO_N])
    await archive_task(session_factory, seeded[SUM_TO_N])
    await archive_task(session_factory, seeded[DIGIT_SUM])

    async with session_factory() as session:
        view = await services.open_task(session, seeded[SUM_TO_N])
    assert view.archived
    async with session_factory() as session:
        history = await services.task_history(session, seeded[SUM_TO_N])
    assert len(history) == 1
    with pytest.raises(NotFound):
        async with session_factory() as session:
            await services.open_task(session, seeded[DIGIT_SUM])
    with pytest.raises(NotFound):
        async with session_factory() as session:
            await services.task_history(session, seeded[DIGIT_SUM])


# --------------------------------------------------------------------------------------
# Submissions and history
# --------------------------------------------------------------------------------------


async def test_history_newest_first_with_paging(session_factory: Factory, seeded: Seeded) -> None:
    ids = [(await submit(session_factory, seeded[AVERAGE])).id for _ in range(3)]
    async with session_factory() as session:
        await services.run_custom(
            session, seeded[AVERAGE], services.RunInput(source=SOURCE), queue_limit=100
        )
    await submit(session_factory, seeded[BINARY])

    async with session_factory() as session:
        everything = await services.task_history(session, seeded[AVERAGE])
        submits = await services.task_history(session, seeded[AVERAGE], kind="submit")
        page = await services.task_history(session, seeded[AVERAGE], kind="submit", limit=2)
        rest = await services.task_history(
            session, seeded[AVERAGE], kind="submit", before=page[-1].id
        )
    assert [s.kind for s in everything] == ["run", "submit", "submit", "submit"]
    assert [s.id for s in submits] == ids[::-1]
    assert [s.attempt for s in submits] == [3, 2, 1]
    assert [s.id for s in page] == ids[:0:-1]
    assert [s.id for s in rest] == ids[:1]
    assert all(s.version == 1 for s in everything)


async def test_get_submission(session_factory: Factory, seeded: Seeded) -> None:
    created = await submit(session_factory, seeded[AVERAGE])
    async with session_factory() as session:
        view = await services.get_submission(session, created.id)
    assert view == created
    with pytest.raises(NotFound):
        async with session_factory() as session:
            await services.get_submission(session, created.id + 100)


async def test_hidden_tests_are_redacted(session_factory: Factory, seeded: Seeded) -> None:
    created = await submit(session_factory, seeded[AVERAGE])
    result = wrong_on_every_test("average", 5)
    tests = list(result.debug.tests)  # type: ignore[union-attr]
    finding = SanitizerFinding(
        kind=SanitizerKind.INTEGER_OVERFLOW,
        message="<secret message>",
        file="solution.c",
        line=7,
        report="<secret report>",
    )
    tests[4] = tests[4].model_copy(update={"verdict": Verdict.SAN, "sanitizer": finding})
    result = result.model_copy(
        update={"debug": result.debug.model_copy(update={"tests": tests})}  # type: ignore[union-attr]
    )
    await finish_with(session_factory, created.id, result)
    async with session_factory() as session:
        view = await services.get_submission(session, created.id)

    assert isinstance(view.result, PublicJudgeResult)
    assert view.result.debug is not None
    shown = view.result.debug.tests
    assert [test.visible for test in shown] == [True, True, False, False, False]
    visible = shown[0]
    assert visible.input == "2 2 2\n"
    assert visible.expected == expected_output("average", 0).decode()
    assert visible.stdout == "<actual average #0>\n"
    assert visible.stderr == "<stderr average #0>\n"
    assert visible.check is not None
    for test in shown[2:]:
        assert (test.input, test.expected, test.stdout, test.stderr, test.check) == (
            None,
            None,
            None,
            None,
            None,
        )
        assert test.verdict in (Verdict.WA, Verdict.SAN)
        assert test.cpu_time_ms == 1.5
    assert shown[4].sanitizer is not None
    assert (shown[4].sanitizer.kind, shown[4].sanitizer.line) == (SanitizerKind.INTEGER_OVERFLOW, 7)
    dumped = view.model_dump_json()
    for index in (2, 3, 4):
        assert f"average #{index}" not in dumped
    hidden_inputs = [t.input.decode() for t in TASKS[AVERAGE].tests if not t.visible]  # type: ignore[union-attr]
    for text in hidden_inputs:
        assert json.dumps(text)[1:-1] not in dumped
    assert "<secret" not in dumped


async def test_a_result_that_no_longer_loads_is_left_out(
    session_factory: Factory, seeded: Seeded
) -> None:
    created = await submit(session_factory, seeded[AVERAGE])
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Submission)
            .where(db.Submission.id == created.id)
            .values(status="done", result={"verdict": "nonsense"})
        )
    async with session_factory() as session:
        view = await services.get_submission(session, created.id)
    assert view.status == "done"
    assert view.result is None


# --------------------------------------------------------------------------------------
# Waiting for a submission
# --------------------------------------------------------------------------------------


async def test_wait_returns_when_the_submission_finishes(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    created = await submit(session_factory, seeded[AVERAGE])
    watcher = CompletionWatcher(app_database_url)
    try:

        async def wait() -> services.SubmissionView:
            async with session_factory() as session:
                return await services.wait_for_submission(session, watcher, created.id, 20)

        started = time.monotonic()
        waiting = asyncio.create_task(wait())
        await asyncio.sleep(0.3)
        assert not waiting.done()
        await finish_with(session_factory, created.id, wrong_on_every_test("average", 5))
        view = await asyncio.wait_for(waiting, 5)
        assert view.status == "done"
        assert time.monotonic() - started < 3  # woken by the notification, not by polling
        assert watcher.listening
    finally:
        await watcher.close()


async def test_wait_times_out_with_the_current_state(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    created = await submit(session_factory, seeded[AVERAGE])
    watcher = CompletionWatcher(app_database_url)
    try:
        started = time.monotonic()
        async with session_factory() as session:
            view = await services.wait_for_submission(session, watcher, created.id, 0.4)
        assert view.status == "queued"
        assert 0.35 < time.monotonic() - started < 3
    finally:
        await watcher.close()


async def test_wait_polls_without_notifications(session_factory: Factory, seeded: Seeded) -> None:
    created = await submit(session_factory, seeded[AVERAGE])
    watcher = CompletionWatcher("postgresql+asyncpg://clern:clern@127.0.0.1:1/none")

    async def wait() -> services.SubmissionView:
        async with session_factory() as session:
            return await services.wait_for_submission(session, watcher, created.id, 10)

    waiting = asyncio.create_task(wait())
    try:
        await asyncio.sleep(0.2)
        # No notification can arrive: the watcher has no connection.
        async with session_factory() as session, session.begin():
            await session.execute(
                update(db.Submission).where(db.Submission.id == created.id).values(status="error")
            )
        view = await asyncio.wait_for(waiting, 5)
        assert view.status == "error"
        assert not watcher.listening
    finally:
        waiting.cancel()
        await watcher.close()


async def test_wait_for_a_finished_submission_returns_at_once(
    session_factory: Factory, seeded: Seeded
) -> None:
    done = await answer(session_factory, seeded[FORMAT], ChoiceAnswer(option=1))
    watcher = CompletionWatcher("postgresql+asyncpg://clern:clern@127.0.0.1:1/none")
    started = time.monotonic()
    async with session_factory() as session:
        view = await services.wait_for_submission(session, watcher, done.id, 10)
    assert view.verdict == "WA"
    assert time.monotonic() - started < 6  # one failed connection attempt at most
    await watcher.close()
