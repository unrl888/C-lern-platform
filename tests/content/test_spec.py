"""The content hash and the stored spec: no database needed."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from clern.content.spec import (
    HASH_FORMAT,
    content_hash,
    format_location,
    task_spec,
    unstorable_reason,
    unstorable_strings,
)
from clern.tasks import Course, ShortTask, load_course
from clern.tasks.models import ProgramTask

if TYPE_CHECKING:
    from conftest import Tree

QUESTION_TASKS = frozenset(
    {
        "input-output/format-specifier",
        "conditions-and-loops/true-conditions",
        "functions/function-terms",
        "functions/recursive-sum",
    }
)
CODE_TASKS = frozenset(
    {
        "input-output/seconds-to-time",
        "input-output/average",
        "conditions-and-loops/sum-to-n",
        "conditions-and-loops/countdown",
        "conditions-and-loops/sum-and-max",
        "functions/digit-sum",
        "functions/binary",
    }
)
PREDICT_TASKS = frozenset({"input-output/integer-division"})
ALL_TASKS = QUESTION_TASKS | CODE_TASKS | PREDICT_TASKS

HASH_SCRIPT = """
import json, sys
from clern.content.spec import content_hash
from clern.tasks import load_course
course = load_course(sys.argv[1])
print(json.dumps({f"{l.id}/{t.id}": content_hash(course, t) for l, t in course.tasks()}))
"""


def hashes(root: Path) -> dict[str, str]:
    course = load_course(root)
    return {f"{lesson.id}/{task.id}": content_hash(course, task) for lesson, task in course.tasks()}


def test_demo_has_the_expected_tasks(tree: Tree) -> None:
    assert set(hashes(tree.root)) == ALL_TASKS


def test_stable_across_runs_paths_and_processes(tree: Tree, tmp_path: Path) -> None:
    first = hashes(tree.root)
    assert hashes(tree.root) == first

    elsewhere = tmp_path / "somewhere" / "else"
    shutil.copytree(tree.root, elsewhere)
    assert hashes(elsewhere) == first

    # Another interpreter with another string-hash seed: no dependence on set or dict order.
    output = subprocess.run(
        [sys.executable, "-c", HASH_SCRIPT, str(elsewhere)],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONHASHSEED": "12345"},
    ).stdout
    assert json.loads(output) == first


def test_pinned_value() -> None:
    """The hash of a fixed task. If this fails, every task in every database gets a new
    version on its next import: make sure that is intended (and bump HASH_FORMAT if the
    hashing itself changed)."""
    task = ShortTask.model_validate(
        {
            "id": "answer",
            "title": "Ответ",
            "difficulty": 1,
            "concepts": ["output"],
            "statement": "Сколько будет 2 + 2?\n",
            "accept": ["4"],
        }
    )
    course = Course(id="c", title="C")
    assert HASH_FORMAT == 1
    assert content_hash(course, task) == (
        "0e3038375358e5879f049bd98f3227026d107d3431a9b032244480d22ef6024c"
    )


Edit = Callable[["Tree"], None]


def appending(name: str, file: str, text: str) -> tuple[str, Edit]:
    return name, lambda tree: tree.append(tree.task_file(name, file), text)


def replacing(name: str, file: str, old: str, new: str) -> tuple[str, Edit]:
    return name, lambda tree: tree.replace(tree.task_file(name, file), old, new)


AVERAGE = "input-output/average"
BINARY = "functions/binary"
SECONDS = "input-output/seconds-to-time"

TASK_EDITS: dict[str, tuple[str, Edit]] = {
    "statement": appending(AVERAGE, "statement.md", "\nЕщё.\n"),
    "test input": replacing(AVERAGE, "task.yaml", '"2 2 2\\n"', '"3 3 3\\n"'),
    "test visibility": replacing(
        AVERAGE, "task.yaml", '"-5 0 6\\n"', '"-5 0 6\\n"\n    visible: true'
    ),
    "test input file": appending("conditions-and-loops/sum-and-max", "tests/thousand.in", "\n"),
    "hint": replacing(AVERAGE, "task.yaml", "Если поделить", "Если разделить"),
    "checker": replacing(AVERAGE, "task.yaml", "eps: 0.001", "eps: 0.01"),
    "difficulty": replacing(AVERAGE, "task.yaml", "difficulty: 2", "difficulty: 3"),
    "wrong solution": appending(AVERAGE, "wrong/integer-division.c", "/* end */\n"),
    "rule": replacing(BINARY, "task.yaml", "forbid: [loop]", "forbid: [loop, goto]"),
    "own limits": appending(BINARY, "task.yaml", "limits:\n  memory_mb: 128\n"),
    "solution": appending(BINARY, "solution.c", "/* end */\n"),
    "harness": appending("functions/digit-sum", "harness.c", "/* end */\n"),
    "template": appending(SECONDS, "template.c", "/* end */\n"),
    "blank": replacing(SECONDS, "task.yaml", '"% 60"', '"%60"'),
    "predict program": appending("input-output/integer-division", "code.c", "/* end */\n"),
    "choice explanation": replacing(
        "input-output/format-specifier", "task.yaml", "печатает один символ", "печатает символ"
    ),
    "accepted answer": replacing(
        "functions/recursive-sum", "task.yaml", 'accept: ["10"]', 'accept: ["10", "десять"]'
    ),
}


@pytest.mark.parametrize("what", sorted(TASK_EDITS))
def test_sensitive_to_every_part_of_a_task(tree: Tree, what: str) -> None:
    name, edit = TASK_EDITS[what]
    before = hashes(tree.root)
    edit(tree)
    after = hashes(tree.root)
    changed = {task for task in before if before[task] != after[task]}
    assert changed == {name}


COURSE_EDITS: dict[str, tuple[frozenset[str], Callable[[str], str]]] = {
    # std changes how every sandbox-backed task is compiled; questions do not care.
    "std": (CODE_TASKS | PREDICT_TASKS, lambda text: text.replace("std: c99", "std: c11")),
    # The course's limits are folded into the code tasks (predict tasks have none).
    "limits": (CODE_TASKS, lambda text: text.replace("cpu_time_ms: 1000", "cpu_time_ms: 2000")),
    # The course's checker is folded into code and predict tasks that have none of their own.
    "checker": (
        (CODE_TASKS | PREDICT_TASKS) - {AVERAGE, "conditions-and-loops/sum-and-max"},
        lambda text: text.replace("checker: lines", "checker: exact"),
    ),
    # Course texts are not part of any task.
    "title": (frozenset(), lambda text: text.replace("Демо-курс", "Курс")),
}


@pytest.mark.parametrize("what", sorted(COURSE_EDITS))
def test_course_settings_that_reach_the_tasks(tree: Tree, what: str) -> None:
    expected, edit = COURSE_EDITS[what]
    before = hashes(tree.root)
    tree.write("course.yaml", edit(tree.read("course.yaml")))
    after = hashes(tree.root)
    assert {task for task in before if before[task] != after[task]} == expected


def test_insensitive_to_yaml_layout_and_lesson_texts(tree: Tree) -> None:
    before = hashes(tree.root)
    task_yaml = tree.task_file(AVERAGE, "task.yaml")
    tree.write(task_yaml, "# a comment\n" + tree.read(task_yaml).replace("difficulty: 2\n", ""))
    tree.append(task_yaml, "difficulty: 2  # moved\n")
    tree.replace("lessons/01-input-output/lesson.yaml", "printf и scanf", "Функции printf и scanf")
    # Introducing more does not change what is stored or how submissions are judged.
    tree.replace(
        "lessons/01-input-output/lesson.yaml",
        "functions: [printf, scanf]",
        "functions: [printf, scanf, puts]",
    )
    assert hashes(tree.root) == before


def test_spec_is_the_model_without_source_dir(tree: Tree) -> None:
    course = load_course(tree.root)
    for _, task in course.tasks():
        spec = task_spec(task)
        assert "source_dir" not in spec
        assert spec["type"] == task.type
        assert str(tree.root) not in json.dumps(spec)
    task = next(t for _, t in course.tasks() if t.id == "sum-and-max")
    assert isinstance(task, ProgramTask)
    spec = task_spec(task)
    assert isinstance(spec["tests"][3]["input"], str)  # bytes are base64


def test_unstorable_text() -> None:
    assert unstorable_reason("fine\ttext ✓") is None
    nul = unstorable_reason("a\x00b")
    assert nul is not None
    assert "NUL" in nul
    surrogate = unstorable_reason("a\ud800b")
    assert surrogate is not None
    assert "surrogate" in surrogate

    value = {"ok": ["x", 1, None], "tests": [{"stdin": "x"}, {"stdin": "\x00"}], "bad\x00": 1}
    found = list(unstorable_strings(value))
    assert [location for location, _ in found] == [("tests", 1, "stdin"), ("bad\x00",)]
    assert found[1][1].startswith("key ")
    assert format_location(("tests", 1, "stdin")) == "tests[1].stdin"
    assert format_location(("hints", 0)) == "hints[0]"
