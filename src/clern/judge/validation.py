"""Validating an authored task end to end: the gate that keeps unsound tasks out.

`validate_task` runs the task's reference through both phases of the pipeline, checks
the task's tests and its wrong solutions and starter, and returns every problem found.
Each problem has a stable `code` (the constants below) and a `detail` for the author;
tests are named as in task.yaml, `tests[i]` (0-based).

Code tasks:

- the reference builds in both phases without any compiler output, passes its own rules
  and uses only what the lesson and the earlier ones introduce (`check_gating`);
- in the debug phase every test exits 0 with no sanitizer finding and no truncation; in
  the release phase every test exits 0 within the task's limits using at most
  `JudgeSettings.headroom` of the CPU and memory limits;
- debug and release outputs agree under the task's checker; the expected outputs are the
  release outputs; no two tests are identical and no expected output is empty;
- every wrong solution and the starter, judged like submissions, are not `OK` (and a
  wrong solution must compile, or it proves nothing about the tests).

Predict tasks: the program builds without output, uses only introduced material, exits 0
in both phases with identical, non-empty, untruncated output and no sanitizer finding;
no distractor equals that output under the task's checker.
"""

from collections.abc import Sequence
from typing import Final

from clern.judge.checkers import check_output
from clern.judge.gating import GatingFinding, check_gating
from clern.judge.pipeline import (
    EMPTY_FACTS,
    PlatformError,
    SandboxJudge,
    debug_limits,
    efficiency_of,
    phase_outcomes,
    release_limits,
    task_test_cases,
)
from clern.judge.result import (
    Phase,
    PredictReference,
    ReferenceData,
    TaskValidation,
    TestOutcome,
    ValidationProblem,
)
from clern.judge.rules import RuleKind, Violation, check_rules
from clern.judge.verdicts import Verdict
from clern.sandbox.models import CompileResult, Report, RunStatus, SourceFacts, TestCase
from clern.tasks.course import Course, Lesson
from clern.tasks.models import CodeTask, PredictTask, TaskLimits

SANDBOX_ERROR: Final = "sandbox_error"
"""The platform failed while validating; nothing can be said about the task."""
DUPLICATE_TEST: Final = "duplicate_test"
EMPTY_EXPECTED_OUTPUT: Final = "empty_expected_output"
REFERENCE_COMPILE_ERROR: Final = "reference_compile_error"
REFERENCE_COMPILER_OUTPUT: Final = "reference_compiler_output"
"""Warnings (or any other diagnostics) when building the reference."""
REFERENCE_ANALYSIS_ERROR: Final = "reference_analysis_error"
REFERENCE_RULE_VIOLATION: Final = "reference_rule_violation"
REFERENCE_NOT_INTRODUCED: Final = "reference_not_introduced"
"""Concept gating: the reference uses a construct, header or function not introduced yet."""
REFERENCE_RUNTIME_ERROR: Final = "reference_runtime_error"
REFERENCE_SANITIZER_FINDING: Final = "reference_sanitizer_finding"
REFERENCE_OUTPUT_TRUNCATED: Final = "reference_output_truncated"
REFERENCE_TIME_LIMIT: Final = "reference_time_limit"
REFERENCE_MEMORY_LIMIT: Final = "reference_memory_limit"
REFERENCE_SLOW: Final = "reference_slow"
"""The reference uses more than the allowed share of the CPU limit."""
REFERENCE_MEMORY_HEAVY: Final = "reference_memory_heavy"
"""The reference uses more than the allowed share of the memory limit."""
REFERENCE_UNSTABLE: Final = "reference_unstable"
"""Debug and release outputs of the reference differ."""
WRONG_SOLUTION_PASSED: Final = "wrong_solution_passed"
WRONG_SOLUTION_DOES_NOT_COMPILE: Final = "wrong_solution_does_not_compile"
STARTER_PASSES: Final = "starter_passes"
DISTRACTOR_MATCHES_OUTPUT: Final = "distractor_matches_output"

PROBLEM_CODES: Final = frozenset(
    {
        SANDBOX_ERROR,
        DUPLICATE_TEST,
        EMPTY_EXPECTED_OUTPUT,
        REFERENCE_COMPILE_ERROR,
        REFERENCE_COMPILER_OUTPUT,
        REFERENCE_ANALYSIS_ERROR,
        REFERENCE_RULE_VIOLATION,
        REFERENCE_NOT_INTRODUCED,
        REFERENCE_RUNTIME_ERROR,
        REFERENCE_SANITIZER_FINDING,
        REFERENCE_OUTPUT_TRUNCATED,
        REFERENCE_TIME_LIMIT,
        REFERENCE_MEMORY_LIMIT,
        REFERENCE_SLOW,
        REFERENCE_MEMORY_HEAVY,
        REFERENCE_UNSTABLE,
        WRONG_SOLUTION_PASSED,
        WRONG_SOLUTION_DOES_NOT_COMPILE,
        STARTER_PASSES,
        DISTRACTOR_MATCHES_OUTPUT,
    }
)

DETAIL_LIMIT = 2000
"""Compiler output and other quoted text in a detail is cut to this many characters."""

_RUN_PROBLEMS: Final = {
    Verdict.OL: REFERENCE_OUTPUT_TRUNCATED,
    Verdict.TL: REFERENCE_TIME_LIMIT,
    Verdict.ML: REFERENCE_MEMORY_LIMIT,
    Verdict.RE: REFERENCE_RUNTIME_ERROR,
    Verdict.SAN: REFERENCE_SANITIZER_FINDING,
}


def _quote(text: str) -> str:
    text = text.strip()
    return text if len(text) <= DETAIL_LIMIT else text[:DETAIL_LIMIT] + " [...]"


def _lines(lines: Sequence[int]) -> str:
    if not lines:
        return ""
    word = "line" if len(lines) == 1 else "lines"
    return f" on {word} " + ", ".join(map(str, lines))


class _Problems:
    def __init__(self) -> None:
        self.items: list[ValidationProblem] = []
        self._compiler_outputs: set[str] = set()

    def add(self, code: str, detail: str) -> None:
        self.items.append(ValidationProblem(code=code, detail=detail))

    def __bool__(self) -> bool:
        return bool(self.items)

    # -- reports ------------------------------------------------------------------------

    def compile(self, phase: Phase, compile_result: CompileResult) -> bool:
        """Report a failed build or any compiler output; True when the build succeeded."""
        if not compile_result.ok:
            reason = "timed out" if compile_result.timed_out else "failed"
            self.add(
                REFERENCE_COMPILE_ERROR,
                f"{phase.value} build {reason}: {_quote(compile_result.output)}",
            )
            return False
        output = compile_result.output.strip()
        if output and output not in self._compiler_outputs:  # each text once for both phases
            self._compiler_outputs.add(output)
            self.add(
                REFERENCE_COMPILER_OUTPUT,
                f"{phase.value} build: {_quote(compile_result.output)}",
            )
        return True

    def run(self, phase: Phase, label: str, outcome: TestOutcome) -> bool:
        """Report a run that did not exit cleanly; True when it did."""
        code = _RUN_PROBLEMS.get(outcome.verdict)
        if code is None:
            return True
        where = f"{label}, {phase.value} phase"
        finding = outcome.sanitizer
        if finding is not None:
            location = f" at {finding.file}:{finding.line}" if finding.line is not None else ""
            self.add(code, f"{where}: {finding.kind.value}{location}: {finding.message}")
        elif outcome.status is RunStatus.SIGNALED:
            self.add(code, f"{where}: killed by signal {outcome.signal}")
        elif outcome.verdict is Verdict.RE:
            self.add(code, f"{where}: exit code {outcome.exit_code}")
        else:
            self.add(
                code,
                f"{where}: {outcome.status.value} (cpu {outcome.cpu_time_ms:.0f} ms, "
                f"max rss {outcome.max_rss_kb} KB)",
            )
        return False

    def analysis(
        self,
        report: Report,
        course: Course,
        lesson: Lesson,
        task: CodeTask | PredictTask,
    ) -> SourceFacts | None:
        """Report a failed analysis, rule violations and gating findings; return the facts."""
        assert report.analysis is not None
        if not report.analysis.ok or report.analysis.facts is None:
            self.add(REFERENCE_ANALYSIS_ERROR, _quote(report.analysis.error))
            return None
        facts = report.analysis.facts
        if not isinstance(task, PredictTask):
            for violation in check_rules(task.effective_rules(), facts):
                self.add(REFERENCE_RULE_VIOLATION, _describe_violation(violation))
        for finding in check_gating(facts, course.allowed_for(lesson.id)):
            self.add(REFERENCE_NOT_INTRODUCED, _describe_gating(finding, lesson))
        return facts


def _describe_violation(violation: Violation) -> str:
    if violation.kind is RuleKind.FORBID:
        return f"forbid {violation.item!r}: used{_lines(violation.lines)}"
    if violation.kind is RuleKind.REQUIRE:
        return f"require {violation.item!r}: not used"
    return (
        f"max_count {violation.item!r} is {violation.bound}: used {violation.count} times"
        f"{_lines(violation.lines)}"
    )


def _describe_gating(finding: GatingFinding, lesson: Lesson) -> str:
    return (
        f"{finding.kind.value} {finding.name!r}{_lines(finding.lines)} is not introduced by "
        f"lesson {lesson.id!r} or an earlier one"
    )


def _test_label(task: CodeTask, index: int) -> str:
    name = task.tests[index].name
    return f"tests[{index}]" + (f" ({name})" if name else "")


def _duplicate_tests(task: CodeTask, problems: _Problems) -> None:
    seen: dict[tuple[bytes, tuple[str, ...]], int] = {}
    for index, test in enumerate(task.tests):
        key = (test.input, tuple(test.args))
        if key in seen:
            problems.add(
                DUPLICATE_TEST,
                f"{_test_label(task, index)} has the same input and arguments as "
                f"{_test_label(task, seen[key])}",
            )
        else:
            seen[key] = index


# --------------------------------------------------------------------------------------
# Code tasks
# --------------------------------------------------------------------------------------


async def _validate_code(
    judge: SandboxJudge, course: Course, lesson: Lesson, task: CodeTask
) -> TaskValidation:
    problems = _Problems()
    _duplicate_tests(task, problems)
    settings = judge.settings
    cap = settings.validation_output_bytes
    tests = task_test_cases(task)
    names = [test.name for test in task.tests]
    source = task.reference_source

    debug_job = judge.job(
        course,
        task,
        source,
        Phase.DEBUG,
        tests,
        debug_limits(task.limits, cap, settings),
        analyse=True,
    )
    try:
        debug_report = await judge.run_job(debug_job)
    except PlatformError as error:
        problems.add(SANDBOX_ERROR, f"reference, debug phase: {error}")
        return TaskValidation(problems=problems.items)
    facts = problems.analysis(debug_report, course, lesson, task)
    assert debug_report.compile is not None
    if not problems.compile(Phase.DEBUG, debug_report.compile):
        return TaskValidation(problems=problems.items)
    debug = phase_outcomes(Phase.DEBUG, debug_job, debug_report, names, None, task.checker)
    clean = [problems.run(Phase.DEBUG, _test_label(task, o.index), o) for o in debug]
    if not all(clean):
        return TaskValidation(problems=problems.items)

    release_job = judge.job(
        course,
        task,
        source,
        Phase.RELEASE,
        tests,
        release_limits(task.limits, cap, settings),
        count_instructions=True,
    )
    try:
        release_report = await judge.run_job(release_job)
    except PlatformError as error:
        problems.add(SANDBOX_ERROR, f"reference, release phase: {error}")
        return TaskValidation(problems=problems.items)
    assert release_report.compile is not None
    if not problems.compile(Phase.RELEASE, release_report.compile):
        return TaskValidation(problems=problems.items)
    release = phase_outcomes(Phase.RELEASE, release_job, release_report, names, None, task.checker)
    clean = [problems.run(Phase.RELEASE, _test_label(task, o.index), o) for o in release]
    if not all(clean):
        return TaskValidation(problems=problems.items)

    cpu_budget = task.limits.cpu_time_ms * settings.headroom
    memory_budget = task.limits.memory_mb * 1024 * settings.headroom
    for debug_outcome, outcome in zip(debug, release, strict=True):
        label = _test_label(task, outcome.index)
        if outcome.cpu_time_ms > cpu_budget:
            problems.add(
                REFERENCE_SLOW,
                f"{label}: {outcome.cpu_time_ms:.0f} ms of CPU, more than "
                f"{settings.headroom:.0%} of the {task.limits.cpu_time_ms} ms limit",
            )
        if outcome.max_rss_kb > memory_budget:
            problems.add(
                REFERENCE_MEMORY_HEAVY,
                f"{label}: {outcome.max_rss_kb} KB resident, more than "
                f"{settings.headroom:.0%} of the {task.limits.memory_mb} MB limit",
            )
        agreement = check_output(task.checker, outcome.stdout, debug_outcome.stdout)
        if not agreement.ok:
            problems.add(
                REFERENCE_UNSTABLE,
                f"{label}: the debug build's output differs from the release build's "
                f"({agreement.outcome.value}, {agreement.mismatch!r})",
            )
        if not outcome.stdout.strip():
            problems.add(EMPTY_EXPECTED_OUTPUT, f"{label}: the reference prints nothing")

    efficiency = efficiency_of(release)
    assert efficiency is not None  # every release run exited cleanly
    reference = ReferenceData(
        expected=[outcome.stdout for outcome in release],
        efficiency=efficiency,
        facts=facts if facts is not None else EMPTY_FACTS,
    )

    for name, wrong in sorted(task.wrong.items()):
        result = await judge.judge(course, task, wrong, reference)
        if result.verdict is Verdict.IE:
            problems.add(SANDBOX_ERROR, f"wrong/{name}: {result.error}")
        elif result.verdict is Verdict.OK:
            problems.add(WRONG_SOLUTION_PASSED, f"wrong/{name} passes every test")
        elif result.verdict is Verdict.CE:
            problems.add(
                WRONG_SOLUTION_DOES_NOT_COMPILE,
                f"wrong/{name} does not compile, so it does not test the tests",
            )
    if task.starter.strip():
        result = await judge.judge(course, task, task.starter, reference)
        if result.verdict is Verdict.IE:
            problems.add(SANDBOX_ERROR, f"starter: {result.error}")
        elif result.verdict is Verdict.OK:
            problems.add(STARTER_PASSES, "the starter code already passes every test")

    return TaskValidation(problems=problems.items, reference=None if problems else reference)


# --------------------------------------------------------------------------------------
# Predict tasks
# --------------------------------------------------------------------------------------


async def _validate_predict(
    judge: SandboxJudge, course: Course, lesson: Lesson, task: PredictTask
) -> TaskValidation:
    problems = _Problems()
    settings = judge.settings
    cap = settings.validation_output_bytes
    limits = TaskLimits()
    tests = [TestCase(id="0", stdin=task.input)]
    label = "the program"

    debug_job = judge.job(
        course,
        task,
        task.code,
        Phase.DEBUG,
        tests,
        debug_limits(limits, cap, settings),
        analyse=True,
    )
    try:
        debug_report = await judge.run_job(debug_job)
    except PlatformError as error:
        problems.add(SANDBOX_ERROR, f"debug phase: {error}")
        return TaskValidation(problems=problems.items)
    problems.analysis(debug_report, course, lesson, task)
    assert debug_report.compile is not None
    if not problems.compile(Phase.DEBUG, debug_report.compile):
        return TaskValidation(problems=problems.items)
    [debug] = phase_outcomes(Phase.DEBUG, debug_job, debug_report, [None], None, task.checker)
    if not problems.run(Phase.DEBUG, label, debug):
        return TaskValidation(problems=problems.items)

    release_job = judge.job(
        course, task, task.code, Phase.RELEASE, tests, release_limits(limits, cap, settings)
    )
    try:
        release_report = await judge.run_job(release_job)
    except PlatformError as error:
        problems.add(SANDBOX_ERROR, f"release phase: {error}")
        return TaskValidation(problems=problems.items)
    assert release_report.compile is not None
    if not problems.compile(Phase.RELEASE, release_report.compile):
        return TaskValidation(problems=problems.items)
    [release] = phase_outcomes(
        Phase.RELEASE, release_job, release_report, [None], None, task.checker
    )
    if not problems.run(Phase.RELEASE, label, release):
        return TaskValidation(problems=problems.items)

    expected = release.stdout
    if debug.stdout != expected:
        problems.add(
            REFERENCE_UNSTABLE,
            f"the debug build prints {_quote(repr(debug.stdout))}, "
            f"the release build {_quote(repr(expected))}",
        )
    if not expected.strip():
        problems.add(EMPTY_EXPECTED_OUTPUT, "the program prints nothing")
    for index, distractor in enumerate(task.distractors):
        if check_output(task.checker, expected, distractor.encode()).ok:
            problems.add(
                DISTRACTOR_MATCHES_OUTPUT,
                f"distractors[{index}] equals the real output under the "
                f"{task.checker.type!r} checker",
            )
    reference = PredictReference(expected=expected)
    return TaskValidation(problems=problems.items, reference=None if problems else reference)


async def validate_task(
    judge: SandboxJudge, course: Course, lesson: Lesson, task: CodeTask | PredictTask
) -> TaskValidation:
    """Every problem of `task` (see the module docstring); its reference data when none.

    Never raises for anything the task's code does; platform failures are reported as
    `sandbox_error` problems.
    """
    try:
        if isinstance(task, PredictTask):
            return await _validate_predict(judge, course, lesson, task)
        return await _validate_code(judge, course, lesson, task)
    except PlatformError as error:
        return TaskValidation(problems=[ValidationProblem(code=SANDBOX_ERROR, detail=str(error))])
