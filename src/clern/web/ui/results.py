"""Submission results arranged for display: which phase's tests to list, which compiler
output to show, where outputs differ and which lines of the code to mark.

Built from `clern.services.results` views only, so nothing here can show more than the
view holds: a hidden test has no input, outputs or report to show in the first place.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from markupsafe import Markup

from clern.judge.checkers import Mismatch
from clern.judge.result import Phase
from clern.judge.verdicts import Verdict
from clern.sandbox.models import CompileResult
from clern.services.results import (
    PublicJudgeResult,
    PublicMismatch,
    PublicPhase,
    PublicSanitizer,
    PublicTest,
    SubmissionView,
)
from clern.web.ui.markup import code_lines
from clern.web.ui.present import OutputLine, mismatch_line, output_lines

USER_FILE = "solution.c"


@dataclass(frozen=True)
class CompileOutput:
    compile: CompileResult
    phase: Phase
    warnings: int

    @property
    def text(self) -> str:
        return self.compile.output.rstrip()


@dataclass(frozen=True)
class Finding:
    """One sanitizer finding, with the tests it showed up on (the same error usually
    shows up on every test)."""

    sanitizer: PublicSanitizer
    """From the first test that has the message and report, if any does."""
    where: str
    """The tests, in words: `пример 1, пример 2, скрытый тест №3`."""
    tests: int


@dataclass(frozen=True)
class JudgeReport:
    result: PublicJudgeResult
    phase: PublicPhase | None
    """The phase whose tests are listed."""
    compiles: list[CompileOutput]
    """Compiler output worth showing: always the failed build, otherwise any warnings."""
    failed: PublicTest | None
    findings: list[Finding]
    """Sanitizer findings, the same one on several tests listed once, in test order."""
    instructions: bool
    """Whether any listed test has an instruction count."""
    examples: dict[int, int]
    """Test index -> example number (1-based), for the visible tests."""

    @property
    def tests(self) -> list[PublicTest]:
        return self.phase.tests if self.phase is not None else []


def _listed_phase(result: PublicJudgeResult) -> PublicPhase | None:
    """The deciding phase when there is one, else the most informative one that ran."""
    if result.phase is Phase.RELEASE and result.release is not None:
        return result.release
    if result.phase is Phase.DEBUG and result.debug is not None:
        return result.debug
    if result.release is not None and result.release.tests:
        return result.release
    return result.debug


def _warnings(output: str) -> int:
    return output.count("warning:")


def _compiles(result: PublicJudgeResult) -> list[CompileOutput]:
    shown: list[CompileOutput] = []
    seen: set[str] = set()
    for phase in (result.debug, result.release):
        if phase is None:
            continue
        text = phase.compile.output.strip()
        if (phase.compile.ok and not text) or text in seen:
            continue
        seen.add(text)
        shown.append(CompileOutput(phase.compile, phase.phase, _warnings(text)))
    return shown


def _test_name(test: PublicTest, examples: dict[int, int]) -> str:
    if test.visible and test.index in examples:
        return f"пример {examples[test.index]}"
    return f"скрытый тест №{test.index + 1}"


def _findings(tests: list[PublicTest], examples: dict[int, int]) -> list[Finding]:
    groups: dict[tuple[object, ...], list[PublicTest]] = {}
    for test in tests:
        found = test.sanitizer
        if found is None:
            continue
        key = (found.kind, found.file, found.line, found.function)
        groups.setdefault(key, []).append(test)
    findings = []
    for group in groups.values():
        shown = next((test for test in group if test.sanitizer and test.sanitizer.message), None)
        sanitizer = (shown or group[0]).sanitizer
        assert sanitizer is not None
        where = ", ".join(_test_name(test, examples) for test in group)
        findings.append(Finding(sanitizer, where, len(group)))
    return findings


def judge_report(result: PublicJudgeResult) -> JudgeReport:
    phase = _listed_phase(result)
    tests = phase.tests if phase is not None else []
    failed = next((test for test in tests if test.index == result.failed_test), None)
    if failed is None and phase is not None and phase.failed_test is not None:
        failed = next((test for test in tests if test.index == phase.failed_test), None)
    every = [test for phase_ in (result.debug, result.release) if phase_ for test in phase_.tests]
    visible = sorted({test.index for test in every if test.visible})
    examples = {index: number for number, index in enumerate(visible, 1)}
    with_findings = [test for test in tests if test.sanitizer is not None]
    if not with_findings:
        # The listed phase may be the release one; findings come from the debug phase.
        other = result.debug if phase is not result.debug else None
        with_findings = [test for test in (other.tests if other else []) if test.sanitizer]
    return JudgeReport(
        result=result,
        phase=phase,
        compiles=_compiles(result),
        failed=failed,
        findings=_findings(with_findings, examples),
        instructions=any(test.instructions is not None for test in tests),
        examples=examples,
    )


@dataclass(frozen=True)
class OutputDiff:
    expected: list[OutputLine]
    actual: list[OutputLine]
    mismatch: Mismatch | None
    layout_only: bool
    """Only whitespace differs (`PE`)."""


def output_diff(test: PublicTest) -> OutputDiff:
    check = test.check
    mismatch = check.mismatch if check is not None else None
    expected_mark = actual_mark = None
    if mismatch is not None:
        expected_mark = mismatch_line(test.expected, mismatch.unit, mismatch.index)
        actual_mark = mismatch_line(test.stdout, mismatch.unit, mismatch.index)
    return OutputDiff(
        expected=output_lines(test.expected or "", expected_mark),
        actual=output_lines(test.stdout or "", actual_mark),
        mismatch=mismatch,
        layout_only=test.verdict == Verdict.PE,
    )


@dataclass(frozen=True)
class CodeLine:
    number: int
    html: Markup
    marked: bool


def marked_code(source: str, marks: Iterable[int]) -> list[CodeLine]:
    """`source` highlighted, with line numbers; lines in `marks` are highlighted."""
    wanted = set(marks)
    return [
        CodeLine(number, html, number in wanted)
        for number, html in enumerate(code_lines(source), 1)
    ]


COMPILE_ERROR = re.compile(rf"^{re.escape(USER_FILE)}:(\d+):\d+: (?:fatal )?error:", re.MULTILINE)


def problem_lines(submission: SubmissionView) -> list[int]:
    """Lines of the user's code that the result points at: compile errors, broken rules,
    sanitizer findings."""
    result = submission.result
    if not isinstance(result, PublicJudgeResult):
        return []
    lines = [line for found in result.violations for line in found.lines]
    report = judge_report(result)
    for output in report.compiles:
        if not output.compile.ok:
            lines.extend(int(number) for number in COMPILE_ERROR.findall(output.text))
    for finding in report.findings:
        found = finding.sanitizer
        if found.line is not None and found.file in (None, USER_FILE):
            lines.append(found.line)
    count = len(code_lines(submission.source or ""))
    return sorted(line for line in set(lines) if 1 <= line <= count)


def predict_mismatch_line(mismatch: PublicMismatch, answer: str | None) -> int | None:
    return mismatch_line(answer, mismatch.unit, mismatch.index)
