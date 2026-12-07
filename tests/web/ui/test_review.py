"""Review in the interface: the review page in its states, the way through the queue
(`/review/next`), the header links, a task page on review (what it says and what it keeps
back) and the line under a result."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio

from clern.judge.verdicts import Verdict
from clern.runner import Worker
from clern.services.days import study_day
from clern.web.ui import wording as W
from clern.web.ui.present import day as day_label

from ...services.support import (
    BINARY,
    COUNTDOWN,
    DIGIT_SUM,
    FORMAT,
    RECURSIVE_SUM,
    SECONDS,
    SUM_TO_N,
    ScriptedJudge,
    Seeded,
    judge_result,
    midday_zone,
    move_back,
    record_solve,
    schedule_concepts,
)
from .support import HTMX, Factory, Page, Start, page, parse, post_form, submission_id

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


async def finish(factory: Factory, url: str, *results: Any) -> None:
    worker = Worker(factory, ScriptedJudge(queue=list(results)), url, zone=ZONE)
    async with worker.connected():
        for _ in results:
            assert await worker.process_next() is not None


async def location(client: httpx.AsyncClient, url: str) -> str:
    response = await client.get(url)
    assert response.status_code == 303, (url, response.status_code)
    return response.headers["location"]


def plain(text: str) -> str:
    """`text` as `Page.text` has it: whitespace, no-break spaces too, collapsed."""
    return re.sub(r"\s+", " ", text).strip()


MENU = ["/", "/courses", "/review", "/stats", "/settings"]


def nav(found: Page) -> list[str]:
    return [element.attrs["href"] for element in found.find("a", class_="menu__link")]


def review_lines(found: Page) -> list[str]:
    return [
        element.attrs["class"]
        for element in found.find("p")
        if "review-line" in element.attrs.get("class", "")
    ]


# --------------------------------------------------------------------------------------
# The review page and the way through it
# --------------------------------------------------------------------------------------


async def test_the_review_page_with_nothing_scheduled(client: httpx.AsyncClient) -> None:
    found = await page(client, "/review")
    assert nav(found) == MENU
    assert found.find("a", class_="menu__link", href="/review", aria_current="page")
    assert not found.find(class_="menu__count")
    assert "Повторять пока нечего" in found.text
    assert not found.find(class_="review-upcoming")
    assert not found.find("li", class_="day")  # no calendar without a schedule
    (rules,) = found.find("details", class_="review-rules")
    assert "open" in rules.attrs  # nothing else to read here yet
    for rule in W.REVIEW_RULES:
        assert rule in found.text
    assert plain("через 1 день ступень 1 3 дня ступень 2") in found.text
    assert plain("35 дней ступень 5") in found.text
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
    assert not found.find("a", class_="review-item")
    tomorrow = today() + timedelta(days=1)
    assert plain(f"Следующее повторение — завтра, {day_label(tomorrow, today())}.") in found.text
    assert plain(W.review_upcoming(2, 2)) in found.text
    assert not found.find(class_="menu__count")
    # The calendar: four weeks from this Monday, today marked, tomorrow's topics counted.
    cells = found.find("li", class_="day")
    assert len(cells) == 28
    assert len(found.find("li", class_="day--past")) == today().weekday()
    (now,) = found.find("li", class_="day--today")
    assert now.attrs["aria-current"] == "date"
    assert now.attrs["title"] == f"Сегодня, {day_label(today(), today())}: повторять нечего"
    after = cells[cells.index(now) + 1]
    assert after.attrs["title"] == f"{day_label(tomorrow, today())}: {W.topics(2)}"
    assert "day--l2" in after.attrs["class"]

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
    links = [e.attrs["href"] for e in found.find("a", class_="review-item")]
    assert links == [f"/tasks/{fmt}?from=review", f"/tasks/{rsum}?from=review"]
    assert found.find("a", class_="button--primary", href=f"/tasks/{fmt}?from=review")
    assert plain(f"Сегодня, {day_label(today(), today())} 2 задачи из 2 тем") in found.text
    assert "Урок 1 ·" in found.text
    assert "Урок 3 ·" in found.text
    # Each on its step of the ladder, with the day it was last attempted.
    assert found.text.count("ступень 2 из 5") == 2
    assert found.text.count("решалась сегодня") == 2
    (now,) = found.find("li", class_="day--today")
    assert now.attrs["title"] == f"Сегодня, {day_label(today(), today())}: {W.topics(2)}"
    assert "output" not in found.text
    assert "recursion" not in found.text
    assert found.find(class_="menu__count")
    assert "Повторение 2 задачи на сегодня" in found.text

    course = await page(client, f"/courses/{seeded.course_id}")
    assert "Повторение 2 задачи на сегодня" in course.text

    # The first page plans the day with them: the tasks, and the topics they refresh.
    first = await page(client, "/")
    assert "и повторить две задачи" in first.text
    assert "Повторение — по двум темам, которые пора освежить." in first.text
    assert "Две темы пора освежить" in first.text
    assert first.find("a", class_="button", href="/review")
    assert first.find("a", class_="button", href="/review/next")
    names = first.find("span", class_="topic-list__name")
    assert len(names) == 2
    assert first.text.count("ступень 2 из 5") == 2
    assert "и ещё" not in first.text
    assert "Все темы расписания — на сегодня" in first.text

    assert await location(client, "/review/next") == f"/tasks/{fmt}?from=review"
    assert await location(client, f"/review/next?after={fmt}") == f"/tasks/{rsum}?from=review"
    assert await location(client, f"/review/next?after={rsum}") == f"/tasks/{fmt}?from=review"
    for after in ("x", "-1", "0", "99999999999999999999"):
        assert await location(client, f"/review/next?after={after}") == f"/tasks/{fmt}?from=review"

    # Reviewed: one left; past it, back to the review page.
    await post_form(client, f"/tasks/{fmt}/answer", {"option": "0"})
    found = await page(client, "/review")
    assert [e.attrs["href"] for e in found.find("a", class_="review-item")] == [
        f"/tasks/{rsum}?from=review"
    ]
    assert await location(client, f"/review/next?after={rsum}") == "/review"


async def test_the_header_links_are_on_every_page(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    await record_solve(session_factory, seeded[BINARY], hours_ago=30)
    await schedule_concepts(session_factory, seeded.course_id, 1, today(), "recursion")
    for url in (f"/courses/{seeded.course_id}", f"/tasks/{seeded[BINARY]}", "/review"):
        found = await page(client, url)
        assert nav(found) == MENU, url
        assert "Повторение 1 задача на сегодня" in found.text, url
    # Error pages have the links, without the number.
    for url in ("/no/such/page", "/tasks/999999", "/submissions/999999"):
        found = await page(client, url, 404)
        assert nav(found) == MENU, url
        assert not found.find(class_="menu__count"), url


# --------------------------------------------------------------------------------------
# A task on review
# --------------------------------------------------------------------------------------


def storage_keys(found: Page) -> list[str]:
    return [e.attrs["data-storage-key"] for e in found.elements if "data-storage-key" in e.attrs]


def next_links(found: Page) -> list[str]:
    return [href for href in found.urls() if href.startswith("/review/next")]


@pytest.mark.parametrize(
    ("name", "kind", "concepts"),
    [
        (BINARY, "code", ("recursion",)),
        (SECONDS, "code", ("input",)),  # a program with blanks is written in the editor too
        (COUNTDOWN, "parsons", ("loops",)),
    ],
)
async def test_a_task_on_review(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    name: str,
    kind: str,
    concepts: tuple[str, ...],
) -> None:
    task_id = seeded[name]
    plain = f"clern:{kind}:{task_id}:v1"

    found = await page(client, f"/tasks/{task_id}")  # not solved yet
    assert W.REVIEW_NOTICE not in found.text
    assert storage_keys(found) == [plain]
    assert next_links(found) == []

    await record_solve(session_factory, task_id, hours_ago=30)
    await schedule_concepts(session_factory, seeded.course_id, 2, today(), *concepts)
    found = await page(client, f"/tasks/{task_id}")
    assert W.REVIEW_NOTICE in found.text
    assert found.find("p", class_="review-notice", role="status")
    # A new draft for the review: the old one (or the solution) is not put back.
    assert storage_keys(found) == [f"{plain}:review-{today().isoformat()}"]
    assert next_links(found) == [f"/review/next?after={task_id}"]
    assert "Следующая задача" not in found.text


async def test_when_a_task_is_not_on_review(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    digits = seeded[DIGIT_SUM]
    await record_solve(session_factory, digits, hours_ago=1)  # attempted in this sitting
    await schedule_concepts(session_factory, seeded.course_id, 1, today(), "functions")
    found = await page(client, f"/tasks/{digits}")
    assert W.REVIEW_NOTICE not in found.text
    assert storage_keys(found) == [f"clern:code:{digits}:v1"]
    assert next_links(found) == []
    assert "Следующая задача" in found.text

    # Opened from the review page: the way on is the queue, whatever the task's state.
    task = seeded[SUM_TO_N]
    found = await page(client, f"/tasks/{task}?from=review")
    assert next_links(found) == [f"/review/next?after={task}"]
    assert W.REVIEW_NOTICE not in found.text
    assert storage_keys(found) == [f"clern:code:{task}:v1"]
    for other in ("reviews", "Review", "review%20"):
        found = await page(client, f"/tasks/{task}?from={other}")
        assert next_links(found) == [], other


async def answer(client: httpx.AsyncClient, task_id: int, text: str) -> int:
    return submission_id(await post_form(client, f"/tasks/{task_id}/answer", {"text": text}))


def old_attempts(found: Page) -> list[str]:
    """Links to earlier attempts and to the history of the task."""
    return [href for href in found.urls() if "/submissions/" in href or "/history" in href]


async def test_a_task_on_review_gives_nothing_away(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    rsum = seeded[RECURSIVE_SUM]  # a short answer with an explanation

    async def attempts() -> Page:
        fragment = await client.get(f"/tasks/{rsum}/attempts", headers=HTMX)
        assert fragment.status_code == 200
        return parse(fragment.text)

    first = await answer(client, rsum, "10")
    shown = [f"/submissions/{first}", f"/tasks/{rsum}/history"]
    found = await page(client, f"/tasks/{rsum}")
    assert found.find("h2", id="explanation-title")
    assert old_attempts(found) == shown
    assert old_attempts(await attempts()) == shown

    # Due for review: the explanation and the old answers would be the answer.
    await move_back(session_factory, rsum)
    await schedule_concepts(session_factory, seeded.course_id, 2, today(), "recursion")
    found = await page(client, f"/tasks/{rsum}")
    assert W.REVIEW_NOTICE in found.text
    assert not found.find("h2", id="explanation-title")
    for hidden in (found, await attempts()):
        assert old_attempts(hidden) == []
        assert plain(W.REVIEW_HIDDEN) in hidden.text
        assert hidden.find("section", id="attempts")  # still there to be refreshed
    # Hints stay behind their button: opening one is recorded and fails the review.
    assert found.find("section", id="hints")

    # The review attempt is judged: the list comes back with it, and so does the rest.
    second = await answer(client, rsum, "9")
    shown = [f"/submissions/{second}", f"/submissions/{first}", f"/tasks/{rsum}/history"]
    assert old_attempts(await attempts()) == shown
    found = await page(client, f"/tasks/{rsum}")
    assert W.REVIEW_NOTICE not in found.text
    assert W.REVIEW_HIDDEN not in found.text
    assert found.find("h2", id="explanation-title")
    assert old_attempts(found) == shown


# --------------------------------------------------------------------------------------
# The line under a result
# --------------------------------------------------------------------------------------


async def result_pages(client: httpx.AsyncClient, number: int) -> list[Page]:
    fragment = await client.get(f"/submissions/{number}/result", headers=HTMX)
    assert fragment.status_code == 200
    return [await page(client, f"/submissions/{number}"), parse(fragment.text)]


async def test_the_result_says_what_the_review_did(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    rsum = seeded[RECURSIVE_SUM]
    first = await answer(client, rsum, "10")  # entered: nothing to say
    for found in await result_pages(client, first):
        assert review_lines(found) == []

    async def due_again() -> None:
        await move_back(session_factory, rsum)
        await schedule_concepts(session_factory, seeded.course_id, 2, today(), "recursion")

    await due_again()
    promoted = await answer(client, rsum, "10")
    for found in await result_pages(client, promoted):
        assert review_lines(found) == ["review-line review-line--promoted"]
        assert plain(W.review_note("promoted", 7, True)) in found.text
        assert "не раньше чем через 7 дней" in found.text

    await due_again()
    failed = await answer(client, rsum, "9")
    for found in await result_pages(client, failed):
        assert review_lines(found) == ["review-line review-line--lapsed"]
        assert "Повторение не засчитано: тема вернётся завтра." in found.text

    await due_again()
    await post_form(client, f"/tasks/{rsum}/hints", htmx=True)
    helped = await answer(client, rsum, "10")
    for found in await result_pages(client, helped):
        assert review_lines(found) == ["review-line review-line--lapsed"]
        assert plain(W.review_note("lapsed", 1, True)) in found.text
        assert "открывались подсказки или решение" in found.text

    # With htmx the answer comes back as the fragment, with the line.
    await due_again()
    response = await post_form(client, f"/tasks/{rsum}/answer", {"text": "10"}, htmx=True)
    assert review_lines(parse(response.text)) == ["review-line review-line--promoted"]
    # No labels in the line.
    assert "recursion" not in response.text


async def test_the_result_of_judged_code_says_it_too(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory, app_database_url: str
) -> None:
    binary = seeded[BINARY]
    submission_id(await post_form(client, f"/tasks/{binary}/submit", {"source": SOURCE}))
    await finish(session_factory, app_database_url, judge_result())
    await move_back(session_factory, binary)
    await schedule_concepts(session_factory, seeded.course_id, 4, today(), "recursion", "functions")

    number = submission_id(await post_form(client, f"/tasks/{binary}/submit", {"source": SOURCE}))
    found = await page(client, f"/submissions/{number}")  # still in the queue
    assert review_lines(found) == []
    await finish(session_factory, app_database_url, judge_result(Verdict.WA))
    for found in await result_pages(client, number):
        assert review_lines(found) == ["review-line review-line--lapsed"]
        assert "Повторение не засчитано: тема вернётся завтра." in found.text
    assert re.search(r"review-line__mark", (await client.get(f"/submissions/{number}")).text)
