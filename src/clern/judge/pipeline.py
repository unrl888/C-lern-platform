"""The judging pipeline: `SandboxJudge` implements `clern.judge.result.Judge` on a sandbox.

A submission is judged in up to two sandbox jobs (see `clern.judge.result`):

1. **debug**: clang analysis of `task.analysis_file`, a sanitizer build, every test. The
   limits are relaxed for the sanitizers (`JudgeSettings`). Rules are checked on the
   analysis; each test gets a verdict from its run status, a sanitizer finding or the
   output checker.
2. **release**: only when the debug phase is `OK` and no rule is violated. An `-O2` build
   run with the task's own limits and instruction counting; outputs are compared again,
   so a program whose optimised build prints something else fails here.

Platform failures never escape: a sandbox error, a supervisor error or a report that does
not match its job becomes verdict `IE` with `error` set to `<code>: <detail>`.
"""

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from clern.judge.checkers import CheckerSpec, CheckResult, check_output
from clern.judge.result import (
    CustomRunResult,
    Efficiency,
    JudgeResult,
    Phase,
    PhaseResult,
    ReferenceData,
    SanitizerFinding,
    TaskValidation,
    TestOutcome,
)
from clern.judge.rules import Violation, check_rules
from clern.judge.sanitizers import is_crash, sanitizer_finding
from clern.judge.verdicts import Verdict
from clern.sandbox.base import JobTooLarge, Sandbox, SandboxError, SandboxTimeout
from clern.sandbox.models import (
    Analysis,
    Build,
    CompileResult,
    Job,
    Limits,
    Report,
    RunStatus,
    SourceFacts,
    TestCase,
    TestResult,
)
from clern.sandbox.presets import (
    SANITIZER_RUN_ENV,
    analysis_flags,
    measured_flags,
    sanitize_flags,
)
from clern.tasks.course import Course, Lesson
from clern.tasks.models import CodeTask, PredictTask, TaskLimits

MAX_CPU_TIME_MS: Final = 60_000
MAX_WALL_TIME_MS: Final = 120_000
MAX_OUTPUT_BYTES: Final = 8 * 1024 * 1024
"""Upper bounds of `clern.sandbox.models.Limits` (a test keeps them in sync)."""

DEFAULT_STACK_KB: Final = Limits().stack_kb

CUSTOM_TEST_ID: Final = "custom"


class JudgeSettings(BaseModel):
    """Numbers the pipeline derives job limits from. Defaults were measured with gcc 14
    on the sandbox image (arm64), see the comments.

    Debug build (`-O0` with ASan + UBSan) compared with the release build (`-O2`):

    - CPU: 2-3x for scanf-heavy code and qsort, ~3x for arithmetic loops, 5-8x for arrays
      and recursion, up to 14x where -O2 vectorises (a matrix product) and 25x for a
      malloc/free loop. Start-up is ~4 ms; printing a report (symbolisation) ~70-100 ms.
    - Memory: a trivial program is ~14 MB resident (release: ~1 MB); heap data grows by
      the shadow (1/8) and redzones; producing a report briefly needs 40-50 MB.
    - Stack: instrumented frames are ~2.5x larger, so recursion that fits 8 MB at -O2
      overflowed it at -O0.
    - The demo course's references: 3.5-4 ms CPU and 14-16 MB per test in the debug
      build against 0.3 ms and 1.2 MB in the release build: start-up dominates.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    debug_cpu_factor: float = Field(default=5.0, ge=1)
    debug_cpu_extra_ms: int = Field(default=1000, ge=0)
    """Debug CPU limit = task limit * factor + extra. A solution using the whole release
    limit passes if its debug build is at most ~5x slower, and the reference (which may
    use half of it) up to ~11x; the extra second covers start-up and the report."""

    debug_memory_factor: float = Field(default=2.0, ge=1)
    debug_memory_extra_mb: int = Field(default=128, ge=0)
    debug_memory_cap_mb: int = Field(default=384, gt=0)
    """Debug memory limit = min(cap, task limit * factor + extra): shadow memory, the
    32 MB quarantine and report symbolisation fit, and the cap leaves ~128 MB of the
    container's 512 MB to the supervisor and the tmpfs mounts."""

    debug_stack_factor: int = Field(default=4, ge=1)
    """Debug stack = default stack (8 MB) * factor."""

    wall_factor: float = Field(default=2.0, ge=1)
    wall_extra_ms: int = Field(default=1000, ge=0)
    """Wall-clock limit of every run = CPU limit * factor + extra (1 s CPU -> 3 s wall)."""

    min_output_bytes: int = Field(default=64 * 1024, gt=0, le=MAX_OUTPUT_BYTES)
    output_factor: float = Field(default=2.0, ge=1)
    """Output cap for judging = max(min_output_bytes, factor * longest expected output),
    at most `MAX_OUTPUT_BYTES`."""

    validation_output_bytes: int = Field(default=MAX_OUTPUT_BYTES, gt=0, le=MAX_OUTPUT_BYTES)
    """Output cap for reference runs, whose output is not known yet."""

    custom_output_bytes: int = Field(default=64 * 1024, gt=0, le=MAX_OUTPUT_BYTES)
    """Output cap for `run_custom`."""

    debug_build_timeout_ms: int = Field(default=20_000, gt=0, le=60_000)
    release_build_timeout_ms: int = Field(default=10_000, gt=0, le=60_000)

    headroom: float = Field(default=0.5, gt=0, le=1)
    """Validation: the reference may use at most this share of the CPU and memory limit."""


# --------------------------------------------------------------------------------------
# Limits and jobs
# --------------------------------------------------------------------------------------


def wall_time_ms(cpu_time_ms: int, settings: JudgeSettings) -> int:
    wall = math.ceil(cpu_time_ms * settings.wall_factor) + settings.wall_extra_ms
    return min(MAX_WALL_TIME_MS, max(wall, cpu_time_ms))


def output_cap(expected: Sequence[bytes], settings: JudgeSettings) -> int:
    """The output cap for judging against `expected`: never below what a correct answer
    needs (twice the longest expected output, at least `min_output_bytes`), within the
    sandbox's maximum."""
    longest = max((len(output) for output in expected), default=0)
    wanted = max(settings.min_output_bytes, math.ceil(settings.output_factor * longest))
    return min(MAX_OUTPUT_BYTES, wanted)


def release_limits(limits: TaskLimits, output_bytes: int, settings: JudgeSettings) -> Limits:
    """The task's real limits; wall-clock time derived from CPU time."""
    cpu = min(MAX_CPU_TIME_MS, limits.cpu_time_ms)
    return Limits(
        cpu_time_ms=cpu,
        wall_time_ms=wall_time_ms(cpu, settings),
        memory_kb=limits.memory_mb * 1024,
        output_bytes=output_bytes,
    )


def debug_limits(limits: TaskLimits, output_bytes: int, settings: JudgeSettings) -> Limits:
    """The task's limits relaxed for a sanitizer build (see `JudgeSettings`)."""
    cpu = math.ceil(limits.cpu_time_ms * settings.debug_cpu_factor) + settings.debug_cpu_extra_ms
    cpu = min(MAX_CPU_TIME_MS, cpu)
    memory_mb = math.ceil(limits.memory_mb * settings.debug_memory_factor)
    memory_mb = min(settings.debug_memory_cap_mb, memory_mb + settings.debug_memory_extra_mb)
    return Limits(
        cpu_time_ms=cpu,
        wall_time_ms=wall_time_ms(cpu, settings),
        memory_kb=memory_mb * 1024,
        output_bytes=output_bytes,
        stack_kb=DEFAULT_STACK_KB * settings.debug_stack_factor,
    )


def task_test_cases(task: CodeTask) -> list[TestCase]:
    """The task's tests as sandbox test cases; ids are the 0-based indices."""
    return [
        TestCase(id=str(index), stdin=test.input, args=list(test.args))
        for index, test in enumerate(task.tests)
    ]


def build_job(
    course: Course,
    task: CodeTask | PredictTask,
    source: str,
    *,
    phase: Phase,
    tests: Sequence[TestCase],
    limits: Limits,
    settings: JudgeSettings,
    analyse: bool = False,
    count_instructions: bool = False,
) -> Job:
    """One sandbox job for `source` as the user's part of `task`."""
    std = course.std_flag
    debug = phase is Phase.DEBUG
    return Job(
        files=task.job_files(source),
        analysis=Analysis(file=task.analysis_file, flags=analysis_flags(std)) if analyse else None,
        build=Build(
            sources=list(task.build_sources),
            flags=sanitize_flags(std) if debug else measured_flags(std),
            timeout_ms=(
                settings.debug_build_timeout_ms if debug else settings.release_build_timeout_ms
            ),
        ),
        tests=list(tests),
        limits=limits,
        run_env=dict(SANITIZER_RUN_ENV) if debug else {},
        count_instructions=count_instructions,
    )


# --------------------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------------------


class PlatformError(Exception):
    """The platform, not the submission, failed. `str()` is `<code>: <detail>`."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def check_report(job: Job, report: Report) -> None:
    """Raise `PlatformError` unless `report` is a complete answer to `job`."""
    if report.error is not None:
        raise PlatformError("supervisor_error", report.error)
    if job.analysis is not None:
        if report.analysis is None:
            raise PlatformError("report_mismatch", "analysis was requested but is missing")
        if report.analysis.ok and report.analysis.facts is None:
            raise PlatformError("report_mismatch", "analysis succeeded without facts")
    if job.build is None:
        return
    if report.compile is None:
        raise PlatformError("report_mismatch", "a build was requested but its result is missing")
    expected_ids = [test.id for test in job.tests] if report.compile.ok else []
    actual_ids = [test.id for test in report.tests]
    if actual_ids != expected_ids:
        raise PlatformError(
            "report_mismatch", f"expected test results {expected_ids}, got {actual_ids}"
        )
    for result in report.tests:
        if result.status is RunStatus.EXITED and result.exit_code is None:
            raise PlatformError("report_mismatch", f"test {result.id} exited without a code")


def run_verdict(
    result: TestResult,
    finding: SanitizerFinding | None,
    expected: bytes | None,
    checker: CheckerSpec,
) -> tuple[Verdict, CheckResult | None]:
    """The verdict of one run, and the output check when there was one.

    `expected` None means the output is not compared (a reference run): a clean exit is
    `OK` whatever it printed.
    """
    if (
        result.status is RunStatus.OUTPUT_LIMIT
        or result.stdout_truncated
        or result.stderr_truncated
    ):
        return Verdict.OL, None
    if result.status is RunStatus.TIME_LIMIT:
        return Verdict.TL, None
    if result.status is RunStatus.MEMORY_LIMIT:
        return Verdict.ML, None
    if finding is not None:
        return (Verdict.RE if is_crash(finding.kind) else Verdict.SAN), None
    if result.status is RunStatus.SIGNALED or result.exit_code != 0:
        return Verdict.RE, None
    if expected is None:
        return Verdict.OK, None
    check = check_output(checker, expected, result.stdout)
    return check.verdict, check


def phase_outcomes(
    phase: Phase,
    job: Job,
    report: Report,
    names: Sequence[str | None],
    expected: Sequence[bytes] | None,
    checker: CheckerSpec,
) -> list[TestOutcome]:
    outcomes: list[TestOutcome] = []
    for index, result in enumerate(report.tests):
        finding = sanitizer_finding(result, job.files) if phase is Phase.DEBUG else None
        verdict, check = run_verdict(
            result, finding, expected[index] if expected is not None else None, checker
        )
        outcomes.append(
            TestOutcome(
                index=index,
                name=names[index] if index < len(names) else None,
                verdict=verdict,
                status=result.status,
                exit_code=result.exit_code,
                signal=result.signal,
                cpu_time_ms=result.cpu_time_ms,
                wall_time_ms=result.wall_time_ms,
                max_rss_kb=result.max_rss_kb,
                instructions=result.instructions,
                stdout=result.stdout,
                stderr=result.stderr,
                stdout_truncated=result.stdout_truncated,
                stderr_truncated=result.stderr_truncated,
                check=check,
                sanitizer=finding,
            )
        )
    return outcomes


def phase_result(
    phase: Phase, compile_result: CompileResult, tests: list[TestOutcome]
) -> PhaseResult:
    if not compile_result.ok:
        return PhaseResult(phase=phase, compile=compile_result, tests=tests, verdict=Verdict.CE)
    for outcome in tests:
        if outcome.verdict is not Verdict.OK:
            return PhaseResult(
                phase=phase,
                compile=compile_result,
                tests=tests,
                verdict=outcome.verdict,
                failed_test=outcome.index,
            )
    return PhaseResult(phase=phase, compile=compile_result, tests=tests, verdict=Verdict.OK)


def efficiency_of(tests: Sequence[TestOutcome]) -> Efficiency | None:
    """Totals of a release phase; None unless every test ran to completion."""
    if not tests or any(outcome.status is not RunStatus.EXITED for outcome in tests):
        return None
    counts = [outcome.instructions for outcome in tests]
    return Efficiency(
        cpu_time_ms=sum(outcome.cpu_time_ms for outcome in tests),
        max_rss_kb=max(outcome.max_rss_kb for outcome in tests),
        instructions=None if None in counts else sum(c for c in counts if c is not None),
    )


EMPTY_FACTS: Final = SourceFacts(constructs={}, calls={}, includes=[], functions=[])


# --------------------------------------------------------------------------------------
# The judge
# --------------------------------------------------------------------------------------


@dataclass
class _Judging:
    """What is known so far about one submission; becomes the `JudgeResult`."""

    verdict: Verdict = Verdict.IE
    phase: Phase | None = None
    failed_test: int | None = None
    facts: SourceFacts | None = None
    analysis_error: str | None = None
    violations: list[Violation] = field(default_factory=list)
    debug: PhaseResult | None = None
    release: PhaseResult | None = None
    efficiency: Efficiency | None = None
    error: str | None = None

    def decide(self, verdict: Verdict, phase: PhaseResult | None = None) -> None:
        self.verdict = verdict
        if phase is not None:
            self.phase = phase.phase
            self.failed_test = phase.failed_test

    def fail(self, error: PlatformError) -> None:
        self.verdict = Verdict.IE
        self.phase = None
        self.failed_test = None
        self.error = str(error)

    def result(self, started: float) -> JudgeResult:
        return JudgeResult(
            verdict=self.verdict,
            phase=self.phase,
            failed_test=self.failed_test,
            facts=self.facts,
            analysis_error=self.analysis_error,
            violations=self.violations,
            debug=self.debug,
            release=self.release,
            efficiency=self.efficiency,
            error=self.error,
            duration_ms=(time.monotonic() - started) * 1000,
        )


class SandboxJudge:
    """`clern.judge.result.Judge` on a `Sandbox`: one sandbox job per phase."""

    def __init__(self, sandbox: Sandbox, settings: JudgeSettings | None = None) -> None:
        self.sandbox = sandbox
        self.settings = settings or JudgeSettings()

    # -- building blocks (also used by clern.judge.validation) -------------------------

    async def run_job(self, job: Job) -> Report:
        """Run `job`; any platform failure, a report not matching the job included,
        raises `PlatformError`."""
        try:
            report = await self.sandbox.run(job)
        except SandboxTimeout as error:
            raise PlatformError("sandbox_timeout", str(error)) from error
        except JobTooLarge as error:
            raise PlatformError("job_too_large", str(error)) from error
        except SandboxError as error:
            raise PlatformError("sandbox_error", str(error)) from error
        check_report(job, report)
        return report

    def job(
        self,
        course: Course,
        task: CodeTask | PredictTask,
        source: str,
        phase: Phase,
        tests: Sequence[TestCase],
        limits: Limits,
        *,
        analyse: bool = False,
        count_instructions: bool = False,
    ) -> Job:
        return build_job(
            course,
            task,
            source,
            phase=phase,
            tests=tests,
            limits=limits,
            settings=self.settings,
            analyse=analyse,
            count_instructions=count_instructions,
        )

    # -- Judge ----------------------------------------------------------------------------

    async def judge(
        self, course: Course, task: CodeTask, source: str, reference: ReferenceData
    ) -> JudgeResult:
        started = time.monotonic()
        judging = _Judging()
        try:
            await self._judge(course, task, source, reference, judging)
        except PlatformError as error:
            judging.fail(error)
        except Exception as error:  # never raise: a bug here must not lose the submission
            judging.fail(PlatformError("internal_error", f"{type(error).__name__}: {error}"))
        return judging.result(started)

    async def _judge(
        self,
        course: Course,
        task: CodeTask,
        source: str,
        reference: ReferenceData,
        judging: _Judging,
    ) -> None:
        if len(reference.expected) != len(task.tests):
            raise PlatformError(
                "reference_mismatch",
                f"{len(reference.expected)} expected outputs for {len(task.tests)} tests",
            )
        settings = self.settings
        cap = output_cap(reference.expected, settings)
        tests = task_test_cases(task)
        names = [test.name for test in task.tests]

        debug_job = self.job(
            course,
            task,
            source,
            Phase.DEBUG,
            tests,
            debug_limits(task.limits, cap, settings),
            analyse=True,
        )
        report = await self.run_job(debug_job)
        assert report.analysis is not None  # check_report
        assert report.compile is not None
        if report.analysis.ok:
            judging.facts = report.analysis.facts
        else:
            judging.analysis_error = report.analysis.error
        rules = task.effective_rules()
        if judging.facts is not None and not rules.empty:
            judging.violations = check_rules(rules, judging.facts)
        debug = phase_result(
            Phase.DEBUG,
            report.compile,
            phase_outcomes(Phase.DEBUG, debug_job, report, names, reference.expected, task.checker),
        )
        judging.debug = debug

        if debug.verdict is Verdict.CE:
            judging.decide(Verdict.CE)
            return
        if judging.violations or (not rules.empty and judging.facts is None):
            judging.decide(Verdict.RV)
            return
        if debug.verdict is not Verdict.OK:
            judging.decide(debug.verdict, debug)
            return

        release_job = self.job(
            course,
            task,
            source,
            Phase.RELEASE,
            tests,
            release_limits(task.limits, cap, settings),
            count_instructions=True,
        )
        report = await self.run_job(release_job)
        assert report.compile is not None  # check_report
        release = phase_result(
            Phase.RELEASE,
            report.compile,
            phase_outcomes(
                Phase.RELEASE, release_job, report, names, reference.expected, task.checker
            ),
        )
        judging.release = release
        judging.efficiency = efficiency_of(release.tests)
        if release.verdict is Verdict.CE:
            judging.decide(Verdict.CE)
        elif release.verdict is not Verdict.OK:
            judging.decide(release.verdict, release)
        else:
            judging.decide(Verdict.OK)

    async def run_custom(
        self, course: Course, task: CodeTask, source: str, stdin: bytes
    ) -> CustomRunResult:
        settings = self.settings
        try:
            job = self.job(
                course,
                task,
                source,
                Phase.DEBUG,
                [TestCase(id=CUSTOM_TEST_ID, stdin=stdin)],
                debug_limits(task.limits, settings.custom_output_bytes, settings),
            )
            report = await self.run_job(job)
        except PlatformError as error:
            return _failed_custom_run(str(error))
        except Exception as error:  # never raise
            return _failed_custom_run(f"internal_error: {type(error).__name__}: {error}")
        assert report.compile is not None  # check_report
        if not report.compile.ok:
            return CustomRunResult(compile=report.compile)
        [result] = report.tests
        return CustomRunResult(
            compile=report.compile,
            status=result.status,
            exit_code=result.exit_code,
            signal=result.signal,
            cpu_time_ms=result.cpu_time_ms,
            wall_time_ms=result.wall_time_ms,
            max_rss_kb=result.max_rss_kb,
            stdout=result.stdout,
            stderr=result.stderr,
            stdout_truncated=result.stdout_truncated,
            stderr_truncated=result.stderr_truncated,
            sanitizer=sanitizer_finding(result, job.files),
        )

    async def validate(
        self, course: Course, lesson: Lesson, task: CodeTask | PredictTask
    ) -> TaskValidation:
        # Imported here: clern.judge.validation builds on this module.
        from clern.judge.validation import validate_task

        return await validate_task(self, course, lesson, task)


def _failed_custom_run(error: str) -> CustomRunResult:
    return CustomRunResult(error=error)
