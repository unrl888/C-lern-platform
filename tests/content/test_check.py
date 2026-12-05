"""`import_course` paths that never touch a database."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from clern.content import (
    CODE_UNSTORABLE_TEXT,
    SelectionError,
    TaskOutcome,
    TaskResult,
    import_course,
)
from clern.judge.result import TaskValidation
from clern.tasks import CodeTaskBase, PredictTask, load_course

if TYPE_CHECKING:
    from conftest import FakeJudge, Tree

pytestmark = pytest.mark.asyncio(loop_scope="session")

AVERAGE = "input-output/average"


async def test_check_only_needs_no_database(fake_judge: FakeJudge, tree: Tree) -> None:
    seen: list[TaskResult] = []
    report = await import_course(None, fake_judge, tree.root, check_only=True, on_task=seen.append)

    course = load_course(tree.root)
    assert report.ok
    assert report.check_only
    assert list(report.tasks) == seen  # reported as they happen, in course order
    assert [(r.name, r.outcome, r.version) for r in report.tasks] == [
        (f"{lesson.id}/{task.id}", TaskOutcome.VALID, None) for lesson, task in course.tasks()
    ]
    assert fake_judge.calls == [
        f"{lesson.id}/{task.id}"
        for lesson, task in course.tasks()
        if isinstance(task, CodeTaskBase | PredictTask)
    ]
    assert report.counts() == {"valid": 12}


async def test_check_only_reports_every_kind_of_failure(fake_judge: FakeJudge, tree: Tree) -> None:
    fake_judge.fail(AVERAGE, ("starter_passes", "template.c passes"), ("duplicate_test", "x"))
    fake_judge.script["functions/binary"] = OSError("docker is not running")
    tree.append(tree.task_file("functions/recursive-sum", "statement.md"), "\x00")

    report = await import_course(None, fake_judge, tree.root, check_only=True)

    failed = {result.name: result for result in report.failed}
    assert set(failed) == {AVERAGE, "functions/binary", "functions/recursive-sum"}
    assert [p.code for p in failed[AVERAGE].problems] == ["starter_passes", "duplicate_test"]
    assert failed["functions/binary"].problems[0].detail == "OSError: docker is not running"
    assert failed["functions/recursive-sum"].problems[0].code == CODE_UNSTORABLE_TEXT
    assert report.counts() == {"valid": 9, "failed": 3}


async def test_a_judge_that_returns_no_reference_fails_the_task(
    fake_judge: FakeJudge, tree: Tree
) -> None:
    fake_judge.script[AVERAGE] = TaskValidation()  # no problems, but no reference either
    report = await import_course(None, fake_judge, tree.root, check_only=True)
    (result,) = report.failed
    assert result.name == AVERAGE
    assert [p.code for p in result.problems] == ["invalid_reference"]


async def test_content_that_does_not_load_reports_every_problem(
    fake_judge: FakeJudge, tree: Tree
) -> None:
    tree.path(tree.task_file(AVERAGE, "statement.md")).unlink()
    tree.replace(tree.task_file("functions/binary", "task.yaml"), "difficulty: 3", "difficulty: 9")

    report = await import_course(None, fake_judge, tree.root, check_only=True)

    assert not report.loaded
    assert not report.ok
    assert report.course is None
    assert report.tasks == ()
    assert fake_judge.calls == []
    paths = {problem.path for problem in report.content_problems}
    assert paths == {
        tree.path(tree.task_file(AVERAGE, "statement.md")),
        tree.path(tree.task_file("functions/binary", "task.yaml")),
    }


async def test_a_database_is_required_unless_check_only(fake_judge: FakeJudge, tree: Tree) -> None:
    with pytest.raises(ValueError, match="session factory"):
        await import_course(None, fake_judge, tree.root)


async def test_only_checks_the_selected_lessons_and_tasks(
    fake_judge: FakeJudge, tree: Tree
) -> None:
    seen: list[TaskResult] = []
    report = await import_course(
        None,
        fake_judge,
        tree.root,
        check_only=True,
        on_task=seen.append,
        only=["02-conditions-and-loops", "functions/binary", "03-functions/04-binary"],
    )

    assert report.ok
    assert report.only == ("02-conditions-and-loops", "functions/binary", "03-functions/04-binary")
    assert [result.name for result in seen] == [
        "conditions-and-loops/true-conditions",
        "conditions-and-loops/sum-to-n",
        "conditions-and-loops/countdown",
        "conditions-and-loops/sum-and-max",
        "functions/binary",
    ]
    assert list(report.tasks) == seen
    assert fake_judge.calls == [
        "conditions-and-loops/sum-to-n",
        "conditions-and-loops/countdown",
        "conditions-and-loops/sum-and-max",
        "functions/binary",
    ]


async def test_only_still_loads_the_whole_course(fake_judge: FakeJudge, tree: Tree) -> None:
    tree.path(tree.task_file(AVERAGE, "statement.md")).unlink()
    report = await import_course(
        None, fake_judge, tree.root, check_only=True, only=["03-functions"]
    )
    assert not report.loaded
    assert fake_judge.calls == []


async def test_only_with_unknown_names_names_what_exists(fake_judge: FakeJudge, tree: Tree) -> None:
    with pytest.raises(SelectionError) as caught:
        await import_course(
            None,
            fake_judge,
            tree.root,
            check_only=True,
            only=["04-arrays", "functions/missing", "01-input-output", "x/y/z"],
        )
    assert caught.value.problems == (
        "no lesson '04-arrays' in the course;"
        " its lessons: 01-input-output, 02-conditions-and-loops, 03-functions",
        "no task 'missing' in lesson 03-functions;"
        " its tasks: 01-function-terms, 02-recursive-sum, 03-digit-sum, 04-binary",
        "no lesson 'x' in the course;"
        " its lessons: 01-input-output, 02-conditions-and-loops, 03-functions",
    )
    assert fake_judge.calls == []


async def test_only_is_for_checks(fake_judge: FakeJudge, tree: Tree) -> None:
    with pytest.raises(ValueError, match="check_only"):
        await import_course(None, fake_judge, tree.root, only=["03-functions"])
