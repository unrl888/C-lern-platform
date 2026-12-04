"""Fixtures for the judging pipeline tests.

Without Docker: `ScriptedSandbox` answers each job with a function of the job, and `Kit`
builds the reports and tasks those tests need (test modules cannot import this file, so
helpers are handed out as fixtures).

With Docker (tests marked `docker`): `docker_judge` is a `SandboxJudge` on the real
`DockerSandbox`. The image `clern-sandbox:dev` is used as it is when it exists and only
built when it is missing; the tests skip when Docker is unavailable. At the end of the
session no `clern-job-*` container may be left.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from clern.judge.pipeline import JudgeSettings, SandboxJudge
from clern.judge.rules import Rules
from clern.sandbox import DockerSandbox, SandboxSettings
from clern.sandbox.docker import CONTAINER_PREFIX
from clern.sandbox.models import (
    AnalysisResult,
    CompileResult,
    FunctionFacts,
    Job,
    Report,
    RunStatus,
    SourceFacts,
    TestResult,
)
from clern.tasks import Course, Lesson, ProgramTask, TaskTest, load_course
from clern.tasks.course import Introduces

REPO_ROOT = Path(__file__).resolve().parents[3]
DEMO = REPO_ROOT / "examples" / "demo"
IMAGE_DIR = REPO_ROOT / "sandbox-image"
HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures" / "sanitizers"
PROGRAMS = HERE / "programs"
IMAGE = "clern-sandbox:dev"
BUILD_TIMEOUT_S = 1800

Responder = Callable[[Job], Report]


# --------------------------------------------------------------------------------------
# A scripted sandbox
# --------------------------------------------------------------------------------------


class ScriptedSandbox:
    """Answers the n-th job with the n-th response: a report builder, a report or an
    exception to raise. Records every job."""

    def __init__(self, *responses: Responder | Report | BaseException) -> None:
        self.responses = list(responses)
        self.jobs: list[Job] = []

    async def run(self, job: Job) -> Report:
        self.jobs.append(job)
        if not self.responses:
            raise AssertionError(f"unexpected sandbox job #{len(self.jobs)}")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        if isinstance(response, Report):
            return response
        return response(job)


class RoutingSandbox:
    """Answers every job with `route(job)`; for validation, where the order of jobs
    depends on what the pipeline finds."""

    def __init__(self, route: Responder) -> None:
        self.route = route
        self.jobs: list[Job] = []

    async def run(self, job: Job) -> Report:
        self.jobs.append(job)
        return self.route(job)


# --------------------------------------------------------------------------------------
# Report builders
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Run:
    """What one test run did; turned into a `TestResult` for the job's test ids."""

    stdout: bytes = b""
    stderr: bytes = b""
    status: RunStatus = RunStatus.EXITED
    exit_code: int | None = 0
    signal: int | None = None
    cpu_time_ms: float = 2.0
    wall_time_ms: float = 3.0
    max_rss_kb: int = 1200
    instructions: int | None = None
    stdout_truncated: bool = False
    stderr_truncated: bool = False

    def result(self, test_id: str) -> TestResult:
        return TestResult(
            id=test_id,
            status=self.status,
            exit_code=self.exit_code if self.status is RunStatus.EXITED else None,
            signal=self.signal if self.status is RunStatus.SIGNALED else None,
            cpu_time_ms=self.cpu_time_ms,
            wall_time_ms=self.wall_time_ms,
            max_rss_kb=self.max_rss_kb,
            stdout=self.stdout,
            stderr=self.stderr,
            stdout_truncated=self.stdout_truncated,
            stderr_truncated=self.stderr_truncated,
            instructions=self.instructions,
        )


def make_facts(
    constructs: dict[str, list[int]] | None = None,
    calls: dict[str, list[int]] | None = None,
    includes: Sequence[str] = ("stdio.h",),
    functions: Sequence[tuple[str, int, Sequence[str]]] = (("main", 3, ("printf",)),),
) -> SourceFacts:
    return SourceFacts(
        constructs=constructs if constructs is not None else {"function_def": [3]},
        calls=calls if calls is not None else {"printf": [5]},
        includes=list(includes),
        functions=[
            FunctionFacts(name=name, line=line, calls=sorted(set(called)))
            for name, line, called in functions
        ],
    )


@dataclass
class Answer:
    """A report for whatever job it is given: one `Run` per test (the last one repeats)."""

    runs: Sequence[Run] = (Run(),)
    compile_ok: bool = True
    compile_output: str = ""
    facts: SourceFacts | None = field(default_factory=make_facts)
    analysis_error: str = "solution.c:1:1: error: expected expression"
    error: str | None = None

    def __call__(self, job: Job) -> Report:
        analysis = None
        if job.analysis is not None:
            analysis = (
                AnalysisResult(ok=True, facts=self.facts)
                if self.facts is not None
                else AnalysisResult(ok=False, error=self.analysis_error)
            )
        compile_result = CompileResult(
            ok=self.compile_ok,
            exit_code=0 if self.compile_ok else 1,
            duration_ms=100.0,
            output=self.compile_output,
            binary_size=10_000 if self.compile_ok else None,
        )
        tests: list[TestResult] = []
        if self.compile_ok:
            for index, test in enumerate(job.tests):
                run = self.runs[min(index, len(self.runs) - 1)]
                tests.append(run.result(test.id))
        return Report(analysis=analysis, compile=compile_result, tests=tests, error=self.error)


def fixture_stderr(case: str) -> bytes:
    return (FIXTURES / f"{case}.stderr").read_bytes()


# --------------------------------------------------------------------------------------
# Tasks and courses
# --------------------------------------------------------------------------------------

SOLUTION = '#include <stdio.h>\n\nint main(void)\n{\n    printf("1\\n");\n    return 0;\n}\n'


def make_task(
    *,
    tests: Sequence[TaskTest] | None = None,
    rules: Rules | None = None,
    wrong: dict[str, str] | None = None,
    template: str | None = None,
    **extra: Any,
) -> ProgramTask:
    return ProgramTask(
        id="task",
        title="Task",
        difficulty=1,
        concepts=["output"],
        statement="Print something.",
        solution=SOLUTION,
        template=template,
        tests=list(tests) if tests is not None else [TaskTest(stdin="1\n"), TaskTest(stdin="2\n")],
        rules=rules or Rules(),
        wrong=wrong or {},
        **extra,
    )


def make_course(*tasks: Any, std: str = "c11") -> Course:
    lesson = Lesson(
        id="lesson",
        title="Lesson",
        introduces=Introduces(
            concepts=["output"], headers=["stdio.h"], functions=["printf", "scanf"]
        ),
        tasks=list(tasks),
    )
    return Course(id="course", title="Course", std=std, lessons=[lesson])


class Kit:
    """Builders for the tests without Docker."""

    Run = Run
    Answer = Answer
    ScriptedSandbox = ScriptedSandbox
    RoutingSandbox = RoutingSandbox
    make_facts = staticmethod(make_facts)
    make_task = staticmethod(make_task)
    make_course = staticmethod(make_course)
    fixture_stderr = staticmethod(fixture_stderr)
    SOLUTION = SOLUTION

    @staticmethod
    def judge(sandbox: Any, settings: JudgeSettings | None = None) -> SandboxJudge:
        return SandboxJudge(sandbox, settings)


@pytest.fixture
def kit() -> type[Kit]:
    return Kit


@pytest.fixture(scope="session")
def demo() -> Course:
    return load_course(DEMO)


# --------------------------------------------------------------------------------------
# Docker
# --------------------------------------------------------------------------------------


def docker_unavailable_reason() -> str | None:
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


def image_exists(image: str) -> bool:
    result = subprocess.run(
        ["docker", "image", "inspect", image], capture_output=True, timeout=60, check=False
    )
    return result.returncode == 0


@pytest.fixture(scope="session")
def judge_image() -> Iterator[str]:
    reason = docker_unavailable_reason()
    if reason is not None:
        pytest.skip(f"Docker is not available: {reason}")
    if not image_exists(IMAGE):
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
def docker_judge(judge_image: str) -> SandboxJudge:
    return SandboxJudge(DockerSandbox(SandboxSettings(image=judge_image)))


@pytest.fixture
def program() -> Callable[[str], str]:
    """The text of a C file in `programs/`."""

    def read(name: str) -> str:
        return (PROGRAMS / name).read_text(encoding="utf-8")

    return read
