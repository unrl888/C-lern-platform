"""The wire contract between `DockerSandbox` and the supervisor, end to end.

These tests talk to the container with raw bytes where the models would not let us
build the payload, and check the raw report as well as its validated form.
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING, Any

import pytest

from clern.sandbox import DockerSandbox
from clern.sandbox.models import (
    PROTOCOL_VERSION,
    Analysis,
    Build,
    Job,
    Limits,
    Report,
    RunStatus,
    TestCase,
)

if TYPE_CHECKING:
    from conftest import CRunner

pytestmark = pytest.mark.docker

RAW_DEADLINE_S = 120.0

# Bytes whose base64 needs the two alphabet-specific characters: "+/+/" or "-_-_".
SPECIAL = b"\xfb\xff\xbf" * 4


async def exchange(sandbox: DockerSandbox, payload: bytes) -> dict[str, Any]:
    """Send raw bytes as the job; return the raw report, after checking it validates."""
    raw = await sandbox._run_container(payload, RAW_DEADLINE_S)
    Report.model_validate_json(raw)
    document = json.loads(raw)
    assert isinstance(document, dict)
    return document


def full_job(c: CRunner) -> Job:
    """A job with every field set to something other than its default."""
    return Job(
        version=PROTOCOL_VERSION,
        files={
            "multi_main.c": c.source("multi_main.c"),
            "multi_util.c": c.source("multi_util.c"),
            "multi_util.h": c.source("multi_util.h"),
            "echo.c": c.source("echo.c"),
        },
        analysis=Analysis(file="multi_main.c", flags=["-std=c11", "-DUNUSED=1"]),
        build=Build(
            compiler="clang",
            sources=["echo.c"],
            flags=["-std=c11", "-O1", "-Wall"],
            link_flags=["-lm", "-lc"],
            timeout_ms=20_000,
        ),
        tests=[
            TestCase(id="binary", stdin=SPECIAL, args=["a", "b c"]),
            TestCase(id="empty"),
        ],
        limits=Limits(
            cpu_time_ms=2000,
            wall_time_ms=4000,
            memory_kb=32_768,
            output_bytes=1024,
            stack_kb=4096,
            file_size_kb=1024,
        ),
        run_env={"CLERN_TEST": "yes"},
        count_instructions=True,
    )


async def test_full_job_round_trip(c: CRunner, sandbox: DockerSandbox) -> None:
    job = full_job(c)
    document = await exchange(sandbox, job.model_dump_json().encode())
    assert document["error"] is None
    assert document["version"] == PROTOCOL_VERSION
    report = Report.model_validate(document)
    assert report.analysis is not None
    assert report.analysis.ok, report.analysis
    assert report.compile is not None
    assert report.compile.ok, report.compile.output
    assert [result.id for result in report.tests] == ["binary", "empty"]
    binary, empty = report.tests
    assert binary.status is RunStatus.EXITED
    assert binary.stdout == SPECIAL
    assert empty.status is RunStatus.EXITED
    assert empty.stdout == b""
    assert binary.instructions is not None
    assert binary.instructions > 0
    # Bytes travel as URL-safe base64, as pydantic writes them.
    [raw_binary, _] = document["tests"]
    assert raw_binary["stdout"] == base64.urlsafe_b64encode(SPECIAL).decode()
    assert "-" in raw_binary["stdout"]
    assert "_" in raw_binary["stdout"]


async def test_standard_base64_and_missing_padding_are_accepted(
    c: CRunner, sandbox: DockerSandbox
) -> None:
    job = c.job("echo.c", tests=[TestCase(id="std"), TestCase(id="unpadded")])
    document = json.loads(job.model_dump_json())
    document["tests"][0]["stdin"] = base64.standard_b64encode(SPECIAL).decode()
    document["tests"][1]["stdin"] = base64.urlsafe_b64encode(b"ab").decode().rstrip("=")
    report = Report.model_validate(await exchange(sandbox, json.dumps(document).encode()))
    assert report.error is None
    assert [result.stdout for result in report.tests] == [SPECIAL, b"ab"]


@pytest.mark.parametrize("name", ["../escape.c", ".hidden.c", "dir/file.c", "", "x" * 300])
async def test_file_names_must_be_plain(c: CRunner, sandbox: DockerSandbox, name: str) -> None:
    # `Job` refuses such names on the host (see test_host.py). The supervisor must not rely
    # on that, so the job goes in as raw JSON.
    document = json.loads(c.job("hello.c", tests=[TestCase(id="t")]).model_dump_json())
    document["files"] = {name: document["files"]["hello.c"]}
    document["build"]["sources"] = [name]
    report = Report.model_validate(await exchange(sandbox, json.dumps(document).encode()))
    assert report.error is not None
    assert report.error.startswith("invalid job: files")
    assert report.compile is None
    assert report.tests == []


async def test_file_names_are_never_options(c: CRunner) -> None:
    # A plain name may start with "-"; it must still be a file to the compiler and clang.
    name = "-fsyntax-only.c"
    job = Job(
        files={name: c.source("hello.c")},
        analysis=Analysis(file=name),
        build=Build(sources=[name]),
        tests=[TestCase(id="t")],
    )
    report = await c.run(job)
    assert report.analysis is not None
    assert report.analysis.facts is not None
    assert report.analysis.facts.calls == {"printf": [4]}
    assert report.compile is not None
    assert report.compile.ok, report.compile.output
    assert report.tests[0].stdout == b"Hello, world!\n"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {"version": PROTOCOL_VERSION + 1},
            f"unsupported protocol version {PROTOCOL_VERSION + 1}",
        ),
        ({"surprise": True}, "surprise"),
        ({"files": {}}, "at least one file"),
        ({"build": {"sources": ["missing.c"]}}, "missing.c"),
        ({"analysis": {"file": "missing.c"}}, "missing.c"),
        ({"limits": {"cpu_time_ms": 0}}, "cpu_time_ms"),
        ({"limits": {"wall_time_ms": 120_001}}, "wall_time_ms"),
        ({"build": {"sources": ["hello.c"], "compiler": "tcc"}}, "compiler"),
        ({"run_env": {"A=B": "c"}}, "run_env"),
        ({"tests": [{"id": "t", "stdin": "not base64!"}]}, "stdin"),
    ],
)
async def test_malformed_jobs_get_an_error_report(
    c: CRunner, sandbox: DockerSandbox, change: dict[str, Any], message: str
) -> None:
    document = json.loads(c.job("hello.c", tests=[TestCase(id="t")]).model_dump_json())
    document.update(change)
    report = await exchange(sandbox, json.dumps(document).encode())
    assert report["error"] is not None
    assert report["error"].startswith("invalid job:")
    assert message in report["error"]
    assert report["compile"] is None
    assert report["tests"] == []


@pytest.mark.parametrize("payload", [b"", b"not json", b"[1, 2]", b"\xff\xfe", b"{" * 100_000])
async def test_garbage_gets_an_error_report(sandbox: DockerSandbox, payload: bytes) -> None:
    report = await exchange(sandbox, payload)
    assert report["error"] is not None
    assert report["error"].startswith("invalid job:")
