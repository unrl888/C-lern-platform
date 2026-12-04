"""The host allow-list and the refusal of cross-site writes (`clern.web.perimeter`)."""

import httpx
import pytest
from fastapi import FastAPI

from clern.config import Settings
from clern.web.app import create_app
from clern.web.middleware import REQUEST_ID_HEADER
from clern.web.perimeter import host_name, same_origin

from .conftest import MakeSettings, Serve

# A path no route answers: 404 or 405 means the request got past the perimeter.
PASSED = {404, 405}


@pytest.fixture
def app(make_settings: MakeSettings) -> FastAPI:
    return create_app(make_settings(allowed_hosts=("testserver", "localhost", "[::1]")))


# -- helpers ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "name"),
    [
        ("localhost", "localhost"),
        ("LocalHost:8765", "localhost"),
        ("127.0.0.1:8765", "127.0.0.1"),
        ("[::1]:8765", "[::1]"),
        ("[::1]", "[::1]"),
        (" example.org:443 ", "example.org"),
    ],
)
def test_host_name(header: str, name: str) -> None:
    assert host_name(header) == name


@pytest.mark.parametrize(
    ("origin", "host", "expected"),
    [
        ("http://127.0.0.1:8765", "127.0.0.1:8765", True),
        ("http://LOCALHOST:8765", "localhost:8765", True),
        ("https://clern.example.org", "clern.example.org", True),  # TLS ends at a proxy
        ("http://127.0.0.1:3000", "127.0.0.1:8765", False),  # another local server
        ("http://evil.example", "127.0.0.1:8765", False),
        ("null", "127.0.0.1:8765", False),  # sandboxed frames, file:// pages
        ("", "127.0.0.1:8765", False),
        ("ftp://127.0.0.1:8765", "127.0.0.1:8765", False),
    ],
)
def test_same_origin(origin: str, host: str, expected: bool) -> None:
    assert same_origin(origin, host) is expected


# -- hosts --------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_an_unknown_host_is_refused(app: FastAPI, serve: Serve, method: str) -> None:
    async with serve(app) as client:
        response = await client.request(method, "/healthz", headers={"Host": "evil.example"})
    assert response.status_code == 400
    assert response.json() == {"detail": {"code": "unknown_host"}}
    assert response.headers[REQUEST_ID_HEADER]


@pytest.mark.parametrize("host", ["testserver", "localhost:8765", "LOCALHOST", "[::1]:8765"])
async def test_listed_hosts_are_served(app: FastAPI, serve: Serve, host: str) -> None:
    async with serve(app) as client:
        response = await client.get("/healthz", headers={"Host": host})
    assert response.status_code == 200


@pytest.mark.parametrize(
    "host", ["localhost.evil.example", "evil.example:8765", "127.0.0.1.nip.io"]
)
async def test_lookalike_hosts_are_refused(app: FastAPI, serve: Serve, host: str) -> None:
    async with serve(app) as client:
        response = await client.get("/healthz", headers={"Host": host})
    assert response.status_code == 400


async def test_a_star_allows_every_host(make_settings: MakeSettings, serve: Serve) -> None:
    async with serve(create_app(make_settings(allowed_hosts=("*",)))) as client:
        response = await client.get("/healthz", headers={"Host": "anything.example"})
    assert response.status_code == 200


def test_the_default_hosts_are_loopback_only() -> None:
    assert Settings(_env_file=None).allowed_hosts == ("127.0.0.1", "localhost", "[::1]")


def test_hosts_come_from_the_environment_as_a_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLERN_ALLOWED_HOSTS", "clern.example.org, localhost ,")
    assert Settings(_env_file=None).allowed_hosts == ("clern.example.org", "localhost")


def test_an_empty_host_list_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLERN_ALLOWED_HOSTS", " , ")
    with pytest.raises(ValueError, match="allowed_hosts"):
        Settings(_env_file=None)


# -- cross-site writes ----------------------------------------------------------------------


async def _post(serve: Serve, app: FastAPI, headers: dict[str, str]) -> httpx.Response:
    async with serve(app) as client:
        return await client.post("/no-such-route", headers=headers)


@pytest.mark.parametrize("site", ["cross-site", "same-site", "CROSS-SITE", "unexpected"])
async def test_a_write_from_another_site_is_refused(app: FastAPI, serve: Serve, site: str) -> None:
    response = await _post(serve, app, {"Sec-Fetch-Site": site})
    assert response.status_code == 403
    assert response.json() == {"detail": {"code": "cross_site_request"}}
    assert response.headers[REQUEST_ID_HEADER]


@pytest.mark.parametrize("site", ["same-origin", "none"])
async def test_a_write_from_our_own_pages_passes(app: FastAPI, serve: Serve, site: str) -> None:
    response = await _post(serve, app, {"Sec-Fetch-Site": site})
    assert response.status_code in PASSED


async def test_fetch_metadata_wins_over_origin(app: FastAPI, serve: Serve) -> None:
    # A browser that sends Sec-Fetch-Site is believed; Origin is the fallback for old ones.
    headers = {"Sec-Fetch-Site": "cross-site", "Origin": "http://testserver"}
    assert (await _post(serve, app, headers)).status_code == 403


@pytest.mark.parametrize(
    "origin", ["http://evil.example", "http://testserver:3000", "null", "http://testserver.evil"]
)
async def test_a_write_with_a_foreign_origin_is_refused(
    app: FastAPI, serve: Serve, origin: str
) -> None:
    response = await _post(serve, app, {"Origin": origin})
    assert response.status_code == 403


@pytest.mark.parametrize("origin", ["http://testserver", "https://testserver", "http://TESTSERVER"])
async def test_a_write_with_our_own_origin_passes(app: FastAPI, serve: Serve, origin: str) -> None:
    response = await _post(serve, app, {"Origin": origin})
    assert response.status_code in PASSED


async def test_a_client_that_is_not_a_browser_passes(app: FastAPI, serve: Serve) -> None:
    assert (await _post(serve, app, {})).status_code in PASSED


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
async def test_every_unsafe_method_is_guarded(app: FastAPI, serve: Serve, method: str) -> None:
    async with serve(app) as client:
        response = await client.request(
            method, "/no-such-route", headers={"Sec-Fetch-Site": "cross-site"}
        )
    assert response.status_code == 403


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
async def test_reads_from_another_site_are_not_refused(
    app: FastAPI, serve: Serve, method: str
) -> None:
    # Reading is harmless without credentials, and the browser keeps the response from the
    # other site anyway (no CORS headers are sent).
    async with serve(app) as client:
        response = await client.request(
            method,
            "/healthz",
            headers={"Sec-Fetch-Site": "cross-site", "Origin": "http://evil.example"},
        )
    assert response.status_code in {200, 405}
    assert "access-control-allow-origin" not in response.headers


async def test_a_cross_site_submission_never_reaches_the_api(app: FastAPI, serve: Serve) -> None:
    # The route exists and would try the (unreachable) database: 403 comes first.
    async with serve(app) as client:
        response = await client.post(
            "/api/tasks/1/submissions",
            headers={"Sec-Fetch-Site": "cross-site", "Content-Type": "text/plain"},
            content=b'{"source": "int main(void) { return 0; }"}',
        )
    assert response.status_code == 403
