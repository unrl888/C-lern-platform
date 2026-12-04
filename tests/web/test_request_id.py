import logging
import re
from typing import Any

import pytest
import structlog
from fastapi import FastAPI

from clern.log import get_logger
from clern.web.app import create_app

from .conftest import MakeSettings, Serve

GENERATED_ID = re.compile(r"[0-9a-f]{32}")


@pytest.fixture
def app(make_settings: MakeSettings) -> FastAPI:
    app = create_app(make_settings())

    @app.get("/log-something")
    async def log_something() -> dict[str, str]:
        get_logger("tests.handler").info("inside handler")
        return {}

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    return app


def events(caplog: pytest.LogCaptureFixture, logger: str) -> list[dict[str, Any]]:
    """structlog event dicts that reached the stdlib logger `logger`."""
    return [r.msg for r in caplog.records if r.name == logger and isinstance(r.msg, dict)]


async def test_generates_an_id_when_none_is_sent(app: FastAPI, serve: Serve) -> None:
    async with serve(app) as client:
        first = await client.get("/healthz")
        second = await client.get("/healthz")

    assert GENERATED_ID.fullmatch(first.headers["X-Request-ID"])
    assert GENERATED_ID.fullmatch(second.headers["X-Request-ID"])
    assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]


@pytest.mark.parametrize("incoming", ["abc-123", "0f8fad5b-d9cb-469f-a165-70867728950e", "a.b_c"])
async def test_honours_a_sane_incoming_id(app: FastAPI, serve: Serve, incoming: str) -> None:
    async with serve(app) as client:
        response = await client.get("/healthz", headers={"X-Request-ID": incoming})

    assert response.headers["X-Request-ID"] == incoming


@pytest.mark.parametrize(
    "incoming",
    ["", "has space", 'quote"d', "semi;colon", "<script>", "x" * 129, "été"],
)
async def test_replaces_an_insane_incoming_id(app: FastAPI, serve: Serve, incoming: str) -> None:
    async with serve(app) as client:
        response = await client.get("/healthz", headers={b"X-Request-ID": incoming.encode()})

    assert GENERATED_ID.fullmatch(response.headers["X-Request-ID"])


async def test_writes_one_access_line_with_the_request_id(
    app: FastAPI, serve: Serve, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with serve(app) as client:
        response = await client.get("/log-something", headers={"X-Request-ID": "req-1"})

    assert response.status_code == 200
    [access] = events(caplog, "clern.web.access")
    assert access["event"] == "request"
    assert access["request_id"] == "req-1"
    assert access["method"] == "GET"
    assert access["path"] == "/log-something"
    assert access["status"] == 200
    assert access["duration_ms"] >= 0
    # Lines written by the handler carry the same id.
    [inner] = events(caplog, "tests.handler")
    assert inner["request_id"] == "req-1"
    # And the id does not outlive the request.
    assert "request_id" not in structlog.contextvars.get_contextvars()


async def test_unhandled_error_becomes_a_500_with_the_request_id(
    app: FastAPI, serve: Serve, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with serve(app) as client:
        response = await client.get("/boom", headers={"X-Request-ID": "req-2"})

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert response.headers["X-Request-ID"] == "req-2"
    [access] = events(caplog, "clern.web.access")
    assert access["status"] == 500
    assert access["request_id"] == "req-2"
    assert access["exc_info"] is True
