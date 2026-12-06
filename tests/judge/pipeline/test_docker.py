"""The judging pipeline end to end on the real sandbox, with the demo course.

Every test starts one or more sandbox containers, one at a time. Tasks are narrowed to
one test (and smaller limits) where a run is meant to hit a limit, to keep this quick.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from clern.judge import validation as v
from clern.judge.pipeline import SandboxJudge, debug_limits
from clern.judge.result import (
    JudgeResult,
    Phase,
    PredictReference,
    ReferenceData,
    SanitizerKind,
)
from clern.judge.rules import RuleKind
from clern.judge.sanitizers import sanitizer_finding
from clern.judge.verdicts import Verdict
from clern.sandbox.models import Build, Job, RunStatus, TestCase
from clern.sandbox.presets import SANITIZER_RUN_ENV, sanitize_flags
from clern.tasks import (
    CodeTaskBase,
    Course,
    FillTask,
    FixTask,
    FunctionTask,
    Lesson,
    ParsonsTask,
    PredictTask,
    ProgramTask,
    TaskLimits,
)
from clern.tasks.models import CodeTask

pytestmark = pytest.mark.docker

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sanitizers"

Program = Callable[[str], str]


def find(course: Course, task_id: str) -> tuple[Lesson, Any]:
    for lesson, task in course.tasks():
        if task.id == task_id:
            return lesson, task
    raise KeyError(task_id)


_REFERENCES: dict[str, ReferenceData] = {}


async def reference_of(judge: SandboxJudge, course: Course, task_id: str) -> ReferenceData:
    """The demo task's reference data, validated once per session."""
    if task_id not in _REFERENCES:
        lesson, task = find(course, task_id)
        validation = await judge.validate(course, lesson, task)
        assert validation.ok, validation.problems
        assert isinstance(validation.reference, ReferenceData)
        _REFERENCES[task_id] = validation.reference
    return _REFERENCES[task_id]


async def judge_source(
    judge: SandboxJudge, course: Course, task: CodeTask, source: str, reference: ReferenceData
) -> JudgeResult:
    result = await judge.judge(course, task, source, reference)
    assert result.error is None, result.error
    return result


def narrowed(
    task: CodeTask, reference: ReferenceData, index: int, **limits: int
) -> tuple[CodeTask, ReferenceData]:
    """`task` with only its test `index` (and other limits), and the matching reference."""
    update: dict[str, Any] = {"tests": [task.tests[index]]}
    if limits:
        update["limits"] = task.limits.model_copy(update=limits)
    copy = task.model_copy(update=update)
    return copy, reference.model_copy(update={"expected": [reference.expected[index]]})


# --------------------------------------------------------------------------------------
# Verdicts
# --------------------------------------------------------------------------------------


async def test_a_correct_solution_is_ok(docker_judge: SandboxJudge, demo: Course) -> None:
    _, task = find(demo, "sum-and-max")
    reference = await reference_of(docker_judge, demo, "sum-and-max")
    result = await judge_source(docker_judge, demo, task, task.reference_source, reference)
    assert result.verdict is Verdict.OK
    assert result.violations == []
    assert result.facts is not None
    assert result.facts.constructs["for"] == [10]
    assert result.debug is not None
    assert result.release is not None
    assert [t.verdict for t in result.release.tests] == [Verdict.OK] * 4
    assert all(t.instructions is not None and t.instructions > 0 for t in result.release.tests)
    assert all(t.instructions is None for t in result.debug.tests)
    assert result.efficiency is not None
    assert result.efficiency.instructions == reference.efficiency.instructions  # deterministic
    assert result.efficiency.max_rss_kb < 64 * 1024
    assert result.debug.tests[0].max_rss_kb > result.release.tests[0].max_rss_kb  # ASan


async def test_wrong_answer(docker_judge: SandboxJudge, demo: Course, program: Program) -> None:
    _, task = find(demo, "sum-and-max")
    reference = await reference_of(docker_judge, demo, "sum-and-max")
    result = await judge_source(
        docker_judge, demo, task, program("sum_and_max_zero_max.c"), reference
    )
    assert result.verdict is Verdict.WA
    assert (result.phase, result.failed_test) == (Phase.DEBUG, 1)  # "одно число": -7
    assert result.debug is not None
    check = result.debug.tests[1].check
    assert check is not None
    assert check.mismatch is not None
    assert (check.mismatch.expected, check.mismatch.actual) == ("-7", "0")
    assert result.release is None


async def test_wrong_answer_with_the_float_checker(
    docker_judge: SandboxJudge, demo: Course
) -> None:
    _, task = find(demo, "average")
    reference = await reference_of(docker_judge, demo, "average")
    result = await judge_source(
        docker_judge, demo, task, task.wrong["integer-division.c"], reference
    )
    assert result.verdict is Verdict.WA
    assert result.debug is not None
    assert result.debug.tests[0].verdict is Verdict.OK  # 2 matches 2.000000
    assert result.failed_test == 1


async def test_presentation_error(docker_judge: SandboxJudge, demo: Course) -> None:
    _, task = find(demo, "countdown")
    reference = await reference_of(docker_judge, demo, "countdown")
    one_line = task.reference_source.replace('printf("%d\\n", n);', 'printf("%d ", n);')
    assert one_line != task.reference_source
    result = await judge_source(docker_judge, demo, task, one_line, reference)
    assert result.verdict is Verdict.PE
    assert result.failed_test == 0


async def test_compile_error(docker_judge: SandboxJudge, demo: Course, program: Program) -> None:
    _, task = find(demo, "sum-to-n")
    reference = await reference_of(docker_judge, demo, "sum-to-n")
    result = await judge_source(docker_judge, demo, task, program("syntax_error.c"), reference)
    assert result.verdict is Verdict.CE
    assert result.phase is None
    assert result.debug is not None
    assert "expected ';'" in result.debug.compile.output
    assert result.debug.tests == []
    assert result.analysis_error is not None  # clang does not parse it either


async def test_runtime_error_exit_code(
    docker_judge: SandboxJudge, demo: Course, program: Program
) -> None:
    _, task = find(demo, "sum-and-max")
    reference = await reference_of(docker_judge, demo, "sum-and-max")
    result = await judge_source(
        docker_judge, demo, task, program("sum_and_max_exit_1.c"), reference
    )
    assert result.verdict is Verdict.RE
    assert result.debug is not None
    first = result.debug.tests[0]
    assert (first.status, first.exit_code, first.sanitizer) == (RunStatus.EXITED, 1, None)


async def test_runtime_error_segfault(
    docker_judge: SandboxJudge, demo: Course, program: Program
) -> None:
    _, task = find(demo, "sum-to-n")
    reference = await reference_of(docker_judge, demo, "sum-to-n")
    result = await judge_source(
        docker_judge, demo, task, program("sum_to_n_missing_ampersand.c"), reference
    )
    assert result.verdict is Verdict.RE
    assert result.debug is not None
    finding = result.debug.tests[0].sanitizer
    assert finding is not None
    assert finding.kind is SanitizerKind.NULL_DEREFERENCE  # scanf writes to address 0
    assert (finding.file, finding.line, finding.function) == ("solution.c", 6, "main")


async def test_runtime_error_null_pointer_in_a_function_task(
    docker_judge: SandboxJudge, demo: Course, program: Program
) -> None:
    _, task = find(demo, "digit-sum")
    assert isinstance(task, FunctionTask)
    reference = await reference_of(docker_judge, demo, "digit-sum")
    result = await judge_source(docker_judge, demo, task, program("digit_sum_null.c"), reference)
    assert result.verdict is Verdict.RE
    assert result.failed_test == 0
    assert result.debug is not None
    finding = result.debug.tests[0].sanitizer
    assert finding is not None
    assert finding.kind is SanitizerKind.NULL_DEREFERENCE
    assert (finding.file, finding.line, finding.function) == ("solution.c", 10, "digit_sum")


async def test_runtime_error_signal(
    docker_judge: SandboxJudge, demo: Course, program: Program
) -> None:
    _, task = find(demo, "sum-to-n")
    reference = await reference_of(docker_judge, demo, "sum-to-n")
    result = await judge_source(docker_judge, demo, task, program("sum_to_n_abort.c"), reference)
    assert result.verdict is Verdict.RE
    assert result.debug is not None
    first = result.debug.tests[0]
    assert (first.status, first.signal, first.sanitizer) == (RunStatus.SIGNALED, 6, None)


async def test_time_limit(docker_judge: SandboxJudge, demo: Course, program: Program) -> None:
    _, task = find(demo, "sum-to-n")
    reference = await reference_of(docker_judge, demo, "sum-to-n")
    task, reference = narrowed(task, reference, 0, cpu_time_ms=100)
    result = await judge_source(docker_judge, demo, task, program("sum_to_n_forever.c"), reference)
    assert result.verdict is Verdict.TL
    assert result.phase is Phase.DEBUG
    assert result.debug is not None
    assert result.debug.tests[0].cpu_time_ms >= 100 * 5 + 1000  # the debug limit


async def test_memory_limit_in_the_release_phase(
    docker_judge: SandboxJudge, demo: Course, program: Program
) -> None:
    _, task = find(demo, "sum-to-n")
    reference = await reference_of(docker_judge, demo, "sum-to-n")
    task, reference = narrowed(task, reference, 0, memory_mb=16)
    result = await judge_source(docker_judge, demo, task, program("sum_to_n_hungry.c"), reference)
    assert result.verdict is Verdict.ML
    assert result.phase is Phase.RELEASE
    assert result.debug is not None
    assert result.debug.verdict is Verdict.OK  # the debug limit is relaxed
    assert result.release is not None
    assert result.release.tests[0].status is RunStatus.MEMORY_LIMIT
    assert result.efficiency is None


async def test_output_limit(docker_judge: SandboxJudge, demo: Course, program: Program) -> None:
    _, task = find(demo, "sum-to-n")
    reference = await reference_of(docker_judge, demo, "sum-to-n")
    task, reference = narrowed(task, reference, 0)
    result = await judge_source(docker_judge, demo, task, program("sum_to_n_flood.c"), reference)
    assert result.verdict is Verdict.OL
    assert result.debug is not None
    assert result.debug.tests[0].stdout_truncated
    assert len(result.debug.tests[0].stdout) == 64 * 1024


async def test_release_output_differs_from_debug(
    docker_judge: SandboxJudge, demo: Course, program: Program
) -> None:
    _, task = find(demo, "sum-to-n")
    reference = await reference_of(docker_judge, demo, "sum-to-n")
    result = await judge_source(docker_judge, demo, task, program("sum_to_n_aliasing.c"), reference)
    assert result.verdict is Verdict.WA
    assert (result.phase, result.failed_test) == (Phase.RELEASE, 0)
    assert result.debug is not None
    assert result.release is not None
    assert result.debug.verdict is Verdict.OK
    assert (result.debug.tests[0].stdout, result.release.tests[0].stdout) == (b"15\n", b"16\n")
    assert result.efficiency is not None


# --------------------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------------------


async def test_forbidden_loop_and_missing_recursion(
    docker_judge: SandboxJudge, demo: Course, program: Program
) -> None:
    _, task = find(demo, "binary")
    reference = await reference_of(docker_judge, demo, "binary")
    result = await judge_source(docker_judge, demo, task, program("binary_loop.c"), reference)
    assert result.verdict is Verdict.RV
    assert [(v.kind, v.item, v.lines) for v in result.violations] == [
        (RuleKind.FORBID, "loop", [9, 12]),
        (RuleKind.REQUIRE, "recursion", []),
    ]
    assert result.debug is not None
    assert result.debug.verdict is Verdict.OK  # the tests ran and passed
    assert result.release is None


async def test_missing_recursion_only(
    docker_judge: SandboxJudge, demo: Course, program: Program
) -> None:
    _, task = find(demo, "binary")
    reference = await reference_of(docker_judge, demo, "binary")
    result = await judge_source(docker_judge, demo, task, program("binary_unrolled.c"), reference)
    assert result.verdict is Verdict.RV
    assert [(v.kind, v.item) for v in result.violations] == [(RuleKind.REQUIRE, "recursion")]
    assert result.debug is not None
    assert result.debug.verdict is Verdict.OK


async def test_max_count_exceeded(
    docker_judge: SandboxJudge, demo: Course, program: Program
) -> None:
    _, task = find(demo, "sum-and-max")
    reference = await reference_of(docker_judge, demo, "sum-and-max")
    result = await judge_source(
        docker_judge, demo, task, program("sum_and_max_two_loops.c"), reference
    )
    assert result.verdict is Verdict.RV
    [violation] = result.violations
    assert (violation.kind, violation.item, violation.count, violation.bound) == (
        RuleKind.MAX_COUNT,
        "loop",
        2,
        1,
    )
    assert violation.lines == [9, 15]


# --------------------------------------------------------------------------------------
# Sanitizers
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "kind", "line"),
    [
        ("sum_and_max_heap_overflow.c", SanitizerKind.HEAP_BUFFER_OVERFLOW, 19),
        ("sum_and_max_leak.c", SanitizerKind.MEMORY_LEAK, 9),
    ],
)
async def test_memory_errors(
    docker_judge: SandboxJudge,
    demo: Course,
    program: Program,
    name: str,
    kind: SanitizerKind,
    line: int,
) -> None:
    _, task = find(demo, "sum-and-max")
    reference = await reference_of(docker_judge, demo, "sum-and-max")
    result = await judge_source(docker_judge, demo, task, program(name), reference)
    assert result.verdict is Verdict.SAN
    assert (result.phase, result.failed_test) == (Phase.DEBUG, 0)
    assert result.debug is not None
    first = result.debug.tests[0]
    assert first.sanitizer is not None
    assert (first.sanitizer.kind, first.sanitizer.file, first.sanitizer.line) == (
        kind,
        "solution.c",
        line,
    )
    assert first.check is None
    if kind is SanitizerKind.MEMORY_LEAK:
        assert first.stdout == b""  # LSan's _exit lost the buffered answer


async def test_signed_overflow(docker_judge: SandboxJudge, demo: Course, program: Program) -> None:
    _, task = find(demo, "sum-to-n")
    reference = await reference_of(docker_judge, demo, "sum-to-n")
    result = await judge_source(docker_judge, demo, task, program("sum_to_n_overflow.c"), reference)
    assert result.verdict is Verdict.SAN
    assert result.failed_test == 3  # n = 10000; the small tests pass
    assert result.debug is not None
    finding = result.debug.tests[3].sanitizer
    assert finding is not None
    assert finding.kind is SanitizerKind.INTEGER_OVERFLOW
    assert finding.line == 9
    assert "cannot be represented in type 'int'" in finding.message


async def test_the_fixtures_match_live_runs(docker_judge: SandboxJudge) -> None:
    """The saved stderr still describes what the image produces (kind and location)."""
    runs = json.loads((FIXTURES / "runs.json").read_text(encoding="utf-8"))
    job = Job(
        files={"solution.c": (FIXTURES / "solution.c").read_text(encoding="utf-8")},
        build=Build(sources=["solution.c"], flags=sanitize_flags("-std=c99")),
        tests=[TestCase(id=name, args=[name], stdin=b"5\n") for name in runs],
        limits=debug_limits(TaskLimits(), 64 * 1024, docker_judge.settings),
        run_env=dict(SANITIZER_RUN_ENV),
    )
    report = await docker_judge.run_job(job)
    for live in report.tests:
        saved = live.model_copy(update={"stderr": (FIXTURES / f"{live.id}.stderr").read_bytes()})
        assert (live.status.value, live.exit_code) == (
            runs[live.id]["status"],
            runs[live.id]["exit_code"],
        ), live.id
        now = sanitizer_finding(live, ["solution.c"])
        then = sanitizer_finding(saved, ["solution.c"])
        assert (now is None) == (then is None), live.id
        if now is not None and then is not None:
            assert (now.kind, now.function) == (then.kind, then.function), live.id
            # The stack runs out wherever its last page happens to end: on entering the
            # function or on the call inside it. Which of the two differs from run to run.
            if now.kind is not SanitizerKind.STACK_OVERFLOW:
                assert now.line == then.line, live.id


# --------------------------------------------------------------------------------------
# Task types assembled from parts
# --------------------------------------------------------------------------------------


async def test_function_task(docker_judge: SandboxJudge, demo: Course) -> None:
    _, task = find(demo, "digit-sum")
    reference = await reference_of(docker_judge, demo, "digit-sum")
    recursive = "int digit_sum(int n)\n{\n    return n == 0 ? 0 : n % 10 + digit_sum(n / 10);\n}\n"
    result = await judge_source(docker_judge, demo, task, recursive, reference)
    assert result.verdict is Verdict.OK
    assert result.facts is not None
    assert [f.name for f in result.facts.functions] == ["digit_sum"]
    result = await judge_source(
        docker_judge, demo, task, "int other(int n) { return n; }\n", reference
    )
    assert result.verdict is Verdict.CE  # the harness calls digit_sum
    assert [(v.kind, v.item) for v in result.violations] == [
        (RuleKind.REQUIRE, "function:digit_sum")
    ]


async def test_fill_task(docker_judge: SandboxJudge, demo: Course) -> None:
    _, task = find(demo, "seconds-to-time")
    assert isinstance(task, FillTask)
    reference = await reference_of(docker_judge, demo, "seconds-to-time")
    good = task.fill(["/ 3600", "% 3600 / 60", "% 60"])
    result = await judge_source(docker_judge, demo, task, good, reference)
    assert result.verdict is Verdict.OK
    bad = task.fill(["/ 3600", "/ 60", "% 60"])
    result = await judge_source(docker_judge, demo, task, bad, reference)
    assert result.verdict is Verdict.WA
    assert result.failed_test == 0


async def test_parsons_task(docker_judge: SandboxJudge, demo: Course) -> None:
    _, task = find(demo, "countdown")
    assert isinstance(task, ParsonsTask)
    reference = await reference_of(docker_judge, demo, "countdown")
    blocks = task.blocks
    result = await judge_source(docker_judge, demo, task, task.assemble(blocks), reference)
    assert result.verdict is Verdict.OK
    printing = blocks.index('        printf("%d\\n", n);')
    swapped = list(blocks)
    swapped[printing], swapped[printing + 1] = swapped[printing + 1], swapped[printing]
    result = await judge_source(docker_judge, demo, task, task.assemble(swapped), reference)
    assert result.verdict is Verdict.WA


# --------------------------------------------------------------------------------------
# run_custom
# --------------------------------------------------------------------------------------


async def test_run_custom(docker_judge: SandboxJudge, demo: Course, program: Program) -> None:
    _, task = find(demo, "digit-sum")
    result = await docker_judge.run_custom(demo, task, task.reference_source, b"123\n4005\n")
    assert result.error is None
    assert result.compile.ok
    assert (result.status, result.exit_code) == (RunStatus.EXITED, 0)
    assert result.stdout == b"6\n9\n"
    assert result.sanitizer is None

    _, task = find(demo, "sum-and-max")
    result = await docker_judge.run_custom(
        demo, task, program("sum_and_max_heap_overflow.c"), b"2\n1 2\n"
    )
    assert result.sanitizer is not None
    assert result.sanitizer.kind is SanitizerKind.HEAP_BUFFER_OVERFLOW
    assert result.exit_code is not None

    result = await docker_judge.run_custom(demo, task, program("syntax_error.c"), b"")
    assert not result.compile.ok
    assert result.status is None


# --------------------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------------------


async def test_every_demo_task_is_valid(docker_judge: SandboxJudge, demo: Course) -> None:
    validated = 0
    for lesson, task in demo.tasks():
        if not isinstance(task, CodeTaskBase | PredictTask):
            continue
        validation = await docker_judge.validate(demo, lesson, task)
        assert validation.ok, (task.id, validation.problems)
        if isinstance(task, PredictTask):
            assert validation.reference == PredictReference(expected=b"3\n2\n-3\n")
        else:
            assert isinstance(validation.reference, ReferenceData)
            assert len(validation.reference.expected) == len(task.tests)
            assert validation.reference.efficiency.instructions is not None
        validated += 1
    assert validated == 8


async def test_a_wrong_solution_that_passes(docker_judge: SandboxJudge, demo: Course) -> None:
    lesson, task = find(demo, "average")
    assert isinstance(task, ProgramTask)
    weak = task.model_copy(
        update={"wrong": {**task.wrong, "same.c": task.solution.replace("    ", "  ")}}
    )
    validation = await docker_judge.validate(demo, lesson, weak)
    assert [p.code for p in validation.problems] == [v.WRONG_SOLUTION_PASSED]
    assert validation.problems[0].detail == "wrong/same.c passes every test"
    assert validation.reference is None


async def test_a_starter_that_passes(docker_judge: SandboxJudge, demo: Course) -> None:
    lesson, task = find(demo, "sum-to-n")
    assert isinstance(task, FixTask)
    fixed = task.model_copy(update={"template": task.template.replace("i < n", "i < n + 1")})
    validation = await docker_judge.validate(demo, lesson, fixed)
    assert [p.code for p in validation.problems] == [v.STARTER_PASSES]


async def test_a_reference_with_a_warning(docker_judge: SandboxJudge, demo: Course) -> None:
    lesson, task = find(demo, "sum-to-n")
    noisy = task.model_copy(
        update={"solution": task.solution.replace("int sum = 0;", "int sum = 0;\n    int unused;")}
    )
    validation = await docker_judge.validate(demo, lesson, noisy)
    assert [p.code for p in validation.problems] == [v.REFERENCE_COMPILER_OUTPUT]
    assert "unused variable 'unused'" in validation.problems[0].detail


async def test_a_reference_using_what_was_not_introduced(
    docker_judge: SandboxJudge, demo: Course
) -> None:
    lesson, task = find(demo, "average")
    assert lesson.id == "input-output"
    looping = task.model_copy(
        update={
            "solution": (
                "#include <ctype.h>\n#include <stdio.h>\n\nint main(void)\n{\n"
                '    int a, b, c;\n    scanf("%d %d %d", &a, &b, &c);\n'
                "    double sum = 0;\n    for (int i = 0; i < 3; i++) {\n"
                "        sum += i == 0 ? a : i == 1 ? b : c;\n    }\n"
                "    printf(\"%.6f\\n\", sum / 3.0 + isdigit('x'));\n    return 0;\n}\n"
            )
        }
    )
    validation = await docker_judge.validate(demo, lesson, looping)
    found = {(p.code, p.detail.split(" on ")[0].split(" is ")[0]) for p in validation.problems}
    assert found == {
        (v.REFERENCE_NOT_INTRODUCED, "item 'for'"),
        (v.REFERENCE_NOT_INTRODUCED, "item 'op:<'"),
        (v.REFERENCE_NOT_INTRODUCED, "item 'op:++'"),
        (v.REFERENCE_NOT_INTRODUCED, "item 'op:+='"),
        (v.REFERENCE_NOT_INTRODUCED, "item 'ternary'"),
        (v.REFERENCE_NOT_INTRODUCED, "item 'op:=='"),
        (v.REFERENCE_NOT_INTRODUCED, "item 'char_literal'"),
        (v.REFERENCE_NOT_INTRODUCED, "header 'ctype.h'"),
        (v.REFERENCE_NOT_INTRODUCED, "function 'isdigit'"),  # visible thanks to __NO_CTYPE
    }
    assert validation.reference is None


async def test_limits_of_the_debug_phase_fit_the_reference(
    docker_judge: SandboxJudge, demo: Course
) -> None:
    # A smaller task limit still leaves the sanitizer build enough room for the demo.
    lesson, task = find(demo, "sum-and-max")
    tight = task.model_copy(update={"limits": TaskLimits(cpu_time_ms=50, memory_mb=8)})
    validation = await docker_judge.validate(demo, lesson, tight)
    assert validation.ok, validation.problems
