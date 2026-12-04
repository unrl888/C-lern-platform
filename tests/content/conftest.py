"""Fixtures for the content importer tests.

`FakeJudge` stands in for `SandboxJudge`: its `validate` answers from a per-task script
(a `TaskValidation` or an exception to raise) and otherwise returns made-up reference data.
The demo course is copied to `tmp_path` by `demo_dir`, so tests can edit it. Test modules
cannot import this file, so helpers are handed out as fixtures.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from clern.judge.result import (
    Efficiency,
    PredictReference,
    ReferenceData,
    TaskValidation,
    ValidationProblem,
)
from clern.sandbox.models import FunctionFacts, SourceFacts
from clern.tasks import Course, Lesson, PredictTask
from clern.tasks.models import CodeTask

DEMO = Path(__file__).resolve().parents[2] / "examples" / "demo"


def fake_reference(
    task: CodeTask | PredictTask, mark: str = ""
) -> ReferenceData | PredictReference:
    """Reference data that depends on the task and `mark` only."""
    if isinstance(task, PredictTask):
        return PredictReference(expected=f"{task.id} output{mark}\n".encode())
    return ReferenceData(
        expected=[f"{task.id} test {index}{mark}\n".encode() for index in range(len(task.tests))],
        efficiency=Efficiency(cpu_time_ms=1.25, max_rss_kb=1024, instructions=12345),
        facts=SourceFacts(
            constructs={"call": [5]},
            calls={"printf": [5]},
            includes=["stdio.h"],
            functions=[FunctionFacts(name="main", line=3, calls=["printf"])],
        ),
    )


@dataclass
class FakeJudge:
    """`validate` only; scripted per task by `"lesson/task"`."""

    script: dict[str, TaskValidation | BaseException] = field(default_factory=dict)
    mark: str = ""
    """Appended to the made-up expected outputs, to tell validation runs apart."""
    calls: list[str] = field(default_factory=list)

    def reference(self, task: CodeTask | PredictTask) -> ReferenceData | PredictReference:
        """What an unscripted `validate` returns for `task` right now."""
        return fake_reference(task, self.mark)

    def fail(self, name: str, *problems: tuple[str, str]) -> None:
        self.script[name] = TaskValidation(
            problems=[ValidationProblem(code=code, detail=detail) for code, detail in problems]
        )

    async def validate(
        self, course: Course, lesson: Lesson, task: CodeTask | PredictTask
    ) -> TaskValidation:
        name = f"{lesson.id}/{task.id}"
        self.calls.append(name)
        scripted = self.script.get(name)
        if isinstance(scripted, BaseException):
            raise scripted
        if scripted is not None:
            return scripted
        return TaskValidation(reference=fake_reference(task, self.mark))


@dataclass
class Tree:
    """A copy of the demo course that tests may edit."""

    root: Path

    def task_dir(self, name: str) -> Path:
        """`"lesson/task"` -> the task directory."""
        lesson_id, task_id = name.split("/")
        (lesson_dir,) = (self.root / "lessons").glob(f"*-{lesson_id}")
        (task_dir,) = (lesson_dir / "tasks").glob(f"[0-9]*-{task_id}")
        return task_dir

    def task_file(self, name: str, file: str) -> str:
        """A file of task `"lesson/task"`, relative to the course root."""
        return str((self.task_dir(name) / file).relative_to(self.root))

    def path(self, relative: str) -> Path:
        return self.root / relative

    def read(self, relative: str) -> str:
        return self.path(relative).read_bytes().decode()

    def write(self, relative: str, content: str | bytes) -> None:
        path = self.path(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())

    def replace(self, relative: str, old: str, new: str) -> None:
        text = self.read(relative)
        assert old in text, f"{old!r} not in {relative}"
        self.write(relative, text.replace(old, new, 1))

    def append(self, relative: str, text: str) -> None:
        self.write(relative, self.read(relative) + text)


@pytest.fixture
def fake_judge() -> FakeJudge:
    return FakeJudge()


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    root = tmp_path / "demo"
    shutil.copytree(DEMO, root)
    return Tree(root)
