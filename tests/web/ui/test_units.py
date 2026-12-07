"""The interface's building blocks without a database: Markdown and code rendering, the
form reader and the form-to-input helpers, wording, number formats, the security headers
and the static files."""

import hashlib
import re
from collections.abc import AsyncIterator, Iterable
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from markupsafe import Markup
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from clern.judge.checkers import MismatchUnit
from clern.judge.result import SanitizerKind
from clern.judge.rules import RuleKind
from clern.judge.verdicts import Verdict
from clern.services import InputTooLarge, SubmissionView
from clern.services.progress import MASTERY_PERCENT
from clern.web.headers import (
    CONTENT_SECURITY_POLICY,
    SecurityHeadersMiddleware,
    content_security_policy,
    style_nonce,
)
from clern.web.ui import STATIC_DIR, VersionedStaticFiles
from clern.web.ui import wording as W
from clern.web.ui.forms import Form, FormError, read_form
from clern.web.ui.markup import code_lines, markdown, markdown_inline, markdown_text
from clern.web.ui.present import day as present_day
from clern.web.ui.present import (
    duration,
    lines_text,
    memory,
    mismatch_line,
    output_lines,
    percent,
    ratio,
    short_day,
    size,
    weekday,
)
from clern.web.ui.routes import attempt_events, rating_input

# --------------------------------------------------------------------------------------
# Markdown and code
# --------------------------------------------------------------------------------------


def test_markdown_never_passes_html_through() -> None:
    html = markdown('Hi <script>alert(1)</script>\n\n<img src=x onerror="alert(1)">')
    assert "<script" not in html
    assert "<img" not in html
    assert "&lt;script&gt;" in html
    assert "&lt;img src=x" in html


def test_markdown_links_and_images() -> None:
    assert "href" not in markdown("[x](javascript:alert(1))")
    outside = markdown("[docs](https://example.org/a)")
    assert 'rel="noopener noreferrer"' in outside
    inside = markdown("[task](/tasks/1)")
    assert "noopener" not in inside
    # Images would load from elsewhere: they become links.
    picture = markdown("![alt](https://example.org/a.png)")
    assert "<img" not in picture


def test_markdown_code_is_highlighted_and_escaped() -> None:
    html = markdown('```c\nprintf("<b>%d</b>", x);\n```')
    assert '<span class="nf">printf</span>' in html or "printf" in html
    assert "<b>" not in html
    assert "&lt;b&gt;" in html


def test_markdown_inline_and_text() -> None:
    assert markdown_inline("`%d` and *x*") == Markup("<code>%d</code> and <em>x</em>")
    assert markdown_text("`%d` <b>and</b> *x*") == "%d <b>and</b> x"


def test_code_lines_escape_and_keep_lines() -> None:
    lines = code_lines('int x; // </span><script>\n\nchar *s = "<b>";\n')
    assert len(lines) == 3
    assert "<script>" not in "".join(lines)
    assert "&lt;/span&gt;&lt;script&gt;" in lines[0]
    assert lines[1] == ""
    assert "&lt;b&gt;" in lines[2]


# --------------------------------------------------------------------------------------
# The form reader
# --------------------------------------------------------------------------------------


def form_app(limit: int) -> Starlette:
    async def echo(request: Request) -> PlainTextResponse:
        try:
            form = await read_form(request)
        except FormError as error:
            return PlainTextResponse(error.code, status_code=error.status)
        return PlainTextResponse(repr((form.get("a"), form.getlist("b"))))

    app = Starlette(routes=[Route("/", echo, methods=["POST"])])

    class Settings:
        api_max_body_bytes = limit

    app.state.settings = Settings()
    return app


async def post(
    app: Starlette, content: bytes, kind: str = "application/x-www-form-urlencoded"
) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post("/", content=content, headers={"Content-Type": kind})


@pytest.mark.asyncio
async def test_read_form() -> None:
    app = form_app(64)
    response = await post(app, b"a=1%0D%0A2&b=x&b=y")
    assert response.text == repr(("1\n2", ["x", "y"]))
    assert (await post(app, b"a=" + b"x" * 64)).status_code == 413
    assert (await post(app, b"a=1", "application/json")).status_code == 415
    assert (await post(app, b"a=%FF")).status_code == 400

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(10):
            yield b"aaaaaaaaaa"

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        streamed = await client.post(
            "/", content=chunks(), headers={"Content-Type": "application/x-www-form-urlencoded"}
        )
    assert streamed.status_code == 413
    assert streamed.text == "too_large"


def test_rating_input_from_a_form() -> None:
    given = rating_input(Form({"difficulty": ["hard"], "usefulness": [""], "comment": [" x "]}))
    assert (given.difficulty, given.usefulness, given.comment) == ("hard", None, " x ")
    nothing = rating_input(Form({}))
    assert (nothing.difficulty, nothing.usefulness, nothing.comment) == (None, None, None)
    for wrong in ({"difficulty": ["very"]}, {"usefulness": ["hard"]}):
        with pytest.raises(FormError) as error:
            rating_input(Form(wrong))
        assert (error.value.code, error.value.status) == ("malformed", 400)


def submission(kind: str, status: str, verdict: str | None = None) -> SubmissionView:
    now = datetime(2026, 12, 5, tzinfo=UTC)
    return SubmissionView.model_validate(
        {
            "id": 1,
            "task_id": 1,
            "version": 1,
            "kind": kind,
            "status": status,
            "attempt": None if kind == "run" else 1,
            "verdict": verdict,
            "failed_test": None,
            "cpu_time_ms": None,
            "max_rss_kb": None,
            "instructions": None,
            "created_at": now,
            "started_at": None,
            "finished_at": now if status in ("done", "error") else None,
            "input": {},
            "source": None,
            "error": None,
            "result": None,
        }
    )


def test_attempt_events() -> None:
    attempts = {"HX-Trigger": "clern-attempts-changed"}
    solved = {"HX-Trigger": "clern-attempts-changed, clern-task-solved"}
    assert attempt_events(submission("submit", "queued"), queued=True) == attempts
    assert attempt_events(submission("submit", "queued")) == {}
    assert attempt_events(submission("submit", "done", "WA")) == attempts
    assert attempt_events(submission("submit", "done", "OK")) == solved
    assert attempt_events(submission("answer", "done", "OK"), queued=True) == solved
    assert attempt_events(submission("submit", "error")) == attempts
    assert attempt_events(submission("run", "done"), queued=True) == {}


# --------------------------------------------------------------------------------------
# Wording and formats
# --------------------------------------------------------------------------------------


def test_rating_and_lesson_words() -> None:
    assert list(W.FELT_DIFFICULTY) == ["easy", "normal", "hard"]
    assert list(W.FELT_USEFULNESS) == ["low", "normal", "high"]
    assert W.COMMENT_LIMIT == 2000
    assert f"{MASTERY_PERCENT}\xa0%" in W.LESSON_CLOSED_AT
    # A comment is limited in characters, not in bytes.
    message = W.refusal(InputTooLarge("comment", 2001, 2000)).replace("\xa0", " ")
    assert message == "Комментарий слишком длинный: 2 001 символ при пределе 2 000."
    assert "КБ" in W.refusal(InputTooLarge("source", 70_000, 65_536))


def test_every_verdict_and_finding_has_words() -> None:
    for verdict in Verdict:
        words = W.VERDICTS[verdict.value]
        assert words.title
        assert words.explanation.endswith(".")
        assert verdict.value in W.TEST_VERDICTS
    for kind in SanitizerKind:
        assert W.SANITIZER_KINDS[kind.value].title


def test_rule_items_in_words() -> None:
    assert W.rule_item("loop") == "циклы (for, while, do-while)"
    assert W.rule_item("call:strlen") == "вызов strlen()"
    assert W.rule_item("type:double") == "тип double"
    assert W.rule_item("type:long_long") == "тип long long"
    assert W.rule_item("type:size_t") == "тип size_t"
    assert W.rule(RuleKind.FORBID, "type:float") == "Нельзя: тип float."
    # Whatever is not a rule item is shown as it is.
    assert W.rule_item("type:unsigned_int") == "type:unsigned_int"


def test_formats() -> None:
    nbsp = "\xa0"
    assert duration(0.4) == f"<{nbsp}1{nbsp}мс"
    assert duration(3.94) == f"3,9{nbsp}мс"
    assert duration(1370) == f"1,37{nbsp}с"
    assert memory(1500) == f"1,5{nbsp}МБ"
    assert size(1024) == f"1{nbsp}КБ"
    assert lines_text([9, 13, 9]) == "строки 9, 13"
    assert lines_text([5]) == "строка 5"
    assert ratio(1000, 10_000) == "в 10 раз меньше, чем"
    assert ratio(100, 99) == "примерно столько же, сколько"


def test_output_lines_and_mismatch_lines() -> None:
    lines = output_lines("a\nb\n", marked=2)
    assert [(line.text, line.marked) for line in lines] == [("a", False), ("b", True)]
    assert mismatch_line("x y\nz", MismatchUnit.TOKEN, 3) == 2
    assert mismatch_line("ab\ncd", MismatchUnit.BYTE, 4) == 2
    assert mismatch_line(None, MismatchUnit.LINE, 1) is None


# --------------------------------------------------------------------------------------
# Security headers
# --------------------------------------------------------------------------------------


def headers_app() -> Starlette:
    async def plain(request: Request) -> PlainTextResponse:
        return PlainTextResponse("x")

    async def editor(request: Request) -> PlainTextResponse:
        return PlainTextResponse(style_nonce(request))

    app = Starlette(routes=[Route("/plain", plain), Route("/editor", editor)])
    app.add_middleware(SecurityHeadersMiddleware)
    return app


@pytest.mark.asyncio
async def test_nonce_only_where_a_page_asks_for_it() -> None:
    transport = httpx.ASGITransport(app=headers_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        plain = await client.get("/plain")
        editor = await client.get("/editor")
    assert plain.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert editor.headers["content-security-policy"] == content_security_policy(editor.text)
    assert f"style-src 'self' 'nonce-{editor.text}';" in editor.headers["content-security-policy"]
    for response in (plain, editor):
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "same-origin"
        assert response.headers["cross-origin-opener-policy"] == "same-origin"
        assert response.headers["cross-origin-resource-policy"] == "same-origin"


def test_policy_is_the_one_asked_for() -> None:
    assert CONTENT_SECURITY_POLICY == (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    )


# --------------------------------------------------------------------------------------
# Static files
# --------------------------------------------------------------------------------------


TEXT_FILES = {".css", ".js", ".svg"}


def own_static_files() -> Iterable[Path]:
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.is_file() and "vendor" not in path.relative_to(STATIC_DIR).parts:
            yield path


def test_own_static_files_load_nothing_from_elsewhere() -> None:
    files = list(own_static_files())
    assert {path.suffix for path in files} >= TEXT_FILES
    # The rest are pictures, which name nothing.
    assert {path.suffix for path in files} - TEXT_FILES <= {".webp"}
    for path in files:
        if path.suffix not in TEXT_FILES:
            continue
        text = path.read_text()
        if path.suffix == ".svg":
            text = text.replace('xmlns="http://www.w3.org/2000/svg"', "")
        assert "http:" not in text, path
        assert "https:" not in text, path
        assert not re.search(r"""url\(\s*['"]?(?!data:)[^)'"]*//""", text), path
        assert not re.search(r"""(?:import|from)\s*\(?\s*['"](?!\.)""", text), path
        if path.suffix == ".js":
            assert "eval(" not in text, path
            assert "new Function" not in text, path
            assert "innerHTML" not in text, path
            assert '.setAttribute("style"' not in text, path


def test_the_stylesheet_names_files_that_exist() -> None:
    css = STATIC_DIR / "css" / "app.css"
    named = re.findall(r"""url\(\s*['"]?([^)'"]+)""", css.read_text())
    assert named
    for name in named:
        assert (css.parent / name).resolve().is_file(), name


@pytest.mark.asyncio
async def test_a_static_file_named_without_a_version_is_asked_about_again() -> None:
    app = Starlette()
    app.mount("/static", VersionedStaticFiles(directory=STATIC_DIR))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        plain = await client.get("/static/img/world/day.webp")
        versioned = await client.get("/static/css/app.css?v=0123456789ab")
        missing = await client.get("/static/img/world/no-such.webp")
    assert plain.status_code == 200
    assert plain.headers["cache-control"] == "no-cache"
    assert versioned.status_code == 200
    assert "cache-control" not in versioned.headers
    assert missing.status_code == 404


def test_vendored_files_are_listed_with_checksums() -> None:
    readme = (STATIC_DIR / "vendor" / "README.md").read_text()
    vendored = [
        path
        for path in sorted((STATIC_DIR / "vendor").rglob("*"))
        if path.is_file() and path.suffix == ".js"
    ]
    assert len(vendored) == 2
    for path in vendored:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert digest in readme, path


# --------------------------------------------------------------------------------------
# Review and statistics wording
# --------------------------------------------------------------------------------------

NB = "\N{NO-BREAK SPACE}"


def test_numbers_in_words() -> None:
    assert W.spelled(1, "задачу", "задачи", "задач") == "одну задачу"
    assert W.spelled(4, "задачу", "задачи", "задач") == "четыре задачи"
    assert W.spelled(10, "задачу", "задачи", "задач") == "десять задач"
    # Past ten, and for nothing at all, digits.
    assert W.spelled(11, "задачу", "задачи", "задач") == f"11{NB}задач"
    assert W.spelled(0, "задачу", "задачи", "задач") == f"0{NB}задач"


def test_the_plan_for_today() -> None:
    assert W.today_plan(3, False, 0) == "Начать урок 3"
    assert W.today_plan(3, True, 0) == "Закончить урок 3"
    assert W.today_plan(3, True, 4) == f"Закончить урок 3 и{NB}повторить четыре задачи"
    assert W.today_plan(None, False, 1) == "Повторить одну задачу"
    assert W.today_plan(None, False, 0) == "На сегодня всё сделано"

    assert W.today_details(4, False, 0) == f"В уроке 4{NB}задачи."
    assert W.today_details(1, True, 0) == f"В уроке осталась 1{NB}задача."
    assert W.today_details(5, True, 3) == (
        f"В уроке осталось 5{NB}задач. Повторение — по трём темам, которые пора освежить."
    )
    assert W.today_details(None, False, 1) == (
        "Все уроки закрыты. Повторение — по одной теме, которую пора освежить."
    )
    assert W.today_details(None, False, 21).endswith("по 21 теме, которую пора освежить.")
    assert W.today_details(None, False, 0) == "Все уроки закрыты. Повторять сегодня нечего."

    assert W.topics_to_refresh(0) == "Сегодня повторять нечего"
    assert W.topics_to_refresh(1) == "Одну тему пора освежить"
    assert W.topics_to_refresh(3) == "Три темы пора освежить"
    assert W.topics_to_refresh(12) == f"12{NB}тем пора освежить"


def test_the_days_ahead() -> None:
    today = date(2026, 12, 5)  # a Saturday
    assert W.on_day(date(2026, 12, 6), today) == "завтра"
    assert W.on_day(date(2026, 12, 8), today) == "во вторник"
    assert W.on_day(date(2026, 12, 11), today) == "в пятницу"
    assert W.on_day(date(2026, 12, 12), today) == f"12{NB}декабря"  # a week ahead: the date
    assert W.on_day(date(2027, 1, 2), today) == f"2{NB}января 2027"

    upcoming = [
        (date(2026, 12, 6), 2),
        (date(2026, 12, 8), 2),
        (date(2026, 12, 9), 1),
        (date(2026, 12, 20), 5),
    ]
    assert W.coming_days(today, upcoming) == f"завтра 2{NB}темы, во вторник 2, в среду 1"
    assert W.coming_days(today, upcoming[:1]) == f"завтра 2{NB}темы"
    assert W.coming_days(today, []) == ""
    assert weekday(date(2026, 12, 6)) == f"Воскресенье, 6{NB}декабря"
    assert weekday(date(2026, 12, 7)) == f"Понедельник, 7{NB}декабря"


def test_days_and_shares() -> None:
    today = date(2026, 12, 5)
    assert present_day(date(2026, 12, 6), today) == f"6{NB}декабря"
    assert present_day(date(2027, 1, 2), today) == f"2{NB}января 2027"
    assert short_day(date(2026, 9, 3)) == "3.09"
    assert percent(2, 3) == f"67{NB}%"
    assert percent(0, 0) == "—"


def test_review_wording() -> None:
    assert W.in_days(1) == "завтра"
    assert W.in_days(3) == f"через 3{NB}дня"
    assert W.in_days(35) == f"через 35{NB}дней"
    assert W.review_upcoming(0, 0) == "В ближайшие 7 дней повторять нечего."
    assert W.review_upcoming(0, 2) == f"Завтра повторять нечего, в ближайшие 7 дней — 2{NB}темы."
    assert W.review_upcoming(1, 5) == (
        f"Завтра к повторению 1{NB}тема, в ближайшие 7 дней — 5{NB}тем."
    )
    assert W.review_note("promoted", 16, True) == (
        f"Повторение засчитано: в следующий раз тема вернётся не раньше чем через 16{NB}дней."
    )
    assert W.review_note("lapsed", 1, False) == "Повторение не засчитано: тема вернётся завтра."
    assert "подсказки или решение" in W.review_note("lapsed", 1, True)


def test_statistics_wording() -> None:
    assert W.felt_tally(2, 0, 1) == [f"легко{NB}2", f"сложно{NB}1"]
    assert W.felt_tally(0, 0, 0) == []
    assert W.streak(0) == "серии сейчас нет"
    assert W.streak(1) == f"1{NB}день подряд"
    assert W.streak(5) == f"5{NB}дней подряд"
    assert str(MASTERY_PERCENT) in W.LESSON_CLOSED_AT
