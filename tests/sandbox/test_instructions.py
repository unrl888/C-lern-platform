"""Counting executed instructions with valgrind (cachegrind)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from clern.sandbox.models import Limits, RunStatus, TestCase

if TYPE_CHECKING:
    from conftest import CRunner

pytestmark = pytest.mark.docker


async def test_counts_are_deterministic_and_grow_with_work(c: CRunner) -> None:
    tests = [
        TestCase(id="small-1", args=["1000"]),
        TestCase(id="small-2", args=["1000"]),
        TestCase(id="large", args=["100000"]),
    ]
    report = await c.run(c.job("work.c", tests=tests, count_instructions=True))
    small_1, small_2, large = report.tests
    for result in report.tests:
        assert result.status is RunStatus.EXITED
        assert result.exit_code == 0
    if small_1.instructions is None:
        pytest.skip("valgrind could not count instructions on this platform")
    assert small_2.instructions is not None
    assert large.instructions is not None
    assert small_1.instructions == small_2.instructions
    # 99,000 more iterations of a loop body that is a handful of instructions.
    assert large.instructions - small_1.instructions > 99_000 * 2
    assert small_1.instructions > 10_000  # the dynamic loader and libc start-up count too


async def test_counts_do_not_change_the_measurements(c: CRunner) -> None:
    test = TestCase(id="t", args=["20000000"])  # about 20 ms natively, 0.5 s under valgrind
    plain = await c.run(c.job("work.c", tests=[test]))
    counted = await c.run(c.job("work.c", tests=[test], count_instructions=True))
    [plain_result], [counted_result] = plain.tests, counted.tests
    assert plain_result.instructions is None
    assert counted_result.stdout == plain_result.stdout
    # Times come from the real run, not from the run under valgrind (tens of times slower).
    assert counted_result.cpu_time_ms < 10 * plain_result.cpu_time_ms + 50
    assert counted_result.wall_time_ms < 10 * plain_result.wall_time_ms + 200


async def test_failed_runs_are_not_counted(c: CRunner) -> None:
    job = c.job(
        "busy_loop.c",
        tests=[TestCase(id="t")],
        limits=Limits(cpu_time_ms=300, wall_time_ms=2000),
        count_instructions=True,
    )
    report = await c.run(job)
    [result] = report.tests
    assert result.status is RunStatus.TIME_LIMIT
    assert result.instructions is None
