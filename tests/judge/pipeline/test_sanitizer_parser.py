"""Sanitizer reports -> `SanitizerFinding`, on stderr captured from the sandbox (no Docker).

The fixtures in `fixtures/sanitizers/` were produced by `regenerate.py`: every case of
`solution.c` built with the judge's debug flags and run with `SANITIZER_RUN_ENV` in
the sandbox image (gcc 14, arm64). `@case` comments in `solution.c` mark the expected
lines.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from clern.judge.result import SanitizerKind
from clern.judge.sanitizers import (
    CRASH_KINDS,
    REPORT_LIMIT,
    is_crash,
    parse_sanitizer_report,
    sanitizer_finding,
)
from clern.sandbox.models import RunStatus, TestResult
from clern.sandbox.presets import SANITIZER_EXIT_CODE, SANITIZER_RUN_ENV

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sanitizers"
SOURCE = (FIXTURES / "solution.c").read_text(encoding="utf-8")
RUNS: dict[str, dict[str, object]] = json.loads((FIXTURES / "runs.json").read_text("utf-8"))
FILES = ("solution.c",)

K = SanitizerKind

# case -> (kind, function of the reported frame)
FINDINGS: dict[str, tuple[SanitizerKind, str]] = {
    "heap_overflow": (K.HEAP_BUFFER_OVERFLOW, "heap_overflow"),
    "heap_underflow": (K.HEAP_BUFFER_OVERFLOW, "heap_underflow"),
    "stack_buffer_overflow": (K.STACK_BUFFER_OVERFLOW, "stack_buffer_overflow"),
    "stack_buffer_underflow": (K.STACK_BUFFER_OVERFLOW, "stack_buffer_underflow"),
    "vla_overflow": (K.STACK_BUFFER_OVERFLOW, "vla_overflow"),
    "strcpy_overflow": (K.STACK_BUFFER_OVERFLOW, "strcpy_overflow"),
    "global_overflow": (K.GLOBAL_BUFFER_OVERFLOW, "global_overflow"),
    "use_after_free": (K.USE_AFTER_FREE, "use_after_free"),
    "use_after_scope": (K.USE_AFTER_SCOPE, "use_after_scope"),
    "double_free": (K.DOUBLE_FREE, "double_free"),
    "bad_free": (K.BAD_FREE, "bad_free"),
    "leak": (K.MEMORY_LEAK, "duplicate"),
    "leak_exit_3": (K.MEMORY_LEAK, "leak_exit_3"),
    "null_load": (K.NULL_DEREFERENCE, "null_load"),
    "null_member": (K.NULL_DEREFERENCE, "null_member"),
    "null_strlen": (K.NULL_DEREFERENCE, "null_strlen"),
    "null_index": (K.NULL_DEREFERENCE, "null_index"),
    "scanf_int": (K.NULL_DEREFERENCE, "scanf_int"),
    "wild_pointer": (K.SEGFAULT, "wild_pointer"),
    "stack_overflow": (K.STACK_OVERFLOW, "recurse"),
    "signed_overflow": (K.INTEGER_OVERFLOW, "signed_overflow"),
    "multiply_overflow": (K.INTEGER_OVERFLOW, "multiply_overflow"),
    "negate_overflow": (K.INTEGER_OVERFLOW, "negate_overflow"),
    "divide_overflow": (K.INTEGER_OVERFLOW, "divide_overflow"),
    "divide_by_zero": (K.DIVISION_BY_ZERO, "divide_by_zero"),
    "modulo_by_zero": (K.DIVISION_BY_ZERO, "modulo_by_zero"),
    "shift_too_far": (K.INVALID_SHIFT, "shift_too_far"),
    "shift_negative_exponent": (K.INVALID_SHIFT, "shift_negative_exponent"),
    "shift_negative_value": (K.INVALID_SHIFT, "shift_negative_value"),
    "index_out_of_bounds": (K.INDEX_OUT_OF_BOUNDS, "index_out_of_bounds"),
    "vla_bound": (K.OTHER, "vla_bound"),
    "bool_load": (K.OTHER, "bool_load"),
    "memcpy_overlap": (K.OTHER, "memcpy_overlap"),
}

NOT_FINDINGS = ("huge_malloc", "abort_now", "fake_report", "exit_86", "clean")

MESSAGES = {
    "heap_overflow": r"heap-buffer-overflow on address 0x[0-9a-f]+",
    "double_free": r"attempting double-free on 0x[0-9a-f]+",
    "bad_free": r"attempting free on address which was not malloc\(\)-ed: 0x[0-9a-f]+",
    "leak": r"Direct leak of 6 byte\(s\) in 1 object\(s\)",
    "wild_pointer": r"SEGV on unknown address 0x000012345678",
    "stack_overflow": r"stack-overflow on address 0x[0-9a-f]+",
    "signed_overflow": (
        r"signed integer overflow: 2147483647 \+ 1 cannot be represented in type 'int'"
    ),
    "divide_by_zero": r"division by zero",
    "index_out_of_bounds": r"index 10 out of bounds for type 'int \[10\]'",
    "null_load": r"load of null pointer of type 'int'",
}


def marker_line(case: str) -> int:
    for number, line in enumerate(SOURCE.splitlines(), start=1):
        if re.search(rf"@{case}\b", line):
            return number
    raise AssertionError(f"no @{case} marker in solution.c")


def captured(case: str) -> TestResult:
    run = RUNS[case]
    status = RunStatus(str(run["status"]))
    return TestResult(
        id=case,
        status=status,
        exit_code=run["exit_code"],
        signal=run["signal"],
        cpu_time_ms=1.0,
        wall_time_ms=1.0,
        max_rss_kb=1000,
        stdout=str(run["stdout"]).encode(),
        stderr=(FIXTURES / f"{case}.stderr").read_bytes(),
    )


def test_every_case_was_captured() -> None:
    assert set(RUNS) == set(FINDINGS) | set(NOT_FINDINGS)
    assert {kind for kind, _ in FINDINGS.values()} == set(SanitizerKind)


def test_the_run_env_uses_one_exit_code_for_every_tool() -> None:
    for name in ("ASAN_OPTIONS", "UBSAN_OPTIONS", "LSAN_OPTIONS"):
        assert f"exitcode={SANITIZER_EXIT_CODE}" in SANITIZER_RUN_ENV[name].split(":")


@pytest.mark.parametrize("case", sorted(FINDINGS))
def test_finding(case: str) -> None:
    kind, function = FINDINGS[case]
    result = captured(case)
    assert result.exit_code == SANITIZER_EXIT_CODE
    finding = sanitizer_finding(result, FILES)
    assert finding is not None
    assert finding.kind is kind
    assert finding.file == "solution.c"
    assert finding.line == marker_line(case)
    assert finding.function == function
    assert finding.message
    assert "\n" not in finding.message
    assert " pc 0x" not in finding.message  # register noise is stripped
    assert finding.report.startswith(finding.report.lstrip())
    assert len(finding.report) <= REPORT_LIMIT
    if case in MESSAGES:
        assert re.fullmatch(MESSAGES[case], finding.message), finding.message


@pytest.mark.parametrize("case", NOT_FINDINGS)
def test_not_a_finding(case: str) -> None:
    assert sanitizer_finding(captured(case), FILES) is None


def test_a_fake_report_with_the_sanitizer_exit_code_would_be_read() -> None:
    # Documented limit: a program that prints a report and exits with the sanitizers'
    # code on purpose is indistinguishable from the real thing.
    result = captured("fake_report").model_copy(update={"exit_code": SANITIZER_EXIT_CODE})
    finding = sanitizer_finding(result, FILES)
    assert finding is not None
    assert finding.kind is SanitizerKind.INTEGER_OVERFLOW  # the last headline wins


def test_the_last_report_wins_over_text_the_program_printed() -> None:
    fake = b"solution.c:1:1: runtime error: signed integer overflow: fake\n"
    stderr = fake + (FIXTURES / "heap_overflow.stderr").read_bytes()
    finding = parse_sanitizer_report(stderr, FILES)
    assert finding is not None
    assert finding.kind is SanitizerKind.HEAP_BUFFER_OVERFLOW
    stderr = (
        (FIXTURES / "heap_overflow.stderr").read_bytes()[:40]
        + b"\n"
        + (FIXTURES / "signed_overflow.stderr").read_bytes()
    )
    finding = parse_sanitizer_report(stderr, FILES)
    assert finding is not None
    assert finding.kind is SanitizerKind.INTEGER_OVERFLOW


def test_a_leak_does_not_need_stdout() -> None:
    result = captured("leak_exit_3")
    assert result.stdout == b""  # printf's buffer was lost: LSan exits with _exit
    finding = sanitizer_finding(result, FILES)
    assert finding is not None
    assert finding.kind is SanitizerKind.MEMORY_LEAK


def test_only_job_files_count_as_locations() -> None:
    # Frames in libc and in the sanitizer runtime are skipped; frames in a file that is
    # not part of the job give no location.
    finding = sanitizer_finding(captured("scanf_int"), FILES)
    assert finding is not None
    assert (finding.file, finding.function) == ("solution.c", "scanf_int")
    finding = sanitizer_finding(captured("heap_overflow"), ("harness.c",))
    assert finding is not None
    assert (finding.file, finding.line, finding.function) == (None, None, None)


def test_a_function_task_reports_the_users_file() -> None:
    stderr = (
        b"solution.c:4:13: runtime error: signed integer overflow: 2147483647 + 1 cannot be "
        b"represented in type 'int'\n"
        b"    #0 0xaaaad0 in square /work/src/solution.c:4\n"
        b"    #1 0xaaaad4 in main /work/src/harness.c:12\n"
        b"\nSUMMARY: UndefinedBehaviorSanitizer: signed-integer-overflow solution.c:4:13 in \n"
    )
    finding = parse_sanitizer_report(stderr, ("solution.c", "harness.c"))
    assert finding is not None
    assert (finding.file, finding.line, finding.function) == ("solution.c", 4, "square")
    harness_first = stderr.replace(b"solution.c:4:13: runtime", b"harness.c:12:5: runtime")
    finding = parse_sanitizer_report(harness_first, ("solution.c", "harness.c"))
    assert finding is not None
    assert (finding.file, finding.line, finding.function) == ("harness.c", 12, "main")


def test_ubsan_kind_falls_back_to_the_message_without_a_summary() -> None:
    for case in ("signed_overflow", "divide_by_zero", "shift_too_far", "null_load"):
        text = (FIXTURES / f"{case}.stderr").read_bytes()
        without_summary = b"".join(
            line for line in text.splitlines(keepends=True) if not line.startswith(b"SUMMARY")
        )
        with_summary = parse_sanitizer_report(text, FILES)
        fallback = parse_sanitizer_report(without_summary, FILES)
        assert with_summary is not None
        assert fallback is not None
        assert fallback.kind is with_summary.kind


def test_long_reports_are_cut() -> None:
    finding = sanitizer_finding(captured("stack_overflow"), FILES)
    assert finding is not None
    assert len((FIXTURES / "stack_overflow.stderr").read_bytes()) > REPORT_LIMIT
    assert len(finding.report) == REPORT_LIMIT
    assert finding.report.startswith("==")


def test_garbage_is_not_a_finding() -> None:
    assert parse_sanitizer_report(b"", FILES) is None
    assert parse_sanitizer_report(b"\xff\xfe runtime error without a location", FILES) is None
    assert parse_sanitizer_report(b"ERROR: AddressSanitizer: no pid prefix\n", FILES) is None


def test_crash_kinds() -> None:
    crashes = {K.NULL_DEREFERENCE, K.SEGFAULT, K.STACK_OVERFLOW, K.DIVISION_BY_ZERO}
    assert crashes == CRASH_KINDS
    assert is_crash(K.SEGFAULT)
    assert not is_crash(K.HEAP_BUFFER_OVERFLOW)
    assert not is_crash(K.MEMORY_LEAK)
