import asyncio
import os
import sys
from typing import Any

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import BIGINT, DATE, TEXT, Connection, inspect, text
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from .conftest import REPO_ROOT, alembic_config, run_alembic

RATINGS_REVISION = "373c3aa1d024"


async def reflect(database_url: str) -> dict[str, Any]:
    def run(connection: Connection) -> dict[str, Any]:
        inspector = inspect(connection)
        tables = set(inspector.get_table_names())
        schema: dict[str, Any] = {"tables": tables}
        if "events" in tables:
            schema["columns"] = {c["name"]: c for c in inspector.get_columns("events")}
            schema["column_order"] = [c["name"] for c in inspector.get_columns("events")]
            schema["pk"] = inspector.get_pk_constraint("events")
            schema["indexes"] = {
                ix["name"]: (ix["column_names"], ix["unique"])
                for ix in inspector.get_indexes("events")
            }
            schema["foreign_keys"] = inspector.get_foreign_keys("events")
        if "alembic_version" in tables:
            rows = connection.execute(text("SELECT version_num FROM alembic_version"))
            schema["versions"] = [row[0] for row in rows]
        return schema

    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(run)
    finally:
        await engine.dispose()


def test_migrations_have_a_single_head() -> None:
    assert len(ScriptDirectory.from_config(alembic_config()).get_heads()) == 1


@pytest.mark.db
async def test_upgrade_head_on_an_empty_database_creates_events(empty_database: str) -> None:
    assert (await reflect(empty_database))["tables"] == set()

    # Through the real CLI, so the URL travels the same way as in `make migrate`.
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "alembic",
        "upgrade",
        "head",
        cwd=REPO_ROOT,
        env={**os.environ, "CLERN_DATABASE_URL": empty_database},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    assert process.returncode == 0, output.decode()

    schema = await reflect(empty_database)
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    assert schema["tables"] == {
        "alembic_version",
        "concept_reviews",
        "courses",
        "events",
        "lessons",
        "submissions",
        "task_ratings",
        "task_states",
        "task_versions",
        "tasks",
    }
    assert schema["versions"] == [head]

    assert schema["column_order"] == [
        "id",
        "created_at",
        "kind",
        "payload",
        "task_id",
        "submission_id",
    ]
    columns = schema["columns"]

    assert isinstance(columns["id"]["type"], BIGINT)
    assert columns["id"]["nullable"] is False
    assert columns["id"]["identity"]["always"] is True

    assert isinstance(columns["created_at"]["type"], TIMESTAMP)
    assert columns["created_at"]["type"].timezone is True
    assert columns["created_at"]["nullable"] is False
    assert columns["created_at"]["default"] == "now()"

    assert isinstance(columns["kind"]["type"], TEXT)
    assert columns["kind"]["nullable"] is False
    assert columns["kind"]["default"] is None

    assert isinstance(columns["payload"]["type"], JSONB)
    assert columns["payload"]["nullable"] is False
    assert columns["payload"]["default"] == "'{}'::jsonb"

    assert schema["pk"]["name"] == "pk_events"
    assert schema["pk"]["constrained_columns"] == ["id"]
    assert schema["indexes"] == {
        "ix_events_created_at": (["created_at"], False),
        "ix_events_kind_created_at": (["kind", "created_at"], False),
        "ix_events_task_id_created_at": (["task_id", "created_at"], False),
    }
    assert sorted(fk["name"] for fk in schema["foreign_keys"]) == [
        "fk_events_submission_id_submissions",
        "fk_events_task_id_tasks",
    ]


@pytest.mark.db
async def test_downgrade_to_base_removes_events(migrated_database: str) -> None:
    assert "events" in (await reflect(migrated_database))["tables"]

    await run_alembic(migrated_database, command.downgrade, "base")

    schema = await reflect(migrated_database)
    assert schema["tables"] == {"alembic_version"}
    assert schema["versions"] == []


@pytest.mark.db
async def test_task_ratings_check_what_is_stored_and_come_and_go(migrated_database: str) -> None:
    def ratings(connection: Connection) -> dict[str, Any] | None:
        inspector = inspect(connection)
        if "task_ratings" not in inspector.get_table_names():
            return None
        return {
            "checks": {
                check["name"]: check["sqltext"]
                for check in inspector.get_check_constraints("task_ratings")
            },
            "pk": inspector.get_pk_constraint("task_ratings")["constrained_columns"],
            "foreign_keys": {
                fk["name"]: (fk["referred_table"], fk["options"].get("ondelete"))
                for fk in inspector.get_foreign_keys("task_ratings")
            },
        }

    async def read() -> dict[str, Any] | None:
        engine = create_async_engine(migrated_database, poolclass=NullPool)
        try:
            async with engine.connect() as connection:
                return await connection.run_sync(ratings)
        finally:
            await engine.dispose()

    found = await read()
    assert found is not None
    assert found["pk"] == ["task_id"]
    assert set(found["checks"]) == {
        "ck_task_ratings_difficulty",
        "ck_task_ratings_usefulness",
        "ck_task_ratings_comment_length",
        "ck_task_ratings_not_empty",
    }
    assert "2000" in found["checks"]["ck_task_ratings_comment_length"]
    assert found["foreign_keys"] == {
        "fk_task_ratings_task_id_tasks": ("tasks", "CASCADE"),
        "fk_task_ratings_task_version_id_task_versions": ("task_versions", "CASCADE"),
    }

    await run_alembic(migrated_database, command.downgrade, RATINGS_REVISION + "-1")
    assert await read() is None
    await run_alembic(migrated_database, command.upgrade, "head")
    assert await read() is not None


@pytest.mark.db
async def test_concept_reviews_check_boxes_and_come_and_go(migrated_database: str) -> None:
    def reviews(connection: Connection) -> dict[str, Any] | None:
        inspector = inspect(connection)
        if "concept_reviews" not in inspector.get_table_names():
            return None
        return {
            "columns": {c["name"]: c for c in inspector.get_columns("concept_reviews")},
            "checks": {
                check["name"]: check["sqltext"]
                for check in inspector.get_check_constraints("concept_reviews")
            },
            "pk": inspector.get_pk_constraint("concept_reviews")["constrained_columns"],
            "foreign_keys": {
                fk["name"]: (fk["referred_table"], fk["options"].get("ondelete"))
                for fk in inspector.get_foreign_keys("concept_reviews")
            },
            "indexes": {
                ix["name"]: ix["column_names"] for ix in inspector.get_indexes("concept_reviews")
            },
        }

    async def read() -> dict[str, Any] | None:
        engine = create_async_engine(migrated_database, poolclass=NullPool)
        try:
            async with engine.connect() as connection:
                return await connection.run_sync(reviews)
        finally:
            await engine.dispose()

    async def execute(statement: str) -> None:
        engine = create_async_engine(migrated_database, poolclass=NullPool)
        try:
            async with engine.begin() as connection:
                await connection.execute(text(statement))
        finally:
            await engine.dispose()

    found = await read()
    assert found is not None
    assert found["pk"] == ["course_id", "concept"]
    assert isinstance(found["columns"]["due_on"]["type"], DATE)
    assert found["columns"]["due_on"]["nullable"] is False
    assert set(found["checks"]) == {"ck_concept_reviews_box", "ck_concept_reviews_counters"}
    assert found["foreign_keys"] == {
        "fk_concept_reviews_course_id_courses": ("courses", "CASCADE"),
    }
    assert found["indexes"] == {"ix_concept_reviews_due_on": ["due_on"]}

    await execute("INSERT INTO courses (slug, title, std) VALUES ('c', 'C', 'c99')")
    await execute(
        "INSERT INTO concept_reviews (course_id, concept, box, due_on)"
        " SELECT id, 'loops', 5, DATE '2026-12-06' FROM courses"
    )
    for box in (0, 6):
        with pytest.raises(IntegrityError):
            await execute(
                "INSERT INTO concept_reviews (course_id, concept, box, due_on)"
                f" SELECT id, 'box-{box}', {box}, DATE '2026-12-06' FROM courses"
            )

    await run_alembic(migrated_database, command.downgrade, "-1")
    assert await read() is None
    await run_alembic(migrated_database, command.upgrade, "head")
    assert await read() is not None


@pytest.mark.db
async def test_models_match_the_migrated_schema(migrated_database: str) -> None:
    # Raises AutogenerateDiffsDetected if `alembic revision --autogenerate` would emit anything.
    await run_alembic(migrated_database, command.check)
