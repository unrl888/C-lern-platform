"""The HTML interface: every page and task type renders, and the flows work end to end
(submit, run, answer, hints, solution, rating, history), with and without htmx; the result
fragment shows every verdict and state; the course shows closed and current lessons."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update

from clern import services
from clern.db import models as db
from clern.judge.checkers import CheckOutcome, CheckResult, Mismatch, MismatchUnit
from clern.judge.result import (
    CustomRunResult,
    JudgeResult,
    Phase,
    PhaseResult,
    SanitizerFinding,
    SanitizerKind,
)
from clern.judge.rules import RuleKind, Violation
from clern.judge.verdicts import Verdict
from clern.sandbox.models import RunStatus
from clern.services import TaskView
from clern.tasks.models import ChoiceTask, MatchTask, ParsonsTask, ProgramTask
from clern.web.ui import wording as W
from clern.web.ui.markup import markdown_text

from ...services.support import (
    AVERAGE,
    BINARY,
    COUNTDOWN,
    DIGIT_SUM,
    FACTS,
    FORMAT,
    FUNCTION_TERMS,
    INTEGER_DIVISION,
    RECURSIVE_SUM,
    SECONDS,
    SUM_AND_MAX,
    SUM_TO_N,
    TRUE_CONDITIONS,
    ScriptedJudge,
    Seeded,
    compile_result,
    demo_tasks,
    judge_result,
    outcome,
    wrong_on_every_test,
)
from .support import (
    HTMX,
    Element,
    Factory,
    Page,
    Start,
    page,
    parse,
    post_form,
    process,
    submission_id,
)

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

TASKS = demo_tasks()
SOURCE = "int main(void) { return 0; }\n"
ALL_TASKS = [
    INTEGER_DIVISION,
    FORMAT,
    SECONDS,
    AVERAGE,
    TRUE_CONDITIONS,
    SUM_TO_N,
    COUNTDOWN,
    SUM_AND_MAX,
    FUNCTION_TERMS,
    RECURSIVE_SUM,
    DIGIT_SUM,
    BINARY,
]
USER_EVENTS = db.Event.kind != "content_imported"


def editor_text(found: Page) -> str:
    """The text inside the code textarea (the parser keeps it as data)."""
    return found.text


async def event_kinds(factory: Factory) -> list[str]:
    async with factory() as session:
        query = select(db.Event.kind).where(USER_EVENTS).order_by(db.Event.id)
        return list((await session.scalars(query)).all())


async def task_view(factory: Factory, task_id: int) -> TaskView:
    async with factory() as session:
        return await services.task_view(session, task_id)


async def lesson_ids(factory: Factory) -> list[int]:
    async with factory() as session:
        query = select(db.Lesson.id).order_by(db.Lesson.position)
        return list((await session.scalars(query)).all())


async def mark_solved(factory: Factory, *names: str, seeded: Seeded) -> None:
    async with factory() as session, session.begin():
        for name in names:
            session.add(
                db.TaskState(
                    task_id=seeded[name], attempts=1, solved_at=func.now(), solved_attempt=1
                )
            )


# --------------------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------------------


def menu(found: Page) -> list[str]:
    return [element.attrs["href"] for element in found.find("a", class_="menu__link")]


async def test_the_first_page_is_the_plan_for_today(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    first, second, _ = await lesson_ids(session_factory)
    course = f"/courses/{seeded.course_id}"
    found = await page(client, "/")
    assert menu(found) == ["/", "/courses", "/review", "/stats", "/settings"]
    assert found.find("a", class_="menu__link", href="/", aria_current="page")
    assert found.find("p", class_="float-chip")  # the date, over the valley
    # Nothing attempted: the first lesson is to be started with its first task.
    assert "Привет" in found.text
    assert "Начать урок 1" in found.text
    assert "В уроке 4 задачи." in found.text
    assert found.find("a", class_="button--primary", href=f"/tasks/{seeded[ALL_TASKS[0]]}")
    assert found.find("a", class_="next-row", href=f"/tasks/{seeded[ALL_TASKS[0]]}")
    assert found.find("a", href=f"{course}?lesson={first}")
    assert "0 из 4 решено" in found.text
    assert f"Дальше · задача 1 {TASKS[ALL_TASKS[0]].title}" in found.text
    assert "Сегодня повторять нечего" in found.text
    assert "Темы появятся здесь через день после первой решённой задачи." in found.text
    assert "0 дней подряд" in found.text
    assert "На этой неделе проверок ещё не было" in found.text
    assert "Повторений в расписании пока нет" in found.text
    assert len(found.find("span", class_="cell--today")) == 1

    # The first lesson closed: the second one is next.
    await mark_solved(session_factory, *ALL_TASKS[:4], seeded=seeded)
    found = await page(client, "/")
    assert "Начать урок 2" in found.text
    assert found.find("a", href=f"{course}?lesson={second}")
    assert found.find("a", class_="button--primary", href=f"/tasks/{seeded[ALL_TASKS[4]]}")

    # Every lesson closed: nothing to go on with.
    await mark_solved(session_factory, *ALL_TASKS[4:], seeded=seeded)
    found = await page(client, "/")
    assert "На сегодня всё сделано" in found.text
    assert "Все уроки закрыты. Повторять сегодня нечего." in found.text
    assert "Решено 12 из 12 задач" in found.text
    assert not found.find("a", class_="button--primary")
    assert found.find("a", class_="button", href=course)


async def test_the_first_page_once_the_day_has_begun(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    await post_form(client, f"/tasks/{seeded[FORMAT]}/answer", {"option": "0"})
    found = await page(client, "/")
    assert "Закончить урок 1" in found.text
    assert "В уроке осталось 3 задачи." in found.text
    assert "Продолжить урок" in found.text
    assert "1 из 4 решено" in found.text
    # The first task not solved yet is the next one.
    assert found.find("a", class_="button--primary", href=f"/tasks/{seeded[ALL_TASKS[0]]}")
    # The week, in the menu and on the page: one attempt today, the first day of a streak.
    assert "Серия 1 день" in found.text
    assert "1 день подряд" in found.text
    assert "1 проверка за неделю, сегодня 1" in found.text
    (cell,) = found.find("span", class_="cell--today")
    assert "cell--l1" in cell.attrs["class"]
    assert "верно — 1" in cell.attrs["title"]
    # What is solved today comes back tomorrow.
    assert "Ближайшее повторение — завтра." in found.text
    assert "Дальше: завтра 1 тема" in found.text


@pytest.mark.usefixtures("session_factory")  # an empty database
async def test_the_first_page_without_a_course(start: Start) -> None:
    async with start() as client:
        found = await page(client, "/")
        assert "Курсов пока нет" in found.text
        assert menu(found) == ["/", "/courses", "/review", "/stats", "/settings"]
        lessons = await page(client, "/courses")
    assert "Курсов пока нет" in lessons.text


async def test_the_only_course_opens_at_once(client: httpx.AsyncClient, seeded: Seeded) -> None:
    response = await client.get("/courses")
    assert response.status_code == 303
    assert response.headers["location"] == f"/courses/{seeded.course_id}"


async def test_several_courses_are_listed(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
) -> None:
    async with session_factory() as session, session.begin():
        session.add(db.Course(slug="second", title="Второй курс", description=None, std="c99"))
    found = await page(client, "/courses")
    assert found.find("a", class_="menu__link", href="/courses", aria_current="page")
    assert "Демо-курс" in found.text
    assert "Второй курс" in found.text
    assert found.find("a", href=f"/courses/{seeded.course_id}")
    first = (await lesson_ids(session_factory))[0]
    assert found.find("a", href=f"/courses/{seeded.course_id}?lesson={first}")
    assert "К текущему уроку" in found.text
    assert "закрыто 0" in found.text


def tiles(found: Page, state: str | None = None) -> list[str]:
    """The ids of the lessons' tiles, all of them or those in `state`."""
    class_ = "tile" if state is None else f"tile--{state}"
    return [element.attrs["id"] for element in found.find("a", class_=class_)]


async def test_course_page(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    course = f"/courses/{seeded.course_id}"
    lessons = await lesson_ids(session_factory)
    found = await page(client, course)
    assert found.find("a", class_="menu__link", href="/courses", aria_current="true")
    # A tile per lesson; it opens its lesson in place, and by a plain link without htmx.
    assert tiles(found) == [f"lesson-{lesson}" for lesson in lessons]
    for lesson in lessons:
        (tile,) = found.find("a", id=f"lesson-{lesson}")
        assert tile.attrs["href"] == tile.attrs["hx-get"] == f"{course}?lesson={lesson}"
        assert (tile.attrs["hx-target"], tile.attrs["hx-select"]) == ("#lessons", "#lessons")
        assert "data-address" in tile.attrs
    assert found.find("div", id="lessons")
    assert "0 из 12 задач" in found.text
    assert "уроков закрыто: 0 из 3" in found.text
    assert found.find("svg", class_="meter")
    assert W.LESSON_CLOSED_AT.replace("\xa0", " ") in found.text
    # The lesson that is open lists its tasks; the others are behind their tiles.
    for name in ALL_TASKS[:4]:
        assert TASKS[name].title in found.text
        assert found.find("a", class_="task-row", href=f"/tasks/{seeded[name]}")
    for name in ALL_TASKS[4:]:
        assert TASKS[name].title not in found.text
    for words in ("Программа", "Заполнить пропуски", "Что выведет программа"):
        assert words in found.text
    # A cell per task in the tiles and in the open lesson, none of them coloured yet.
    assert len(found.find("span", class_="cell--untouched")) == 12 + 4
    assert len(found.find("span", class_="cell--first")) == 1  # the legend's

    # The open lesson leads to the lessons on either side, in place like the tiles.
    assert not found.find("a", rel="prev")
    (after,) = found.find("a", rel="next")
    assert after.attrs["href"] == after.attrs["hx-get"] == f"{course}?lesson={lessons[1]}"
    assert after.attrs["hx-select"] == "#lessons"
    assert "data-address" in after.attrs
    assert "Следующий урок: Урок 2" in found.text

    found = await page(client, f"{course}?lesson={lessons[1]}")
    assert tiles(found, "open") == [f"lesson-{lessons[1]}"]
    for name in ALL_TASKS[4:8]:
        assert found.find("a", class_="task-row", href=f"/tasks/{seeded[name]}")
    assert not found.find("a", class_="task-row", href=f"/tasks/{seeded[ALL_TASKS[0]]}")
    assert "Собрать из строк" in found.text
    ((before,), (after,)) = found.find("a", rel="prev"), found.find("a", rel="next")
    assert before.attrs["href"] == f"{course}?lesson={lessons[0]}"
    assert after.attrs["href"] == f"{course}?lesson={lessons[2]}"
    found = await page(client, f"{course}?lesson={lessons[2]}")
    assert found.find("a", rel="prev")
    assert not found.find("a", rel="next")
    # Not a lesson of the course, not a number: the current lesson.
    for lesson in ("999999", "abc", "-1", "99999999999999999999"):
        found = await page(client, f"{course}?lesson={lesson}")
        assert tiles(found, "open") == [f"lesson-{lessons[0]}"], lesson


async def test_course_page_shows_closed_and_current_lessons(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    first, second, _ = await lesson_ids(session_factory)
    course = f"/courses/{seeded.course_id}"
    found = await page(client, course)
    # The current lesson is the one that starts open; the button leads to its first task.
    assert tiles(found, "current") == tiles(found, "open") == [f"lesson-{first}"]
    assert found.find("a", class_="tile--open", aria_current="true")
    assert tiles(found, "fresh") == tiles(found)[1:]
    assert not tiles(found, "closed")
    assert found.find("a", class_="button--primary", href=f"/tasks/{seeded[ALL_TASKS[0]]}")
    assert "Урок 1 · текущий" in found.text
    assert "Начать · задача 1" in found.text
    assert "Чтобы закрыть урок, решите ещё 4 задачи: нужно 4 из 4." in found.text

    # 3 of 4 is 75 %: still open, one task to go.
    await mark_solved(session_factory, *ALL_TASKS[:3], seeded=seeded)
    found = await page(client, course)
    assert "решите ещё 1 задачу: нужно 4 из 4" in found.text
    # Solved without a miss before: the brighter cell, in the tile and in the list of
    # tasks. The button skips what is solved.
    assert len(found.find("span", class_="cell--first")) == 3 + 3 + 1  # and the legend's
    assert found.find("a", class_="button--primary", href=f"/tasks/{seeded[ALL_TASKS[3]]}")
    assert "Продолжить · задача 4" in found.text

    await mark_solved(session_factory, ALL_TASKS[3], seeded=seeded)
    found = await page(client, course)
    assert tiles(found, "closed") == [f"lesson-{first}"]
    assert tiles(found, "current") == tiles(found, "open") == [f"lesson-{second}"]
    assert "Урок 2 · текущий" in found.text
    assert "уроков закрыто: 1 из 3" in found.text
    # A closed lesson stays open to read: no goal, the way in is its first task.
    found = await page(client, f"{course}?lesson={first}")
    assert tiles(found, "open") == [f"lesson-{first}"]
    assert "Урок 1 · закрыт" in found.text
    assert "Чтобы закрыть урок" not in found.text
    assert found.find("a", class_="button", href=f"/tasks/{seeded[ALL_TASKS[0]]}")
    assert "Открыть урок" in found.text
    assert not found.find("a", class_="button--primary")

    await mark_solved(session_factory, *ALL_TASKS[4:], seeded=seeded)
    found = await page(client, course)
    assert len(tiles(found, "closed")) == 3
    assert not tiles(found, "current")
    assert tiles(found, "open") == [f"lesson-{first}"]
    assert "уроков закрыто: 3 из 3" in found.text


async def test_every_task_type_renders(client: httpx.AsyncClient, seeded: Seeded) -> None:
    for name in ALL_TASKS:
        task = TASKS[name]
        found = await page(client, f"/tasks/{seeded[name]}")
        assert task.title in found.text, name
        assert W.TASK_TYPES[task.type] in found.text, name
        form = found.find("form", id="work-form")
        assert len(form) == 1, name
        match task.type:
            case "program" | "function" | "fix" | "fill":
                (editor,) = found.find("textarea", name="source")
                assert "data-editor" in editor.attrs
                assert editor.attrs["data-storage-key"] == f"clern:code:{seeded[name]}:v1"
                assert found.find("textarea", name="stdin")  # run on my input
                (run,) = found.find("button", formaction=f"/tasks/{seeded[name]}/run")
                assert run.attrs["hx-post"] == f"/tasks/{seeded[name]}/run"
                assert found.find("meta", name="clern-style-nonce")
            case "parsons":
                assert found.find("form", data_parsons="")
                assert len(found.find("li", class_="parsons__item")) >= 3
            case "choice":
                assert len(found.find("input", type="radio", name="option")) == len(task.options)
            case "multi":
                assert len(found.find("input", type="checkbox", name="option")) == len(task.options)
            case "match":
                assert isinstance(task, MatchTask)
                assert len(found.find("select", class_="select")) == len(task.pairs)
            case "short":
                assert found.find("input", name="text")
            case "predict":
                assert found.find("input", type="radio", name="choice")
                assert "Программа" in found.text
        if task.type not in ("program", "function", "fix", "fill"):
            assert not found.find("meta", name="clern-style-nonce"), name


async def test_code_task_shows_examples_and_limits(
    client: httpx.AsyncClient,
    seeded: Seeded,
) -> None:
    found = await page(client, f"/tasks/{seeded[AVERAGE]}")
    # The examples are a table: a number, the input under the test's name, the output.
    assert found.find("table", class_="examples__table")
    assert "1 равные числа 2 2 2" in found.text
    assert "1 2 4" in found.text
    assert "ещё на 3 скрытых тестах" in found.text
    assert "1 с на тест · 64 МБ памяти" in found.text
    # The starter code is in the editor.
    task = TASKS[AVERAGE]
    assert isinstance(task, ProgramTask)
    assert task.template
    assert task.template.splitlines()[0] in editor_text(found)
    binary = await page(client, f"/tasks/{seeded[BINARY]}")
    assert "Ограничения задачи" in binary.text
    assert "Нельзя: циклы" in binary.text
    assert "Обязательно: рекурсия" in binary.text


async def test_task_navigation(client: httpx.AsyncClient, seeded: Seeded) -> None:
    first = await page(client, f"/tasks/{seeded[INTEGER_DIVISION]}")
    assert not first.find("a", rel="prev")
    assert first.find("a", href=f"/tasks/{seeded[FORMAT]}", rel="next")
    last = await page(client, f"/tasks/{seeded[BINARY]}")
    assert last.find("a", href=f"/tasks/{seeded[DIGIT_SUM]}", rel="prev")
    assert not last.find("a", rel="next")
    assert "4 / 4 — задача 4 из 4 урока 3" in last.text
    # The lesson as a strip of cells, the open task marked.
    cells = last.find("a", class_="cell")
    assert [cell.attrs["href"] for cell in cells] == [
        f"/tasks/{seeded[name]}" for name in ALL_TASKS[8:]
    ]
    (here,) = last.find("a", class_="cell--current")
    assert (here.attrs["href"], here.attrs["aria-current"]) == (f"/tasks/{seeded[BINARY]}", "page")
    # Where the task is: the lessons, then its lesson.
    crumbs = [link.attrs["href"] for link in last.find("a") if "/courses/" in link.attrs["href"]]
    assert crumbs[0] == f"/courses/{seeded.course_id}"
    assert crumbs[1].startswith(f"/courses/{seeded.course_id}?lesson=")
    assert last.find("a", class_="menu__link", href="/courses", aria_current="true")


async def test_opening_a_task_is_recorded(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
) -> None:
    await page(client, f"/tasks/{seeded[AVERAGE]}")
    assert await event_kinds(session_factory) == ["task_opened"]


# --------------------------------------------------------------------------------------
# Submitting code
# --------------------------------------------------------------------------------------


async def test_submit_without_javascript(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    response = await post_form(client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": SOURCE})
    number = submission_id(response)

    pending = await page(client, f"/submissions/{number}")
    assert "В очереди на проверку" in pending.text
    (poll,) = pending.find(data_pending="")
    assert poll.attrs["hx-get"] == f"/submissions/{number}/result?wait=25"

    judge = ScriptedJudge()
    await process(session_factory, app_database_url, judge)
    assert judge.calls[0].source == SOURCE
    done = await page(client, f"/submissions/{number}")
    assert W.VERDICTS["OK"].title in done.text
    assert "Попытка №1" in done.text
    # A first OK enters the task's three concepts into the review schedule.
    assert await event_kinds(session_factory) == [
        "submission_created",
        *["concept_reviewed"] * 3,
        "submission_judged",
    ]


async def test_submit_with_htmx_returns_the_pending_fragment(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    response = await post_form(
        client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": SOURCE}, htmx=True
    )
    assert response.status_code == 202
    assert response.headers["hx-trigger"] == "clern-attempts-changed"
    assert "<html" not in response.text
    fragment = parse(response.text)
    (poll,) = fragment.find(data_pending="")
    number = int(poll.attrs["hx-get"].split("/")[2])

    async def finish() -> None:
        await asyncio.sleep(0.2)
        await process(session_factory, app_database_url, ScriptedJudge())

    # The long poll answers as soon as the submission is judged.
    waited, _ = await asyncio.gather(
        client.get(f"/submissions/{number}/result?wait=10", headers=HTMX), finish()
    )
    assert waited.status_code == 200
    assert waited.headers["hx-trigger"] == "clern-attempts-changed, clern-task-solved"
    assert W.VERDICTS["OK"].title in parse(waited.text).text

    attempts = await client.get(f"/tasks/{seeded[AVERAGE]}/attempts", headers=HTMX)
    assert attempts.status_code == 200
    assert "№1" in parse(attempts.text).text


async def test_pending_fragment_without_wait_answers_at_once(
    client: httpx.AsyncClient,
    seeded: Seeded,
) -> None:
    number = submission_id(
        await post_form(client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": SOURCE})
    )
    response = await client.get(f"/submissions/{number}/result", headers=HTMX)
    assert response.status_code == 200
    assert "hx-trigger" not in response.headers
    assert "В очереди" in parse(response.text).text


async def test_run_on_my_input(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    response = await post_form(
        client, f"/tasks/{seeded[AVERAGE]}/run", {"source": SOURCE, "stdin": "1 2 <b>3</b>\r\n"}
    )
    number = submission_id(response)
    judge = ScriptedJudge()
    await process(session_factory, app_database_url, judge)
    assert judge.calls[0].method == "run_custom"
    assert judge.calls[0].stdin == b"1 2 <b>3</b>\n"  # CRLF from the form becomes LF
    found = await page(client, f"/submissions/{number}")
    assert "Запуск на своём вводе" in found.text
    assert "1 2 <b>3</b>" in found.text  # the echoed output, as text
    assert "Программа завершилась нормально" in found.text

    # A run with htmx does not refresh the list of attempts.
    again = await post_form(
        client, f"/tasks/{seeded[AVERAGE]}/run", {"source": SOURCE, "stdin": ""}, htmx=True
    )
    assert again.status_code == 202
    assert "hx-trigger" not in again.headers


async def test_fill_submission(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    """A program with blanks is written in the editor like any other: the page has no
    inputs inside the code, the blanks are comments, and what is sent is the source."""
    task = await task_view(session_factory, seeded[SECONDS])
    assert task.code is not None
    assert task.code.starter.count("/* ваш код */") == 3
    assert "{{" not in task.code.starter
    found = await page(client, f"/tasks/{seeded[SECONDS]}")
    assert not found.find("input", type="text")
    assert "int hours = total /* ваш код */;" in found.text
    assert W.TASK_INSTRUCTIONS["fill"] in found.text

    source = task.code.starter.replace("/* ваш код */", "/ 60", 1)
    submission_id(await post_form(client, f"/tasks/{seeded[SECONDS]}/submit", {"source": source}))
    judge = ScriptedJudge()
    await process(session_factory, app_database_url, judge)
    assert judge.calls[0].source == source


@pytest.mark.parametrize("action", ["submit", "run"])
async def test_a_form_without_the_source_is_not_an_empty_program(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory, action: str
) -> None:
    """A page opened before blanks became comments still sends `blank-N` fields. That is
    refused with advice to reload, not judged as an empty program and counted as a try."""
    stale = {"blank-1": "/ 3600", "blank-2": "% 3600 / 60", "blank-3": "% 60"}
    response = await post_form(client, f"/tasks/{seeded[SECONDS]}/{action}", stale)
    assert response.status_code == 422
    assert W.INVALID_INPUT["wrong_input_shape"] in response.text
    async with session_factory() as session:
        assert (await session.scalars(select(db.Submission))).all() == []


async def test_parsons_submission(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    spec = TASKS[COUNTDOWN]
    assert isinstance(spec, ParsonsTask)
    task = await task_view(session_factory, seeded[COUNTDOWN])
    assert task.parsons is not None
    # Some lines repeat (`}`): any of the equal blocks will do, each used once.
    by_text: dict[str, list[int]] = {}
    for block in task.parsons.blocks:
        by_text.setdefault(block.text.strip(), []).append(block.id)
    order = [by_text[line.strip()].pop() for line in spec.blocks]
    response = await post_form(
        client, f"/tasks/{seeded[COUNTDOWN]}/submit", [("order", str(i)) for i in order]
    )
    submission_id(response)
    judge = ScriptedJudge()
    await process(session_factory, app_database_url, judge)
    assert judge.calls[0].source == ParsonsTask.assemble(spec.blocks)


async def test_parsons_without_lines_is_refused(
    client: httpx.AsyncClient,
    seeded: Seeded,
) -> None:
    response = await post_form(client, f"/tasks/{seeded[COUNTDOWN]}/submit", {}, htmx=True)
    assert response.status_code == 422
    assert W.INVALID_INPUT["empty_order"] in parse(response.text).text


# --------------------------------------------------------------------------------------
# Answers
# --------------------------------------------------------------------------------------


async def answer_page(client: httpx.AsyncClient, task_id: int, data: Any) -> Page:
    number = submission_id(await post_form(client, f"/tasks/{task_id}/answer", data))
    return await page(client, f"/submissions/{number}")


async def test_choice_answers(
    client: httpx.AsyncClient,
    seeded: Seeded,
) -> None:
    spec = TASKS[FORMAT]
    assert isinstance(spec, ChoiceTask)
    right = next(i for i, option in enumerate(spec.options) if option.correct)
    wrong = next(i for i, option in enumerate(spec.options) if not option.correct)
    found = await answer_page(client, seeded[FORMAT], {"option": str(wrong)})
    assert W.ANSWER_VERDICTS["WA"].title in found.text
    assert "Ваш ответ" in found.text
    found = await answer_page(client, seeded[FORMAT], {"option": str(right)})
    assert W.ANSWER_VERDICTS["OK"].title in found.text


async def test_a_wrong_choice_is_named_whatever_the_order_on_screen(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    # The options are reshuffled after every attempt; an answer names an option by its
    # id, so the result must show the option that was picked and its explanation.
    spec = TASKS[FORMAT]
    assert isinstance(spec, ChoiceTask)
    url = f"/tasks/{seeded[FORMAT]}/answer"
    wrong = [index for index, option in enumerate(spec.options) if not option.correct]
    orders = set()
    for index in wrong + wrong:
        task = await page(client, f"/tasks/{seeded[FORMAT]}")
        orders.add(tuple(radio.attrs["value"] for radio in task.find("input", name="option")))
        picked = spec.options[index]
        assert picked.explain is not None
        shown = markdown_text(picked.text)
        full = await answer_page(client, seeded[FORMAT], {"option": str(index)})
        assert f"Ваш ответ {shown}" in full.text
        fragment = parse((await post_form(client, url, {"option": str(index)}, htmx=True)).text)
        for found in (full, fragment):
            assert f"Вы выбрали: {shown}" in found.text
            assert markdown_text(picked.explain) in found.text
            for other in spec.options:
                if other is not picked and other.explain is not None:
                    assert markdown_text(other.explain) not in found.text
    assert len(orders) > 1


async def test_multi_answer(client: httpx.AsyncClient, seeded: Seeded) -> None:
    spec = TASKS[TRUE_CONDITIONS]
    right = [("option", str(i)) for i, option in enumerate(spec.options) if option.correct]  # type: ignore[attr-defined]
    found = await answer_page(client, seeded[TRUE_CONDITIONS], right)
    assert W.ANSWER_VERDICTS["OK"].title in found.text


async def test_match_answer(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
) -> None:
    spec = TASKS[FUNCTION_TERMS]
    assert isinstance(spec, MatchTask)
    task = await task_view(session_factory, seeded[FUNCTION_TERMS])
    assert task.match is not None
    right_ids = {item.text.strip(): item.id for item in task.match.right}
    fields = {
        f"right-{left.id}": str(right_ids[spec.pairs[left.id].right.strip()])
        for left in task.match.left
    }
    found = await answer_page(client, seeded[FUNCTION_TERMS], fields)
    assert W.ANSWER_VERDICTS["OK"].title in found.text

    fields[f"right-{task.match.left[0].id}"] = ""
    response = await post_form(client, f"/tasks/{seeded[FUNCTION_TERMS]}/answer", fields)
    assert response.status_code == 422
    assert W.FORM_ERRORS["match_all"] in parse(response.text).text


async def test_short_answer(client: httpx.AsyncClient, seeded: Seeded) -> None:
    found = await answer_page(client, seeded[RECURSIVE_SUM], {"text": "9"})
    assert W.ANSWER_VERDICTS["WA"].title in found.text
    found = await answer_page(client, seeded[RECURSIVE_SUM], {"text": " 10 "})
    assert W.ANSWER_VERDICTS["OK"].title in found.text


async def test_predict_answer(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
) -> None:
    task = await task_view(session_factory, seeded[INTEGER_DIVISION])
    assert task.predict is not None
    assert task.predict.choices is not None
    right = next(choice.id for choice in task.predict.choices if choice.text == "3\n2\n-3")
    wrong = next(choice.id for choice in task.predict.choices if choice.text == "3\n2\n-4")
    found = await answer_page(client, seeded[INTEGER_DIVISION], {"choice": str(wrong)})
    assert W.ANSWER_VERDICTS["WA"].title in found.text
    found = await answer_page(client, seeded[INTEGER_DIVISION], {"choice": str(right)})
    assert W.ANSWER_VERDICTS["OK"].title in found.text
    # Solved: the task page now shows the explanation.
    solved = await page(client, f"/tasks/{seeded[INTEGER_DIVISION]}")
    assert "Разбор" in solved.text


async def test_answer_with_htmx(client: httpx.AsyncClient, seeded: Seeded) -> None:
    response = await post_form(
        client, f"/tasks/{seeded[RECURSIVE_SUM]}/answer", {"text": "10"}, htmx=True
    )
    assert response.status_code == 200
    assert response.headers["hx-trigger"] == "clern-attempts-changed, clern-task-solved"
    assert W.ANSWER_VERDICTS["OK"].title in parse(response.text).text
    wrong = await post_form(
        client, f"/tasks/{seeded[RECURSIVE_SUM]}/answer", {"text": "9"}, htmx=True
    )
    assert wrong.headers["hx-trigger"] == "clern-attempts-changed"


@pytest.mark.parametrize(
    ("name", "data", "status", "message"),
    [
        (FORMAT, {}, 422, W.FORM_ERRORS["choose_option"]),
        (FORMAT, {"option": "x"}, 400, W.FORM_ERRORS["malformed"]),
        (TRUE_CONDITIONS, {}, 422, W.FORM_ERRORS["choose_some"]),
        (RECURSIVE_SUM, {"text": "   "}, 422, W.FORM_ERRORS["empty_answer"]),
        (RECURSIVE_SUM, {"text": "1\x000"}, 422, W.INVALID_INPUT["nul_character"]),
        (FORMAT, {"option": "9"}, 422, W.INVALID_INPUT["malformed_answer"]),
        (AVERAGE, {"text": "10"}, 422, W.INVALID_INPUT["not_a_question"]),
    ],
)
async def test_refused_answers_are_explained(
    client: httpx.AsyncClient,
    seeded: Seeded,
    name: str,
    data: dict[str, str],
    status: int,
    message: str,
) -> None:
    url = f"/tasks/{seeded[name]}/answer"
    fragment = await post_form(client, url, data, htmx=True)
    assert fragment.status_code == status
    assert "<html" not in fragment.text
    assert message in parse(fragment.text).text
    full = await post_form(client, url, data)
    assert full.status_code == status
    assert message in parse(full.text).text
    assert "<html" in full.text


# --------------------------------------------------------------------------------------
# Hints, solution, history
# --------------------------------------------------------------------------------------


def tabs(found: Page) -> list[str]:
    """The tabs of the task's card, as their labels name them."""
    return [
        element.attrs["for"].removeprefix("tab-")
        for element in found.find("label", class_="segments__item")
    ]


def open_tab(found: Page) -> str:
    """The tab of the task's card that starts open."""
    (radio,) = found.find("input", type="radio", name="side", checked="")
    return radio.attrs["id"].removeprefix("tab-")


async def test_the_tabs_of_a_task(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    average = seeded[AVERAGE]
    found = await page(client, f"/tasks/{average}")
    # Radio buttons and their labels: they work without JavaScript. The radios belong to
    # a form of their own, so they are never posted with an answer.
    assert tabs(found) == ["statement", "hints", "attempts"]
    radios = found.find("input", type="radio", name="side")
    assert [radio.attrs["id"] for radio in radios] == ["tab-statement", "tab-hints", "tab-attempts"]
    assert {radio.attrs["form"] for radio in radios} == {"tabs"}
    (form,) = found.find("form", id="tabs")
    assert "hidden" in form.attrs
    assert "action" not in form.attrs
    for name in ("statement", "hints", "attempts"):
        assert len(found.find("div", class_=f"tabbed__panel--{name}")) == 1, name
    assert found.find("section", id="hints")
    assert found.find("section", id="solution")
    assert found.find("section", id="attempts")
    # The output under the editor has two tabs of its own: the result and a run.
    output = found.find("input", type="radio", name="out")
    assert [radio.attrs["id"] for radio in output] == ["out-result", "out-input"]
    assert "checked" in output[0].attrs
    assert found.find("div", id="result", class_="result-slot")
    assert found.find("div", id="run-result", class_="result-slot")
    assert "Здесь появится результат проверки." in found.text

    # `?tab=` says which tab starts open; anything else is the statement.
    assert open_tab(await page(client, f"/tasks/{average}?tab=attempts")) == "attempts"
    assert open_tab(await page(client, f"/tasks/{average}?tab=hints")) == "hints"
    for tab in ("statement", "explanation", "Hints", "x"):
        assert open_tab(await page(client, f"/tasks/{average}?tab={tab}")) == "statement", tab

    # A question without hints has no such tab, whatever the address says.
    terms = seeded[FUNCTION_TERMS]
    assert not TASKS[FUNCTION_TERMS].hints
    found = await page(client, f"/tasks/{terms}?tab=hints")
    assert tabs(found) == ["statement", "attempts"]
    assert open_tab(found) == "statement"
    assert not found.find("input", type="radio", name="out")

    # Once the task is solved its explanation gets a tab.
    rsum = seeded[RECURSIVE_SUM]
    assert "explanation" not in tabs(await page(client, f"/tasks/{rsum}"))
    await post_form(client, f"/tasks/{rsum}/answer", {"text": "10"})
    found = await page(client, f"/tasks/{rsum}")
    assert tabs(found)[-1] == "explanation"
    assert found.find("div", class_="tabbed__panel--explanation")
    assert "Попытки 1" in found.text


async def test_the_attempts_come_back_with_their_counter(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    rsum = seeded[RECURSIVE_SUM]
    found = await page(client, f"/tasks/{rsum}")
    (counter,) = found.find("span", id="attempts-count")
    assert "hx-swap-oob" not in counter.attrs
    assert "Попыток пока не было." in found.text
    await post_form(client, f"/tasks/{rsum}/answer", {"text": "9"})
    await post_form(client, f"/tasks/{rsum}/answer", {"text": "10"})
    fragment = await client.get(f"/tasks/{rsum}/attempts", headers=HTMX)
    shown = parse(fragment.text)
    assert shown.find("section", id="attempts")
    assert len(shown.find("a", class_="attempt__link")) == 2
    (counter,) = shown.find("span", id="attempts-count", hx_swap_oob="true")
    assert "segments__meta" in counter.attrs["class"]
    assert shown.text.endswith("2")


async def test_hints_one_by_one(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
) -> None:
    hints = TASKS[AVERAGE].hints
    assert len(hints) == 2
    before = await page(client, f"/tasks/{seeded[AVERAGE]}")
    # The hints are behind their tab, which counts the open ones.
    assert tabs(before) == ["statement", "hints", "attempts"]
    assert open_tab(before) == "statement"
    assert "Подсказки 0/2 открыто" in before.text
    assert "Показать подсказку 1 из 2" in before.text
    assert not before.find(hx_swap_oob="true")

    # Without htmx the page comes back with the tab of the hints open.
    response = await post_form(client, f"/tasks/{seeded[AVERAGE]}/hints")
    assert response.status_code == 303
    assert response.headers["location"] == f"/tasks/{seeded[AVERAGE]}?tab=hints#hints"
    after = await page(client, f"/tasks/{seeded[AVERAGE]}?tab=hints")
    assert open_tab(after) == "hints"
    assert hints[0] in after.text
    assert "Подсказки 1/2 открыто" in after.text
    assert "Поделите на" not in after.text  # the second hint is still hidden
    assert not after.find(class_="hint--fresh")  # nothing comes up as a page opens

    # With htmx the hints come back alone, and the counter of their tab with them.
    fragment = await post_form(client, f"/tasks/{seeded[AVERAGE]}/hints", htmx=True)
    assert fragment.status_code == 200
    shown = parse(fragment.text)
    assert "Поделите на" in shown.text
    assert "Открыты все подсказки: 2 из 2." in shown.text
    # The new one takes focus and comes up; the one shown before stays still.
    assert len(shown.find("li", class_="hint")) == 2
    assert shown.find("li", class_="hint--fresh", tabindex="-1")
    assert len(shown.find("li", class_="hint--fresh")) == 1
    assert not shown.find("button")  # nothing left to reveal
    (counter,) = shown.find("span", id="hints-count", hx_swap_oob="true")
    assert "segments__meta" in counter.attrs["class"]
    assert "2/2 открыто" in shown.text
    kinds = await event_kinds(session_factory)
    assert kinds.count("hint_revealed") == 2


async def test_solution_behind_a_confirmation(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
) -> None:
    spec = TASKS[AVERAGE]
    assert isinstance(spec, ProgramTask)
    marker = "(a + b + c) / 3.0;"
    task_page = await page(client, f"/tasks/{seeded[AVERAGE]}")
    # Under the hints, behind a confirmation.
    (fold,) = task_page.find("details", class_="confirm")
    assert "open" not in fold.attrs
    assert "Эталонное решение Откроется после подтверждения" in task_page.text
    assert "Да, показать решение" in task_page.text
    assert marker not in task_page.text
    confirm = await page(client, f"/tasks/{seeded[AVERAGE]}/solution")
    assert marker not in confirm.text
    assert "solution_viewed" not in await event_kinds(session_factory)

    response = await post_form(client, f"/tasks/{seeded[AVERAGE]}/solution")
    assert response.status_code == 303
    assert response.headers["location"] == f"/tasks/{seeded[AVERAGE]}/solution"
    shown = await page(client, f"/tasks/{seeded[AVERAGE]}/solution")
    assert marker in shown.text
    assert "solution_viewed" in await event_kinds(session_factory)

    fragment = await post_form(client, f"/tasks/{seeded[AVERAGE]}/solution", htmx=True)
    assert fragment.status_code == 200
    assert fragment.headers["hx-trigger"] == "clern-solution-viewed"
    assert marker in parse(fragment.text).text


async def test_no_solution_for_questions(client: httpx.AsyncClient, seeded: Seeded) -> None:
    found = await page(client, f"/tasks/{seeded[FORMAT]}/solution", status=422)
    assert W.INVALID_INPUT["no_solution"] in found.text
    response = await post_form(client, f"/tasks/{seeded[FORMAT]}/solution", htmx=True)
    assert response.status_code == 422
    assert W.INVALID_INPUT["no_solution"] in parse(response.text).text


# --------------------------------------------------------------------------------------
# Rating
# --------------------------------------------------------------------------------------


def chosen_marks(found: Page) -> list[Element]:
    """The marks of the rating that are chosen (the tabs are radio buttons too)."""
    return [
        radio
        for radio in found.find("input", type="radio", checked="")
        if radio.attrs["name"] in ("difficulty", "usefulness")
    ]


async def test_rating_appears_once_the_task_is_worked_on(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    task_id = seeded[RECURSIVE_SUM]
    fresh = await page(client, f"/tasks/{task_id}")
    (slot,) = fresh.find(id="rating")
    assert "hidden" in slot.attrs
    assert slot.attrs["hx-get"] == f"/tasks/{task_id}/rating"
    assert "clern-attempts-changed from:body" in slot.attrs["hx-trigger"]
    assert "clern-solution-viewed from:body" in slot.attrs["hx-trigger"]
    assert not fresh.find("form", action=f"/tasks/{task_id}/rating")
    early = await post_form(client, f"/tasks/{task_id}/rating", {"difficulty": "easy"})
    assert early.status_code == 409
    assert W.CONFLICTS["not_attempted"] in parse(early.text).text

    # A wrong answer: the rating is there, folded into one line.
    await post_form(client, f"/tasks/{task_id}/answer", {"text": "1"})
    for found in (
        await page(client, f"/tasks/{task_id}"),
        parse((await client.get(f"/tasks/{task_id}/rating", headers=HTMX)).text),
    ):
        (panel,) = found.find("section", id="rating")
        assert "rating--folded" in panel.attrs["class"]
        assert panel.attrs["hx-trigger"] == "clern-task-solved from:body"
        assert found.find("details", class_="rating__fold")
        assert "Оценить задачу" in found.text
        assert found.find("form", action=f"/tasks/{task_id}/rating")


async def test_rating_without_javascript(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    task_id = seeded[RECURSIVE_SUM]
    await post_form(client, f"/tasks/{task_id}/answer", {"text": "10"})
    solved = await page(client, f"/tasks/{task_id}")
    (panel,) = solved.find("section", id="rating")
    assert "hx-get" not in panel.attrs  # open for good
    assert "Как вам задача?" in solved.text
    for label in (*W.FELT_DIFFICULTY.values(), *W.FELT_USEFULNESS.values()):
        assert label in solved.text
    (form,) = solved.find("form", action=f"/tasks/{task_id}/rating")
    assert form.attrs["method"] == "post"
    assert len(solved.find("input", type="radio", name="difficulty")) == 3
    assert len(solved.find("input", type="radio", name="usefulness")) == 3
    assert not chosen_marks(solved)

    response = await post_form(
        client,
        f"/tasks/{task_id}/rating",
        {"difficulty": "hard", "usefulness": "", "comment": "  Задача на рекурсию\r\n"},
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/tasks/{task_id}#rating"
    rated = await page(client, f"/tasks/{task_id}")
    (checked,) = chosen_marks(rated)
    assert (checked.attrs["name"], checked.attrs["value"]) == ("difficulty", "hard")
    assert rated.find("details", class_="rating__comment", open="")
    assert "Задача на рекурсию" in rated.text
    assert "Оценка сохранена" in rated.text
    view = await task_view(session_factory, task_id)
    assert view.rating is not None
    assert (view.rating.difficulty, view.rating.usefulness) == ("hard", None)
    assert view.rating.comment == "Задача на рекурсию"
    assert (await event_kinds(session_factory)).count("task_rated") == 1


async def test_rating_with_htmx(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    task_id = seeded[FORMAT]
    await post_form(client, f"/tasks/{task_id}/answer", {"option": "0"}, htmx=True)
    fragment = await client.get(f"/tasks/{task_id}/rating", headers=HTMX)
    assert fragment.status_code == 200
    assert "<html" not in fragment.text
    found = parse(fragment.text)
    (form,) = found.find("form", hx_post=f"/tasks/{task_id}/rating")
    assert form.attrs["hx-target"] == "#rating-status"
    assert form.attrs["hx-trigger"] == "submit, change"
    assert found.find(id="rating-status", role="status")

    saved = await post_form(client, f"/tasks/{task_id}/rating", {"usefulness": "high"}, htmx=True)
    assert saved.status_code == 200
    assert "<html" not in saved.text
    assert "Оценка сохранена" in parse(saved.text).text
    assert not parse(saved.text).find("form")  # only the status line is swapped
    view = await task_view(session_factory, task_id)
    assert view.rating is not None
    assert view.rating.usefulness == "high"


@pytest.mark.parametrize(
    ("data", "status", "message"),
    [
        ({}, 422, W.INVALID_INPUT["empty_rating"]),
        ({"difficulty": "", "comment": " "}, 422, W.INVALID_INPUT["empty_rating"]),
        ({"difficulty": "very"}, 400, W.FORM_ERRORS["malformed"]),
        ({"comment": "я" * 2001}, 413, "слишком длинный: 2 001 символ при пределе 2 000."),
    ],
)
async def test_refused_ratings_are_explained(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    data: dict[str, str],
    status: int,
    message: str,
) -> None:
    await post_form(client, f"/tasks/{seeded[RECURSIVE_SUM]}/answer", {"text": "1"})
    url = f"/tasks/{seeded[RECURSIVE_SUM]}/rating"
    fragment = await post_form(client, url, data, htmx=True)
    assert fragment.status_code == status
    assert "<html" not in fragment.text
    assert message in parse(fragment.text).text.replace("\xa0", " ")
    full = await post_form(client, url, data)
    assert full.status_code == status
    assert message in parse(full.text).text.replace("\xa0", " ")
    assert "task_rated" not in await event_kinds(session_factory)


async def test_rating_on_the_submission_page(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory, app_database_url: str
) -> None:
    right = submission_id(
        await post_form(client, f"/tasks/{seeded[RECURSIVE_SUM]}/answer", {"text": "10"})
    )
    found = await page(client, f"/submissions/{right}")
    assert "Как вам задача?" in found.text
    assert found.find("form", action=f"/tasks/{seeded[RECURSIVE_SUM]}/rating")

    run = submission_id(
        await post_form(client, f"/tasks/{seeded[AVERAGE]}/run", {"source": SOURCE, "stdin": ""})
    )
    await process(session_factory, app_database_url, ScriptedJudge())
    assert not (await page(client, f"/submissions/{run}")).find(id="rating")


async def test_history(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    task_id = seeded[AVERAGE]
    for _ in range(3):
        submission_id(await post_form(client, f"/tasks/{task_id}/submit", {"source": SOURCE}))
    submission_id(
        await post_form(client, f"/tasks/{task_id}/run", {"source": SOURCE, "stdin": "1"})
    )
    await process(session_factory, app_database_url, ScriptedJudge(), count=4)

    everything = await page(client, f"/tasks/{task_id}/history")
    rows = everything.find("tr")
    assert len(rows) == 1 + 4
    assert "запуск" in everything.text
    assert "№3" in everything.text
    runs = await page(client, f"/tasks/{task_id}/history?kind=run")
    assert len(runs.find("tr")) == 1 + 1
    submits = await page(client, f"/tasks/{task_id}/history?kind=submit")
    assert len(submits.find("tr")) == 1 + 3

    links = [
        element.attrs["href"]
        for element in submits.find("a")
        if element.attrs.get("href", "").startswith("/submissions/")
    ]
    newest = int(links[0].rsplit("/", 1)[1])
    older = await page(client, f"/tasks/{task_id}/history?kind=submit&before={newest}")
    assert len(older.find("tr")) == 1 + 2
    # Junk in the query is ignored rather than refused.
    await page(client, f"/tasks/{task_id}/history?kind=bogus&before=abc")

    # The task page lists the latest attempts.
    task_page = await page(client, f"/tasks/{task_id}")
    assert len(task_page.find("li", class_="attempt")) == 3


async def test_history_of_a_question(client: httpx.AsyncClient, seeded: Seeded) -> None:
    await answer_page(client, seeded[RECURSIVE_SUM], {"text": "9"})
    found = await page(client, f"/tasks/{seeded[RECURSIVE_SUM]}/history")
    assert W.ANSWER_VERDICTS["WA"].title in found.text
    assert not found.find("a", href=f"/tasks/{seeded[RECURSIVE_SUM]}/history?kind=run")


# --------------------------------------------------------------------------------------
# Every verdict and state of the result fragment
# --------------------------------------------------------------------------------------


def mismatch(index: int) -> CheckResult:
    return CheckResult(
        outcome=CheckOutcome.WRONG_ANSWER,
        mismatch=Mismatch(unit=MismatchUnit.LINE, index=index, expected="x", actual="x "),
    )


def limited(verdict: Verdict, status: RunStatus) -> JudgeResult:
    test = outcome(0, verdict).model_copy(update={"status": status, "exit_code": None})
    return judge_result(verdict, tests=[test])


def compile_error() -> JudgeResult:
    failed = compile_result("solution.c:1:5: error: expected ';' before '}' token", ok=False)
    return JudgeResult(
        verdict=Verdict.CE,
        phase=Phase.DEBUG,
        facts=None,
        debug=PhaseResult(phase=Phase.DEBUG, compile=failed, verdict=Verdict.CE),
        duration_ms=10.0,
    )


def sanitizer_finding() -> JudgeResult:
    finding = SanitizerFinding(
        kind=SanitizerKind.INDEX_OUT_OF_BOUNDS,
        message="index 3 out of bounds for type 'int [3]'",
        file="solution.c",
        line=1,
        function="main",
        report="solution.c:1:17: runtime error: index 3 out of bounds",
    )
    test = outcome(0, Verdict.SAN).model_copy(update={"sanitizer": finding, "exit_code": 86})
    return judge_result(Verdict.SAN, tests=[test])


def rule_violation() -> JudgeResult:
    violation = Violation(kind=RuleKind.FORBID, item="loop", count=1, lines=[1])
    return JudgeResult(
        verdict=Verdict.RV,
        facts=FACTS,
        violations=[violation],
        debug=PhaseResult(
            phase=Phase.DEBUG,
            compile=compile_result(),
            tests=[outcome(0)],
            verdict=Verdict.OK,
        ),
        duration_ms=10.0,
    )


def runtime_error() -> JudgeResult:
    test = outcome(0, Verdict.RE).model_copy(
        update={"status": RunStatus.SIGNALED, "exit_code": None, "signal": 11}
    )
    return judge_result(Verdict.RE, tests=[test])


def presentation_error() -> JudgeResult:
    test = outcome(0, Verdict.PE, stdout=b"2.000000 \n", check=mismatch(1))
    return judge_result(Verdict.PE, tests=[test])


RESULTS: dict[str, Any] = {
    "OK": lambda: judge_result(),
    "WA": lambda: wrong_on_every_test("average", 5),
    "PE": presentation_error,
    "CE": compile_error,
    "RE": runtime_error,
    "TL": lambda: limited(Verdict.TL, RunStatus.TIME_LIMIT),
    "ML": lambda: limited(Verdict.ML, RunStatus.MEMORY_LIMIT),
    "OL": lambda: limited(Verdict.OL, RunStatus.OUTPUT_LIMIT),
    "RV": rule_violation,
    "SAN": sanitizer_finding,
    "IE": lambda: judge_result(Verdict.IE, error="the sandbox went away"),
}


@pytest.mark.parametrize("verdict", list(RESULTS))
async def test_result_fragment_shows_every_verdict(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
    verdict: str,
) -> None:
    number = submission_id(
        await post_form(client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": SOURCE})
    )
    await process(session_factory, app_database_url, ScriptedJudge(queue=[RESULTS[verdict]()]))
    response = await client.get(f"/submissions/{number}/result?wait=1", headers=HTMX)
    assert response.status_code == 200
    fragment = parse(response.text)
    assert fragment.find(data_verdict=verdict) or verdict == "IE"
    assert W.VERDICTS[verdict].title in fragment.text
    assert W.VERDICTS[verdict].explanation in fragment.text
    full = await page(client, f"/submissions/{number}")
    assert W.VERDICTS[verdict].title in full.text

    text = fragment.text
    match verdict:
        case "OK":
            assert "Эффективность" in text
            assert "Эталон" in text
            # 1000 instructions against the reference's 10 000.
            assert "Инструкций выполнено в 10 раз меньше, чем у эталонного решения" in text
        case "WA":
            assert "<actual average #0>" in text  # visible test: its output is shown
            assert "<actual average #2>" not in text  # hidden test: never
            assert "Первое отличие" in text
        case "CE":
            assert "expected ';' before '}' token" in text
            # The line the compiler complains about is marked in the code.
            assert "Подсвечены строки, на которые указывает результат: строка 1" in full.text
        case "RE":
            assert "сигнал" in text.lower() or "SIGSEGV" in text
        case "RV":
            assert "Задача запрещает" in text
        case "SAN":
            assert W.SANITIZER_KINDS["index_out_of_bounds"].title in text
            assert "строка 1, функция main" in text
            assert "index 3 out of bounds" in text
            assert "кодом 86" not in text
        case "IE":
            assert "the sandbox went away" in text


async def test_result_fragment_while_queued_running_and_failed(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    number = submission_id(
        await post_form(client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": SOURCE})
    )
    queued = parse((await client.get(f"/submissions/{number}/result", headers=HTMX)).text)
    assert "В очереди на проверку" in queued.text
    assert queued.find(data_pending="")

    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Submission).where(db.Submission.id == number).values(status="running")
        )
    running = parse((await client.get(f"/submissions/{number}/result", headers=HTMX)).text)
    assert "Проверяется" in running.text
    assert running.find(data_pending="")
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Submission).where(db.Submission.id == number).values(status="queued")
        )

    await process(
        session_factory, app_database_url, ScriptedJudge(queue=[RuntimeError("boom <b>")])
    )
    failed = await client.get(f"/submissions/{number}/result", headers=HTMX)
    assert failed.status_code == 200
    shown = parse(failed.text)
    assert W.VERDICTS["IE"].title in shown.text
    assert "boom <b>" in shown.text  # the error, as text
    assert "hx-get" not in failed.text  # finished: no more polling


async def test_run_results(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    number = submission_id(
        await post_form(client, f"/tasks/{seeded[AVERAGE]}/run", {"source": SOURCE, "stdin": ""})
    )
    failed = compile_result("solution.c:1:1: error: <oops>", ok=False)
    await process(
        session_factory,
        app_database_url,
        ScriptedJudge(queue=[CustomRunResult(compile=failed)]),
    )
    found = await page(client, f"/submissions/{number}")
    assert "<oops>" in found.text
    assert "Программа не скомпилировалась" in found.text
