"""`load_task_version` and `course_for_judging` on rows built in memory: no database."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from clern.content import StoredTaskError, course_for_judging, load_task_version, task_spec
from clern.db import models as db
from clern.judge.result import PredictReference
from clern.tasks import CodeTaskBase, PredictTask, Task, load_course

if TYPE_CHECKING:
    from conftest import FakeJudge, Tree


def row(spec: Any, reference: dict[str, Any] | None = None) -> db.TaskVersion:
    return db.TaskVersion(
        task_id=7, version=2, content_hash="0" * 64, spec=spec, reference=reference
    )


def demo_task(tree: Tree, task_id: str) -> Task:
    return next(task for _, task in load_course(tree.root).tasks() if task.id == task_id)


def test_every_demo_task_loads_back(tree: Tree, fake_judge: FakeJudge) -> None:
    for _, task in load_course(tree.root).tasks():
        reference = None
        if isinstance(task, CodeTaskBase | PredictTask):
            reference = fake_judge.reference(task).model_dump(mode="json")
        stored = load_task_version(row(task_spec(task), reference))
        assert stored.task == task.model_copy(update={"source_dir": None})
        assert stored.task.source_dir is None
        if isinstance(task, CodeTaskBase | PredictTask):
            assert stored.reference == fake_judge.reference(task)
        else:
            assert stored.reference is None


def test_a_spec_that_no_longer_validates_names_the_task(tree: Tree) -> None:
    spec = task_spec(demo_task(tree, "format-specifier"))
    del spec["title"]
    spec["options"][0]["colour"] = "red"
    with pytest.raises(StoredTaskError) as caught:
        load_task_version(row(spec))
    message = str(caught.value)
    assert message.startswith(
        "task 'format-specifier' (id 7), version 2: stored spec does not validate: "
    )
    assert "choice.title: Field required" in message
    assert "choice.options.0.colour: Extra inputs are not permitted" in message
    assert (caught.value.slug, caught.value.task_id, caught.value.version) == (
        "format-specifier",
        7,
        2,
    )


@pytest.mark.parametrize("spec", [{"id": "gone", "type": "essay"}, [], "text"])
def test_an_unusable_spec(spec: Any) -> None:
    with pytest.raises(StoredTaskError, match=r"version 2: stored spec does not validate"):
        load_task_version(row(spec))


def test_a_code_task_needs_its_reference(tree: Tree, fake_judge: FakeJudge) -> None:
    task = demo_task(tree, "average")
    assert isinstance(task, CodeTaskBase)
    spec = task_spec(task)

    with pytest.raises(StoredTaskError, match="'program' task needs reference data"):
        load_task_version(row(spec))

    predict_shaped = PredictReference(expected=b"x").model_dump(mode="json")
    with pytest.raises(StoredTaskError, match="stored reference does not validate"):
        load_task_version(row(spec, predict_shaped))

    reference = fake_judge.reference(task).model_dump(mode="json")
    reference["expected"] = reference["expected"][:-1]
    with pytest.raises(StoredTaskError, match="4 expected outputs for 5 tests"):
        load_task_version(row(spec, reference))


def test_a_predict_task_needs_its_reference(tree: Tree) -> None:
    spec = task_spec(demo_task(tree, "integer-division"))
    with pytest.raises(StoredTaskError, match="'predict' task needs reference data"):
        load_task_version(row(spec))


def test_a_question_task_has_no_reference(tree: Tree) -> None:
    spec = task_spec(demo_task(tree, "recursive-sum"))
    with pytest.raises(StoredTaskError, match="'short' task has no reference data"):
        load_task_version(row(spec, {"expected": "eA=="}))


def test_course_for_judging() -> None:
    course = course_for_judging(db.Course(slug="demo", title="Демо", description=None, std="c11"))
    assert (course.id, course.title, course.std, course.lessons) == ("demo", "Демо", "c11", [])
    with pytest.raises(ValueError, match="course 'demo' does not validate: std"):
        course_for_judging(db.Course(slug="demo", title="Демо", description=None, std="c23"))
