"""Shared helpers for the services, runner and web tests (imported as `..services.support`).

- `seed_demo` imports `examples/demo` with the real importer and a fake validator that makes
  up reference data (`fake_reference`).
- `ScriptedJudge` is a fake `clern.judge.result.Judge`: it answers each call from a script
  (by source, else in order, else a default) and can be held at a gate.
- `judge_result` and friends build realistic results.
- `midday_zone`, `move_back`, `record_solve` and `schedule_concepts` arrange time and the
  review schedule.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern.content import import_course, load_task_version, task_spec
from clern.content.stored import StoredTask
from clern.db import models as db
from clern.judge.checkers import CheckOutcome, CheckResult, Mismatch, MismatchUnit
from clern.judge.result import (
    CustomRunResult,
    Efficiency,
    JudgeResult,
    Phase,
    PhaseResult,
    PredictReference,
    ReferenceData,
    TaskValidation,
    TestOutcome,
)
from clern.judge.verdicts import Verdict
from clern.sandbox.models import CompileResult, FunctionFacts, RunStatus, SourceFacts
from clern.tasks import Course, Lesson, PredictTask, load_course
from clern.tasks.models import CodeTask, CodeTaskBase, Task

DEMO = Path(__file__).resolve().parents[2] / "examples" / "demo"

INTEGER_DIVISION = "input-output/integer-division"  # predict, multiple-choice
FORMAT = "input-output/format-specifier"  # choice
SECONDS = "input-output/seconds-to-time"  # fill
AVERAGE = "input-output/average"  # program, 2 visible + 3 hidden tests
TRUE_CONDITIONS = "conditions-and-loops/true-conditions"  # multi
SUM_TO_N = "conditions-and-loops/sum-to-n"  # fix
COUNTDOWN = "conditions-and-loops/countdown"  # parsons
SUM_AND_MAX = "conditions-and-loops/sum-and-max"  # program
FUNCTION_TERMS = "functions/function-terms"  # match
RECURSIVE_SUM = "functions/recursive-sum"  # short
DIGIT_SUM = "functions/digit-sum"  # function
BINARY = "functions/binary"  # program

PREDICT_OUTPUT = b"3\n2\n-3\n"
"""The real output of integer-division's code.c."""


def expected_output(task_id: str, index: int) -> bytes:
    """The made-up expected output of test `index`: unique, so a leak is easy to spot."""
    return f"<expected {task_id} #{index}>\n".encode()


FACTS = SourceFacts(
    constructs={"function_def": [3]},
    calls={"printf": [5]},
    includes=["stdio.h"],
    functions=[FunctionFacts(name="main", line=3, calls=["printf"])],
)


def fake_reference(task: CodeTask | PredictTask) -> ReferenceData | PredictReference:
    if isinstance(task, PredictTask):
        real = PREDICT_OUTPUT if task.id == "integer-division" else f"{task.id}\n".encode()
        return PredictReference(expected=real)
    return ReferenceData(
        expected=[expected_output(task.id, index) for index in range(len(task.tests))],
        efficiency=Efficiency(cpu_time_ms=1.0, max_rss_kb=1024, instructions=10_000),
        facts=FACTS,
    )


class FakeValidator:
    async def validate(
        self, course: Course, lesson: Lesson, task: CodeTask | PredictTask
    ) -> TaskValidation:
        return TaskValidation(reference=fake_reference(task))


@dataclass(frozen=True)
class Seeded:
    course_id: int
    tasks: dict[str, int]
    """"lesson/task" -> task id."""

    def __getitem__(self, name: str) -> int:
        return self.tasks[name]


async def seed_demo(session_factory: async_sessionmaker[AsyncSession]) -> Seeded:
    report = await import_course(session_factory, FakeValidator(), DEMO)
    assert report.ok, report
    async with session_factory() as session:
        rows = await session.execute(
            select(db.Task.id, db.Lesson.slug, db.Task.slug, db.Lesson.course_id).join(
                db.Lesson, db.Task.lesson_id == db.Lesson.id
            )
        )
        tasks = {}
        course_id = 0
        for task_id, lesson, task, course in rows:
            tasks[f"{lesson}/{task}"] = task_id
            course_id = course
    assert len(tasks) == 12
    return Seeded(course_id, tasks)


async def seed_second_course(
    session_factory: async_sessionmaker[AsyncSession], directory: Path
) -> int:
    """Import a copy of the demo course as a second course, "Второй курс" (slug `second`),
    in `directory`; return its id."""
    target = directory / "second"
    shutil.copytree(DEMO, target)
    course_file = target / "course.yaml"
    course_file.write_text(
        course_file.read_text(encoding="utf-8").replace("Демо-курс", "Второй курс"),
        encoding="utf-8",
    )
    report = await import_course(session_factory, FakeValidator(), target)
    assert report.ok, report
    async with session_factory() as session:
        found = await session.scalar(select(db.Course.id).where(db.Course.slug == "second"))
    assert found is not None
    return found


def demo_tasks() -> dict[str, Task]:
    """The demo course's tasks by "lesson/task", loaded from disk."""
    return {f"{lesson.id}/{task.id}": task for lesson, task in load_course(DEMO).tasks()}


def stored(task: Task) -> StoredTask:
    """`task` as stored and loaded back, with made-up reference data."""
    reference = fake_reference(task) if isinstance(task, CodeTaskBase | PredictTask) else None
    row = db.TaskVersion(
        id=1,
        task_id=1,
        version=1,
        content_hash="x",
        spec=task_spec(task),
        reference=reference.model_dump(mode="json") if reference is not None else None,
    )
    return load_task_version(row)


async def set_spec(
    session_factory: async_sessionmaker[AsyncSession], task_id: int, spec: dict[str, Any]
) -> None:
    """Overwrite the current version's spec (to break it)."""
    async with session_factory() as session, session.begin():
        version_id = await session.scalar(
            select(db.Task.current_version_id).where(db.Task.id == task_id)
        )
        await session.execute(
            update(db.TaskVersion).where(db.TaskVersion.id == version_id).values(spec=spec)
        )


# --------------------------------------------------------------------------------------
# Time and the review schedule
# --------------------------------------------------------------------------------------


def midday_zone() -> str:
    """An IANA zone in which it is about noon now: far from the 04:00 boundary of a study
    day, so that no test can straddle two days. (`Etc/GMT-3` is three hours east.)"""
    offset = (12 - datetime.now(UTC).hour) % 24
    offset = offset - 24 if offset > 12 else offset
    return "Etc/GMT" if offset == 0 else f"Etc/GMT{-offset:+d}"


async def move_back(
    session_factory: async_sessionmaker[AsyncSession], task_id: int, hours: float = 7
) -> None:
    """Move everything that happened to the task `hours` back: its attempts, its events and
    its solve. After 7 hours the next attempt starts a new sitting."""
    shift = timedelta(hours=hours)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Submission)
            .where(db.Submission.task_id == task_id)
            .values(
                created_at=db.Submission.created_at - shift,
                started_at=db.Submission.started_at - shift,
                finished_at=db.Submission.finished_at - shift,
            )
        )
        await session.execute(
            update(db.Event)
            .where(db.Event.task_id == task_id)
            .values(created_at=db.Event.created_at - shift)
        )
        await session.execute(
            update(db.TaskState)
            .where(db.TaskState.task_id == task_id)
            .values(solved_at=db.TaskState.solved_at - shift)
        )


async def record_solve(
    session_factory: async_sessionmaker[AsyncSession], task_id: int, hours_ago: float
) -> None:
    """A judged `OK` submission `hours_ago`, written directly, and the task solved by it.
    Nothing else: no events, no review schedule."""
    moment = datetime.now(UTC) - timedelta(hours=hours_ago)
    source = "int main(void) { return 0; }\n"
    async with session_factory() as session, session.begin():
        version = await session.scalar(
            select(db.Task.current_version_id).where(db.Task.id == task_id)
        )
        session.add(
            db.Submission(
                task_id=task_id,
                task_version_id=version,
                kind="submit",
                status="done",
                attempt=1,
                input={"source": source},
                source=source,
                verdict="OK",
                created_at=moment,
                started_at=moment,
                finished_at=moment,
            )
        )
        await session.execute(
            insert(db.TaskState)
            .values(task_id=task_id, attempts=1, solved_at=moment, solved_attempt=1)
            .on_conflict_do_update(
                index_elements=[db.TaskState.task_id], set_={"solved_at": moment}
            )
        )


async def schedule_concepts(
    session_factory: async_sessionmaker[AsyncSession],
    course_id: int,
    box: int,
    due_on: date,
    *concepts: str,
) -> None:
    """Put `concepts` in `box`, due on `due_on`, whatever their schedule was."""
    async with session_factory() as session, session.begin():
        for concept in concepts:
            await session.execute(
                insert(db.ConceptReview)
                .values(course_id=course_id, concept=concept, box=box, due_on=due_on)
                .on_conflict_do_update(
                    index_elements=[db.ConceptReview.course_id, db.ConceptReview.concept],
                    set_={"box": box, "due_on": due_on},
                )
            )


# --------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------


def compile_result(output: str = "", ok: bool = True) -> CompileResult:
    return CompileResult(ok=ok, exit_code=0 if ok else 1, duration_ms=12.5, output=output)


def outcome(
    index: int,
    verdict: Verdict = Verdict.OK,
    *,
    stdout: bytes = b"",
    stderr: bytes = b"",
    check: CheckResult | None = None,
) -> TestOutcome:
    return TestOutcome(
        index=index,
        verdict=verdict,
        status=RunStatus.EXITED,
        exit_code=0,
        cpu_time_ms=1.5,
        wall_time_ms=2.0,
        max_rss_kb=1500,
        stdout=stdout,
        stderr=stderr,
        check=check,
    )


def judge_result(
    verdict: Verdict = Verdict.OK,
    *,
    instructions: int | None = 1000,
    tests: list[TestOutcome] | None = None,
    compile_output: str = "",
    error: str | None = None,
) -> JudgeResult:
    """A judged submission; `OK` gets efficiency, others fail on their first test."""
    tests = tests if tests is not None else [outcome(0, verdict)]
    failed = next((test.index for test in tests if test.verdict != Verdict.OK), None)
    debug = PhaseResult(
        phase=Phase.DEBUG,
        compile=compile_result(compile_output),
        tests=tests,
        verdict=verdict if verdict != Verdict.IE else Verdict.OK,
        failed_test=failed,
    )
    ok = verdict == Verdict.OK
    return JudgeResult(
        verdict=verdict,
        phase=None if ok or verdict == Verdict.IE else Phase.DEBUG,
        failed_test=failed,
        facts=FACTS,
        debug=debug if verdict != Verdict.IE else None,
        efficiency=Efficiency(cpu_time_ms=3.0, max_rss_kb=2048, instructions=instructions)
        if ok
        else None,
        error=error,
        duration_ms=250.0,
    )


def wrong_on_every_test(task_id: str, count: int) -> JudgeResult:
    """`WA` with an output and a mismatch for each of `count` tests."""
    tests = [
        outcome(
            index,
            Verdict.WA,
            stdout=f"<actual {task_id} #{index}>\n".encode(),
            stderr=f"<stderr {task_id} #{index}>\n".encode(),
            check=CheckResult(
                outcome=CheckOutcome.WRONG_ANSWER,
                mismatch=Mismatch(
                    unit=MismatchUnit.LINE,
                    index=1,
                    expected=f"<expected {task_id} #{index}>",
                    actual=f"<actual {task_id} #{index}>",
                ),
            ),
        )
        for index in range(count)
    ]
    return judge_result(Verdict.WA, tests=tests)


def run_result(stdout: bytes = b"hello\n") -> CustomRunResult:
    return CustomRunResult(
        compile=compile_result(),
        status=RunStatus.EXITED,
        exit_code=0,
        cpu_time_ms=1.0,
        wall_time_ms=2.0,
        max_rss_kb=1000,
        stdout=stdout,
    )


# --------------------------------------------------------------------------------------
# A fake judge
# --------------------------------------------------------------------------------------


type Scripted = JudgeResult | CustomRunResult | BaseException


@dataclass
class Call:
    method: str
    task_id: str
    source: str
    stdin: bytes | None = None


@dataclass
class ScriptedJudge:
    """Answers `judge` and `run_custom` from `by_source`, then `queue`, then a default
    (`OK` with 1000 instructions; a run echoes its input)."""

    by_source: dict[str, Scripted] = field(default_factory=dict)
    queue: list[Scripted] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    gate: asyncio.Event | None = None
    """When set, every call waits for it."""
    started: asyncio.Event = field(default_factory=asyncio.Event)
    """Set when a call starts."""
    on_call: Callable[[Call], None] | None = None

    def _next(self, source: str) -> Scripted | None:
        if source in self.by_source:
            return self.by_source[source]
        if self.queue:
            return self.queue.pop(0)
        return None

    async def _enter(self, call: Call) -> Scripted | None:
        self.calls.append(call)
        if self.on_call is not None:
            self.on_call(call)
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        item = self._next(call.source)
        if isinstance(item, BaseException):
            raise item
        return item

    async def judge(
        self, course: Course, task: CodeTask, source: str, reference: ReferenceData
    ) -> JudgeResult:
        assert course.std == "c99"
        assert len(reference.expected) == len(task.tests)
        item = await self._enter(Call("judge", task.id, source))
        if item is None:
            return judge_result()
        assert isinstance(item, JudgeResult)
        return item

    async def run_custom(
        self, course: Course, task: CodeTask, source: str, stdin: bytes
    ) -> CustomRunResult:
        item = await self._enter(Call("run_custom", task.id, source, stdin))
        if item is None:
            return run_result(stdout=stdin)
        assert isinstance(item, CustomRunResult)
        return item

    async def validate(
        self, course: Course, lesson: Lesson, task: CodeTask | PredictTask
    ) -> TaskValidation:
        raise AssertionError("the runner never validates")
