"""`python -m clern.content import`: output and exit codes, with the judge and database injected."""

from __future__ import annotations

import io
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from clern.content.__main__ import STATUS_WIDTH, main, run
from clern.tasks import load_course

if TYPE_CHECKING:
    from conftest import FakeJudge, Tree

AVERAGE = "input-output/average"
FORMAT = "input-output/format-specifier"


async def run_cli(
    argv: list[str],
    judge: FakeJudge,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = await run(argv, judge=judge, session_factory=session_factory, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def lines(statuses: dict[str, str], tree: Tree) -> str:
    """Task lines in course order; `statuses` maps a task to its status, `*` all others."""
    names = [f"{lesson.id}/{task.id}" for lesson, task in load_course(tree.root).tasks()]
    return "".join(
        f"{statuses.get(name, statuses['*']):<{STATUS_WIDTH}} {name}\n" for name in names
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_check(fake_judge: FakeJudge, tree: Tree) -> None:
    code, out, err = await run_cli(["import", str(tree.root), "--check"], fake_judge)

    assert (code, err) == (0, "")
    assert out == (
        lines({"*": "valid"}, tree) + "\ndemo: 12 valid; check only, nothing was written\n"
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_check_with_a_failed_task(fake_judge: FakeJudge, tree: Tree) -> None:
    fake_judge.fail(
        AVERAGE,
        ("wrong_solution_passed", "wrong/integer-division.c passes:\ntests[0]: OK"),
        ("starter_passes", "template.c passes"),
    )
    code, out, _ = await run_cli(["import", str(tree.root), "--check"], fake_judge)

    task_dir = tree.task_dir(AVERAGE)
    assert code == 1
    assert out == (
        lines({AVERAGE: "FAILED", "*": "valid"}, tree) + "\ninput-output/average (program):\n"
        f"  - {task_dir}: wrong_solution_passed: wrong/integer-division.c passes:\n"
        "      tests[0]: OK\n"
        f"  - {task_dir}: starter_passes: template.c passes\n"
        "\ndemo: 11 valid, 1 failed; check only, nothing was written\n"
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_content_that_does_not_load(fake_judge: FakeJudge, tree: Tree) -> None:
    statement = tree.path(tree.task_file(AVERAGE, "statement.md"))
    statement.unlink()
    code, out, _ = await run_cli(["import", str(tree.root), "--check"], fake_judge)

    assert code == 2
    assert out == (
        "the course does not load (1 problem):\n"
        f"  {statement}: missing file\n"
        "nothing was imported\n"
    )
    assert fake_judge.calls == []


@pytest.mark.asyncio(loop_scope="session")
async def test_an_unreachable_database(fake_judge: FakeJudge, tree: Tree) -> None:
    engine = create_async_engine(
        "postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none",
        poolclass=NullPool,
        connect_args={"timeout": 3},
    )
    try:
        code, out, err = await run_cli(
            ["import", str(tree.root)], fake_judge, async_sessionmaker(engine)
        )
    finally:
        await engine.dispose()
    assert code == 2
    assert out == ""
    assert err.startswith("error: the database failed: ")
    assert fake_judge.calls == []


@pytest.mark.asyncio(loop_scope="session")
async def test_check_and_force_exclude_each_other(fake_judge: FakeJudge, tree: Tree) -> None:
    with pytest.raises(SystemExit) as caught:
        await run_cli(["import", str(tree.root), "--check", "--force"], fake_judge)
    assert caught.value.code == 2


@pytest.mark.asyncio(loop_scope="session")
async def test_check_only_one_lesson(fake_judge: FakeJudge, tree: Tree) -> None:
    code, out, err = await run_cli(
        ["import", str(tree.root), "--check", "--only", "02-conditions-and-loops"], fake_judge
    )

    assert (code, err) == (0, "")
    names = [
        f"{lesson.id}/{task.id}"
        for lesson, task in load_course(tree.root).tasks()
        if lesson.id == "conditions-and-loops"
    ]
    assert out == (
        "".join(f"{'valid':<{STATUS_WIDTH}} {name}\n" for name in names)
        + "\ndemo: 4 valid; check only, nothing was written; only 02-conditions-and-loops\n"
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_check_only_tasks_by_id(fake_judge: FakeJudge, tree: Tree) -> None:
    argv = ["import", str(tree.root), "--check", "--only", AVERAGE, "--only", FORMAT]
    code, out, _ = await run_cli(argv, fake_judge)

    assert code == 0
    assert out == (
        f"{'valid':<{STATUS_WIDTH}} {FORMAT}\n{'valid':<{STATUS_WIDTH}} {AVERAGE}\n"
        f"\ndemo: 2 valid; check only, nothing was written; only {AVERAGE}, {FORMAT}\n"
    )
    assert fake_judge.calls == [AVERAGE]


@pytest.mark.asyncio(loop_scope="session")
async def test_only_with_an_unknown_name(fake_judge: FakeJudge, tree: Tree) -> None:
    code, out, err = await run_cli(
        ["import", str(tree.root), "--check", "--only", "04-arrays"], fake_judge
    )

    assert (code, out) == (2, "")
    assert err == (
        "error: --only: no lesson '04-arrays' in the course;"
        " its lessons: 01-input-output, 02-conditions-and-loops, 03-functions\n"
    )
    assert fake_judge.calls == []


@pytest.mark.asyncio(loop_scope="session")
async def test_only_needs_check(
    fake_judge: FakeJudge, tree: Tree, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        await run_cli(["import", str(tree.root), "--only", "03-functions"], fake_judge)
    assert caught.value.code == 2
    assert "--only works with --check only" in capsys.readouterr().err
    assert fake_judge.calls == []


def test_main_builds_the_real_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # The content fails to load before the real judge or the database is used.
    assert main(["import", str(tmp_path / "missing"), "--check"]) == 2
    assert "course directory does not exist" in capsys.readouterr().out


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_import_lifecycle(
    session_factory: async_sessionmaker[AsyncSession],
    fake_judge: FakeJudge,
    tree: Tree,
    tmp_path: Path,
) -> None:
    argv = ["import", str(tree.root)]

    code, out, err = await run_cli(argv, fake_judge, session_factory)
    assert (code, err) == (0, "")
    assert out == (
        lines({"*": "new v1"}, tree)
        + "\ndemo: 12 new; lessons: 3 added (input-output, conditions-and-loops, functions)\n"
    )

    code, out, _ = await run_cli(argv, fake_judge, session_factory)
    assert code == 0
    assert out == lines({"*": "unchanged"}, tree) + "\ndemo: 12 unchanged\n"

    # A change that fails validation: the old version stays current.
    statement = tree.task_file(AVERAGE, "statement.md")
    original = tree.read(statement)
    tree.append(statement, "\nУточнение.\n")
    fake_judge.fail(AVERAGE, ("wrong_solution_passed", "wrong/integer-division.c passes"))
    code, out, _ = await run_cli(argv, fake_judge, session_factory)
    assert code == 1
    assert out == (
        lines({AVERAGE: "FAILED", "*": "unchanged"}, tree).replace(
            f"{AVERAGE}\n", f"{AVERAGE} (v1 stays current)\n"
        )
        + "\ninput-output/average (program):\n"
        f"  - {tree.task_dir(AVERAGE)}: wrong_solution_passed: wrong/integer-division.c passes\n"
        "\ndemo: 11 unchanged, 1 failed\n"
    )

    fake_judge.script.clear()
    code, out, _ = await run_cli(argv, fake_judge, session_factory)
    assert code == 0
    assert out == (
        lines({AVERAGE: "updated v2", "*": "unchanged"}, tree) + "\ndemo: 1 updated, 11 unchanged\n"
    )

    tree.write(statement, original)
    code, out, _ = await run_cli(argv, fake_judge, session_factory)
    assert out == (
        lines({AVERAGE: "reverted to v1", "*": "unchanged"}, tree)
        + "\ndemo: 1 reverted, 11 unchanged\n"
    )

    task_dir = tree.task_dir(FORMAT)
    shutil.move(task_dir, tmp_path / "stash")
    code, out, _ = await run_cli(argv, fake_judge, session_factory)
    assert code == 0
    assert out == (
        lines({"*": "unchanged"}, tree)
        + f"{'archived':<{STATUS_WIDTH}} {FORMAT}\n"
        + "\ndemo: 11 unchanged, 1 archived\n"
    )

    shutil.move(tmp_path / "stash", task_dir)
    code, out, _ = await run_cli(argv, fake_judge, session_factory)
    assert code == 0
    assert f"{'unchanged':<{STATUS_WIDTH}} {FORMAT} (restored from the archive)\n" in out

    code, out, _ = await run_cli([*argv, "--force"], fake_judge, session_factory)
    assert code == 0
    assert out.count("refreshed v1") == 8
    assert out.endswith("\ndemo: 4 unchanged, 8 refreshed\n")
