"""The diagnostic build: AddressSanitizer, LeakSanitizer and UBSan inside the sandbox."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from clern.sandbox.models import Limits, RunStatus, TestCase, TestResult
from clern.sandbox.presets import SANITIZE_FLAGS, SANITIZE_MEMORY_KB, SANITIZER_RUN_ENV

if TYPE_CHECKING:
    from conftest import CRunner

pytestmark = pytest.mark.docker

LIMITS = Limits(memory_kb=SANITIZE_MEMORY_KB, cpu_time_ms=5000, wall_time_ms=10_000)


async def run_sanitized(c: CRunner, name: str) -> TestResult:
    job = c.job(
        name,
        tests=[TestCase(id="t")],
        flags=SANITIZE_FLAGS,
        limits=LIMITS,
        run_env=dict(SANITIZER_RUN_ENV),
    )
    report = await c.run(job)
    assert report.compile is not None
    assert report.compile.ok, report.compile.output
    [result] = report.tests
    return result


def assert_reported(result: TestResult, *patterns: str) -> str:
    """The program failed (not crashed, not limited) and stderr has every pattern."""
    stderr = result.stderr.decode("utf-8", errors="replace")
    assert result.status is RunStatus.EXITED, (result.status, stderr)
    assert result.exit_code not in (0, None), stderr
    for pattern in patterns:
        assert pattern in stderr, f"{pattern!r} not in:\n{stderr}"
    return stderr


async def test_heap_buffer_overflow(c: CRunner) -> None:
    result = await run_sanitized(c, "asan_overflow.c")
    assert_reported(
        result,
        "ERROR: AddressSanitizer: heap-buffer-overflow",
        "WRITE of size 4",
        "asan_overflow.c:7",
        "SUMMARY: AddressSanitizer: heap-buffer-overflow",
    )
    assert result.stdout == b""  # it stopped before the printf


async def test_use_after_free(c: CRunner) -> None:
    result = await run_sanitized(c, "asan_use_after_free.c")
    assert_reported(
        result,
        "ERROR: AddressSanitizer: heap-use-after-free",
        "READ of size 4",
        "asan_use_after_free.c:8",
        "freed by thread T0 here",
        "asan_use_after_free.c:7",
    )


async def test_signed_integer_overflow(c: CRunner) -> None:
    result = await run_sanitized(c, "ubsan_overflow.c")
    assert_reported(
        result,
        "ubsan_overflow.c:7",
        "runtime error: signed integer overflow",
        "2147483647 + 1 cannot be represented in type 'int'",
    )
    assert result.stdout == b""  # -fno-sanitize-recover: it stops at the first error


async def test_memory_leak(c: CRunner) -> None:
    result = await run_sanitized(c, "lsan_leak.c")
    stderr = assert_reported(
        result,
        "ERROR: LeakSanitizer: detected memory leaks",
        "Direct leak of 12 byte(s) in 1 object(s)",
        "duplicate",
        "lsan_leak.c:6",
        "SUMMARY: AddressSanitizer: 12 byte(s) leaked in 1 allocation(s).",
    )
    assert "main" in stderr
    assert "lsan_leak.c:12" in stderr


async def test_clean_program_is_silent(c: CRunner) -> None:
    result = await run_sanitized(c, "sanitizer_clean.c")
    assert result.status is RunStatus.EXITED
    assert result.exit_code == 0
    assert result.stdout == b"332833500\n"
    assert result.stderr == b""
    # Shadow memory is reserved, not resident: far below the sanitize memory limit.
    assert result.max_rss_kb < SANITIZE_MEMORY_KB // 2
