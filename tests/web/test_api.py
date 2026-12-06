"""The JSON API over HTTP: the real app on the migrated test database, with the demo course
imported (fake reference data) and, where a submission must finish, the runner's `Worker`
driven by hand with a scripted fake judge. Nothing here can start a container."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from datetime import date
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern.db import models as db
from clern.runner import Worker
from clern.sandbox.docker import DockerSandbox
from clern.tasks.models import INPUT_LIMIT, SOURCE_LIMIT
from clern.web.app import create_app

from ..services.support import (
    AVERAGE,
    BINARY,
    FORMAT,
    INTEGER_DIVISION,
    RECURSIVE_SUM,
    SECONDS,
    ScriptedJudge,
    Seeded,
    demo_tasks,
    expected_output,
    move_back,
    schedule_concepts,
    seed_demo,
    wrong_on_every_test,
)
from .conftest import MakeSettings, Serve

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

Factory = async_sessionmaker[AsyncSession]
TASKS = demo_tasks()
SOURCE = "int main(void) { return 0; }\n"
INT4_MAX = 2**31 - 1
INT8_MAX = 2**63 - 1

type Start = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


@pytest.fixture(autouse=True)
def no_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """The web process must never build a sandbox; fail loudly if anything tries."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the web process constructed a DockerSandbox")

    monkeypatch.setattr(DockerSandbox, "__init__", refuse)


@pytest_asyncio.fixture(loop_scope="session")
async def seeded(session_factory: Factory) -> Seeded:
    return await seed_demo(session_factory)


@pytest.fixture
def start(make_settings: MakeSettings, serve: Serve, app_database_url: str) -> Start:
    """`async with start(**settings) as client:` the app on the test database."""

    @contextlib.asynccontextmanager
    async def run(**overrides: Any) -> AsyncIterator[httpx.AsyncClient]:
        app = create_app(make_settings(database_url=app_database_url, **overrides))
        async with serve(app) as client:
            client.app = app  # type: ignore[attr-defined]
            yield client

    return run


@pytest_asyncio.fixture(loop_scope="session")
async def client(start: Start, seeded: Seeded) -> AsyncIterator[httpx.AsyncClient]:
    async with start() as client:
        yield client


def app_of(client: httpx.AsyncClient) -> FastAPI:
    app: FastAPI = client.app  # type: ignore[attr-defined]
    return app


async def process(factory: Factory, url: str, judge: ScriptedJudge, count: int = 1) -> None:
    """Let the runner's worker take `count` submissions off the queue."""
    worker = Worker(factory, judge, url)
    async with worker.connected():
        for _ in range(count):
            assert await worker.process_next() is not None


async def submit(client: httpx.AsyncClient, task_id: int, **body: Any) -> httpx.Response:
    return await client.post(f"/api/tasks/{task_id}/submissions", json=body or {"source": SOURCE})


USER_EVENTS = db.Event.kind != "content_imported"


async def event_kinds(factory: Factory) -> list[str]:
    """Kinds of the events written since the import, in order."""
    async with factory() as session:
        query = select(db.Event.kind).where(USER_EVENTS).order_by(db.Event.id)
        return list((await session.scalars(query)).all())


def detail(response: httpx.Response) -> Any:
    return response.json()["detail"]


# --------------------------------------------------------------------------------------
# Courses and tasks
# --------------------------------------------------------------------------------------


async def test_courses(client: httpx.AsyncClient, seeded: Seeded) -> None:
    response = await client.get("/api/courses")
    assert response.status_code == 200
    (course,) = response.json()
    assert course["id"] == seeded.course_id
    assert (course["lessons"], course["tasks"], course["attempted"], course["solved"]) == (
        3,
        12,
        0,
        0,
    )
    first_lesson = (await client.get(f"/api/courses/{seeded.course_id}")).json()["lessons"][0]
    assert (course["lessons_closed"], course["current_lesson_id"]) == (0, first_lesson["id"])


async def test_course_outline(client: httpx.AsyncClient, seeded: Seeded) -> None:
    response = await client.get(f"/api/courses/{seeded.course_id}")
    assert response.status_code == 200
    outline = response.json()
    assert [lesson["slug"] for lesson in outline["lessons"]] == [
        "input-output",
        "conditions-and-loops",
        "functions",
    ]
    tasks = [task for lesson in outline["lessons"] for task in lesson["tasks"]]
    assert len(tasks) == 12
    assert {task["status"] for task in tasks} == {"untouched"}
    first = outline["lessons"][0]
    assert (first["solved"], first["required"], first["remaining"], first["closed"]) == (
        0,
        4,
        4,
        False,
    )
    assert outline["current_lesson_id"] == first["id"]


async def test_open_task_records_the_open(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    first = await client.get(f"/api/tasks/{seeded[AVERAGE]}")
    again = await client.get(f"/api/tasks/{seeded[AVERAGE]}")
    assert first.status_code == again.status_code == 200
    view = first.json()
    assert (view["id"], view["type"], view["version"]) == (seeded[AVERAGE], "program", 1)
    assert view["hints_total"] == 2
    assert view["hints"] == []
    assert view["progress"]["first_opened_at"] is not None
    assert await event_kinds(session_factory) == ["task_opened", "task_opened"]
    async with session_factory() as session:
        payloads = (
            await session.scalars(select(db.Event.payload).where(USER_EVENTS).order_by(db.Event.id))
        ).all()
    assert [payload["first"] for payload in payloads] == [True, False]


async def test_task_view_keeps_the_secrets(client: httpx.AsyncClient, seeded: Seeded) -> None:
    task = TASKS[AVERAGE]
    response = await client.get(f"/api/tasks/{seeded[AVERAGE]}")
    text = response.text
    tests = response.json()["code"]["tests"]
    assert [test["index"] for test in tests] == [0, 1]
    assert tests[0]["expected"] == expected_output("average", 0).decode()
    for hidden in (2, 3, 4):
        assert expected_output("average", hidden).decode().strip() not in text
    reference = getattr(task, "reference_source", None)
    assert reference
    assert reference.strip() not in text


@pytest.mark.parametrize(
    ("path", "what"),
    [
        ("/api/courses/999999", "course"),
        ("/api/tasks/999999", "task"),
        ("/api/tasks/999999/submissions", "task"),
        ("/api/submissions/999999", "submission"),
    ],
)
async def test_unknown_ids_are_404(client: httpx.AsyncClient, path: str, what: str) -> None:
    response = await client.get(path)
    assert response.status_code == 404
    assert detail(response) == {"code": "not_found", "what": what, "id": 999999}


@pytest.mark.parametrize(
    "path",
    [
        "/api/courses/0",
        f"/api/courses/{INT4_MAX + 1}",
        "/api/tasks/-1",
        f"/api/tasks/{INT4_MAX + 1}",
        "/api/tasks/abc",
        "/api/submissions/0",
        f"/api/submissions/{INT8_MAX + 1}",
        "/api/tasks/1/submissions?limit=0",
        "/api/tasks/1/submissions?limit=201",
        "/api/tasks/1/submissions?kind=bogus",
        f"/api/tasks/1/submissions?before={INT8_MAX + 1}",
        "/api/submissions/1?wait=-1",
        "/api/submissions/1?wait=301",
    ],
)
async def test_malformed_ids_and_queries_are_422(client: httpx.AsyncClient, path: str) -> None:
    response = await client.get(path)
    assert response.status_code == 422, response.text


async def test_archived_task_without_submissions_is_404(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    await archive(session_factory, seeded[BINARY])
    assert (await client.get(f"/api/tasks/{seeded[BINARY]}")).status_code == 404


async def archive(factory: Factory, task_id: int) -> None:
    async with factory() as session, session.begin():
        await session.execute(
            update(db.Task).where(db.Task.id == task_id).values(archived_at=func.now())
        )


# --------------------------------------------------------------------------------------
# Submissions and runs
# --------------------------------------------------------------------------------------


async def test_submit_is_accepted(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    response = await submit(client, seeded[AVERAGE])
    assert response.status_code == 202
    view = response.json()
    assert (view["task_id"], view["kind"], view["status"], view["attempt"]) == (
        seeded[AVERAGE],
        "submit",
        "queued",
        1,
    )
    assert (view["source"], view["input"], view["result"]) == (
        SOURCE,
        {"source": SOURCE},
        None,
    )
    assert await event_kinds(session_factory) == ["submission_created"]


async def test_submit_a_program_with_blanks(client: httpx.AsyncClient, seeded: Seeded) -> None:
    """A `fill` task takes the whole program, as its view gives it: a comment per blank."""
    starter = (await client.get(f"/api/tasks/{seeded[SECONDS]}")).json()["code"]["starter"]
    assert starter.count("/* ваш код */") == 3
    source = starter.replace("/* ваш код */", "/ 3600", 1)
    response = await submit(client, seeded[SECONDS], source=source)
    assert response.status_code == 202
    assert response.json()["input"] == {"source": source}
    # Fillings, one per blank, are no longer a request.
    old = await submit(client, seeded[SECONDS], fillings=["/ 3600", "% 3600 / 60", "% 60"])
    assert old.status_code == 422


async def test_run_is_accepted_and_finishes(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory, app_database_url: str
) -> None:
    response = await client.post(
        f"/api/tasks/{seeded[AVERAGE]}/runs", json={"source": SOURCE, "stdin": "1 2\n"}
    )
    assert response.status_code == 202
    view = response.json()
    assert (view["kind"], view["status"], view["attempt"]) == ("run", "queued", None)
    await process(session_factory, app_database_url, ScriptedJudge())
    done = (await client.get(f"/api/submissions/{view['id']}")).json()
    assert done["status"] == "done"
    assert done["result"]["stdout"] == "1 2\n"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"order": [1]}, "wrong_input_shape"),
        ({"source": "int x;\x00"}, "nul_character"),
        ({}, "wrong_input_shape"),
    ],
)
async def test_input_refused_by_the_service_is_422(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory, body: Any, code: str
) -> None:
    response = await client.post(f"/api/tasks/{seeded[AVERAGE]}/submissions", json=body)
    assert response.status_code == 422
    assert detail(response)["code"] == code
    assert await event_kinds(session_factory) == []


@pytest.mark.parametrize(
    "content",
    [
        b"{",
        b'{"source": 5}',
        b'{"source": "x", "bogus": 1}',
        b'["source"]',
        b'{"source": "\\ud800"}',
    ],
)
async def test_malformed_bodies_are_422_without_echoing_them(
    client: httpx.AsyncClient, seeded: Seeded, content: bytes
) -> None:
    response = await client.post(
        f"/api/tasks/{seeded[AVERAGE]}/submissions",
        content=content,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422, response.text
    errors = detail(response)
    if isinstance(errors, list):
        assert all(error["loc"][0] == "body" for error in errors)
        assert all("input" not in error for error in errors)
    else:
        assert errors["code"] == "invalid_unicode"


async def test_submit_to_an_unknown_task_is_404(client: httpx.AsyncClient) -> None:
    response = await submit(client, 999999)
    assert response.status_code == 404
    assert detail(response) == {"code": "not_found", "what": "task", "id": 999999}


async def test_submit_to_an_archived_task_is_409(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    assert (await submit(client, seeded[AVERAGE])).status_code == 202
    await archive(session_factory, seeded[AVERAGE])
    # Still readable (it has a submission), but closed for work.
    assert (await client.get(f"/api/tasks/{seeded[AVERAGE]}")).json()["archived"] is True
    response = await submit(client, seeded[AVERAGE])
    assert response.status_code == 409
    assert detail(response) == {"code": "task_archived", "task_id": seeded[AVERAGE]}


async def test_queue_full_is_409(start: Start, seeded: Seeded) -> None:
    async with start(queue_limit=2) as client:
        assert (await submit(client, seeded[AVERAGE])).status_code == 202
        run = await client.post(f"/api/tasks/{seeded[BINARY]}/runs", json={"source": SOURCE})
        assert run.status_code == 202
        refused = [
            await submit(client, seeded[AVERAGE]),
            await client.post(f"/api/tasks/{seeded[BINARY]}/runs", json={"source": SOURCE}),
        ]
        assert [response.status_code for response in refused] == [409, 409]
        assert [detail(response) for response in refused] == [
            {"code": "queue_full", "limit": 2}
        ] * 2
        # Answers are not queued.
        answered = await client.post(
            f"/api/tasks/{seeded[FORMAT]}/answers", json={"type": "choice", "option": 0}
        )
        assert answered.status_code == 201


# --------------------------------------------------------------------------------------
# Sizes
# --------------------------------------------------------------------------------------


async def test_body_over_the_limit_is_413(start: Start, seeded: Seeded) -> None:
    async with start(api_max_body_bytes=2048) as client:
        response = await submit(client, seeded[AVERAGE], source="x" * 4096)
    assert response.status_code == 413
    assert detail(response) == {"code": "body_too_large", "limit": 2048}


async def test_streamed_body_over_the_limit_is_413(start: Start, seeded: Seeded) -> None:
    sent: list[int] = []

    async def chunks() -> AsyncIterator[bytes]:
        yield b'{"source": "'
        for _ in range(1000):
            sent.append(1)
            yield b"x" * 1024
        yield b'"}'

    async with start(api_max_body_bytes=2048) as client:
        response = await client.post(
            f"/api/tasks/{seeded[AVERAGE]}/submissions",
            content=chunks(),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413
    assert detail(response) == {"code": "body_too_large", "limit": 2048}


async def test_source_over_the_limit_is_413(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    size = SOURCE_LIMIT + 1
    response = await submit(client, seeded[AVERAGE], source="x" * size)
    assert response.status_code == 413
    assert detail(response) == {
        "code": "too_large",
        "what": "source",
        "size": size,
        "limit": SOURCE_LIMIT,
    }
    assert await event_kinds(session_factory) == []


async def test_stdin_over_the_limit_is_413(client: httpx.AsyncClient, seeded: Seeded) -> None:
    size = INPUT_LIMIT + 1
    response = await client.post(
        f"/api/tasks/{seeded[AVERAGE]}/runs", json={"source": SOURCE, "stdin": "1" * size}
    )
    assert response.status_code == 413
    assert detail(response) == {
        "code": "too_large",
        "what": "stdin",
        "size": size,
        "limit": INPUT_LIMIT,
    }


# --------------------------------------------------------------------------------------
# Answers, hints, solutions
# --------------------------------------------------------------------------------------


async def test_answers(client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory) -> None:
    wrong = await client.post(
        f"/api/tasks/{seeded[RECURSIVE_SUM]}/answers", json={"type": "short", "text": "9"}
    )
    right = await client.post(
        f"/api/tasks/{seeded[RECURSIVE_SUM]}/answers", json={"type": "short", "text": "10"}
    )
    assert wrong.status_code == right.status_code == 201
    assert [wrong.json()["verdict"], right.json()["verdict"]] == ["WA", "OK"]
    assert [wrong.json()["attempt"], right.json()["attempt"]] == [1, 2]
    assert right.json()["status"] == "done"
    assert right.json()["result"]["verdict"] == "OK"
    # The first solve (a retry, so not fresh) puts the task's one concept into the review
    # schedule, written in the same transaction just before the answer's own event.
    assert await event_kinds(session_factory) == [
        "answer_submitted",
        "concept_reviewed",
        "answer_submitted",
    ]

    courses = (await client.get("/api/courses")).json()
    assert (courses[0]["attempted"], courses[0]["solved"]) == (0, 1)


async def test_predict_choice_answer(client: httpx.AsyncClient, seeded: Seeded) -> None:
    view = (await client.get(f"/api/tasks/{seeded[INTEGER_DIVISION]}")).json()
    choices = view["predict"]["choices"]
    right = next(choice["id"] for choice in choices if choice["text"] == "3\n2\n-3")
    response = await client.post(
        f"/api/tasks/{seeded[INTEGER_DIVISION]}/answers", json={"type": "predict", "choice": right}
    )
    assert response.status_code == 201
    assert response.json()["verdict"] == "OK"


async def test_wrong_predict_answer_does_not_show_the_real_output(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    # The real output is 3, 2, -3; this choice differs on line 3 only.
    view = (await client.get(f"/api/tasks/{seeded[INTEGER_DIVISION]}")).json()
    wrong = next(c["id"] for c in view["predict"]["choices"] if c["text"] == "3\n2\n-4")
    response = await client.post(
        f"/api/tasks/{seeded[INTEGER_DIVISION]}/answers", json={"type": "predict", "choice": wrong}
    )
    assert response.status_code == 201
    later = await client.get(f"/api/submissions/{response.json()['id']}")
    for shown in (response, later):
        result = shown.json()["result"]
        assert result["verdict"] == "WA"
        assert result["feedback"]["check"]["mismatch"] == {
            "unit": "line",
            "index": 3,
            "actual": "-4",
            "actual_truncated": False,
        }
        assert '"-3"' not in shown.text
    # What is stored keeps the expected fragment.
    async with session_factory() as session:
        stored = await session.scalar(
            select(db.Submission.result).where(db.Submission.id == response.json()["id"])
        )
    assert stored is not None
    assert stored["feedback"]["check"]["mismatch"]["expected"] == "-3"


@pytest.mark.parametrize(
    ("task", "body", "code"),
    [
        (FORMAT, {"type": "choice", "option": 9}, "malformed_answer"),
        (FORMAT, {"type": "short", "text": "%d"}, "malformed_answer"),
        (RECURSIVE_SUM, {"type": "short", "text": "1\u00000"}, "nul_character"),
        (AVERAGE, {"type": "short", "text": "10"}, "not_a_question"),
    ],
)
async def test_answers_refused_by_the_service_are_422(
    client: httpx.AsyncClient, seeded: Seeded, task: str, body: Any, code: str
) -> None:
    response = await client.post(f"/api/tasks/{seeded[task]}/answers", json=body)
    assert response.status_code == 422
    assert detail(response)["code"] == code


@pytest.mark.parametrize(
    "body", [{"type": "bogus"}, {"type": "choice"}, {"type": "choice", "option": "a"}, {}]
)
async def test_malformed_answers_are_422(
    client: httpx.AsyncClient, seeded: Seeded, body: Any
) -> None:
    response = await client.post(f"/api/tasks/{seeded[FORMAT]}/answers", json=body)
    assert response.status_code == 422
    assert isinstance(detail(response), list)


async def test_hints(client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory) -> None:
    hints = TASKS[AVERAGE].hints
    shown = [(await client.post(f"/api/tasks/{seeded[AVERAGE]}/hints")).json() for _ in range(3)]
    assert shown == [
        {"total": 2, "revealed": hints[:1]},
        {"total": 2, "revealed": hints},
        {"total": 2, "revealed": hints},
    ]
    view = (await client.get(f"/api/tasks/{seeded[AVERAGE]}")).json()
    assert view["hints"] == hints
    assert (await event_kinds(session_factory)).count("hint_revealed") == 2


async def test_solution(client: httpx.AsyncClient, seeded: Seeded) -> None:
    first = await client.post(f"/api/tasks/{seeded[AVERAGE]}/solution")
    again = await client.post(f"/api/tasks/{seeded[AVERAGE]}/solution")
    assert first.status_code == again.status_code == 200
    solution = first.json()
    assert (solution["task_id"], solution["type"]) == (seeded[AVERAGE], "program")
    assert solution["source"] == TASKS[AVERAGE].reference_source  # type: ignore[union-attr]
    assert again.json()["first_viewed_at"] == solution["first_viewed_at"]


async def test_question_has_no_solution(client: httpx.AsyncClient, seeded: Seeded) -> None:
    response = await client.post(f"/api/tasks/{seeded[FORMAT]}/solution")
    assert response.status_code == 422
    assert detail(response) == {"code": "no_solution", "type": "choice"}


async def test_actions_on_unknown_tasks_are_404(client: httpx.AsyncClient) -> None:
    responses = [
        await client.post("/api/tasks/999999/hints"),
        await client.post("/api/tasks/999999/solution"),
        await client.post("/api/tasks/999999/answers", json={"type": "choice", "option": 0}),
        await client.post("/api/tasks/999999/runs", json={"source": SOURCE}),
        await client.put("/api/tasks/999999/rating", json={"difficulty": "easy"}),
    ]
    assert [response.status_code for response in responses] == [404] * 5


# --------------------------------------------------------------------------------------
# Rating
# --------------------------------------------------------------------------------------


async def test_rating(client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory) -> None:
    url = f"/api/tasks/{seeded[RECURSIVE_SUM]}/rating"
    early = await client.put(url, json={"difficulty": "hard"})
    assert early.status_code == 409
    assert detail(early) == {"code": "not_attempted", "task_id": seeded[RECURSIVE_SUM]}

    await client.post(
        f"/api/tasks/{seeded[RECURSIVE_SUM]}/answers", json={"type": "short", "text": "9"}
    )
    first = await client.put(url, json={"difficulty": "hard"})
    assert first.status_code == 200
    rating = first.json()
    assert rating["task_id"] == seeded[RECURSIVE_SUM]
    assert (rating["difficulty"], rating["usefulness"], rating["comment"]) == ("hard", None, None)
    assert rating["version"] == 1

    changed = await client.put(
        url, json={"difficulty": "normal", "usefulness": "high", "comment": " Хорошая задача "}
    )
    assert changed.status_code == 200
    assert (changed.json()["usefulness"], changed.json()["comment"]) == ("high", "Хорошая задача")
    view = (await client.get(f"/api/tasks/{seeded[RECURSIVE_SUM]}")).json()
    assert view["can_rate"] is True
    assert view["rating"] == changed.json()
    assert (await event_kinds(session_factory)).count("task_rated") == 2


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({}, 422, "empty_rating"),
        ({"comment": "   "}, 422, "empty_rating"),
        ({"comment": "a\u0000b"}, 422, "nul_character"),
        ({"comment": "я" * 2001}, 413, "too_large"),
        ({"difficulty": "very"}, 422, None),
        ({"usefulness": "hard"}, 422, None),
        ({"difficulty": "easy", "stars": 5}, 422, None),
    ],
)
async def test_rating_refusals(
    client: httpx.AsyncClient,
    seeded: Seeded,
    session_factory: Factory,
    body: Any,
    status: int,
    code: str | None,
) -> None:
    await client.post(
        f"/api/tasks/{seeded[RECURSIVE_SUM]}/answers", json={"type": "short", "text": "9"}
    )
    response = await client.put(f"/api/tasks/{seeded[RECURSIVE_SUM]}/rating", json=body)
    assert response.status_code == status, response.text
    if code is None:
        assert isinstance(detail(response), list)
    else:
        assert detail(response)["code"] == code
    if code == "too_large":
        assert detail(response) == {"code": code, "what": "comment", "size": 2001, "limit": 2000}
    assert "task_rated" not in await event_kinds(session_factory)


# --------------------------------------------------------------------------------------
# History
# --------------------------------------------------------------------------------------


async def test_history_pages_newest_first(client: httpx.AsyncClient, seeded: Seeded) -> None:
    task_id = seeded[AVERAGE]
    ids = [(await submit(client, task_id)).json()["id"] for _ in range(3)]
    run = await client.post(f"/api/tasks/{task_id}/runs", json={"source": SOURCE})
    path = f"/api/tasks/{task_id}/submissions"

    everything = (await client.get(path)).json()
    assert [item["id"] for item in everything] == [run.json()["id"], *reversed(ids)]
    assert "source" not in everything[0]

    submits = (await client.get(path, params={"kind": "submit", "limit": 2})).json()
    assert [item["id"] for item in submits] == [ids[2], ids[1]]
    older = (await client.get(path, params={"kind": "submit", "before": ids[1]})).json()
    assert [item["id"] for item in older] == [ids[0]]


# --------------------------------------------------------------------------------------
# Results and waiting for them
# --------------------------------------------------------------------------------------


async def test_hidden_tests_are_redacted(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory, app_database_url: str
) -> None:
    submission = (await submit(client, seeded[AVERAGE])).json()
    judge = ScriptedJudge(queue=[wrong_on_every_test("average", 5)])
    await process(session_factory, app_database_url, judge)

    response = await client.get(f"/api/submissions/{submission['id']}")
    view = response.json()
    assert (view["status"], view["verdict"], view["failed_test"]) == ("done", "WA", 0)
    tests = view["result"]["debug"]["tests"]
    assert [test["visible"] for test in tests] == [True, True, False, False, False]
    assert tests[0]["stdout"] == "<actual average #0>\n"
    assert tests[0]["expected"] == "<expected average #0>\n"
    assert tests[0]["check"]["mismatch"]["expected"] == "<expected average #0>"
    for test in tests[2:]:
        assert [test[key] for key in ("input", "expected", "stdout", "stderr", "check")] == [
            None
        ] * 5
        assert test["verdict"] == "WA"
    for hidden in (2, 3, 4):
        assert f"average #{hidden}>" not in response.text


async def test_wait_returns_when_the_submission_finishes(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory, app_database_url: str
) -> None:
    submission_id = (await submit(client, seeded[AVERAGE])).json()["id"]
    watcher = app_of(client).state.watcher
    began = time.monotonic()
    waiting = asyncio.create_task(
        client.get(f"/api/submissions/{submission_id}", params={"wait": 20})
    )
    try:
        # Until the request is registered with the watcher (it is then listening too).
        async with asyncio.timeout(5):
            while submission_id not in watcher._waiters:  # noqa: ASYNC110 - no event to await
                await asyncio.sleep(0.01)
        assert watcher.listening
        await process(session_factory, app_database_url, ScriptedJudge())
        response = await asyncio.wait_for(waiting, 10)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
    # Woken by the notification, not by the 5 s re-read.
    assert time.monotonic() - began < 4
    assert response.status_code == 200
    assert (response.json()["status"], response.json()["verdict"]) == ("done", "OK")


async def test_wait_is_capped_by_the_settings(start: Start, seeded: Seeded) -> None:
    async with start(api_max_wait_s=0.5) as client:
        submission_id = (await submit(client, seeded[AVERAGE])).json()["id"]
        began = time.monotonic()
        response = await client.get(f"/api/submissions/{submission_id}", params={"wait": 300})
        elapsed = time.monotonic() - began
    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    assert 0.4 <= elapsed < 3


async def test_without_wait_the_answer_is_immediate(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    submission_id = (await submit(client, seeded[AVERAGE])).json()["id"]
    began = time.monotonic()
    response = await client.get(f"/api/submissions/{submission_id}")
    assert time.monotonic() - began < 1
    assert response.json()["status"] == "queued"


async def test_wait_on_a_finished_submission_is_immediate(
    client: httpx.AsyncClient, seeded: Seeded
) -> None:
    answered = await client.post(
        f"/api/tasks/{seeded[FORMAT]}/answers", json={"type": "choice", "option": 0}
    )
    began = time.monotonic()
    response = await client.get(f"/api/submissions/{answered.json()['id']}", params={"wait": 20})
    assert time.monotonic() - began < 1
    assert response.json()["status"] == "done"


async def test_wait_for_an_unknown_submission_is_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/submissions/999999", params={"wait": 5})
    assert response.status_code == 404


async def test_review_queue(
    client: httpx.AsyncClient, seeded: Seeded, session_factory: Factory
) -> None:
    queue_fields = {
        "today",
        "items",
        "due",
        "waiting",
        "available_at",
        "next_due_on",
        "tomorrow",
        "week",
        "scheduled",
        "upcoming",
    }
    empty = await client.get("/api/review")
    assert empty.status_code == 200
    assert set(empty.json()) == queue_fields
    assert (empty.json()["items"], empty.json()["scheduled"]) == ([], 0)

    task_id = seeded[RECURSIVE_SUM]
    answered = await client.post(
        f"/api/tasks/{task_id}/answers", json={"type": "short", "text": "10"}
    )
    assert answered.json()["review"] is None  # entered: nothing to say
    await move_back(session_factory, task_id)
    await schedule_concepts(session_factory, seeded.course_id, 2, date(2000, 1, 1), "recursion")

    found = (await client.get("/api/review")).json()
    assert set(found) == queue_fields
    assert (found["due"], found["scheduled"]) == (1, 1)
    [item] = found["items"]
    assert item == {
        "task_id": task_id,
        "title": TASKS[RECURSIVE_SUM].title,
        "type": "short",
        "difficulty": TASKS[RECURSIVE_SUM].difficulty,
        "course_id": seeded.course_id,
        "course_title": item["course_title"],
        "lesson_id": item["lesson_id"],
        "lesson_number": 3,
        "lesson_title": item["lesson_title"],
        "topics": 1,
        "stage": 2,
        "last_attempt_on": item["last_attempt_on"],
    }
    assert date.fromisoformat(item["last_attempt_on"]) <= date.fromisoformat(found["today"])
    # Concept labels stay out of the queue.
    assert "recursion" not in (await client.get("/api/review")).text

    reviewed = await client.post(
        f"/api/tasks/{task_id}/answers", json={"type": "short", "text": "10"}
    )
    assert reviewed.json()["review"] == {"outcome": "promoted", "days": 7}
    assert (await client.get("/api/review")).json()["items"] == []
