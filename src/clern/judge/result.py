"""What the judge produces: the result of one submission and the data kept per task.

These models are the contract between the judging pipeline (which fills them), the database
(which stores them as JSON) and the UI (which renders them). They carry facts, not wording.

A code submission is judged in up to two phases, each one sandbox job:

* `debug` — built with sanitizers. Decides correctness and finds memory errors and
  undefined behaviour. Limits are relaxed because sanitizers are slow and hungry.
* `release` — built with optimisation, run only when the debug phase is clean. Enforces the
  task's real time and memory limits and measures efficiency.
"""

from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from clern.judge.checkers import CheckResult
from clern.judge.rules import Violation
from clern.judge.verdicts import Verdict
from clern.sandbox.models import CompileResult, RunStatus, SourceFacts
from clern.tasks.course import Course, Lesson
from clern.tasks.models import CodeTask, PredictTask


class _Model(BaseModel):
    # bytes are raw in Python and base64 in JSON, exactly as in clern.sandbox.models.
    model_config = ConfigDict(extra="forbid", ser_json_bytes="base64", val_json_bytes="base64")


class Phase(StrEnum):
    DEBUG = "debug"
    RELEASE = "release"


class SanitizerKind(StrEnum):
    HEAP_BUFFER_OVERFLOW = "heap_buffer_overflow"
    STACK_BUFFER_OVERFLOW = "stack_buffer_overflow"
    GLOBAL_BUFFER_OVERFLOW = "global_buffer_overflow"
    USE_AFTER_FREE = "use_after_free"
    USE_AFTER_SCOPE = "use_after_scope"
    DOUBLE_FREE = "double_free"
    BAD_FREE = "bad_free"
    MEMORY_LEAK = "memory_leak"
    NULL_DEREFERENCE = "null_dereference"
    SEGFAULT = "segfault"
    STACK_OVERFLOW = "stack_overflow"
    INTEGER_OVERFLOW = "integer_overflow"
    DIVISION_BY_ZERO = "division_by_zero"
    INVALID_SHIFT = "invalid_shift"
    INDEX_OUT_OF_BOUNDS = "index_out_of_bounds"
    OTHER = "other"


class SanitizerFinding(_Model):
    """One problem reported by AddressSanitizer, LeakSanitizer or UBSan."""

    kind: SanitizerKind
    message: str
    """The tool's own one-line description, e.g.
    `signed integer overflow: 2147483647 + 1 cannot be represented in type 'int'`."""
    file: str | None = None
    line: int | None = None
    """Where it happened in the user's code: the innermost frame that is in a job file."""
    function: str | None = None
    report: str
    """The full report text, truncated."""


class TestOutcome(_Model):
    __test__ = False  # not a pytest class

    index: int
    """Position in the task's `tests`, 0-based."""
    name: str | None = None
    verdict: Verdict
    status: RunStatus
    exit_code: int | None = None
    signal: int | None = None
    cpu_time_ms: float
    wall_time_ms: float
    max_rss_kb: int
    instructions: int | None = None
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    check: CheckResult | None = None
    """Set when the program exited with code 0 and its output was compared."""
    sanitizer: SanitizerFinding | None = None


class PhaseResult(_Model):
    phase: Phase
    compile: CompileResult
    tests: list[TestOutcome] = Field(default_factory=list)
    verdict: Verdict
    """`CE`, or the verdict of the first test that is not `OK`, or `OK`."""
    failed_test: int | None = None
    """Index of that first failing test."""


class Efficiency(_Model):
    """Totals over all tests of a release phase."""

    cpu_time_ms: float
    """Sum over tests."""
    max_rss_kb: int
    """Maximum over tests."""
    instructions: int | None = None
    """Sum over tests; None when instruction counting is unavailable."""


class JudgeResult(_Model):
    """Everything known about one judged code submission.

    Verdict precedence: `IE` (the platform failed) > `CE` > `RV` (a task rule is violated, or
    the task has rules and the source could not be analysed) > the debug phase's verdict >
    the release phase's verdict > `OK`. Tests are still run and reported when the verdict is
    `RV`, so the user sees both.
    """

    verdict: Verdict
    phase: Phase | None = None
    """The phase that decided a test-level verdict; None for IE, CE, RV and OK."""
    failed_test: int | None = None
    facts: SourceFacts | None = None
    analysis_error: str | None = None
    """Set whenever the source could not be analysed. It changes the verdict (to `RV`) only
    when the task has rules; for a task without rules it is informational."""
    violations: list[Violation] = Field(default_factory=list)
    debug: PhaseResult | None = None
    release: PhaseResult | None = None
    efficiency: Efficiency | None = None
    """Present when the release phase ran all tests to completion."""
    error: str | None = None
    """Set for `IE`: what went wrong on the platform side."""
    duration_ms: float
    """Wall time of the whole judging, sandbox start-up included."""


class CustomRunResult(_Model):
    """The program run once on the user's own input (sanitizer build). No verdict."""

    compile: CompileResult | None = None
    """None only when the platform failed before anything was compiled (see `error`)."""
    status: RunStatus | None = None
    """None when the program did not compile."""
    exit_code: int | None = None
    signal: int | None = None
    cpu_time_ms: float | None = None
    wall_time_ms: float | None = None
    max_rss_kb: int | None = None
    stdout: bytes = b""
    stderr: bytes = b""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    sanitizer: SanitizerFinding | None = None
    error: str | None = None
    """Set when the platform failed (the sandbox broke); the rest may be empty."""


class ReferenceData(_Model):
    """Computed from a code task's reference solution when the task is imported."""

    expected: list[bytes]
    """Expected stdout for each test, same order as the task's `tests`."""
    efficiency: Efficiency
    facts: SourceFacts


class PredictReference(_Model):
    """Computed by running a `predict` task's program when the task is imported."""

    expected: bytes


class ValidationProblem(_Model):
    code: str
    """Stable machine-readable identifier, e.g. `reference_failed`, `wrong_solution_passed`."""
    detail: str
    """Specifics for the author: which test, which file, what was observed."""


class TaskValidation(_Model):
    """Outcome of validating one sandbox-backed task at import time.

    `reference` is set only when there are no problems.
    """

    problems: list[ValidationProblem] = Field(default_factory=list)
    reference: ReferenceData | PredictReference | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


class Judge(Protocol):
    """The judging pipeline as the rest of the platform sees it."""

    async def judge(
        self, course: Course, task: CodeTask, source: str, reference: ReferenceData
    ) -> JudgeResult:
        """Judge the user's `source` for `task`. Never raises for anything the submitted code
        does: every outcome, a sandbox failure included, is a `JudgeResult`."""
        ...

    async def run_custom(
        self, course: Course, task: CodeTask, source: str, stdin: bytes
    ) -> CustomRunResult:
        """Build the user's `source` for `task` and run it once on `stdin`. Never raises
        for anything the code does."""
        ...

    async def validate(
        self, course: Course, lesson: Lesson, task: CodeTask | PredictTask
    ) -> TaskValidation:
        """Check an authored task end to end and compute its reference data."""
        ...
