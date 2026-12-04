"""Validate course tasks and judge a solution by hand, in the sandbox.

uv run python -m clern.judge COURSE_DIR LESSON_ID/TASK_ID [SOLUTION.c] [--image IMAGE]
uv run python -m clern.judge COURSE_DIR --all [--image IMAGE]

A developer tool: the output is plain English for a person, not a stable format.
Exit code 0 when everything is valid (and the solution was judged), 1 when a task has
problems, 2 for usage or content errors.
"""

import argparse
import asyncio
import sys
import time
from pathlib import Path

from clern.judge.checkers import CheckResult
from clern.judge.pipeline import SandboxJudge
from clern.judge.result import (
    Efficiency,
    JudgeResult,
    PhaseResult,
    PredictReference,
    ReferenceData,
    SanitizerFinding,
    TaskValidation,
    TestOutcome,
)
from clern.sandbox.docker import DockerSandbox, SandboxSettings
from clern.sandbox.models import CompileResult, RunStatus
from clern.tasks import CodeTaskBase, ContentError, Course, Lesson, PredictTask, load_course
from clern.tasks.models import CodeTask

PREVIEW_LINES = 6
PREVIEW_CHARS = 400


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m clern.judge",
        description="Validate tasks of a course and judge a solution in the sandbox.",
    )
    parser.add_argument("course", type=Path, help="the course directory")
    parser.add_argument("task", nargs="?", help="LESSON_ID/TASK_ID")
    parser.add_argument("solution", nargs="?", type=Path, help="a solution to judge")
    parser.add_argument("--all", action="store_true", help="validate every task of the course")
    parser.add_argument("--image", default=SandboxSettings().image, help="sandbox image")
    options = parser.parse_args(argv)
    if options.all == (options.task is not None):
        parser.error("give either LESSON_ID/TASK_ID or --all")
    if options.all and options.solution is not None:
        parser.error("a solution can only be judged for one task")
    return options


# --------------------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------------------


def _indent(text: str, prefix: str = "    ") -> str:
    return "".join(f"{prefix}{line}\n" for line in text.rstrip("\n").splitlines())


def _preview(data: bytes) -> str:
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    shown = "\n".join(lines[:PREVIEW_LINES])
    if len(shown) > PREVIEW_CHARS:
        shown = shown[:PREVIEW_CHARS] + " [...]"
    elif len(lines) > PREVIEW_LINES:
        shown += f"\n[... {len(lines) - PREVIEW_LINES} more lines]"
    return shown if text else "(empty)"


def _efficiency(efficiency: Efficiency | None) -> str:
    if efficiency is None:
        return "-"
    text = f"cpu {efficiency.cpu_time_ms:.1f} ms, max rss {efficiency.max_rss_kb} KB"
    if efficiency.instructions is not None:
        text += f", {efficiency.instructions:,} instructions"
    return text


def _compile(phase: str, compile_result: CompileResult) -> str:
    if compile_result.ok:
        state = "ok"
    elif compile_result.timed_out:
        state = "TIMED OUT"
    else:
        state = f"FAILED (exit code {compile_result.exit_code})"
    text = f"{phase} build: {state}, {compile_result.duration_ms:.0f} ms\n"
    if compile_result.output.strip():
        text += _indent(compile_result.output)
    return text


def _finding(finding: SanitizerFinding) -> str:
    where = ""
    if finding.file is not None:
        where = f" at {finding.file}:{finding.line}"
        if finding.function:
            where += f" in {finding.function}()"
    return f"sanitizer: {finding.kind.value}{where}: {finding.message}"


def _check(check: CheckResult) -> str:
    mismatch = check.mismatch
    if mismatch is None:
        return check.outcome.value
    return (
        f"{check.outcome.value}: {mismatch.unit.value} {mismatch.index}: "
        f"expected {mismatch.expected!r}, got {mismatch.actual!r}"
    )


def _outcome(outcome: TestOutcome) -> str:
    label = f"tests[{outcome.index}]" + (f" ({outcome.name})" if outcome.name else "")
    if outcome.status is RunStatus.EXITED:
        state = f"exit {outcome.exit_code}"
    elif outcome.status is RunStatus.SIGNALED:
        state = f"signal {outcome.signal}"
    else:
        state = outcome.status.value
    measures = (
        f"cpu {outcome.cpu_time_ms:.1f} ms, wall {outcome.wall_time_ms:.1f} ms, "
        f"rss {outcome.max_rss_kb} KB"
    )
    if outcome.instructions is not None:
        measures += f", {outcome.instructions:,} instr"
    text = f"  {label}: {outcome.verdict.value} ({state}; {measures})\n"
    if outcome.check is not None and not outcome.check.ok:
        text += f"    {_check(outcome.check)}\n"
    if outcome.sanitizer is not None:
        text += f"    {_finding(outcome.sanitizer)}\n"
    elif outcome.verdict.value != "OK" and outcome.stderr:
        text += "    stderr:\n" + _indent(_preview(outcome.stderr), "      ")
    return text


def _phase(phase: PhaseResult | None, name: str) -> str:
    if phase is None:
        return f"{name} phase: not run\n"
    text = f"{name} phase: {phase.verdict.value}\n" + _indent(_compile(name, phase.compile), "  ")
    return text + "".join(_outcome(outcome) for outcome in phase.tests)


def render_validation(
    lesson: Lesson, task: CodeTask | PredictTask, validation: TaskValidation
) -> str:
    header = f"{lesson.id}/{task.id} ({task.type})"
    if not validation.ok:
        text = f"{header}: {len(validation.problems)} problem(s)\n"
        for problem in validation.problems:
            text += f"  - {problem.code}: " + _indent(problem.detail, "      ").lstrip()
        return text
    text = f"{header}: valid\n"
    reference = validation.reference
    if isinstance(reference, PredictReference):
        return text + "  expected output:\n" + _indent(_preview(reference.expected), "    ")
    assert isinstance(reference, ReferenceData)
    assert isinstance(task, CodeTaskBase)
    for index, expected in enumerate(reference.expected):
        name = task.tests[index].name
        label = f"tests[{index}]" + (f" ({name})" if name else "")
        text += f"  {label} expects:\n" + _indent(_preview(expected), "    ")
    return text + f"  reference efficiency: {_efficiency(reference.efficiency)}\n"


def render_judgement(result: JudgeResult, reference: ReferenceData) -> str:
    decided = ""
    if result.phase is not None:
        decided = f" ({result.phase.value} phase, tests[{result.failed_test}])"
    text = (
        f"verdict: {result.verdict.value}{decided}, judged in {result.duration_ms / 1000:.1f} s\n"
    )
    if result.error:
        text += "platform error:\n" + _indent(result.error)
    if result.analysis_error is not None:
        text += "analysis failed:\n" + _indent(result.analysis_error or "(no details)")
    if result.violations:
        text += "rule violations:\n"
        for violation in result.violations:
            lines = f" on lines {violation.lines}" if violation.lines else ""
            bound = f" (bound {violation.bound})" if violation.bound is not None else ""
            text += (
                f"  {violation.kind.value} {violation.item!r}: "
                f"{violation.count} occurrence(s){bound}{lines}\n"
            )
    text += _phase(result.debug, "debug") + _phase(result.release, "release")
    text += f"efficiency: {_efficiency(result.efficiency)}\n"
    text += f"reference:  {_efficiency(reference.efficiency)}\n"
    return text


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


class _UsageError(Exception):
    pass


def _find_task(course: Course, path: str) -> tuple[Lesson, CodeTask | PredictTask]:
    lesson_id, _, task_id = path.partition("/")
    try:
        lesson = course.lesson(lesson_id)
    except KeyError:
        raise _UsageError(f"no lesson {lesson_id!r} in the course") from None
    for task in lesson.tasks:
        if task.id == task_id:
            if not isinstance(task, CodeTaskBase | PredictTask):
                raise _UsageError(f"{path} is a {task.type} task, not run in the sandbox")
            return lesson, task
    raise _UsageError(f"no task {task_id!r} in lesson {lesson_id!r}")


async def _validate_all(judge: SandboxJudge, course: Course) -> int:
    invalid = 0
    for lesson, task in course.tasks():
        if not isinstance(task, CodeTaskBase | PredictTask):
            continue
        started = time.monotonic()
        validation = await judge.validate(course, lesson, task)
        print(render_validation(lesson, task, validation), end="")
        print(f"  ({time.monotonic() - started:.1f} s)\n")
        invalid += not validation.ok
    print("every task is valid" if invalid == 0 else f"{invalid} task(s) have problems")
    return 0 if invalid == 0 else 1


async def _validate_and_judge(
    judge: SandboxJudge,
    course: Course,
    lesson: Lesson,
    task: CodeTask | PredictTask,
    solution: str | None,
) -> int:
    started = time.monotonic()
    validation = await judge.validate(course, lesson, task)
    print(render_validation(lesson, task, validation), end="")
    print(f"  (validated in {time.monotonic() - started:.1f} s)")
    if solution is None:
        return 0 if validation.ok else 1
    if not isinstance(task, CodeTaskBase):
        print("error: only code tasks take a solution", file=sys.stderr)
        return 2
    if not isinstance(validation.reference, ReferenceData):
        print("cannot judge the solution: the task is not valid")
        return 1
    print()
    result = await judge.judge(course, task, solution, validation.reference)
    print(render_judgement(result, validation.reference), end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    options = _parse_args(argv)
    try:
        course = load_course(options.course)
    except ContentError as error:
        print(f"the course does not load:\n{error}", file=sys.stderr)
        return 2
    judge = SandboxJudge(DockerSandbox(SandboxSettings(image=options.image)))
    if options.all:
        return asyncio.run(_validate_all(judge, course))
    try:
        lesson, task = _find_task(course, options.task)
    except _UsageError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    solution: str | None = None
    if options.solution is not None:
        try:
            solution = options.solution.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            print(f"error: cannot read {options.solution}: {error}", file=sys.stderr)
            return 2
    return asyncio.run(_validate_and_judge(judge, course, lesson, task, solution))


if __name__ == "__main__":
    sys.exit(main())
