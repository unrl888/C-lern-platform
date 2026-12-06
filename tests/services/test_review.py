"""The review schedule on the real schema: what finished attempts do to `concept_reviews`
through both callers of `apply_outcome` (answers in the web process, code in the runner),
the `concept_reviewed` event and the note under a result, concurrent finishes, today's
queue and whether a task is on review."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern import services
from clern.db import models as db
from clern.judge.questions import ChoiceAnswer, ShortAnswer
from clern.judge.verdicts import Verdict
from clern.runner import Worker
from clern.services import CodeInput, ReviewNote, RunInput
from clern.services.days import study_day
from clern.services.review import review_queue, task_review

from .support import (
    AVERAGE,
    BINARY,
    DIGIT_SUM,
    FORMAT,
    RECURSIVE_SUM,
    SUM_AND_MAX,
    SUM_TO_N,
    ScriptedJudge,
    Seeded,
    judge_result,
    midday_zone,
    move_back,
    record_solve,
    schedule_concepts,
)

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

Factory = async_sessionmaker[AsyncSession]
SOURCE = "int main(void) { return 0; }\n"


ZONE = ZoneInfo(midday_zone())


def today() -> date:
    return study_day(datetime.now(UTC), ZONE)


def day(offset: int) -> date:
    return today() + timedelta(days=offset)


# --------------------------------------------------------------------------------------
# Two ways an attempt finishes
# --------------------------------------------------------------------------------------


async def process(factory: Factory, url: str, *results: Any) -> None:
    """The runner finishes the queued submissions with `results`, in order."""
    worker = Worker(factory, ScriptedJudge(queue=list(results)), url, zone=ZONE)
    async with worker.connected():
        for _ in results:
            assert await worker.process_next() is not None


@dataclass(frozen=True)
class Path:
    """How an attempt on `task` is made and finished: an answer, checked in the web
    process, or code, judged by the runner."""

    name: str
    task: str
    concepts: tuple[str, ...]

    async def attempt(
        self, factory: Factory, seeded: Seeded, url: str, verdict: Verdict = Verdict.OK
    ) -> services.SubmissionView:
        task_id = seeded[self.task]
        async with factory() as session:
            if self.name == "answer":
                given = ShortAnswer(text="10" if verdict == Verdict.OK else "9")
                return await services.answer(session, task_id, given, zone=ZONE)
            view = await services.submit(
                session, task_id, CodeInput(source=SOURCE), queue_limit=100
            )
        await process(factory, url, judge_result(verdict))
        async with factory() as session:
            return await services.get_submission(session, view.id)


PATHS = [
    Path("answer", RECURSIVE_SUM, ("recursion",)),
    Path("runner", BINARY, ("functions", "recursion")),
]


@pytest.fixture(params=PATHS, ids=[path.name for path in PATHS])
def path(request: pytest.FixtureRequest) -> Path:
    found: Path = request.param
    return found


# --------------------------------------------------------------------------------------
# Reading and arranging the schedule
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    box: int
    due_on: date
    successes: int = 0
    lapses: int = 0


async def schedule(factory: Factory) -> dict[str, Row]:
    async with factory() as session:
        rows = (await session.scalars(select(db.ConceptReview))).all()
    return {row.concept: Row(row.box, row.due_on, row.successes, row.lapses) for row in rows}


async def reviewed(factory: Factory) -> list[db.Event]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(db.Event)
                    .where(db.Event.kind == "concept_reviewed")
                    .order_by(db.Event.id)
                )
            ).all()
        )


async def actions(factory: Factory) -> list[tuple[str, str]]:
    return [(e.payload["concept"], e.payload["action"]) for e in await reviewed(factory)]


async def hint(factory: Factory, task_id: int) -> None:
    async with factory() as session:
        await services.reveal_hint(session, task_id)


async def solved_earlier(factory: Factory, seeded: Seeded, url: str, path: Path) -> None:
    """The task was solved in an earlier sitting; its concepts were entered then."""
    await path.attempt(factory, seeded, url)
    await move_back(factory, seeded[path.task])


# --------------------------------------------------------------------------------------
# Evidence, through both paths
# --------------------------------------------------------------------------------------


async def test_a_first_fresh_solve_enters_the_concepts(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    view = await path.attempt(session_factory, seeded, app_database_url)
    assert view.verdict == "OK"
    assert await schedule(session_factory) == {c: Row(1, day(1)) for c in path.concepts}
    events = await reviewed(session_factory)
    assert [e.payload for e in events] == [
        {
            "course_id": seeded.course_id,
            "concept": concept,
            "action": "entered",
            "box_before": None,
            "box_after": 1,
            "due_on": day(1).isoformat(),
            "study_day": today().isoformat(),
        }
        for concept in path.concepts
    ]
    assert {(e.task_id, e.submission_id) for e in events} == {(seeded[path.task], view.id)}
    assert view.review is None  # entering says nothing under the result


async def test_a_fresh_success_on_a_due_concept_promotes(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await solved_earlier(session_factory, seeded, app_database_url, path)
    await schedule_concepts(session_factory, seeded.course_id, 2, day(-1), *path.concepts)

    view = await path.attempt(session_factory, seeded, app_database_url)

    assert await schedule(session_factory) == {
        c: Row(3, day(7), successes=1) for c in path.concepts
    }
    last = (await reviewed(session_factory))[-len(path.concepts) :]
    moves = [(e.payload["action"], e.payload["box_before"], e.payload["box_after"]) for e in last]
    assert moves == [("promoted", 2, 3)] * len(path.concepts)
    assert {e.submission_id for e in last} == {view.id}
    assert view.review == ReviewNote(outcome="promoted", days=7)


async def test_a_fresh_success_before_the_due_day_postpones(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await solved_earlier(session_factory, seeded, app_database_url, path)
    await schedule_concepts(session_factory, seeded.course_id, 2, day(1), *path.concepts)

    view = await path.attempt(session_factory, seeded, app_database_url)

    assert await schedule(session_factory) == {
        c: Row(2, day(3), successes=1) for c in path.concepts
    }
    assert (await actions(session_factory))[-1][1] == "postponed"
    assert view.review is None  # postponing says nothing under the result


async def test_a_helped_first_solve_only_enters(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await hint(session_factory, seeded[path.task])
    view = await path.attempt(session_factory, seeded, app_database_url)
    assert view.verdict == "OK"
    assert await schedule(session_factory) == {c: Row(1, day(1)) for c in path.concepts}
    assert {action for _, action in await actions(session_factory)} == {"entered"}


async def test_a_helped_first_solve_leaves_scheduled_concepts_alone(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    # The concepts are scheduled already, from other tasks.
    await schedule_concepts(session_factory, seeded.course_id, 3, day(0), *path.concepts)
    await hint(session_factory, seeded[path.task])
    await path.attempt(session_factory, seeded, app_database_url)
    assert await schedule(session_factory) == {c: Row(3, day(0)) for c in path.concepts}
    assert await reviewed(session_factory) == []


async def test_a_helped_success_on_a_solved_task_lapses(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await solved_earlier(session_factory, seeded, app_database_url, path)
    await schedule_concepts(session_factory, seeded.course_id, 3, day(10), *path.concepts)
    await hint(session_factory, seeded[path.task])

    view = await path.attempt(session_factory, seeded, app_database_url)

    assert view.verdict == "OK"
    assert await schedule(session_factory) == {c: Row(2, day(1), lapses=1) for c in path.concepts}
    assert (await actions(session_factory))[-1][1] == "lapsed"
    assert view.review == ReviewNote(outcome="lapsed", days=1)


async def test_help_from_an_earlier_sitting_does_not_count(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await hint(session_factory, seeded[path.task])
    await solved_earlier(session_factory, seeded, app_database_url, path)  # the hint too
    await schedule_concepts(session_factory, seeded.course_id, 1, day(0), *path.concepts)

    await path.attempt(session_factory, seeded, app_database_url)

    assert {row.box for row in (await schedule(session_factory)).values()} == {2}


async def test_a_fresh_failure_on_a_new_task_changes_nothing(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await schedule_concepts(session_factory, seeded.course_id, 2, day(0), *path.concepts)
    view = await path.attempt(session_factory, seeded, app_database_url, Verdict.WA)
    assert view.verdict == "WA"
    assert await schedule(session_factory) == {c: Row(2, day(0)) for c in path.concepts}
    assert await reviewed(session_factory) == []
    assert view.review is None


async def test_a_fresh_failure_on_a_solved_task_lapses(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await solved_earlier(session_factory, seeded, app_database_url, path)
    await schedule_concepts(session_factory, seeded.course_id, 1, day(5), *path.concepts)

    view = await path.attempt(session_factory, seeded, app_database_url, Verdict.WA)

    # Box 1 cannot go lower; the topic comes back tomorrow.
    assert await schedule(session_factory) == {c: Row(1, day(1), lapses=1) for c in path.concepts}
    assert view.review == ReviewNote(outcome="lapsed", days=1)


async def test_a_retry_that_solves_enters(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await path.attempt(session_factory, seeded, app_database_url, Verdict.WA)
    await schedule_concepts(session_factory, seeded.course_id, 4, day(-2), path.concepts[0])
    view = await path.attempt(session_factory, seeded, app_database_url)
    assert view.verdict == "OK"
    # Not fresh, so no promotion; but the task is solved now, so new concepts enter.
    expected = {c: Row(1, day(1)) for c in path.concepts}
    expected[path.concepts[0]] = Row(4, day(-2))
    assert await schedule(session_factory) == expected


async def test_retries_after_solving_change_nothing(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await path.attempt(session_factory, seeded, app_database_url)  # entered
    before = await schedule(session_factory)
    await schedule_concepts(session_factory, seeded.course_id, 2, day(0), *path.concepts)
    await path.attempt(session_factory, seeded, app_database_url, Verdict.WA)
    await path.attempt(session_factory, seeded, app_database_url)
    assert before == {c: Row(1, day(1)) for c in path.concepts}
    assert await schedule(session_factory) == {c: Row(2, day(0)) for c in path.concepts}
    assert {action for _, action in await actions(session_factory)} == {"entered"}


async def test_an_attempt_within_six_hours_is_not_fresh(
    session_factory: Factory, seeded: Seeded, app_database_url: str, path: Path
) -> None:
    await path.attempt(session_factory, seeded, app_database_url)
    await move_back(session_factory, seeded[path.task], hours=5.9)
    await schedule_concepts(session_factory, seeded.course_id, 2, day(0), *path.concepts)
    await path.attempt(session_factory, seeded, app_database_url)
    assert {row.box for row in (await schedule(session_factory)).values()} == {2}


# --------------------------------------------------------------------------------------
# The runner only: compile errors, platform errors, runs, the solution
# --------------------------------------------------------------------------------------


RUNNER = PATHS[1]


async def submit_and_finish(factory: Factory, seeded: Seeded, url: str, result: Any) -> int:
    async with factory() as session:
        view = await services.submit(
            session, seeded[BINARY], CodeInput(source=SOURCE), queue_limit=100
        )
    await process(factory, url, result)
    return view.id


@pytest.mark.parametrize("verdict", [Verdict.CE, Verdict.IE])
async def test_compile_and_platform_errors_are_no_evidence(
    session_factory: Factory, seeded: Seeded, app_database_url: str, verdict: Verdict
) -> None:
    await solved_earlier(session_factory, seeded, app_database_url, RUNNER)
    await schedule_concepts(session_factory, seeded.course_id, 2, day(0), *RUNNER.concepts)

    await submit_and_finish(session_factory, seeded, app_database_url, judge_result(verdict))
    # Not a lapse: a compile error is no attempt.
    assert {row.box for row in (await schedule(session_factory)).values()} == {2}

    # ... and the next attempt is still the first of the sitting.
    await submit_and_finish(session_factory, seeded, app_database_url, judge_result())
    assert {row.box for row in (await schedule(session_factory)).values()} == {3}


async def test_runs_are_no_evidence(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    await solved_earlier(session_factory, seeded, app_database_url, RUNNER)
    await schedule_concepts(session_factory, seeded.course_id, 2, day(0), *RUNNER.concepts)
    async with session_factory() as session:
        await services.run_custom(
            session, seeded[BINARY], RunInput(source=SOURCE, stdin="5\n"), queue_limit=100
        )
    worker = Worker(session_factory, ScriptedJudge(), app_database_url, zone=ZONE)
    async with worker.connected():
        assert await worker.process_next() is not None
    assert {row.box for row in (await schedule(session_factory)).values()} == {2}

    await submit_and_finish(session_factory, seeded, app_database_url, judge_result())
    assert {row.box for row in (await schedule(session_factory)).values()} == {3}


async def test_the_solution_counts_as_help(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    await solved_earlier(session_factory, seeded, app_database_url, RUNNER)
    await schedule_concepts(session_factory, seeded.course_id, 2, day(0), *RUNNER.concepts)
    async with session_factory() as session:
        await services.reveal_solution(session, seeded[BINARY])
    await submit_and_finish(session_factory, seeded, app_database_url, judge_result())
    assert await schedule(session_factory) == {c: Row(1, day(1), lapses=1) for c in RUNNER.concepts}


async def test_a_task_shared_concept_is_reviewed_by_any_task(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    """C is cumulative: solving a new task with a due concept counts as its review."""
    await schedule_concepts(session_factory, seeded.course_id, 1, day(0), "recursion")
    await RUNNER.attempt(session_factory, seeded, app_database_url)  # binary: a new task
    found = await schedule(session_factory)
    assert found["recursion"] == Row(2, day(3), successes=1)  # promoted
    assert found["functions"] == Row(1, day(1))  # entered


# --------------------------------------------------------------------------------------
# Concurrency
# --------------------------------------------------------------------------------------


async def waiting_for_locks(factory: Factory) -> int:
    async with factory() as session:
        found = await session.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        )
    return int(found or 0)


async def until_waiting(factory: Factory, count: int) -> None:
    async with asyncio.timeout(10):
        while await waiting_for_locks(factory) < count:  # noqa: ASYNC110 - polls the server
            await asyncio.sleep(0.02)


async def test_concurrent_finishes_neither_lose_updates_nor_deadlock(
    session_factory: Factory, seeded: Seeded
) -> None:
    """Two tasks list the same two concepts in opposite orders and finish at once. A third
    transaction holds the first concept, so that both pile up behind it: the one that
    started second already holds the other concept if rows are not locked in a fixed
    order, which is a deadlock as soon as the first one gets going."""
    first, second = "x-first", "y-second"
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Task)
            .where(db.Task.id == seeded[RECURSIVE_SUM])
            .values(concepts=[first, second])
        )
        await session.execute(
            update(db.Task).where(db.Task.id == seeded[FORMAT]).values(concepts=[second, first])
        )
    await schedule_concepts(session_factory, seeded.course_id, 1, day(0), first, second)

    async def solve(task: str, given: Any) -> None:
        async with session_factory() as session:
            view = await services.answer(session, seeded[task], given, zone=ZONE)
        assert view.verdict == "OK"

    holder = session_factory()
    tasks: list[asyncio.Task[None]] = []
    try:
        await holder.begin()
        await holder.execute(
            select(db.ConceptReview).where(db.ConceptReview.concept == first).with_for_update()
        )
        tasks.append(asyncio.create_task(solve(RECURSIVE_SUM, ShortAnswer(text="10"))))
        await until_waiting(session_factory, 1)
        tasks.append(asyncio.create_task(solve(FORMAT, ChoiceAnswer(option=0))))
        await until_waiting(session_factory, 2)
        await holder.commit()
        async with asyncio.timeout(15):
            await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await holder.close()

    # Both successes landed: the first promoted (due), the second postponed (no longer due).
    assert await schedule(session_factory) == {
        first: Row(2, day(3), successes=2),
        second: Row(2, day(3), successes=2),
    }
    assert sorted(await actions(session_factory)) == sorted(
        [(first, "promoted"), (second, "promoted"), (first, "postponed"), (second, "postponed")]
    )


# --------------------------------------------------------------------------------------
# The queue and the task's review state
# --------------------------------------------------------------------------------------


async def queue(factory: Factory) -> services.ReviewQueue:
    async with factory() as session:
        return await review_queue(session, zone=ZONE)


async def test_an_empty_schedule(session_factory: Factory, seeded: Seeded) -> None:
    found = await queue(session_factory)
    assert found.model_dump() == {
        "today": today(),
        "items": [],
        "due": 0,
        "waiting": 0,
        "available_at": None,
        "next_due_on": None,
        "tomorrow": 0,
        "week": 0,
        "scheduled": 0,
        "upcoming": [],
    }


async def test_the_queue(session_factory: Factory, seeded: Seeded) -> None:
    course = seeded.course_id
    # loops: sum-to-n (fix), sum-and-max (program); accumulators: both; conditions: sum-and-max
    await record_solve(session_factory, seeded[SUM_TO_N], hours_ago=30)
    await record_solve(session_factory, seeded[SUM_AND_MAX], hours_ago=50)
    # functions, recursion: binary (solved), digit-sum (not solved)
    await record_solve(session_factory, seeded[BINARY], hours_ago=100)
    # input: average, attempted two hours ago
    await record_solve(session_factory, seeded[AVERAGE], hours_ago=2)
    await schedule_concepts(session_factory, course, 2, day(-3), "loops")
    await schedule_concepts(session_factory, course, 1, day(-1), "accumulators", "recursion")
    await schedule_concepts(session_factory, course, 1, day(0), "input")
    await schedule_concepts(session_factory, course, 3, day(0), "pointers")  # no task carries it
    await schedule_concepts(session_factory, course, 1, day(1), "output")
    await schedule_concepts(session_factory, course, 4, day(7), "arithmetic")
    await schedule_concepts(session_factory, course, 5, day(30), "conditions")

    found = await queue(session_factory)

    # loops (most overdue): sum-and-max, attempted longer ago; it covers accumulators too.
    # recursion: binary. input: waiting, average was attempted two hours ago.
    assert [item.task_id for item in found.items] == [seeded[SUM_AND_MAX], seeded[BINARY]]
    assert [item.topics for item in found.items] == [2, 1]
    # The step a task is asked at is the lowest among its due topics: loops is in box 2,
    # accumulators in box 1.
    assert [item.stage for item in found.items] == [1, 1]
    assert [item.last_attempt_on for item in found.items] == [day(-2), day(-4)]
    first = found.items[0]
    assert (first.title, first.type, first.lesson_number, first.course_id) == (
        "Сумма и максимум за один проход",
        "program",
        2,
        course,
    )
    assert (found.due, found.waiting, found.scheduled) == (5, 1, 8)
    assert found.available_at is not None
    expected = datetime.now(UTC) + timedelta(hours=4)
    assert abs((found.available_at - expected).total_seconds()) < 60
    assert (found.next_due_on, found.tomorrow, found.week) == (day(1), 1, 2)
    assert [(due.day, due.topics) for due in found.upcoming] == [
        (day(1), 1),
        (day(7), 1),
        (day(30), 1),
    ]

    # An archived task is not offered; nor is a task of an archived lesson.
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Task)
            .where(db.Task.id == seeded[SUM_AND_MAX])
            .values(archived_at=datetime.now(UTC))
        )
    found = await queue(session_factory)
    assert [item.task_id for item in found.items] == [seeded[SUM_TO_N], seeded[BINARY]]


async def test_a_queue_entry_is_not_repeated(session_factory: Factory, seeded: Seeded) -> None:
    await record_solve(session_factory, seeded[DIGIT_SUM], hours_ago=30)
    await schedule_concepts(
        session_factory, seeded.course_id, 1, day(0), "functions", "loops", "parameters"
    )
    found = await queue(session_factory)
    assert [(item.task_id, item.topics) for item in found.items] == [(seeded[DIGIT_SUM], 3)]


async def task_on_review(factory: Factory, task_id: int) -> bool:
    async with factory() as session:
        return (await task_review(session, task_id, zone=ZONE)).on_review


async def test_when_a_task_is_on_review(session_factory: Factory, seeded: Seeded) -> None:
    binary = seeded[BINARY]
    await schedule_concepts(session_factory, seeded.course_id, 2, day(0), "recursion")
    assert not await task_on_review(session_factory, binary)  # not solved

    await record_solve(session_factory, binary, hours_ago=5)
    assert not await task_on_review(session_factory, binary)  # attempted in this sitting

    await move_back(session_factory, binary, hours=2)
    assert await task_on_review(session_factory, binary)
    async with session_factory() as session:
        assert (await task_review(session, binary, zone=ZONE)).today == today()

    await schedule_concepts(session_factory, seeded.course_id, 2, day(1), "recursion")
    assert not await task_on_review(session_factory, binary)  # nothing due

    await schedule_concepts(session_factory, seeded.course_id, 2, day(0), "recursion")
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Task).where(db.Task.id == binary).values(archived_at=datetime.now(UTC))
        )
    assert not await task_on_review(session_factory, binary)  # cannot be worked on
    assert not await task_on_review(session_factory, 999_999)
