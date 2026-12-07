"""The profile: empty, filled, and switching between courses."""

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
    # The learner's card is there from the start; the numbers wait for an attempt.
    assert found.find("svg", class_="avatar")
    assert "Ученик" in found.text  # no name is set
    assert "0 из 12 задач решено" in found.text
    assert "0 из 3 уроков закрыто" in found.text
    assert "сегодня повторять нечего" in found.text
    assert "Занимаюсь с" not in found.text
    assert "В этом курсе ещё не было попыток" in found.text
    assert found.find("a", href=f"/courses/{seeded.course_id}")
    assert sections(found) == []
    assert not found.find("input", type="radio")
    assert not found.find("svg", class_="activity__svg")
    assert not found.find("nav", class_="filters")  # one course: nothing to switch


@pytest.mark.usefixtures("session_factory")  # an empty database
async def test_no_courses(start: Start) -> None:
    async with start(timezone=midday_zone()) as client:
        found = await page(client, "/stats")
    assert "Курсов пока нет" in found.text


async def test_the_learner_is_called_by_name(start: Start, seeded: Seeded) -> None:
    async with start(timezone=midday_zone(), learner_name="  Алекс ") as client:
        profile = await page(client, "/stats")
        first = await page(client, "/")
    assert profile.find("h2", id="profile-name")
    assert "Алекс Курс «" in profile.text
    assert "Ученик" not in profile.text
    assert "Привет, Алекс" in first.text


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
        "stats-activity",
        "stats-lessons",
        "stats-types",
        "stats-topics",
        "stats-verdicts",
        "stats-weeks",
        "stats-recent",
    ]
    # Below the activity the sections are behind four tabs, the progress first.
    radios = found.find("input", type="radio", name="profile")
    assert [radio.attrs["id"] for radio in radios] == [
        "tab-progress",
        "tab-topics",
        "tab-verdicts",
        "tab-history",
    ]
    assert [radio.attrs["id"] for radio in radios if "checked" in radio.attrs] == ["tab-progress"]
    assert {radio.attrs["form"] for radio in radios} == {"tabs"}
    assert found.find("form", id="tabs")
    text = found.text
    today = study_day(datetime.now(UTC), ZoneInfo(midday_zone()))
    # The learner's card.
    assert "3 из 12 задач решено" in text
    assert "0 из 3 уроков закрыто" in text
    assert "67 % с первой попытки" in text  # the choice and the code; not the short answer
    assert "серия 1 день · 1 день занятий" in text
    assert f"Занимаюсь с {day_label(today, today)}".replace("\xa0", " ") in text
    # Activity: a cell per day for half a year, with its table; today's cell says what
    # happened (in the menu's week too).
    assert len(found.find("div", class_="heatmap__week")) == 26
    title = f"{day_label(today, today)}: верно — 3, с ошибкой — 1"
    assert len(found.find("span", class_="cell--day", title=title)) == 1
    assert len(found.find("span", class_="cell--l2", title=title)) == 2
    assert len(found.find("details", class_="stats-table-toggle")) == 2  # days, lessons
    assert "4 проверки за полгода" in text
    assert "1 день занятий" in text
    assert "Серия 1 день" in text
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
    # Lessons: a bar each, a link to the lesson; the first is the one to go on with.
    assert len(found.find("li", class_="bar-list__row--lesson")) == 3
    assert len(found.find("a", class_="bar-list__name")) == 3
    assert len(found.find("span", class_="stats-current")) == 1
    assert "1/4 решено" in text
    assert len(found.find("li", class_="bar-list__row--type")) == 10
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
    assert "1 из 12 задач решено" in found.text
    found = await page(client, f"/stats?course={seeded.course_id}")
    assert found.find("a", href=f"/stats?course={seeded.course_id}", aria_current="page")
    assert "В этом курсе ещё не было попыток" in found.text
    # Not a number: ignored. No such course: 404.
    found = await page(client, "/stats?course=abc")
    assert found.find("a", href=f"/stats?course={other}", aria_current="page")
    await page(client, "/stats?course=999999", 404)
