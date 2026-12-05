"""What the user may see of a submission: `SubmissionView` and `SubmissionSummary`.

Like task views, this is a security boundary. The stored `JudgeResult` contains everything
the judge saw; the public result is built from an allow-list. For a test that is not
`visible` in the task version the submission was judged against, only the verdict and the
measurements are shown: never its input, its expected output, the program's output (stdout,
stderr, the checker's fragments) or the text of a sanitizer report (the kind and location of
the finding are kept). If that task version cannot be loaded, every test counts as hidden.

An answer's stored `AnswerResult` is shown through `PublicAnswerResult`: the same, except
that `predict` feedback never carries the real output, not even the fragment where the
answer first differs from it (only where that is, and the user's own fragment).

What an attempt did to the review schedule is `ReviewNote`: whether it counted as a review
and in how many days the topic comes back; never which concepts those are.

Program output is decoded as UTF-8 with replacement: the views carry text, not bytes.
"""

import json
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from clern.content.stored import StoredTask
from clern.db import models as db
from clern.judge.checkers import CheckOutcome, CheckResult, MismatchUnit
from clern.judge.questions import (
    AnswerResult,
    ChoiceFeedback,
    MatchFeedback,
    MultiFeedback,
    PredictFeedback,
    ShortFeedback,
)
from clern.judge.result import (
    CustomRunResult,
    Efficiency,
    JudgeResult,
    Phase,
    PhaseResult,
    ReferenceData,
    SanitizerFinding,
    SanitizerKind,
    TestOutcome,
)
from clern.judge.rules import Violation
from clern.judge.verdicts import Verdict
from clern.log import get_logger
from clern.sandbox.models import CompileResult, RunStatus, SourceFacts
from clern.services.leitner import Action, Note
from clern.services.queue import FINISHED_STATUSES
from clern.tasks.models import CodeTaskBase

TEXT_LIMIT = 64 * 1024
"""Test inputs and expected outputs are cut to this many characters."""

log = get_logger(__name__)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PublicSanitizer(_Model):
    kind: SanitizerKind
    file: str | None
    line: int | None
    function: str | None
    message: str | None
    """None for hidden tests."""
    report: str | None
    """None for hidden tests."""


class PublicTest(_Model):
    index: int
    name: str | None
    visible: bool
    verdict: Verdict
    status: RunStatus
    exit_code: int | None
    signal: int | None
    cpu_time_ms: float
    wall_time_ms: float
    max_rss_kb: int
    instructions: int | None
    # Everything below is None for hidden tests.
    input: str | None
    input_truncated: bool
    expected: str | None
    expected_truncated: bool
    stdout: str | None
    stdout_truncated: bool
    stderr: str | None
    stderr_truncated: bool
    check: CheckResult | None
    sanitizer: PublicSanitizer | None


class PublicPhase(_Model):
    phase: Phase
    compile: CompileResult
    verdict: Verdict
    failed_test: int | None
    tests: list[PublicTest]


class PublicJudgeResult(_Model):
    """`JudgeResult` with hidden tests redacted."""

    verdict: Verdict
    phase: Phase | None
    failed_test: int | None
    facts: SourceFacts | None
    analysis_error: str | None
    violations: list[Violation]
    debug: PublicPhase | None
    release: PublicPhase | None
    efficiency: Efficiency | None
    error: str | None
    duration_ms: float
    reference_efficiency: Efficiency | None = None
    """The reference solution's `efficiency` on the same tests, measured at import, for
    comparison; None when the task version does not load."""


class PublicRunResult(_Model):
    """`CustomRunResult` with outputs as text. The input is the user's own: nothing hidden."""

    compile: CompileResult | None
    status: RunStatus | None
    exit_code: int | None
    signal: int | None
    cpu_time_ms: float | None
    wall_time_ms: float | None
    max_rss_kb: int | None
    stdout: str
    stdout_truncated: bool
    stderr: str
    stderr_truncated: bool
    sanitizer: SanitizerFinding | None
    error: str | None


class PublicMismatch(_Model):
    """Where a predicted output first differs from the real one. Unlike
    `clern.judge.checkers.Mismatch` there is no expected fragment: it is the answer."""

    unit: MismatchUnit
    index: int
    """1-based number of the first differing byte, line or token."""
    actual: str | None
    """The answer's fragment there; None when the answer ends first."""
    actual_truncated: bool


class PublicCheck(_Model):
    outcome: CheckOutcome
    mismatch: PublicMismatch | None
    """Set whenever the outcome is not OK."""


class PublicPredictFeedback(_Model):
    type: Literal["predict"] = "predict"
    choice: int | None
    """The chosen choice id, for a task with distractors."""
    check: PublicCheck


type PublicFeedback = Annotated[
    ChoiceFeedback | MultiFeedback | MatchFeedback | ShortFeedback | PublicPredictFeedback,
    Field(discriminator="type"),
]


class PublicAnswerResult(_Model):
    """`clern.judge.questions.AnswerResult` as the user may see it. The other feedback
    types show only what concerns the options the user picked (`choice`, `multi`) or
    whether each pair is right (`match`), so they pass through unchanged."""

    verdict: Verdict
    feedback: PublicFeedback


class ReviewNote(_Model):
    """A review counted (`promoted`: the next one in `days` days at the earliest) or not
    (`lapsed`: the topic is back in `days` days, that is tomorrow). Attempts that only
    entered or postponed concepts get no note."""

    outcome: Literal["promoted", "lapsed"]
    days: int


class SubmissionSummary(_Model):
    id: int
    task_id: int
    version: int | None
    """The number of the task version it was made against."""
    kind: str
    status: str
    attempt: int | None
    verdict: str | None
    failed_test: int | None
    cpu_time_ms: float | None
    max_rss_kb: int | None
    instructions: int | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @property
    def finished(self) -> bool:
        return self.status in FINISHED_STATUSES


class SubmissionView(SubmissionSummary):
    input: dict[str, Any]
    """What the user sent, as stored."""
    source: str | None
    """The complete program judged or run (`submit`, `run`)."""
    error: str | None
    """Why the platform failed, for status `error`."""
    result: PublicJudgeResult | PublicRunResult | PublicAnswerResult | None
    """None until finished, or when a stored result no longer loads."""
    review: ReviewNote | None = None
    """What the attempt did to the review schedule, when it promoted or lapsed a concept."""


# --------------------------------------------------------------------------------------
# Building
# --------------------------------------------------------------------------------------


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _cut(data: bytes) -> tuple[str, bool]:
    text = _text(data)
    if len(text) > TEXT_LIMIT:
        return text[:TEXT_LIMIT], True
    return text, False


def summary(row: db.Submission, version: int | None) -> SubmissionSummary:
    return SubmissionSummary(
        id=row.id,
        task_id=row.task_id,
        version=version,
        kind=row.kind,
        status=row.status,
        attempt=row.attempt,
        verdict=row.verdict,
        failed_test=row.failed_test,
        cpu_time_ms=row.cpu_time_ms,
        max_rss_kb=row.max_rss_kb,
        instructions=row.instructions,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def build_submission_view(
    row: db.Submission, version: int | None, stored: StoredTask | None, note: Note | None = None
) -> SubmissionView:
    """The public view of a submission. `stored` is the task version it was made against,
    or None if that version does not load (every test is then treated as hidden); `note`
    what it did to the review schedule (`clern.services.review.review_note`)."""
    return SubmissionView(
        **summary(row, version).model_dump(),
        input=row.input,
        source=row.source,
        error=row.error,
        result=_public_result(row, stored),
        review=_review_note(note),
    )


def _review_note(note: Note | None) -> ReviewNote | None:
    match note:
        case Note(outcome=Action.PROMOTED, days=days):
            return ReviewNote(outcome="promoted", days=days)
        case Note(outcome=Action.LAPSED, days=days):
            return ReviewNote(outcome="lapsed", days=days)
        case _:
            return None


def _public_result(
    row: db.Submission, stored: StoredTask | None
) -> PublicJudgeResult | PublicRunResult | PublicAnswerResult | None:
    if row.result is None:
        return None
    # Validated as JSON, not as Python objects: bytes are base64 strings in the JSON.
    data = json.dumps(row.result)
    try:
        if row.kind == "submit":
            return _public_judge_result(JudgeResult.model_validate_json(data), stored)
        if row.kind == "run":
            return _public_run_result(CustomRunResult.model_validate_json(data))
        return public_answer_result(AnswerResult.model_validate_json(data))
    except ValidationError as error:
        log.warning("stored result does not load", submission_id=row.id, errors=error.error_count())
        return None


def public_answer_result(result: AnswerResult) -> PublicAnswerResult:
    feedback = result.feedback
    if not isinstance(feedback, PredictFeedback):
        return PublicAnswerResult(verdict=result.verdict, feedback=feedback)
    mismatch = feedback.check.mismatch
    return PublicAnswerResult(
        verdict=result.verdict,
        feedback=PublicPredictFeedback(
            choice=feedback.choice,
            check=PublicCheck(
                outcome=feedback.check.outcome,
                mismatch=None
                if mismatch is None
                else PublicMismatch(
                    unit=mismatch.unit,
                    index=mismatch.index,
                    actual=mismatch.actual,
                    actual_truncated=mismatch.actual_truncated,
                ),
            ),
        ),
    )


def _public_judge_result(result: JudgeResult, stored: StoredTask | None) -> PublicJudgeResult:
    reference = stored.reference if stored is not None else None
    return PublicJudgeResult(
        verdict=result.verdict,
        phase=result.phase,
        failed_test=result.failed_test,
        facts=result.facts,
        analysis_error=result.analysis_error,
        violations=list(result.violations),
        debug=_public_phase(result.debug, stored),
        release=_public_phase(result.release, stored),
        efficiency=result.efficiency,
        error=result.error,
        duration_ms=result.duration_ms,
        reference_efficiency=reference.efficiency if isinstance(reference, ReferenceData) else None,
    )


def _public_phase(phase: PhaseResult | None, stored: StoredTask | None) -> PublicPhase | None:
    if phase is None:
        return None
    return PublicPhase(
        phase=phase.phase,
        compile=phase.compile,
        verdict=phase.verdict,
        failed_test=phase.failed_test,
        tests=[_public_test(outcome, stored) for outcome in phase.tests],
    )


def _public_test(outcome: TestOutcome, stored: StoredTask | None) -> PublicTest:
    task = stored.task if stored is not None else None
    reference = stored.reference if stored is not None else None
    visible = (
        isinstance(task, CodeTaskBase)
        and isinstance(reference, ReferenceData)
        and 0 <= outcome.index < len(task.tests)
        and task.tests[outcome.index].visible
    )
    measurements: dict[str, Any] = {
        "index": outcome.index,
        "name": outcome.name,
        "visible": visible,
        "verdict": outcome.verdict,
        "status": outcome.status,
        "exit_code": outcome.exit_code,
        "signal": outcome.signal,
        "cpu_time_ms": outcome.cpu_time_ms,
        "wall_time_ms": outcome.wall_time_ms,
        "max_rss_kb": outcome.max_rss_kb,
        "instructions": outcome.instructions,
    }
    finding = outcome.sanitizer
    if not visible:
        return PublicTest(
            **measurements,
            input=None,
            input_truncated=False,
            expected=None,
            expected_truncated=False,
            stdout=None,
            stdout_truncated=False,
            stderr=None,
            stderr_truncated=False,
            check=None,
            sanitizer=None
            if finding is None
            else PublicSanitizer(
                kind=finding.kind,
                file=finding.file,
                line=finding.line,
                function=finding.function,
                message=None,
                report=None,
            ),
        )
    assert isinstance(task, CodeTaskBase)
    assert isinstance(reference, ReferenceData)
    input_text, input_truncated = _cut(task.tests[outcome.index].input)
    expected, expected_truncated = _cut(reference.expected[outcome.index])
    return PublicTest(
        **measurements,
        input=input_text,
        input_truncated=input_truncated,
        expected=expected,
        expected_truncated=expected_truncated,
        stdout=_text(outcome.stdout),
        stdout_truncated=outcome.stdout_truncated,
        stderr=_text(outcome.stderr),
        stderr_truncated=outcome.stderr_truncated,
        check=outcome.check,
        sanitizer=None
        if finding is None
        else PublicSanitizer(
            kind=finding.kind,
            file=finding.file,
            line=finding.line,
            function=finding.function,
            message=finding.message,
            report=finding.report,
        ),
    )


def _public_run_result(result: CustomRunResult) -> PublicRunResult:
    return PublicRunResult(
        compile=result.compile,
        status=result.status,
        exit_code=result.exit_code,
        signal=result.signal,
        cpu_time_ms=result.cpu_time_ms,
        wall_time_ms=result.wall_time_ms,
        max_rss_kb=result.max_rss_kb,
        stdout=_text(result.stdout),
        stdout_truncated=result.stdout_truncated,
        stderr=_text(result.stderr),
        stderr_truncated=result.stderr_truncated,
        sanitizer=result.sanitizer,
        error=result.error,
    )
