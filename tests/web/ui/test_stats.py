"""The statistics page: empty, filled, and switching between courses."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from clern.db import models as db
from clern.judge.verdicts import Verdict
from clern.services.days import study_day
from clern.web.ui import wording as W
from clern.web.ui.present import day as day_label

from ...services.support import (
    BINARY,
    FORMAT,
    RECURSIVE_SUM,
    ScriptedJudge,
    Seeded,
    judge_result,
    midday_zone,
    record_solve,
    seed_second_course,
)
from .support import Factory, Page, Start, page, post_form, process, submission_id

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

SOURCE = "int main(void) { return 0; }\n"


@pytest_asyncio.fixture(loop_scope="session")
async def client(start: Start, seeded: Seeded) -> AsyncIterator[httpx.AsyncClient]:
    async with start(timezone=midday_zone()) as client:
        yield client


def sections(found: Page) -> list[str]:
    return [e.attrs["id"] for e in found.find("h2") if e.attrs.get("id", "").startswith("stats-")]


async def test_nothing_attempted(client: httpx.AsyncClient, seeded: Seeded) -> None:
    found = await page(client, "/stats")
    assert found.find("a", class_="menu__link", href="/stats", aria_current="page")
    assert "В этом курсе ещё не было попыток" in found.text
    assert found.find("a", href=f"/courses/{seeded.course_id}")
    assert sections(found) == []
    assert not found.find("svg", class_="activity__svg")
    assert not found.find("nav", class_="filters")  # one course: nothing to switch


@pytest.mark.usefixtures("session_factory")  # an empty database
async def test_no_courses(start: Start) -> None:
    async with start(timezone=midday_zone()) as client:
        found = await page(client, "/stats")
    assert "Курсов пока нет" in found.text


async def test_a_course_with_attempts(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory, app_database_url: str
) -> None:
    await post_form(client, f"/tasks/{seeded[FORMAT]}/answer", {"option": "0"})
    await post_form(client, f"/tasks/{seeded[RECURSIVE_SUM]}/answer", {"text": "9"})
    await post_form(client, f"/tasks/{seeded[RECURSIVE_SUM]}/answer", {"text": "10"})
    for _ in range(2):
        submission_id(
            await post_form(client, f"/tasks/{seeded[BINARY]}/submit", {"source": SOURCE})
        )
    judge = ScriptedJudge(queue=[judge_result(Verdict.CE), judge_result()])
    await process(session_factory, app_database_url, judge, 2)
    async with session_factory() as session:
        last = await session.scalar(select(db.Submission.id).order_by(db.Submission.id.desc()))

    found = await page(client, "/stats")

    assert sections(found) == [
        "stats-summary",
        "stats-activity",
        "stats-weeks",
        "stats-verdicts",
        "stats-topics",
        "stats-lessons",
        "stats-types",
        "stats-recent",
    ]
    text = found.text
    assert "Решено задач 3 из 12" in text
    assert "С первой попытки 67 %" in text  # the choice and the code; not the short answer
    assert "Дней занятий 1 1 день подряд" in text
    # Activity: a cell per day for half a year, with its table; today's cell says what
    # happened (in the tile's row of the last days and in the menu's week too).
    assert len(found.find("div", class_="heatmap__week")) == 26
    today = study_day(datetime.now(UTC), ZoneInfo(midday_zone()))
    title = f"{day_label(today, today)}: верно — 3, с ошибкой — 1"
    cells = found.find("span", class_="cell--l2", title=title)
    assert len(cells) == 3
    assert found.find("details", class_="stats-table-toggle")
    assert "4 попытки за полгода" in text
    assert "1 день занятий" in text
    # And a column per week for twelve weeks.
    (svg,) = found.find("svg", class_="activity__svg")
    assert svg.attrs["role"] == "img"
    assert svg.attrs["viewbox"] == "0 0 120 100"  # the parser lowercases names
    assert len(found.find("g", class_="activity__week")) == 12
    assert len(found.find("rect", class_="chart-bar--ok")) == 1  # this week
    assert len(found.find("rect", class_="chart-bar")) == 2  # with the part for errors
    assert "За 12 недель: верно — 3, с ошибкой — 1" in text
    # Verdicts, named as elsewhere.
    for code in ("OK", "WA", "CE"):
        assert W.verdict(code).title in text
    assert "3 · 60 %" in text  # OK: 3 of 5
    assert len(found.find("svg", class_="verdict-bars__svg")) == 3
    # Lessons: the first is the one to go on with, the second has nothing solved.
    assert "Текущий" in text
    assert "Не начат" in text
    # Topics: labels in code.
    assert found.find("code")
    assert "recursion" in text
    # The latest judged attempts link to their pages; the compile error is not there.
    assert found.find("a", href=f"/submissions/{last}")
    assert len(found.find("a", href=f"/submissions/{last - 1}")) == 0
    assert found.find("a", href="/review")


async def test_switching_courses(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory, tmp_path: Path
) -> None:
    other = await seed_second_course(session_factory, tmp_path)
    found = await page(client, "/stats")
    links = found.find("a", class_="filters__item")
    assert [link.attrs["href"] for link in links] == [
        f"/stats?course={seeded.course_id}",
        f"/stats?course={other}",
    ]
    assert found.find("a", href=f"/stats?course={seeded.course_id}", aria_current="page")

    async with session_factory() as session:
        task_id = await session.scalar(
            select(db.Task.id)
            .join(db.Lesson, db.Lesson.id == db.Task.lesson_id)
            .where(db.Lesson.course_id == other)
            .limit(1)
        )
    assert task_id is not None
    await record_solve(session_factory, task_id, hours_ago=1)
    # The course of the latest attempt by default; any by its link.
    found = await page(client, "/stats")
    assert found.find("a", href=f"/stats?course={other}", aria_current="page")
    assert "Второй курс" in found.text
    assert "Решено задач 1 из 12" in found.text
    found = await page(client, f"/stats?course={seeded.course_id}")
    assert found.find("a", href=f"/stats?course={seeded.course_id}", aria_current="page")
    assert "В этом курсе ещё не было попыток" in found.text
    # Not a number: ignored. No such course: 404.
    found = await page(client, "/stats?course=abc")
    assert found.find("a", href=f"/stats?course={other}", aria_current="page")
    await page(client, "/stats?course=999999", 404)
