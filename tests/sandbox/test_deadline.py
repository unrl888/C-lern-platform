"""Host-side guarantees with a real daemon: the overall deadline, cancellation and
concurrency. No `clern-job-*` container may survive any of them. (The job size limit
needs no daemon and is tested in test_host.py.)"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import pytest

from clern.sandbox import DockerSandbox, SandboxSettings, SandboxTimeout
from clern.sandbox.models import Job, Limits, RunStatus, TestCase

if TYPE_CHECKING:
    from conftest import CRunner

pytestmark = pytest.mark.docker


class ImpatientSandbox(DockerSandbox):
    """Gives every job far less time than its limits need."""

    def deadline_for(self, job: Job) -> float:
        return 2.0


def sleeper(c: CRunner) -> Job:
    limits = Limits(cpu_time_ms=1000, wall_time_ms=10_000)
    return c.job("sleep_forever.c", tests=[TestCase(id="sleep")], limits=limits)


async def test_host_deadline_kills_the_container(
    c: CRunner, sandbox_image: str, assert_no_containers: Callable[[], None]
) -> None:
    sandbox = ImpatientSandbox(SandboxSettings(image=sandbox_image))
    started = time.monotonic()
    with pytest.raises(SandboxTimeout, match=r"deadline of 2\.0 s"):
        await sandbox.run(sleeper(c))
    elapsed = time.monotonic() - started
    assert 2.0 <= elapsed < 15.0
    assert_no_containers()


async def test_cancelled_run_removes_the_container(
    c: CRunner, sandbox: DockerSandbox, assert_no_containers: Callable[[], None]
) -> None:
    task = asyncio.create_task(sandbox.run(sleeper(c)))
    await asyncio.sleep(2.0)  # the program is sleeping inside a running container by now
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert_no_containers()


async def test_jobs_run_concurrently_up_to_the_limit(
    c: CRunner, sandbox_image: str, assert_no_containers: Callable[[], None]
) -> None:
    sandbox = DockerSandbox(SandboxSettings(image=sandbox_image, concurrency=2))
    limits = Limits(cpu_time_ms=1000, wall_time_ms=1000)
    job = c.job("sleep_forever.c", tests=[TestCase(id="sleep")], limits=limits)
    started = time.monotonic()
    reports = await asyncio.gather(*(sandbox.run(job) for _ in range(4)))
    elapsed = time.monotonic() - started
    for report in reports:
        assert report.error is None
        assert report.tests[0].status is RunStatus.TIME_LIMIT
    # Four jobs of about 1.5 s each, two at a time: two rounds, clearly fewer than four.
    assert 2.0 <= elapsed < 6.0
    assert_no_containers()
