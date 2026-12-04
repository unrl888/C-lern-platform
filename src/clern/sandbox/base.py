"""The `Sandbox` interface and its errors.

A program that misbehaves inside its limits (crashes, loops, floods its output) is never
an exception: that is a normal `Report` whose test results say what happened. The
exceptions below are for infrastructure failures only.
"""

from typing import Protocol, runtime_checkable

from clern.sandbox.models import Job, Report


class SandboxError(Exception):
    """The sandbox could not produce a report: Docker or the image is missing, the
    container died without answering, or its answer is not a valid report."""


class SandboxTimeout(SandboxError):
    """The job did not finish within its overall deadline; the container was killed."""


class JobTooLarge(SandboxError):
    """The serialised job exceeds the configured maximum; nothing was started."""


@runtime_checkable
class Sandbox(Protocol):
    async def run(self, job: Job) -> Report:
        """Analyse, compile and run `job` in isolation and return the supervisor's report.

        Raises `SandboxError` (or `SandboxTimeout`) when no valid report could be obtained.
        """
        ...
