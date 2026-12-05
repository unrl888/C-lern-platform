"""`python -m clern.content feedback`: how the learner did and rated the tasks of a course,
as a table and as JSON, read from the database; the course named by directory or id."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from clern import services
from clern.content.__main__ import run
from clern.content.feedback import course_id, duration, lesson_ids, squeeze, terminal_safe
from clern.judge.questions import ChoiceAnswer, ShortAnswer
from clern.services import CodeInput, RatingInput, RunInput
from clern.tasks import load_course

if TYPE_CHECKING:
    from conftest import FakeJudge, Tree

Factory = async_sessionmaker[AsyncSession]

AVERAGE = "input-output/average"
FORMAT = "input-output/format-specifier"
RECURSIVE_SUM = "functions/recursive-sum"
ESCAPE = "\x1b[31m"
BIDI = "‮"


async def run_cli(
    argv: list[str], judge: FakeJudge, session_factory: Factory | None = None
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = await run(argv, judge=judge, session_factory=session_factory, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------------------
# Without a database
# --------------------------------------------------------------------------------------


def test_squeeze_and_duration() -> None:
    assert squeeze(["WA", "WA", "WA", "CE", "OK"]) == "WA*3 CE OK"
    assert squeeze([]) == "-"
    assert [duration(m) for m in (None, 0.4, 12.4, 125, 3 * 24 * 60)] == [
        "-",
        "<1m",
        "12m",
        "2h05m",
        "3d",
    ]


def test_terminal_safe() -> None:
    assert terminal_safe(f"ok {ESCAPE}red{BIDI} ё") == "ok \\u001b[31mred\\u202e ё"


def test_the_course_by_directory_or_id(tmp_path: Path) -> None:
    named = tmp_path / "c-basics"
    named.mkdir()
    assert course_id(str(named)) == ("c-basics", named)
    (named / "course.yaml").write_text("id: c99-basics\ntitle: x\n", encoding="utf-8")
    assert course_id(str(named))[0] == "c99-basics"
    # A broken course.yaml still names the course by its directory.
    (named / "course.yaml").write_text("id: [\n", encoding="utf-8")
    assert course_id(str(named))[0] == "c-basics"
    assert course_id("c-basics-not-a-directory") == ("c-basics-not-a-directory", None)


def test_a_lesson_by_directory_or_id(tmp_path: Path) -> None:
    assert lesson_ids("arrays", None) == {"arrays"}
    assert lesson_ids("04-arrays", None) == {"04-arrays", "arrays"}
    lesson = tmp_path / "lessons" / "04-arrays"
    lesson.mkdir(parents=True)
    (lesson / "lesson.yaml").write_text("id: arrays-1d\ntitle: x\n", encoding="utf-8")
    assert lesson_ids("04-arrays", tmp_path) == {"04-arrays", "arrays", "arrays-1d"}


@pytest.mark.asyncio(loop_scope="session")
async def test_an_unreachable_database(fake_judge: FakeJudge, tree: Tree) -> None:
    engine = create_async_engine(
        "postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none",
        poolclass=NullPool,
        connect_args={"timeout": 3},
    )
    try:
        code, out, err = await run_cli(
            ["feedback", str(tree.root)], fake_judge, async_sessionmaker(engine)
        )
    finally:
        await engine.dispose()
    assert (code, out) == (2, "")
    first, second = err.splitlines()
    assert first.startswith("error: the database failed: ")
    assert second == "no feedback: is the database running and migrated? (make db-up migrate)"
    assert fake_judge.calls == []


# --------------------------------------------------------------------------------------
# On the database
# --------------------------------------------------------------------------------------


async def learn(factory: Factory, tasks: dict[str, int]) -> None:
    """What a learner did: answers, a rating with a hostile comment, hints, a look at the
    solution, a queued submission and a run."""

    async def call(action: Any, *args: Any, **kwargs: Any) -> Any:
        async with factory() as session:
            return await action(session, *args, **kwargs)

    await call(services.open_task, tasks[RECURSIVE_SUM])
    await call(services.answer, tasks[RECURSIVE_SUM], ShortAnswer(text="9"))
    await call(services.answer, tasks[RECURSIVE_SUM], ShortAnswer(text="10"))
    comment = f"Слишком просто.\nВторая строка {ESCAPE}{BIDI}"
    await call(
        services.rate_task,
        tasks[RECURSIVE_SUM],
        RatingInput(difficulty="easy", usefulness="low", comment=comment),
    )
    await call(services.answer, tasks[FORMAT], ChoiceAnswer(option=0))
    await call(services.rate_task, tasks[FORMAT], RatingInput(usefulness="low"))
    await call(services.reveal_hint, tasks[AVERAGE])
    await call(services.reveal_solution, tasks[AVERAGE])
    await call(services.rate_task, tasks[AVERAGE], RatingInput(difficulty="hard"))
    source = "int main(void) { return 0; }\n"
    await call(services.submit, tasks[AVERAGE], CodeInput(source=source), queue_limit=10)
    await call(services.run_custom, tasks[AVERAGE], RunInput(source=source), queue_limit=10)


async def imported(factory: Factory, judge: FakeJudge, tree: Tree) -> dict[str, int]:
    code, _, err = await run_cli(["import", str(tree.root)], judge, factory)
    assert (code, err) == (0, "")
    async with factory() as session:
        outline = await services.course_outline(
            session, (await services.list_courses(session))[0].id
        )
    return {
        f"{lesson.slug}/{task.slug}": task.id for lesson in outline.lessons for task in lesson.tasks
    }


def by_name(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        f"{lesson['id']}/{task['id']}": task
        for lesson in report["lessons"]
        for task in lesson["tasks"]
    }


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_feedback_as_json(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    await learn(session_factory, await imported(session_factory, fake_judge, tree))

    argv = ["feedback", str(tree.root), "--json"]
    code, out, err = await run_cli(argv, fake_judge, session_factory)
    assert (code, err) == (0, "")
    assert ESCAPE not in out
    assert BIDI not in out
    assert "\\u001b" in out
    assert "\\u202e" in out
    report = json.loads(out)
    assert (report["id"], report["title"]) == ("demo", load_course(tree.root).title)
    assert [lesson["id"] for lesson in report["lessons"]] == [
        "input-output",
        "conditions-and-loops",
        "functions",
    ]
    tasks = by_name(report)
    assert len(tasks) == 12

    recursive = tasks[RECURSIVE_SUM]
    assert (recursive["type"], recursive["difficulty"], recursive["version"]) == ("short", 2, 1)
    assert recursive["opened"] is True
    assert (recursive["attempts"], recursive["solved"], recursive["solved_attempt"]) == (2, True, 2)
    assert recursive["verdicts"] == ["WA", "OK"]
    assert recursive["minutes_to_solve"] is not None
    assert recursive["solution_viewed"] is False
    rating = recursive["rating"]
    assert (rating["difficulty"], rating["usefulness"], rating["version"]) == ("easy", "low", 1)
    assert rating["comment"] == f"Слишком просто.\nВторая строка {ESCAPE}{BIDI}"

    average = tasks[AVERAGE]
    assert (average["attempts"], average["solved"], average["verdicts"]) == (1, False, ["queued"])
    assert (average["runs"], average["hints_revealed"], average["hints_total"]) == (1, 1, 2)
    assert (average["solution_viewed"], average["solution_before_solving"]) == (True, True)
    assert average["opened"] is False  # worked on through the API without opening the page
    assert average["minutes_to_solve"] is None

    untouched = tasks["conditions-and-loops/countdown"]
    assert (untouched["attempts"], untouched["verdicts"], untouched["rating"]) == (0, [], None)

    first, _, functions = report["lessons"]
    assert (first["tasks_total"], first["solved"], first["required"]) == (4, 1, 4)
    assert first["closed"] is False
    assert first["felt_difficulty"] == {"easy": 0, "normal": 0, "hard": 1}
    assert first["felt_usefulness"] == {"low": 1, "normal": 0, "high": 0}
    assert (first["comments"], functions["comments"]) == (0, 1)


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_feedback_as_a_table(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    await learn(session_factory, await imported(session_factory, fake_judge, tree))

    code, out, err = await run_cli(["feedback", str(tree.root)], fake_judge, session_factory)
    assert (code, err) == (0, "")
    assert ESCAPE not in out
    assert BIDI not in out
    lines = out.splitlines()
    assert lines[0] == f"demo: {load_course(tree.root).title}"
    assert lines[1] == "3 lesson(s), 12 task(s), 3 rated"
    assert "1. input-output: " in out
    summary = "   solved 1/4 (open, 4 needed to close); felt: hard 1; useful: low 1; comments: 0"
    assert summary in lines
    header = next(line for line in lines if line.lstrip().startswith("#  task"))
    assert header.split() == [
        "#",
        "task",
        "type",
        "diff",
        "solved",
        "att",
        "verdicts",
        "hints",
        "sol",
        "time",
        "felt",
        "useful",
    ]
    (recursive,) = [line for line in lines if " recursive-sum " in line]
    cells = recursive.split()
    assert cells[:7] == ["2", "recursive-sum", "short", "2", "#2", "2", "WA"]
    assert cells[-2:] == ["easy", "low"]
    (average,) = [line for line in lines if " average " in line]
    assert average.split()[4:9] == ["no", "1", "queued", "1/2", "before"]
    assert "      comment: Слишком просто." in lines
    assert "               Вторая строка \\u001b[31m\\u202e" in lines


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_one_lesson_by_directory_id_or_number(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    await imported(session_factory, fake_judge, tree)
    for course, lesson in (
        (str(tree.root), "03-functions"),
        ("demo", "functions"),
        ("demo", "3"),
    ):
        code, out, err = await run_cli(
            ["feedback", course, "--lesson", lesson, "--json"], fake_judge, session_factory
        )
        assert (code, err) == (0, ""), (course, lesson)
        assert [item["id"] for item in json.loads(out)["lessons"]] == ["functions"]


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_what_is_not_there(
    session_factory: Factory, fake_judge: FakeJudge, tree: Tree
) -> None:
    code, out, err = await run_cli(["feedback", str(tree.root)], fake_judge, session_factory)
    assert (code, out) == (2, "")
    assert err == (
        "error: course 'demo' is not in the database: it was never imported"
        " (uv run python -m clern.content import COURSE_DIR)\n"
    )

    await imported(session_factory, fake_judge, tree)
    code, out, err = await run_cli(
        ["feedback", "demo", "--lesson", "99-nothing"], fake_judge, session_factory
    )
    assert (code, out) == (2, "")
    assert err == (
        "error: course 'demo' has no lesson '99-nothing'"
        " (lessons: input-output, conditions-and-loops, functions)\n"
    )
