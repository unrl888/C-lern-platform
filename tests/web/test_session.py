import pytest
from sqlalchemy import text

from clern.db.session import SessionDep
from clern.web.app import create_app

from .conftest import MakeSettings, Serve


@pytest.mark.db
async def test_session_dependency_uses_the_app_engine(
    make_settings: MakeSettings, serve: Serve, database_url: str
) -> None:
    app = create_app(make_settings(database_url=database_url))

    @app.get("/current-database")
    async def current_database(session: SessionDep) -> dict[str, str | None]:
        return {"name": await session.scalar(text("SELECT current_database()"))}

    async with serve(app) as client:
        response = await client.get("/current-database")

    assert response.status_code == 200
    assert response.json() == {"name": database_url.rsplit("/", 1)[1]}
