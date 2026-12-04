import pytest

from clern.web.app import create_app

from .conftest import MakeSettings, Serve


async def test_healthz_does_not_need_the_database(
    make_settings: MakeSettings, serve: Serve
) -> None:
    async with serve(create_app(make_settings())) as client:
        response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_readyz_is_unavailable_when_the_database_is_unreachable(
    make_settings: MakeSettings, serve: Serve
) -> None:
    async with serve(create_app(make_settings())) as client:
        response = await client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


@pytest.mark.db
async def test_readyz_is_ok_when_the_database_answers(
    make_settings: MakeSettings, serve: Serve, database_url: str
) -> None:
    async with serve(create_app(make_settings(database_url=database_url))) as client:
        response = await client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_docs_are_hidden_unless_debug(
    make_settings: MakeSettings, serve: Serve, path: str
) -> None:
    async with serve(create_app(make_settings(debug=False))) as client:
        assert (await client.get(path)).status_code == 404
    async with serve(create_app(make_settings(debug=True))) as client:
        assert (await client.get(path)).status_code == 200
