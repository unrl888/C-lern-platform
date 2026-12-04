"""`SandboxJudge.judge` and `run_custom` against a scripted sandbox (no Docker).

Covers every verdict, the precedence in `JudgeResult`'s docstring, the IE paths, rules
with and without analysis, the jobs the pipeline builds and the limits it derives.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from clern.judge.checkers import CheckOutcome
from clern.judge.pipeline import (
    MAX_CPU_TIME_MS,
    MAX_OUTPUT_BYTES,
    MAX_WALL_TIME_MS,
    JudgeSettings,
    debug_limits,
    output_cap,
    release_limits,
    wall_time_ms,
)
from clern.judge.result import (
    Efficiency,
    JudgeResult,
    Phase,
    ReferenceData,
    SanitizerKind,
)
from clern.judge.rules import RuleKind, Rules
from clern.judge.verdicts import Verdict
from clern.sandbox.base import JobTooLarge, SandboxError, SandboxTimeout
from clern.sandbox.models import CompileResult, Limits, Report, RunStatus, SourceFacts
from clern.sandbox.presets import SANITIZER_EXIT_CODE, SANITIZER_RUN_ENV
from clern.tasks import FunctionTask, TaskLimits, TaskTest

if TYPE_CHECKING:
    from conftest import Kit

SETTINGS = JudgeSettings()
EXPECTED = [b"1\n", b"2\n"]


def reference(expected: list[bytes] = EXPECTED) -> ReferenceData:
    return ReferenceData(
        expected=expected,
        efficiency=Efficiency(cpu_time_ms=2.0, max_rss_kb=1000, instructions=1000),
        facts=SourceFacts(constructs={}, calls={}, includes=[], functions=[]),
    )


async def judge_with(
    kit: type[Kit],
    *responses: object,
    task: object = None,
    expected: list[bytes] = EXPECTED,
    settings: JudgeSettings | None = None,
) -> tuple[JudgeResult, object]:
    task = task or kit.make_task()
    course = kit.make_course(task)
    sandbox = kit.ScriptedSandbox(*responses)  # type: ignore[arg-type]
    result = await kit.judge(sandbox, settings).judge(
        course,
        task,  # type: ignore[arg-type]
        "int main(void) { return 0; }\n",
        reference(expected),
    )
    assert not sandbox.responses, "the pipeline did not run every scripted job"
    return result, sandbox


def correct(kit: type[Kit], **extra: object) -> object:
    return kit.Answer(runs=[kit.Run(stdout=b"1\n", **extra), kit.Run(stdout=b"2\n", **extra)])  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# OK, jobs and limits
# --------------------------------------------------------------------------------------


async def test_a_correct_solution_is_ok_with_efficiency(kit: type[Kit]) -> None:
    release = kit.Answer(
        runs=[
            kit.Run(stdout=b"1\n", cpu_time_ms=3.0, max_rss_kb=1100, instructions=500),
            kit.Run(stdout=b"2\n", cpu_time_ms=4.0, max_rss_kb=1300, instructions=700),
        ]
    )
    result, _ = await judge_with(kit, correct(kit), release)
    assert result.verdict is Verdict.OK
    assert result.phase is None
    assert result.failed_test is None
    assert result.error is None
    assert result.facts is not None
    assert result.analysis_error is None
    assert result.violations == []
    assert result.debug is not None
    assert result.release is not None
    assert result.debug.verdict is Verdict.OK
    assert result.release.verdict is Verdict.OK
    assert [t.verdict for t in result.release.tests] == [Verdict.OK, Verdict.OK]
    assert [t.check.outcome for t in result.release.tests if t.check] == [CheckOutcome.OK] * 2
    assert result.efficiency == Efficiency(cpu_time_ms=7.0, max_rss_kb=1300, instructions=1200)
    assert result.duration_ms >= 0


async def test_the_jobs_follow_the_course_standard_and_the_phases(kit: type[Kit]) -> None:
    task = kit.make_task(limits=TaskLimits(cpu_time_ms=500, memory_mb=32))
    _, sandbox = await judge_with(kit, correct(kit), correct(kit), task=task)
    debug, release = sandbox.jobs  # type: ignore[attr-defined]

    assert debug.analysis is not None
    assert debug.analysis.file == "solution.c"
    assert debug.analysis.flags == ["-std=c11", "-D__NO_CTYPE"]
    assert debug.build is not None
    assert debug.build.flags[0] == "-std=c11"
    assert "-fsanitize=address,undefined" in debug.build.flags
    assert "-fno-sanitize-recover=all" in debug.build.flags
    assert "-O0" in debug.build.flags
    assert debug.run_env == SANITIZER_RUN_ENV
    assert debug.count_instructions is False
    assert [(t.id, t.stdin) for t in debug.tests] == [("0", b"1\n"), ("1", b"2\n")]
    assert debug.limits == Limits(
        cpu_time_ms=500 * 5 + 1000,
        wall_time_ms=(500 * 5 + 1000) * 2 + 1000,
        memory_kb=(32 * 2 + 128) * 1024,
        output_bytes=64 * 1024,
        stack_kb=4 * 8192,
    )

    assert release.analysis is None
    assert release.build is not None
    assert release.build.flags == ["-std=c11", "-Wall", "-Wextra", "-pedantic", "-O2"]
    assert release.run_env == {}
    assert release.count_instructions is True
    assert release.tests == debug.tests
    assert release.limits == Limits(
        cpu_time_ms=500, wall_time_ms=2000, memory_kb=32 * 1024, output_bytes=64 * 1024
    )


async def test_the_output_cap_follows_the_longest_expected_output(kit: type[Kit]) -> None:
    long = b"x" * 100_000 + b"\n"
    answer = kit.Answer(runs=[kit.Run(stdout=long), kit.Run(stdout=b"2\n")])
    result, sandbox = await judge_with(kit, answer, answer, expected=[long, b"2\n"])
    assert result.verdict is Verdict.OK
    assert [job.limits.output_bytes for job in sandbox.jobs] == [2 * len(long)] * 2  # type: ignore[attr-defined]


def test_output_cap() -> None:
    assert output_cap([], SETTINGS) == 64 * 1024
    assert output_cap([b"x" * 100], SETTINGS) == 64 * 1024
    assert output_cap([b"", b"x" * 40_000], SETTINGS) == 80_000
    assert output_cap([b"x" * (5 * 1024 * 1024)], SETTINGS) == MAX_OUTPUT_BYTES
    assert output_cap([b"x" * 100], JudgeSettings(min_output_bytes=1000)) == 1000


def test_limits_are_derived_and_clamped() -> None:
    assert wall_time_ms(1000, SETTINGS) == 3000
    assert wall_time_ms(100_000, SETTINGS) == MAX_WALL_TIME_MS
    heavy = TaskLimits(cpu_time_ms=10_000, memory_mb=256)
    debug = debug_limits(heavy, 1000, SETTINGS)
    assert (debug.cpu_time_ms, debug.wall_time_ms) == (51_000, 103_000)
    clamped = debug_limits(heavy, 1000, JudgeSettings(debug_cpu_factor=10))
    assert (clamped.cpu_time_ms, clamped.wall_time_ms) == (MAX_CPU_TIME_MS, MAX_WALL_TIME_MS)
    assert debug.memory_kb == 384 * 1024  # the cap
    release = release_limits(heavy, 1000, SETTINGS)
    assert (release.cpu_time_ms, release.wall_time_ms) == (10_000, 21_000)
    assert release.memory_kb == 256 * 1024


def test_the_bounds_match_the_sandbox_contract() -> None:
    Limits(
        cpu_time_ms=MAX_CPU_TIME_MS, wall_time_ms=MAX_WALL_TIME_MS, output_bytes=MAX_OUTPUT_BYTES
    )
    for field, value in (
        ("cpu_time_ms", MAX_CPU_TIME_MS + 1),
        ("wall_time_ms", MAX_WALL_TIME_MS + 1),
        ("output_bytes", MAX_OUTPUT_BYTES + 1),
    ):
        with pytest.raises(ValueError, match=field):
            Limits(**{field: value})


# --------------------------------------------------------------------------------------
# Per-test verdicts in the debug phase
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("run", "verdict"),
    [
        ({"status": RunStatus.OUTPUT_LIMIT, "exit_code": None}, Verdict.OL),
        ({"stdout": b"1\n", "stdout_truncated": True}, Verdict.OL),
        ({"status": RunStatus.TIME_LIMIT, "exit_code": None}, Verdict.TL),
        ({"status": RunStatus.MEMORY_LIMIT, "exit_code": None}, Verdict.ML),
        ({"status": RunStatus.SIGNALED, "exit_code": None, "signal": 6}, Verdict.RE),
        ({"stdout": b"1\n", "exit_code": 1}, Verdict.RE),
        ({"stdout": b"7\n"}, Verdict.WA),
        ({"stdout": b""}, Verdict.WA),
        ({"stdout": b" 1\n"}, Verdict.PE),
    ],
)
async def test_debug_verdicts(kit: type[Kit], run: dict[str, object], verdict: Verdict) -> None:
    answer = kit.Answer(runs=[kit.Run(**run), kit.Run(stdout=b"2\n")])  # type: ignore[arg-type]
    result, sandbox = await judge_with(kit, answer)
    assert result.verdict is verdict
    assert result.phase is Phase.DEBUG
    assert result.failed_test == 0
    assert result.release is None
    assert result.efficiency is None
    assert len(sandbox.jobs) == 1  # type: ignore[attr-defined]
    assert result.debug is not None
    first = result.debug.tests[0]
    assert first.verdict is verdict
    assert result.debug.tests[1].verdict is Verdict.OK
    assert (first.check is not None) == (verdict in (Verdict.WA, Verdict.PE))


async def test_the_first_failing_test_decides(kit: type[Kit]) -> None:
    answer = kit.Answer(
        runs=[kit.Run(stdout=b"1\n"), kit.Run(status=RunStatus.TIME_LIMIT, exit_code=None)]
    )
    task = kit.make_task(tests=[TaskTest(stdin="1"), TaskTest(stdin="2"), TaskTest(stdin="3")])
    result, _ = await judge_with(kit, answer, task=task, expected=[b"1\n", b"2\n", b"3\n"])
    assert result.verdict is Verdict.TL
    assert result.failed_test == 1
    assert result.debug is not None
    assert [t.verdict for t in result.debug.tests] == [Verdict.OK, Verdict.TL, Verdict.TL]


@pytest.mark.parametrize(
    ("case", "verdict", "kind"),
    [
        ("heap_overflow", Verdict.SAN, SanitizerKind.HEAP_BUFFER_OVERFLOW),
        ("use_after_free", Verdict.SAN, SanitizerKind.USE_AFTER_FREE),
        ("leak", Verdict.SAN, SanitizerKind.MEMORY_LEAK),
        ("signed_overflow", Verdict.SAN, SanitizerKind.INTEGER_OVERFLOW),
        ("index_out_of_bounds", Verdict.SAN, SanitizerKind.INDEX_OUT_OF_BOUNDS),
        ("bool_load", Verdict.SAN, SanitizerKind.OTHER),
        ("null_load", Verdict.RE, SanitizerKind.NULL_DEREFERENCE),
        ("wild_pointer", Verdict.RE, SanitizerKind.SEGFAULT),
        ("stack_overflow", Verdict.RE, SanitizerKind.STACK_OVERFLOW),
        ("divide_by_zero", Verdict.RE, SanitizerKind.DIVISION_BY_ZERO),
    ],
)
async def test_sanitizer_findings(
    kit: type[Kit], case: str, verdict: Verdict, kind: SanitizerKind
) -> None:
    run = kit.Run(stdout=b"", stderr=kit.fixture_stderr(case), exit_code=SANITIZER_EXIT_CODE)
    result, _ = await judge_with(kit, kit.Answer(runs=[run]))
    assert result.verdict is verdict
    assert result.phase is Phase.DEBUG
    assert result.debug is not None
    finding = result.debug.tests[0].sanitizer
    assert finding is not None
    assert finding.kind is kind
    assert finding.file == "solution.c"
    assert result.debug.tests[0].check is None


async def test_a_leak_is_san_even_though_stdout_was_lost(kit: type[Kit]) -> None:
    # The program printed the right answer, but LSan's _exit dropped the stdio buffer.
    run = kit.Run(stdout=b"", stderr=kit.fixture_stderr("leak"), exit_code=SANITIZER_EXIT_CODE)
    result, _ = await judge_with(kit, kit.Answer(runs=[run]))
    assert result.verdict is Verdict.SAN


@pytest.mark.parametrize(
    ("stderr", "exit_code"),
    [
        (b"", SANITIZER_EXIT_CODE),  # the code alone is not a finding
        (b"==1==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x1\n", 1),
        (b"solution.c:1:1: runtime error: division by zero\n", 1),
    ],
)
async def test_look_alikes_are_plain_runtime_errors(
    kit: type[Kit], stderr: bytes, exit_code: int
) -> None:
    run = kit.Run(stdout=b"1\n", stderr=stderr, exit_code=exit_code)
    result, _ = await judge_with(kit, kit.Answer(runs=[run]))
    assert result.verdict is Verdict.RE
    assert result.debug is not None
    assert result.debug.tests[0].sanitizer is None


async def test_findings_are_not_looked_for_in_the_release_phase(kit: type[Kit]) -> None:
    fake = kit.Run(
        stdout=b"1\n",
        stderr=kit.fixture_stderr("heap_overflow"),
        exit_code=SANITIZER_EXIT_CODE,
    )
    result, _ = await judge_with(kit, correct(kit), kit.Answer(runs=[fake]))
    assert result.verdict is Verdict.RE
    assert result.phase is Phase.RELEASE
    assert result.release is not None
    assert result.release.tests[0].sanitizer is None


# --------------------------------------------------------------------------------------
# Precedence
# --------------------------------------------------------------------------------------

LOOP_RULES = Rules(forbid=["loop"])


async def test_ce_beats_everything_but_ie(kit: type[Kit]) -> None:
    facts = kit.make_facts(constructs={"function_def": [3], "for": [5]})
    answer = kit.Answer(compile_ok=False, compile_output="error: expected ';'", facts=facts)
    result, sandbox = await judge_with(kit, answer, task=kit.make_task(rules=LOOP_RULES))
    assert result.verdict is Verdict.CE
    assert result.phase is None
    assert result.debug is not None
    assert result.debug.verdict is Verdict.CE
    assert result.debug.tests == []
    assert result.debug.compile.output == "error: expected ';'"
    assert [v.item for v in result.violations] == ["loop"]  # still reported
    assert result.release is None
    assert len(sandbox.jobs) == 1  # type: ignore[attr-defined]


async def test_rv_beats_the_debug_verdict_and_tests_are_still_reported(kit: type[Kit]) -> None:
    facts = kit.make_facts(constructs={"function_def": [3], "while": [5, 9]})
    answer = kit.Answer(runs=[kit.Run(stdout=b"wrong\n")], facts=facts)
    result, sandbox = await judge_with(kit, answer, task=kit.make_task(rules=LOOP_RULES))
    assert result.verdict is Verdict.RV
    assert result.phase is None
    assert result.failed_test is None
    [violation] = result.violations
    assert (violation.kind, violation.item, violation.lines) == (RuleKind.FORBID, "loop", [5, 9])
    assert result.debug is not None
    assert result.debug.verdict is Verdict.WA
    assert result.debug.failed_test == 0
    assert result.release is None
    assert len(sandbox.jobs) == 1  # type: ignore[attr-defined]


async def test_rv_skips_the_release_phase_even_when_tests_pass(kit: type[Kit]) -> None:
    answer = correct(kit)
    answer.facts = kit.make_facts(constructs={"function_def": [3]})  # type: ignore[attr-defined]
    rules = Rules(require=["recursion"], max_count={"op:+": 0})
    result, _ = await judge_with(kit, answer, task=kit.make_task(rules=rules))
    assert result.verdict is Verdict.RV
    assert [(v.kind, v.item) for v in result.violations] == [(RuleKind.REQUIRE, "recursion")]
    assert result.debug is not None
    assert result.debug.verdict is Verdict.OK
    assert result.release is None


async def test_max_count(kit: type[Kit]) -> None:
    answer = correct(kit)
    answer.facts = kit.make_facts(constructs={"function_def": [3], "for": [4], "while": [8]})  # type: ignore[attr-defined]
    result, _ = await judge_with(
        kit, answer, task=kit.make_task(rules=Rules(max_count={"loop": 1}))
    )
    assert result.verdict is Verdict.RV
    [violation] = result.violations
    assert (violation.kind, violation.count, violation.bound) == (RuleKind.MAX_COUNT, 2, 1)


async def test_a_failed_analysis_is_rv_when_the_task_has_rules(kit: type[Kit]) -> None:
    answer = correct(kit)
    answer.facts = None  # type: ignore[attr-defined]
    result, sandbox = await judge_with(kit, answer, task=kit.make_task(rules=LOOP_RULES))
    assert result.verdict is Verdict.RV
    assert result.facts is None
    assert result.analysis_error == "solution.c:1:1: error: expected expression"
    assert result.violations == []
    assert result.release is None
    assert len(sandbox.jobs) == 1  # type: ignore[attr-defined]


async def test_a_failed_analysis_is_no_error_without_rules(kit: type[Kit]) -> None:
    answer = correct(kit)
    answer.facts = None  # type: ignore[attr-defined]
    result, _ = await judge_with(kit, answer, correct(kit))
    assert result.verdict is Verdict.OK
    assert result.facts is None
    assert result.analysis_error is not None  # recorded, but it decides nothing


async def test_ce_beats_a_failed_analysis(kit: type[Kit]) -> None:
    answer = kit.Answer(compile_ok=False, compile_output="error", facts=None)
    result, _ = await judge_with(kit, answer, task=kit.make_task(rules=LOOP_RULES))
    assert result.verdict is Verdict.CE


async def test_the_release_phase_decides_after_a_clean_debug_phase(kit: type[Kit]) -> None:
    release = kit.Answer(runs=[kit.Run(stdout=b"1\n"), kit.Run(stdout=b"0\n")])
    result, _ = await judge_with(kit, correct(kit), release)
    assert result.verdict is Verdict.WA
    assert result.phase is Phase.RELEASE
    assert result.failed_test == 1
    assert result.debug is not None
    assert result.debug.verdict is Verdict.OK
    assert result.efficiency is not None  # every test ran to completion


@pytest.mark.parametrize(
    ("status", "verdict"),
    [
        (RunStatus.TIME_LIMIT, Verdict.TL),
        (RunStatus.MEMORY_LIMIT, Verdict.ML),
        (RunStatus.SIGNALED, Verdict.RE),
    ],
)
async def test_release_limits(kit: type[Kit], status: RunStatus, verdict: Verdict) -> None:
    release = kit.Answer(
        runs=[kit.Run(stdout=b"1\n"), kit.Run(status=status, exit_code=None, signal=11)]
    )
    result, _ = await judge_with(kit, correct(kit), release)
    assert result.verdict is verdict
    assert result.phase is Phase.RELEASE
    assert result.failed_test == 1
    assert result.efficiency is None  # not every test completed


async def test_instructions_are_none_unless_every_test_was_counted(kit: type[Kit]) -> None:
    release = kit.Answer(
        runs=[kit.Run(stdout=b"1\n", instructions=10), kit.Run(stdout=b"2\n", instructions=None)]
    )
    result, _ = await judge_with(kit, correct(kit), release)
    assert result.efficiency is not None
    assert result.efficiency.instructions is None


async def test_a_release_build_failure_is_ce(kit: type[Kit]) -> None:
    release = kit.Answer(compile_ok=False, compile_output="cc1: out of memory")
    result, _ = await judge_with(kit, correct(kit), release)
    assert result.verdict is Verdict.CE
    assert result.phase is None
    assert result.release is not None
    assert result.release.verdict is Verdict.CE
    assert result.efficiency is None


# --------------------------------------------------------------------------------------
# IE
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (SandboxError("docker is gone"), "sandbox_error"),
        (SandboxTimeout("deadline of 40 s"), "sandbox_timeout"),
        (JobTooLarge("too big"), "job_too_large"),
        (RuntimeError("a bug"), "internal_error"),
    ],
)
async def test_sandbox_failures_are_ie(kit: type[Kit], failure: Exception, code: str) -> None:
    result, _ = await judge_with(kit, failure)
    assert result.verdict is Verdict.IE
    assert result.error is not None
    assert result.error.startswith(f"{code}: ")
    assert result.debug is None
    assert result.phase is None


def _mismatched(kit: type[Kit], change: str) -> object:
    def respond(job: object) -> Report:
        report: Report = correct(kit)(job)  # type: ignore[operator]
        if change == "error":
            return report.model_copy(update={"error": "internal error: KeyError"})
        if change == "tests":
            return report.model_copy(update={"tests": report.tests[:1]})
        if change == "ids":
            return report.model_copy(update={"tests": list(reversed(report.tests))})
        if change == "compile":
            return report.model_copy(update={"compile": None, "tests": []})
        if change == "analysis":
            return report.model_copy(update={"analysis": None})
        raise AssertionError(change)

    return respond


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("error", "supervisor_error"),
        ("tests", "report_mismatch"),
        ("ids", "report_mismatch"),
        ("compile", "report_mismatch"),
        ("analysis", "report_mismatch"),
    ],
)
async def test_bad_reports_are_ie(kit: type[Kit], change: str, code: str) -> None:
    result, _ = await judge_with(kit, _mismatched(kit, change))
    assert result.verdict is Verdict.IE
    assert result.error is not None
    assert result.error.startswith(f"{code}: ")


async def test_ie_in_the_release_phase_keeps_the_debug_phase(kit: type[Kit]) -> None:
    result, _ = await judge_with(kit, correct(kit), SandboxTimeout("deadline"))
    assert result.verdict is Verdict.IE
    assert result.debug is not None
    assert result.debug.verdict is Verdict.OK
    assert result.release is None
    assert result.facts is not None


async def test_ie_beats_rv(kit: type[Kit]) -> None:
    facts = kit.make_facts(constructs={"function_def": [3], "for": [5]})
    report = kit.Answer(facts=facts, error="internal error")
    result, _ = await judge_with(kit, report, task=kit.make_task(rules=LOOP_RULES))
    assert result.verdict is Verdict.IE


async def test_a_reference_of_the_wrong_length_is_ie_without_a_sandbox_job(
    kit: type[Kit],
) -> None:
    result, sandbox = await judge_with(kit, expected=[b"1\n"])
    assert result.verdict is Verdict.IE
    assert result.error is not None
    assert result.error.startswith("reference_mismatch: ")
    assert sandbox.jobs == []  # type: ignore[attr-defined]


# --------------------------------------------------------------------------------------
# Function tasks
# --------------------------------------------------------------------------------------

HARNESS = (
    '#include <stdio.h>\nint twice(int n);\n#include "solution.c"\nint main(void) { return 0; }\n'
)


def function_task() -> FunctionTask:
    return FunctionTask(
        id="twice",
        title="Twice",
        difficulty=1,
        concepts=["output"],
        statement="Double it.",
        function="twice",
        solution="int twice(int n)\n{\n    return 2 * n;\n}\n",
        harness=HARNESS,
        tests=[TaskTest(stdin="1\n"), TaskTest(stdin="2\n")],
    )


async def test_function_tasks_build_the_harness_and_require_the_function(
    kit: type[Kit],
) -> None:
    task = function_task()
    without = kit.make_facts(constructs={"function_def": [1]}, functions=[("thrice", 1, [])])
    answer = correct(kit)
    answer.facts = without  # type: ignore[attr-defined]
    result, sandbox = await judge_with(kit, answer, task=task)
    [job] = sandbox.jobs  # type: ignore[attr-defined]
    assert set(job.files) == {"solution.c", "harness.c"}
    assert job.files["harness.c"] == HARNESS
    assert job.build.sources == ["harness.c"]
    assert job.analysis.file == "solution.c"
    assert result.verdict is Verdict.RV
    assert [(v.kind, v.item) for v in result.violations] == [(RuleKind.REQUIRE, "function:twice")]


# --------------------------------------------------------------------------------------
# run_custom
# --------------------------------------------------------------------------------------


async def test_run_custom(kit: type[Kit]) -> None:
    task = kit.make_task()
    sandbox = kit.ScriptedSandbox(kit.Answer(runs=[kit.Run(stdout=b"hi\n", stderr=b"dbg\n")]))
    result = await kit.judge(sandbox).run_custom(kit.make_course(task), task, "src", b"in\n")
    assert result.compile.ok
    assert result.status is RunStatus.EXITED
    assert result.exit_code == 0
    assert (result.stdout, result.stderr) == (b"hi\n", b"dbg\n")
    assert result.sanitizer is None
    assert result.error is None
    [job] = sandbox.jobs
    assert job.analysis is None
    assert [(t.id, t.stdin) for t in job.tests] == [("custom", b"in\n")]
    assert job.run_env == SANITIZER_RUN_ENV
    assert job.build is not None
    assert "-fsanitize=address,undefined" in job.build.flags
    assert job.limits == debug_limits(task.limits, 64 * 1024, SETTINGS)


async def test_run_custom_reports_a_finding(kit: type[Kit]) -> None:
    task = kit.make_task()
    run = kit.Run(stderr=kit.fixture_stderr("double_free"), exit_code=SANITIZER_EXIT_CODE)
    sandbox = kit.ScriptedSandbox(kit.Answer(runs=[run]))
    result = await kit.judge(sandbox).run_custom(kit.make_course(task), task, "src", b"")
    assert result.sanitizer is not None
    assert result.sanitizer.kind is SanitizerKind.DOUBLE_FREE


async def test_run_custom_without_a_binary(kit: type[Kit]) -> None:
    task = kit.make_task()
    sandbox = kit.ScriptedSandbox(kit.Answer(compile_ok=False, compile_output="error: x"))
    result = await kit.judge(sandbox).run_custom(kit.make_course(task), task, "src", b"")
    assert not result.compile.ok
    assert result.compile.output == "error: x"
    assert result.status is None
    assert result.error is None


@pytest.mark.parametrize(
    "failure", [SandboxError("gone"), RuntimeError("bug"), "supervisor", "mismatch"]
)
async def test_run_custom_never_raises(kit: type[Kit], failure: object) -> None:
    task = kit.make_task()
    if failure == "supervisor":
        response: object = kit.Answer(error="internal error")
    elif failure == "mismatch":  # a binary but no result for the custom run
        response = Report(compile=CompileResult(ok=True, duration_ms=1.0, output=""), tests=[])
    else:
        response = failure
    sandbox = kit.ScriptedSandbox(response)  # type: ignore[arg-type]
    result = await kit.judge(sandbox).run_custom(kit.make_course(task), task, "src", b"")
    assert result.error is not None
    assert result.status is None
    assert result.compile is None
