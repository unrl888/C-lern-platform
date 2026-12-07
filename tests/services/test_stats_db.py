"""The statistics of a course on the real schema, from a small history made with the real
actions: answers, judged code, a compile error, a hint, a look at a solution, ratings,
and an earlier day. Also which course is shown, and the week over every course."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern import services
from clern.db import models as db
from clern.judge.questions import ChoiceAnswer, ShortAnswer
from clern.judge.verdicts import Verdict
from clern.runner import Worker
from clern.services import CodeInput, RatingInput
from clern.services.days import study_day
from clern.services.errors import NotFound
from clern.services.stats import ACTIVITY_DAYS, course_stats, study_week

from .support import (
    BINARY,
    FORMAT,
    RECURSIVE_SUM,
    SUM_TO_N,
    ScriptedJudge,
    Seeded,
    judge_result,
    midday_zone,
    move_back,
    record_solve,
    seed_second_course,
)

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

Factory = async_sessionmaker[AsyncSession]
ZONE = ZoneInfo(midday_zone())
SOURCE = "int main(void) { return 0; }\n"


def today() -> Any:
    return study_day(datetime.now(UTC), ZONE)


async def submit(factory: Factory, url: str, task_id: int, *results: Any) -> None:
    for result in results:
        async with factory() as session:
            await services.submit(session, task_id, CodeInput(source=SOURCE), queue_limit=100)
        worker = Worker(factory, ScriptedJudge(queue=[result]), url, zone=ZONE)
        async with worker.connected():
            assert await worker.process_next() is not None


async def answer(factory: Factory, task_id: int, given: Any) -> None:
    async with factory() as session:
        await services.answer(session, task_id, given, zone=ZONE)


async def stats(factory: Factory, course_id: int | None = None) -> services.CourseStats:
    async with factory() as session:
        return await course_stats(session, course_id, zone=ZONE)


async def test_nothing_attempted(session_factory: Factory, seeded: Seeded) -> None:
    found = await stats(session_factory)
    assert found.course is not None
    assert found.course.id == seeded.course_id
    assert not found.attempted
    assert found.started_on is None
    assert (found.tiles.solved, found.tiles.tasks, found.tiles.lessons) == (0, 12, 3)
    assert len(found.activity) == ACTIVITY_DAYS
    assert found.verdicts == found.recent == []
    assert [lesson.number for lesson in found.lessons] == [1, 2, 3]


async def test_no_courses(session_factory: Factory) -> None:
    found = await stats(session_factory)
    assert (found.course, found.courses, found.attempted) == (None, [], False)
    assert found.started_on is None
    with pytest.raises(NotFound):
        await stats(session_factory, 1)


async def test_a_small_history(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    rsum, fmt, binary, fix = (seeded[n] for n in (RECURSIVE_SUM, FORMAT, BINARY, SUM_TO_N))
    # Yesterday: a hint, a wrong answer, then the right one.
    async with session_factory() as session:
        await services.reveal_hint(session, rsum)
    await answer(session_factory, rsum, ShortAnswer(text="9"))
    await answer(session_factory, rsum, ShortAnswer(text="10"))
    async with session_factory() as session:
        await services.rate_task(session, rsum, RatingInput(difficulty="hard"))
    await move_back(session_factory, rsum, hours=24)
    # Today: a choice right away, code after a compile error, a fix after a look at the
    # solution that is still wrong.
    await answer(session_factory, fmt, ChoiceAnswer(option=0))
    async with session_factory() as session:
        await services.rate_task(session, fmt, RatingInput(difficulty="easy"))
    await submit(
        session_factory, app_database_url, binary, judge_result(Verdict.CE), judge_result()
    )
    async with session_factory() as session:
        await services.reveal_solution(session, fix)
    await submit(session_factory, app_database_url, fix, judge_result(Verdict.WA))
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.ConceptReview).where(db.ConceptReview.concept == "output").values(lapses=2)
        )

    found = await stats(session_factory)

    assert found.attempted
    assert found.today == today()
    assert found.started_on == today() - timedelta(days=1)
    assert found.tiles.model_dump() == {
        "solved": 3,
        "tasks": 12,
        "lessons_closed": 0,
        "lessons": 3,
        "first_try": 2,  # the choice, and the code (the compile error is no attempt)
        "study_days": 2,
        "streak": 2,
        "review_due": 0,
    }
    assert [(v.verdict, v.count) for v in found.verdicts] == [("OK", 3), ("WA", 2), ("CE", 1)]
    assert found.activity[-1].model_dump() == {"day": today(), "ok": 2, "not_ok": 1}
    assert found.activity[-2].model_dump() == {
        "day": today() - timedelta(days=1),
        "ok": 1,
        "not_ok": 1,
    }
    assert sum(day.ok + day.not_ok for day in found.activity) == 5

    first, second, third = found.lessons
    assert (first.solved, first.total, first.first_try, first.attempts_to_solve) == (1, 4, 1, 1)
    assert (first.felt_easy, first.felt_normal, first.felt_hard) == (1, 0, 0)
    assert (second.solved, second.total, second.attempts_to_solve) == (0, 4, None)
    assert (second.hints, second.solutions) == (0, 1)
    assert (third.solved, third.total, third.first_try, third.attempts_to_solve) == (2, 4, 1, 1.5)
    assert (third.hints, third.solutions, third.felt_hard) == (1, 0, 1)

    topics = [(t.concept, t.solved, t.total, t.first_try, t.lapses) for t in found.topics]
    assert topics[:3] == [
        ("output", 1, 1, 1, 2),  # lapses first
        ("recursion", 2, 2, 1, 0),  # 50 % on the first try
        ("functions", 1, 3, 1, 0),  # 100 %
    ]
    assert [t.concept for t in found.topics[3:]] == sorted(t.concept for t in found.topics[3:])
    assert all(t.solved == 0 for t in found.topics[3:])
    recursion = found.topics[1]
    assert (recursion.box, recursion.due_on) == (1, today() + timedelta(days=1))

    assert [(t.type, t.solved, t.total, t.first_try) for t in found.types[:2]] == [
        ("program", 1, 3, 1),
        ("choice", 1, 1, 1),
    ]
    assert [(r.task_id, r.verdict) for r in found.recent] == [
        (fix, "WA"),
        (binary, "OK"),
        (fmt, "OK"),
        (rsum, "OK"),
        (rsum, "WA"),
    ]
    assert [r.attempt for r in found.recent[:2]] == [1, 2]  # the compile error was №1


async def test_the_week_counts_every_course(
    session_factory: Factory, seeded: Seeded, tmp_path: Path
) -> None:
    async with session_factory() as session:
        week = await study_week(session, zone=ZONE)
    assert (week.today, week.streak) == (today(), 0)
    assert [day.day.weekday() for day in week.days] == list(range(7))
    assert all(day.ok == day.not_ok == 0 for day in week.days)

    other = await seed_second_course(session_factory, tmp_path)
    async with session_factory() as session:
        other_task = await session.scalar(
            select(db.Task.id)
            .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
            .where(db.Lesson.course_id == other)
            .limit(1)
        )
    assert other_task is not None
    await answer(session_factory, seeded[FORMAT], ChoiceAnswer(option=0))
    await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="9"))
    await record_solve(session_factory, other_task, hours_ago=1)

    async with session_factory() as session:
        week = await study_week(session, zone=ZONE)
    now = week.days[today().weekday()]
    assert (now.day, now.ok, now.not_ok) == (today(), 2, 1)
    assert sum(day.ok + day.not_ok for day in week.days) == 3
    assert week.streak == 1


async def test_which_course(session_factory: Factory, seeded: Seeded, tmp_path: Path) -> None:
    other = await seed_second_course(session_factory, tmp_path)
    async with session_factory() as session:
        other_task = await session.scalar(
            select(db.Task.id)
            .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
            .where(db.Lesson.course_id == other)
            .limit(1)
        )
    assert other_task is not None

    found = await stats(session_factory)  # nothing attempted: the first course
    assert found.course is not None
    assert found.course.id == seeded.course_id
    assert [c.id for c in found.courses] == [seeded.course_id, other]

    await record_solve(session_factory, other_task, hours_ago=1)
    found = await stats(session_factory)  # the course of the latest attempt
    assert found.course is not None
    assert found.course.id == other
    assert found.course.title.startswith("Второй курс")
    assert found.attempted

    found = await stats(session_factory, seeded.course_id)  # asked for
    assert found.course is not None
    assert found.course.id == seeded.course_id
    assert not found.attempted
    with pytest.raises(NotFound):
        await stats(session_factory, 999_999)
