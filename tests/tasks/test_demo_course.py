"""The demo course in examples/ is the reference for the format: it must stay valid."""

import shutil
import subprocess
from pathlib import Path

import pytest

from clern.judge.checkers import CheckerSpec
from clern.judge.gating import Allowed
from clern.tasks import (
    TASK_MODELS,
    CodeTaskBase,
    Course,
    FillTask,
    FunctionTask,
    PredictTask,
    ProgramTask,
    load_course,
)

DEMO = Path(__file__).resolve().parents[2] / "examples" / "demo"
COMPILE = ["cc", "-std=c99", "-Wall", "-Wextra", "-pedantic", "-Werror", "-fsyntax-only"]


@pytest.fixture(scope="module")
def course() -> Course:
    return load_course(DEMO)


def test_structure(course: Course) -> None:
    assert course.id == "demo"
    assert course.std == "c99"
    assert [lesson.id for lesson in course.lessons] == [
        "input-output",
        "conditions-and-loops",
        "functions",
    ]
    assert len(list(course.tasks())) == 12


def test_every_task_type_is_used(course: Course) -> None:
    assert {task.type for _, task in course.tasks()} == set(TASK_MODELS)


def test_rule_and_checker_variants(course: Course) -> None:
    tasks = {task.id: task for _, task in course.tasks()}

    binary = tasks["binary"]
    assert isinstance(binary, ProgramTask)
    assert binary.rules.require == ["recursion"]
    assert binary.rules.forbid == ["loop"]
    assert "recursion" in course.allowed_for("functions").items
    assert "recursion" not in course.allowed_for("conditions-and-loops").items

    sum_and_max = tasks["sum-and-max"]
    assert isinstance(sum_and_max, ProgramTask)
    assert sum_and_max.rules.max_count == {"loop": 1}
    assert sum_and_max.checker == CheckerSpec(type="tokens")
    assert len(sum_and_max.tests[-1].input) > 1000  # from tests/thousand.in

    average = tasks["average"]
    assert isinstance(average, ProgramTask)
    assert (average.checker.type, average.checker.eps) == ("float", 0.001)
    assert set(average.wrong) == {"integer-division.c"}

    digit_sum = tasks["digit-sum"]
    assert isinstance(digit_sum, FunctionTask)
    assert digit_sum.build_sources == ["harness.c"]
    assert "function:digit_sum" in digit_sum.effective_rules().require


def test_course_defaults_reach_the_tasks(course: Course) -> None:
    for _, task in course.tasks():
        if isinstance(task, CodeTaskBase):
            assert (task.limits.cpu_time_ms, task.limits.memory_mb) == (1000, 64)


def test_json_round_trip(course: Course) -> None:
    assert Course.model_validate_json(course.model_dump_json()) == course


def test_fill_reference_has_no_blanks(course: Course) -> None:
    fill = next(task for _, task in course.tasks() if isinstance(task, FillTask))
    assert "{{" not in fill.reference_source
    assert "total / 3600" in fill.reference_source


def test_allowed_grows_lesson_by_lesson(course: Course) -> None:
    first = course.allowed_for("input-output")
    assert first == Allowed.build(
        ["address_of", "op:%", "float_literal"], ["stdio.h"], ["printf", "scanf"], ["double"]
    )
    assert course.allowed_for("functions").items >= first.items | {"loop", "user_function"}


@pytest.mark.skipif(shutil.which("cc") is None, reason="no C compiler")
def test_reference_sources_compile(course: Course, tmp_path: Path) -> None:
    """Syntax check only: the demo is trusted code, and nothing is run here."""
    for _, task in course.tasks():
        if not isinstance(task, CodeTaskBase | PredictTask):
            continue
        directory = tmp_path / task.id
        directory.mkdir()
        for name, text in task.reference_files().items():
            (directory / name).write_text(text)
        result = subprocess.run(
            [*COMPILE, *task.build_sources],
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{task.id}: {result.stderr}"
