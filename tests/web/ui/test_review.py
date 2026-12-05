"""Review in the interface: the review page in its states, the way through the queue
(`/review/next`), the header links, a task page on review and the line under a result."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio

from clern.services.days import study_day
from clern.web.ui import wording as W
from clern.web.ui.present import day as day_label

from ...services.support import (
    FORMAT,
    RECURSIVE_SUM,
    Seeded,
    midday_zone,
    move_back,
    schedule_concepts,
)
from .support import Factory, Page, Start, page, post_form

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

MIDDAY = midday_zone()
ZONE = ZoneInfo(MIDDAY)
SOURCE = "int main(void) { return 0; }\n"


@pytest_asyncio.fixture(loop_scope="session")
async def client(start: Start, seeded: Seeded) -> AsyncIterator[httpx.AsyncClient]:
    """The app in a zone where it is about noon: today is the same day in every check."""
    async with start(timezone=MIDDAY) as client:
        yield client


def today() -> Any:
    return study_day(datetime.now(UTC), ZONE)


async def location(client: httpx.AsyncClient, url: str) -> str:
    response = await client.get(url)
    assert response.status_code == 303, (url, response.status_code)
    return response.headers["location"]


def plain(text: str) -> str:
    """`text` as `Page.text` has it: whitespace, no-break spaces too, collapsed."""
    return re.sub(r"\s+", " ", text).strip()


def nav(found: Page) -> list[str]:
    return [element.attrs["href"] for element in found.find("a", class_="site-nav__link")]


# --------------------------------------------------------------------------------------
# The review page and the way through it
# --------------------------------------------------------------------------------------


async def test_the_review_page_with_nothing_scheduled(client: httpx.AsyncClient) -> None:
    found = await page(client, "/review")
    assert nav(found) == ["/review"]
    assert found.find("a", class_="site-nav__link", href="/review", aria_current="page")
    assert not found.find(class_="site-nav__count")
    assert "Повторять пока нечего" in found.text
    assert not found.find(class_="review-upcoming")
    assert found.find("details", class_="review-rules")
    for rule in W.REVIEW_RULES:
        assert rule in found.text
    assert await location(client, "/review/next") == "/review"


async def test_the_review_queue(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    fmt, rsum = seeded[FORMAT], seeded[RECURSIVE_SUM]
    await post_form(client, f"/tasks/{fmt}/answer", {"option": "0"})
    await post_form(client, f"/tasks/{rsum}/answer", {"text": "10"})

    # Solved today: their topics come back tomorrow.
    found = await page(client, "/review")
    assert "На сегодня всё повторено" in found.text
    tomorrow = today() + timedelta(days=1)
    assert plain(f"Следующее повторение — завтра, {day_label(tomorrow, today())}.") in found.text
    assert plain(W.review_upcoming(2, 2)) in found.text
    assert not found.find(class_="site-nav__count")

    # Due today, but attempted just now: a new attempt would not count yet.
    await schedule_concepts(session_factory, seeded.course_id, 2, today(), "output", "recursion")
    found = await page(client, "/review")
    assert "задачи по ним вы решали только что" in found.text
    assert "Загляните после" in found.text
    assert await location(client, "/review/next") == "/review"

    # A sitting later: both tasks are offered, the most overdue topic first.
    await schedule_concepts(
        session_factory, seeded.course_id, 2, today() - timedelta(days=1), "output"
    )
    for task_id in (fmt, rsum):
        await move_back(session_factory, task_id)
    found = await page(client, "/review")
    links = [e.attrs["href"] for e in found.find("a", class_="task-row__link")]
    assert links == [f"/tasks/{fmt}?from=review", f"/tasks/{rsum}?from=review"]
    assert found.find("a", class_="button--primary", href=f"/tasks/{fmt}?from=review")
    assert "Сегодня к повторению 2 задачи" in found.text
    assert "Урок 1." in found.text
    assert "Урок 3." in found.text
    assert "output" not in found.text
    assert "recursion" not in found.text
    assert found.find(class_="site-nav__count")
    assert "Повторение 2 задачи на сегодня" in found.text

    course = await page(client, f"/courses/{seeded.course_id}")
    assert "Повторение 2 задачи на сегодня" in course.text

    assert await location(client, "/review/next") == f"/tasks/{fmt}?from=review"
    assert await location(client, f"/review/next?after={fmt}") == f"/tasks/{rsum}?from=review"
    assert await location(client, f"/review/next?after={rsum}") == f"/tasks/{fmt}?from=review"
    for after in ("x", "-1", "0", "99999999999999999999"):
        assert await location(client, f"/review/next?after={after}") == f"/tasks/{fmt}?from=review"

    # Reviewed: one left; past it, back to the review page.
    await post_form(client, f"/tasks/{fmt}/answer", {"option": "0"})
    found = await page(client, "/review")
    assert [e.attrs["href"] for e in found.find("a", class_="task-row__link")] == [
        f"/tasks/{rsum}?from=review"
    ]
    assert await location(client, f"/review/next?after={rsum}") == "/review"
