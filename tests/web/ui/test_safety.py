"""The HTML interface keeps secrets, escapes what it shows and sends its security headers:
no reference data before solving, attacker-controlled text (task content, program output,
the learner's own rating comment) shown as text, no inline script or style, nothing loaded
from other hosts, HTML errors, a capped form reader and service refusals as messages."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import date

import httpx
import pytest
from sqlalchemy import func, update

from clern.content import task_spec
from clern.db import models as db
from clern.judge.result import Phase, PhaseResult
from clern.judge.verdicts import Verdict
from clern.tasks.models import (
    SOURCE_LIMIT,
    ChoiceTask,
    CodeTaskBase,
    FillTask,
    MatchPair,
    MatchTask,
    MultiTask,
    Task,
)
from clern.web.headers import CONTENT_SECURITY_POLICY, SECURITY_HEADERS
from clern.web.ui import wording as W
from clern.web.ui.markup import markdown_text

from ...services.support import (
    AVERAGE,
    BINARY,
    COUNTDOWN,
    DIGIT_SUM,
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
    expected_output,
    judge_result,
    move_back,
    outcome,
    schedule_concepts,
    set_spec,
    wrong_on_every_test,
)
from .support import HTMX, Factory, Page, Start, parse, post_form, process, submission_id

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
SCRIPT = "<script>alert('x')</script>"
BREAKOUT = '"><img src=x onerror=alert(1)>'


def collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


async def fetch(client: httpx.AsyncClient, url: str, **headers: str) -> httpx.Response:
    response = await client.get(url, headers=headers)
    assert response.headers["content-type"].startswith("text/html"), url
    return response


# --------------------------------------------------------------------------------------
# Secrets
# --------------------------------------------------------------------------------------


def secrets_of(task: Task) -> list[str]:
    """Texts that must not be on any page before the task is solved (or asked for)."""
    found: list[str] = [markdown_text(hint) for hint in task.hints]
    if task.explanation:
        found.append(markdown_text(task.explanation))
    if isinstance(task, CodeTaskBase):
        solution = getattr(task, "solution", None)
        if isinstance(solution, str):
            found.append(collapse(solution))
        if isinstance(task, FillTask):
            found += [blank for blank in task.blanks if len(blank) > 3]
        for index, test in enumerate(task.tests):
            if not test.visible:
                found.append(expected_output(task.id, index).decode().strip())
                shown = collapse(test.input.decode())
                # Short or quoted in the statement (a bound like 10000): not telling.
                if len(shown) >= 4 and shown not in task.statement:
                    found.append(shown)
    return found


async def pages_of(client: httpx.AsyncClient, task_id: int) -> AsyncIterator[str]:
    for url in (
        f"/tasks/{task_id}",
        f"/tasks/{task_id}/history",
        f"/tasks/{task_id}/solution",
    ):
        response = await fetch(client, url)
        assert response.status_code in (200, 422), url
        yield response.text
    yield (await client.get(f"/tasks/{task_id}/attempts", headers=HTMX)).text


async def test_no_secrets_before_solving(client: httpx.AsyncClient, seeded: Seeded) -> None:
    course = (await fetch(client, f"/courses/{seeded.course_id}")).text
    checked = 0
    for name in ALL_TASKS:
        task = TASKS[name]
        secrets = secrets_of(task)
        checked += len(secrets)
        async for html in pages_of(client, seeded[name]):
            text = parse(html).text
            for secret in secrets:
                assert secret not in text, (name, secret)
                assert secret not in html, (name, secret)
        for secret in secrets:
            assert secret not in parse(course).text, (name, secret)
    assert checked > 40


async def test_a_failed_submission_keeps_hidden_tests_hidden(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    task = TASKS[AVERAGE]
    assert isinstance(task, CodeTaskBase)
    number = submission_id(
        await post_form(client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": SOURCE})
    )
    result = wrong_on_every_test(task.id, len(task.tests))
    await process(session_factory, app_database_url, ScriptedJudge(queue=[result]))
    shown = [
        (await fetch(client, f"/submissions/{number}")).text,
        (await client.get(f"/submissions/{number}/result", headers=HTMX)).text,
        (await fetch(client, f"/tasks/{seeded[AVERAGE]}")).text,
    ]
    for html in shown:
        for index, test in enumerate(task.tests):
            mine = f"<actual {task.id} #{index}>"
            expected = f"<expected {task.id} #{index}>"
            stderr = f"<stderr {task.id} #{index}>"
            text = parse(html).text
            if test.visible:
                continue
            for secret in (mine, expected, stderr, collapse(test.input.decode())):
                assert secret not in text, secret
    # The visible tests are shown in full.
    page = parse(shown[0]).text
    assert "<actual average #0>" in page
    assert "<expected average #1>" in page


async def flip(session_factory: Factory, task_id: int, task: Task) -> None:
    await set_spec(session_factory, task_id, task_spec(task))


def work_form(html: str) -> str:
    match = re.search(r'<form class="work-form".*?</form>', html, re.DOTALL)
    assert match is not None
    return match.group(0)


async def test_pages_do_not_tell_which_option_is_correct(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    """The same page whichever option is correct: nothing on it depends on correctness."""
    choice = TASKS[FORMAT]
    assert isinstance(choice, ChoiceTask)
    multi = TASKS[TRUE_CONDITIONS]
    assert isinstance(multi, MultiTask)
    match = TASKS[FUNCTION_TERMS]
    assert isinstance(match, MatchTask)

    def rotated_choice(task: ChoiceTask) -> ChoiceTask:
        flags = [option.correct for option in task.options]
        flags = flags[1:] + flags[:1]
        options = [
            o.model_copy(update={"correct": f}) for o, f in zip(task.options, flags, strict=False)
        ]
        return task.model_copy(update={"options": options})

    def inverted_multi(task: MultiTask) -> MultiTask:
        options = [o.model_copy(update={"correct": not o.correct}) for o in task.options]
        if not any(o.correct for o in options):
            options[0] = options[0].model_copy(update={"correct": True})
        return task.model_copy(update={"options": options})

    def swapped_match(task: MatchTask) -> MatchTask:
        pairs = list(task.pairs)
        first, second = pairs[0], pairs[1]
        pairs[0] = MatchPair(left=first.left, right=second.right)
        pairs[1] = MatchPair(left=second.left, right=first.right)
        return task.model_copy(update={"pairs": pairs})

    changes: list[tuple[str, Task, Task]] = [
        (FORMAT, choice, rotated_choice(choice)),
        (TRUE_CONDITIONS, multi, inverted_multi(multi)),
        (FUNCTION_TERMS, match, swapped_match(match)),
    ]
    for name, original, changed in changes:
        assert changed != original
        url = f"/tasks/{seeded[name]}"
        before = work_form((await fetch(client, url)).text)
        await flip(session_factory, seeded[name], changed)
        after = work_form((await fetch(client, url)).text)
        assert before == after, name
        assert "correct" not in before.lower(), name


# --------------------------------------------------------------------------------------
# Escaping
# --------------------------------------------------------------------------------------


def assert_inert(found: Page, html: str) -> None:
    """No markup came in from the data: only the page's own scripts and its own picture
    (`clern.web.ui.picture`), no handlers."""
    scripts = [element for element in found.elements if element.tag == "script"]
    assert all(element.attrs.get("src", "").startswith("/static/") for element in scripts)
    assert found.inline_scripts == []
    for image in found.find("img"):
        assert set(image.attrs) <= {"src", "alt", "width", "height", "draggable"}, image
        assert image.attrs["src"].startswith(("/static/img/dusk.svg?v=", "/picture?v=")), image
    assert found.event_handlers() == []
    assert "<script>alert" not in html
    assert "<img src=x" not in html


async def test_task_content_is_shown_as_text(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    task = TASKS[FORMAT]
    assert isinstance(task, ChoiceTask)
    hostile = task.model_copy(
        update={
            "title": f"Title {SCRIPT} {BREAKOUT}",
            "statement": (
                f"Statement {SCRIPT}\n\n<img src=x onerror=alert(1)>\n\n"
                "[link](javascript:alert(1)) and `code {BREAKOUT}`"
            ),
            "hints": [f"Hint {SCRIPT}"],
            "options": [
                o.model_copy(update={"text": f"{o.text} {BREAKOUT} {SCRIPT}"}) for o in task.options
            ],
        }
    )
    await set_spec(session_factory, seeded[FORMAT], task_spec(hostile))
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Task).where(db.Task.id == seeded[FORMAT]).values(title=hostile.title)
        )
    await post_form(client, f"/tasks/{seeded[FORMAT]}/hints")
    for url in (f"/tasks/{seeded[FORMAT]}", f"/courses/{seeded.course_id}"):
        html = (await fetch(client, url)).text
        found = parse(html)
        assert_inert(found, html)
        assert f"Title {SCRIPT} {BREAKOUT}" in found.text
    html = (await fetch(client, f"/tasks/{seeded[FORMAT]}")).text
    found = parse(html)
    assert f"Statement {SCRIPT}" in found.text
    assert f"Hint {SCRIPT}" in found.text
    assert not [a for a in found.find("a") if a.attrs.get("href", "").startswith("javascript")]
    for option in hostile.options:
        assert markdown_text(option.text) in found.text
    number = submission_id(
        await post_form(client, f"/tasks/{seeded[FORMAT]}/answer", {"option": "0"})
    )
    html = (await fetch(client, f"/submissions/{number}")).text
    assert_inert(parse(html), html)


async def test_program_output_and_code_are_shown_as_text(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    source = f"int main(void) {{ return 0; }} // </textarea>{SCRIPT}{BREAKOUT}\n"
    printed = f"{SCRIPT}{BREAKOUT}\n".encode()
    warnings = f"solution.c:1:1: warning: {SCRIPT} {BREAKOUT}"
    result = judge_result(
        Verdict.WA,
        tests=[outcome(0, Verdict.WA, stdout=printed, stderr=printed)],
    )
    debug = result.debug
    assert debug is not None
    result = result.model_copy(
        update={
            "debug": PhaseResult(
                phase=Phase.DEBUG,
                compile=compile_result(warnings),
                tests=debug.tests,
                verdict=Verdict.WA,
                failed_test=0,
            )
        }
    )
    judge = ScriptedJudge(queue=[result])
    number = submission_id(
        await post_form(client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": source})
    )
    await process(session_factory, app_database_url, judge)
    for html in (
        (await fetch(client, f"/submissions/{number}")).text,
        (await client.get(f"/submissions/{number}/result", headers=HTMX)).text,
    ):
        found = parse(html)
        assert_inert(found, html)
        assert "</textarea><script>" not in html
        assert SCRIPT in found.text
        assert BREAKOUT in found.text
    run = submission_id(
        await post_form(
            client, f"/tasks/{seeded[AVERAGE]}/run", {"source": source, "stdin": SCRIPT}
        )
    )
    await process(session_factory, app_database_url, ScriptedJudge())
    html = (await fetch(client, f"/submissions/{run}")).text
    assert_inert(parse(html), html)
    assert SCRIPT in parse(html).text


async def test_a_rating_comment_is_shown_as_text(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    task_id = seeded[RECURSIVE_SUM]
    comment = f"</textarea>{SCRIPT}{BREAKOUT}\n{{{{ 7 * 7 }}}} </p><p>"
    await post_form(client, f"/tasks/{task_id}/answer", {"text": "1"})
    saved = await post_form(
        client, f"/tasks/{task_id}/rating", {"usefulness": "low", "comment": comment}, htmx=True
    )
    assert saved.status_code == 200
    responses = [
        saved.text,
        (await fetch(client, f"/tasks/{task_id}")).text,
        (await client.get(f"/tasks/{task_id}/rating", headers=HTMX)).text,
    ]
    for html in responses:
        assert_inert(parse(html), html)
        assert "</textarea><script>" not in html
        assert "</p><p>" not in html
    for html in responses[1:]:
        (textarea,) = parse(html).find("textarea", id="rating-comment")
        assert "&lt;/textarea&gt;&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt;" in html
        assert "{{ 7 * 7 }}" in parse(html).text
        assert textarea.attrs["name"] == "comment"


# --------------------------------------------------------------------------------------
# Headers, inline code, other hosts
# --------------------------------------------------------------------------------------


async def every_page(
    client: httpx.AsyncClient, seeded: Seeded, factory: Factory, url: str
) -> list[tuple[str, httpx.Response]]:
    """Every kind of HTML response, with the URL it came from."""
    for _ in range(2):
        submission_id(
            await post_form(client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": SOURCE})
        )
    submission_id(await post_form(client, f"/tasks/{seeded[AVERAGE]}/run", {"source": SOURCE}))
    answer = submission_id(
        await post_form(client, f"/tasks/{seeded[RECURSIVE_SUM]}/answer", {"text": "1"})
    )
    solved = submission_id(
        await post_form(client, f"/tasks/{seeded[FORMAT]}/answer", {"option": "0"})
    )
    await post_form(client, f"/tasks/{seeded[FORMAT]}/rating", {"difficulty": "easy"})
    await process(factory, url, ScriptedJudge(queue=[wrong_on_every_test("average", 5)]), 3)
    pending = submission_id(
        await post_form(client, f"/tasks/{seeded[AVERAGE]}/submit", {"source": SOURCE})
    )
    # On review: the choice task, solved in an earlier sitting, its topic due; then reviewed.
    await move_back(factory, seeded[FORMAT])
    await schedule_concepts(factory, seeded.course_id, 2, date(2000, 1, 1), "output")
    on_review = [
        "/review",
        "/",  # with topics to refresh
        f"/tasks/{seeded[FORMAT]}",
        f"/tasks/{seeded[AVERAGE]}?from=review",
    ]
    responses = [(u, await client.get(u)) for u in on_review]
    reviewed = submission_id(
        await post_form(client, f"/tasks/{seeded[FORMAT]}/answer", {"option": "0"})
    )
    urls = [
        "/review",  # nothing left today
        "/stats",
        f"/stats?course={seeded.course_id}",
        "/stats?course=999999",
        "/",
        "/courses",
        f"/courses/{seeded.course_id}",
        f"/courses/{seeded.course_id}?lesson=x",
        *(f"/tasks/{seeded[name]}" for name in ALL_TASKS),
        f"/tasks/{seeded[AVERAGE]}?tab=hints",
        f"/tasks/{seeded[AVERAGE]}/history",
        f"/tasks/{seeded[AVERAGE]}/history?kind=run",
        f"/tasks/{seeded[AVERAGE]}/solution",
        f"/tasks/{seeded[FORMAT]}/solution",  # refused: 422 page
        *(f"/submissions/{number}" for number in range(1, 4)),
        f"/submissions/{answer}",
        f"/submissions/{solved}",
        f"/submissions/{pending}",
        f"/submissions/{reviewed}",
        "/no/such/page",
        "/tasks/999999",
        "/submissions/999999",
    ]
    responses += [(u, await client.get(u)) for u in urls]
    fragments = [
        *(
            f"/submissions/{number}/result"
            for number in (*range(1, 4), answer, solved, pending, reviewed)
        ),
        f"/tasks/{seeded[AVERAGE]}/attempts",
        f"/tasks/{seeded[AVERAGE]}/rating",  # folded
        f"/tasks/{seeded[FORMAT]}/rating",  # open, rated
        f"/tasks/{seeded[BINARY]}/rating",  # not yet: a placeholder
    ]
    responses += [(u, await client.get(u, headers=HTMX)) for u in fragments]
    posts = [
        (f"/tasks/{seeded[AVERAGE]}/hints", {}),
        (f"/tasks/{seeded[AVERAGE]}/solution", {}),
        (f"/tasks/{seeded[FORMAT]}/answer", {}),  # refused: a message fragment
        (f"/tasks/{seeded[AVERAGE]}/submit", {"source": SOURCE}),
        (f"/tasks/{seeded[AVERAGE]}/rating", {"difficulty": "hard", "comment": "Трудно"}),
        (f"/tasks/{seeded[AVERAGE]}/rating", {}),  # refused: 422
        (f"/tasks/{seeded[BINARY]}/rating", {"difficulty": "easy"}),  # refused: 409
    ]
    for post, data in posts:
        responses.append((post, await post_form(client, post, data, htmx=True)))
    responses.append(("GET /submit", await client.get(f"/tasks/{seeded[AVERAGE]}/submit")))
    return [(u, r) for u, r in responses if r.status_code != 303]


async def test_security_headers_and_no_inline_code(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    app_database_url: str,
) -> None:
    responses = await every_page(client, seeded, session_factory, app_database_url)
    assert len(responses) > 35
    statuses = {response.status_code for _, response in responses}
    assert {200, 202, 404, 405, 409, 422} <= statuses
    # The markup of the first page, the lessons, the review and the profile is among them.
    everything = "".join(response.text for _, response in responses)
    markers = (
        *("hero__picture", "topic-list", "week--big", "tile--current", "lesson-panel"),
        *("review-list", "review-notice", "review-line--promoted", "menu__count"),
        *("review-calendar", "heatmap__week", "activity__svg", "verdict-bars__svg"),
        *("profile__me", "avatar", "bar-list", "tabbed__panel--history", "line-tabs"),
    )
    for marker in markers:
        assert marker in everything, marker
    for url, response in responses:
        assert response.headers["content-type"].startswith("text/html"), url
        for name, value in SECURITY_HEADERS.items():
            if name.lower() != "content-security-policy":
                assert response.headers[name] == value, (url, name)
        found = parse(response.text)
        nonce = found.find("meta", name="clern-style-nonce")
        policy = response.headers["content-security-policy"]
        if nonce:
            value = nonce[0].attrs["content"]
            assert len(value) >= 20
            assert policy == CONTENT_SECURITY_POLICY.replace(
                "style-src 'self';", f"style-src 'self' 'nonce-{value}';"
            ), url
        else:
            assert policy == CONTENT_SECURITY_POLICY, url
        assert found.inline_scripts == [], url
        assert found.event_handlers() == [], url
        assert found.style_attributes() == [], url
        assert found.style_elements == 0, url
        assert "javascript:" not in response.text, url
        for link in found.urls():
            assert link.startswith(("/", "#")), (url, link)
            assert not link.startswith("//"), (url, link)


async def test_nonce_is_fresh_on_every_editor_page(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    seen = set()
    for _ in range(3):
        response = await fetch(client, f"/tasks/{seeded[AVERAGE]}")
        (meta,) = parse(response.text).find("meta", name="clern-style-nonce")
        seen.add(meta.attrs["content"])
        assert f"'nonce-{meta.attrs['content']}'" in response.headers["content-security-policy"]
    assert len(seen) == 3


# --------------------------------------------------------------------------------------
# Errors, limits, refusals
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("/tasks/999999", W.NOT_FOUND["task"]),
        ("/tasks/0", W.NOT_FOUND["task"]),
        ("/tasks/2147483648", W.NOT_FOUND["task"]),
        ("/tasks/999999/history", W.NOT_FOUND["task"]),
        ("/tasks/999999/solution", W.NOT_FOUND["task"]),
        ("/courses/999999", W.NOT_FOUND["course"]),
        ("/submissions/999999", W.NOT_FOUND["submission"]),
        ("/submissions/9223372036854775808", W.NOT_FOUND["submission"]),
        ("/tasks/abc", W.HTTP_ERRORS[404].explanation),
        ("/tasks/-1", W.HTTP_ERRORS[404].explanation),
        ("/no/such/page", W.HTTP_ERRORS[404].explanation),
    ],
)
async def test_unknown_ids_are_html_404(client: httpx.AsyncClient, url: str, message: str) -> None:
    response = await fetch(client, url)
    assert response.status_code == 404
    found = parse(response.text)
    assert message in found.text
    assert found.find("a", href="/")


async def test_api_errors_stay_json(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/no/such/thing")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/json"
    assert (await client.get("/api/tasks/999999")).json()["detail"]["code"] == "not_found"


async def test_wrong_method_is_an_html_405(client: httpx.AsyncClient, seeded: Seeded) -> None:
    response = await fetch(client, f"/tasks/{seeded[AVERAGE]}/submit")
    assert response.status_code == 405
    assert W.HTTP_ERRORS[405].explanation in parse(response.text).text
    assert "POST" in response.headers["allow"]


async def test_posts_to_unknown_tasks_are_404_messages(client: httpx.AsyncClient) -> None:
    data = {"source": SOURCE, "difficulty": "easy"}
    for action in ("submit", "run", "answer", "hints", "solution", "rating"):
        response = await post_form(client, f"/tasks/999999/{action}", data, htmx=True)
        assert response.status_code == 404, action
        assert W.NOT_FOUND["task"] in parse(response.text).text


async def count_submissions(factory: Factory) -> int:
    async with factory() as session:
        return int(await session.scalar(func.count(db.Submission.id)) or 0)


async def test_form_posts_respect_the_body_limit(
    start: Start, seeded: Seeded, session_factory: Factory
) -> None:
    async with start(api_max_body_bytes=1024) as client:
        url = f"/tasks/{seeded[AVERAGE]}/submit"
        big = {"source": "x" * 4096}
        message = W.FORM_ERRORS["too_large"].format(limit="1 КБ")
        response = await post_form(client, url, big)
        assert response.status_code == 413
        assert message in parse(response.text).text.replace("\xa0", " ")
        fragment = await post_form(client, url, big, htmx=True)
        assert fragment.status_code == 413
        assert "<html" not in fragment.text

        async def chunks() -> AsyncIterator[bytes]:
            yield b"source="
            for _ in range(64):
                yield b"x" * 64

        streamed = await client.post(
            url, content=chunks(), headers={"Content-Type": "application/x-www-form-urlencoded"}
        )
        assert streamed.status_code == 413
        assert "content-length" not in streamed.request.headers

        for kind in ("application/json", "multipart/form-data; boundary=x", "text/plain"):
            other = await client.post(url, content=b"{}", headers={"Content-Type": kind})
            assert other.status_code == 415, kind
            assert W.FORM_ERRORS["unsupported_media_type"] in parse(other.text).text

        small = await post_form(client, url, {"source": SOURCE})
        assert small.status_code == 303
    assert await count_submissions(session_factory) == 1


async def test_service_refusals_are_messages(
    start: Start, seeded: Seeded, session_factory: Factory
) -> None:
    async with start(queue_limit=1, api_max_body_bytes=1024 * 1024) as client:
        url = f"/tasks/{seeded[AVERAGE]}/submit"
        assert (await post_form(client, url, {"source": SOURCE})).status_code == 303
        full = await post_form(client, url, {"source": SOURCE}, htmx=True)
        assert full.status_code == 409
        assert "Очередь проверки заполнена" in parse(full.text).text

        huge = await post_form(client, url, {"source": "x" * (SOURCE_LIMIT + 1)}, htmx=True)
        assert huge.status_code == 413
        assert "слишком большой" in parse(huge.text).text

        async with session_factory() as session, session.begin():
            await session.execute(
                update(db.Task).where(db.Task.id == seeded[AVERAGE]).values(archived_at=func.now())
            )
        archived = await post_form(client, url, {"source": SOURCE})
        assert archived.status_code == 409
        assert W.CONFLICTS["task_archived"] in parse(archived.text).text

        malformed = await post_form(
            client, f"/tasks/{seeded[COUNTDOWN]}/submit", [("order", "x")], htmx=True
        )
        assert malformed.status_code == 400
        assert W.FORM_ERRORS["malformed"] in parse(malformed.text).text

        nul = await post_form(
            client, f"/tasks/{seeded[SUM_TO_N]}/submit", {"source": "a\x00b"}, htmx=True
        )
        assert nul.status_code == 422
        assert W.INVALID_INPUT["nul_character"] in parse(nul.text).text


async def test_cross_site_form_posts_are_still_refused(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    url = f"/tasks/{seeded[AVERAGE]}/submit"
    for headers in (
        {"Origin": "https://evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
    ):
        response = await post_form(client, url, {"source": SOURCE}, headers=headers)
        assert response.status_code == 403, headers
    same = await post_form(client, url, {"source": SOURCE}, headers={"Origin": "http://testserver"})
    assert same.status_code == 303
    assert await count_submissions(session_factory) == 1
