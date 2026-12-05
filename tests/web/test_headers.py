"""Every response carries the security headers (`clern.web.headers`), whoever made it: a
route, the static files, the error pages, the perimeter or the fallback for an unhandled
exception."""

import httpx
import pytest
from fastapi import FastAPI

from clern.web.app import create_app
from clern.web.headers import CONTENT_SECURITY_POLICY, SECURITY_HEADERS
from clern.web.middleware import REQUEST_ID_HEADER

from .conftest import MakeSettings, Serve


@pytest.fixture
def app(make_settings: MakeSettings) -> FastAPI:
    app = create_app(make_settings())

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    return app


def assert_protected(response: httpx.Response) -> None:
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value, name
    # Set once, not once per middleware.
    assert len(response.headers.get_list("content-security-policy")) == 1
    assert response.headers[REQUEST_ID_HEADER]


@pytest.mark.parametrize(
    ("path", "status", "content_type"),
    [
        ("/healthz", 200, "application/json"),
        ("/static/css/app.css", 200, "text/css"),
        ("/static/vendor/htmx/htmx.min.js", 200, "text/javascript"),
        ("/static/no-such-file.js", 404, "text/html"),
        ("/no-such-page", 404, "text/html"),
        ("/api/no-such-endpoint", 404, "application/json"),
    ],
)
async def test_responses_of_the_application(
    app: FastAPI, serve: Serve, path: str, status: int, content_type: str
) -> None:
    async with serve(app) as client:
        response = await client.get(path)
    assert response.status_code == status
    assert response.headers["content-type"].startswith(content_type)
    assert_protected(response)


async def test_a_refused_host(app: FastAPI, serve: Serve) -> None:
    async with serve(app) as client:
        response = await client.get("/healthz", headers={"Host": "evil.example"})
    assert response.status_code == 400
    assert_protected(response)


async def test_a_refused_cross_site_write(app: FastAPI, serve: Serve) -> None:
    async with serve(app) as client:
        response = await client.post("/tasks/1/submit", headers={"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403
    assert_protected(response)


async def test_an_unhandled_exception(app: FastAPI, serve: Serve) -> None:
    async with serve(app) as client:
        response = await client.get("/boom")
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert_protected(response)


async def test_a_wrong_method_on_a_page(app: FastAPI, serve: Serve) -> None:
    async with serve(app) as client:
        response = await client.put("/")
    assert response.status_code == 405
    assert response.headers["content-type"].startswith("text/html")
    assert_protected(response)
