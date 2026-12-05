"""Fixtures for the sandbox tests.

Tests marked `docker` go through the real `DockerSandbox`. The session fixture
`sandbox_image` builds `clern-sandbox:dev` once (`docker build -t clern-sandbox:dev
sandbox-image`) and skips every test that needs it, with the reason, when the Docker
CLI is missing or the daemon does not answer. A build failure with a working daemon is
a real failure, not a skip.
"""

from __future__ import annotations

import importlib
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import ModuleType

import pytest

from clern.sandbox import DockerSandbox, SandboxSettings
from clern.sandbox.docker import CONTAINER_PREFIX
from clern.sandbox.models import (
    Analysis,
    AnalysisResult,
    Build,
    Job,
    Limits,
    Report,
    SourceFacts,
    TestCase,
    is_known_construct,
)
from clern.sandbox.presets import DEFAULT_FLAGS

REPO_ROOT = Path(__file__).resolve().parents[2]
IMAGE_DIR = REPO_ROOT / "sandbox-image"
PROGRAMS = Path(__file__).resolve().parent / "programs"
IMAGE = "clern-sandbox:dev"
BUILD_TIMEOUT_S = 1800


def docker_unavailable_reason() -> str | None:
    """Why the Docker tests cannot run here, or None when they can."""
    docker = shutil.which("docker")
    if docker is None:
        return "the docker CLI is not on PATH"
    try:
        result = subprocess.run(
            [docker, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "the Docker daemon did not answer within 30 s"
    if result.returncode != 0 or not result.stdout.strip():
        detail = (result.stderr.strip().splitlines() or ["no details"])[-1]
        return f"the Docker daemon is not reachable ({detail})"
    return None


def leftover_containers() -> list[str]:
    result = subprocess.run(
        ["docker", "ps", "--all", "--filter", f"name={CONTAINER_PREFIX}", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return [name for name in result.stdout.split() if name.startswith(CONTAINER_PREFIX)]


@pytest.fixture(scope="session")
def sandbox_image() -> Iterator[str]:
    reason = docker_unavailable_reason()
    if reason is not None:
        pytest.skip(f"Docker is not available: {reason}")
    build = subprocess.run(
        ["docker", "build", "-t", IMAGE, str(IMAGE_DIR)],
        capture_output=True,
        text=True,
        timeout=BUILD_TIMEOUT_S,
        check=False,
    )
    if build.returncode != 0:
        pytest.fail(f"building the sandbox image failed:\n{build.stderr[-4000:]}")
    yield IMAGE
    leftovers = leftover_containers()
    if leftovers:
        subprocess.run(["docker", "rm", "--force", *leftovers], capture_output=True, check=False)
        pytest.fail(f"sandbox containers were left behind: {leftovers}")


@pytest.fixture
def sandbox(sandbox_image: str) -> DockerSandbox:
    return DockerSandbox(SandboxSettings(image=sandbox_image))


@pytest.fixture
def assert_no_containers(sandbox_image: str) -> Callable[[], None]:
    """Check, at a point of the test's choosing, that no job container exists."""

    def check() -> None:
        assert leftover_containers() == []

    return check


def check_facts(facts: SourceFacts) -> None:
    """Invariants every `SourceFacts` must satisfy, whatever the source."""
    for name, lines in facts.constructs.items():
        assert is_known_construct(name), f"unknown construct {name!r}"
        assert lines == sorted(lines), name
        assert all(line >= 1 for line in lines), name
    for name, lines in facts.calls.items():
        assert lines == sorted(lines), name
        assert all(line >= 1 for line in lines), name
    for name, lines in facts.types.items():
        assert name.isidentifier(), f"type {name!r} is not a name"
        assert lines == sorted(lines), name
        assert all(line >= 1 for line in lines), name
    for function in facts.functions:
        assert function.calls == sorted(set(function.calls))


class CRunner:
    """Builds jobs from the C files in `programs/` and runs them."""

    def __init__(self, sandbox: DockerSandbox) -> None:
        self.sandbox = sandbox

    @staticmethod
    def source(name: str) -> str:
        path = PROGRAMS / name
        if not path.exists():
            # Programs that attack the tools reading them (`#include "/dev/zero"`, an
            # include bomb) are stored as `<name>.txt`: as `.c` files they make an
            # editor's C indexer eat all the memory of the developer's machine.
            path = PROGRAMS / f"{name}.txt"
        return path.read_text(encoding="utf-8")

    def job(
        self,
        *names: str,
        tests: Sequence[TestCase] = (),
        flags: Sequence[str] = DEFAULT_FLAGS,
        limits: Limits | None = None,
        run_env: dict[str, str] | None = None,
        count_instructions: bool = False,
        build_timeout_ms: int = 10_000,
        extra_files: Sequence[str] = (),
    ) -> Job:
        files = {name: self.source(name) for name in (*names, *extra_files)}
        return Job(
            files=files,
            build=Build(sources=list(names), flags=list(flags), timeout_ms=build_timeout_ms),
            tests=list(tests),
            limits=limits or Limits(),
            run_env=run_env or {},
            count_instructions=count_instructions,
        )

    async def run(self, job: Job) -> Report:
        """Run `job`; the supervisor itself must not report an error."""
        report = await self.sandbox.run(job)
        assert report.error is None, report.error
        return report

    async def analyse(
        self,
        name: str,
        flags: Sequence[str] = ("-std=c99",),
        extra_files: Sequence[str] = (),
    ) -> AnalysisResult:
        files = {file: self.source(file) for file in (name, *extra_files)}
        job = Job(files=files, analysis=Analysis(file=name, flags=list(flags)))
        report = await self.sandbox.run(job)
        assert report.error is None, report.error
        assert report.compile is None
        assert report.tests == []
        assert report.analysis is not None
        if report.analysis.facts is not None:
            check_facts(report.analysis.facts)
        return report.analysis


@pytest.fixture
def c(sandbox: DockerSandbox) -> CRunner:
    return CRunner(sandbox)


@pytest.fixture(scope="session")
def supervisor() -> ModuleType:
    """The supervisor package from sandbox-image/, for testing its pure functions.

    Nothing that needs Linux or PID 1 runs at import time, so this works on any host.
    """
    sys.path.insert(0, str(IMAGE_DIR))
    try:
        package = importlib.import_module("clern_supervisor")
        for module in ("analysis", "job", "main", "process"):
            importlib.import_module(f"clern_supervisor.{module}")
    finally:
        sys.path.remove(str(IMAGE_DIR))
    return package
