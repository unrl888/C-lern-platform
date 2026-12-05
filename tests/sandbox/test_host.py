"""Host side without a Docker daemon: settings, the command line, deadlines, errors."""

from __future__ import annotations

import asyncio
import itertools
import shutil
from pathlib import Path

import pytest

from clern.sandbox import (
    DockerSandbox,
    JobTooLarge,
    Sandbox,
    SandboxError,
    SandboxSettings,
    SandboxTimeout,
)
from clern.sandbox.docker import (
    CONTAINER_PREFIX,
    SANDBOX_GID,
    SANDBOX_UID,
    _read_capped,
    job_deadline_s,
)
from clern.sandbox.models import Analysis, Build, Job, Limits, TestCase
from clern.sandbox.presets import DEFAULT_FLAGS, SANITIZE_FLAGS

NAME = f"{CONTAINER_PREFIX}0123456789abcdef"


def pairs(args: list[str]) -> set[tuple[str, str]]:
    """Every (option, next argument) pair of a command line."""
    return set(itertools.pairwise(args))


def small_job(**changes: object) -> Job:
    job = Job(files={"main.c": "int main(void) { return 0; }\n"}, build=Build(sources=["main.c"]))
    return job.model_copy(update=changes)


# -- the job model ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["../escape.c", ".hidden.c", "dir/file.c", "", "x" * 300, "nul\x00.c"]
)
def test_job_refuses_file_names_that_are_not_plain(name: str) -> None:
    # The supervisor checks this again on its side (see test_contract.py).
    with pytest.raises(ValueError, match="not a plain file name"):
        Job(files={name: "int main(void) { return 0; }\n"}, build=Build(sources=[name]))


# -- the docker run command line ----------------------------------------------------------


def test_command_line_has_every_hardening_flag() -> None:
    args = DockerSandbox().docker_run_args(NAME)
    assert args[:2] == ["docker", "run"]
    assert args[-1] == "clern-sandbox:dev"
    for flag in ("--rm", "--interactive", "--read-only"):
        assert flag in args
    expected = {
        ("--name", NAME),
        ("--pull", "never"),
        ("--network", "none"),
        ("--ipc", "none"),
        ("--log-driver", "none"),
        ("--user", f"{SANDBOX_UID}:{SANDBOX_GID}"),
        ("--cap-drop", "ALL"),
        ("--security-opt", "no-new-privileges"),
        ("--pids-limit", "64"),
        ("--memory", "512m"),
        ("--memory-swap", "512m"),
        ("--cpus", "1"),
        ("--ulimit", "nofile=256:256"),
        ("--ulimit", "core=0:0"),
        ("--sysctl", "kernel.shmmni=0"),
        ("--sysctl", "fs.mqueue.queues_max=0"),
    }
    assert expected <= pairs(args)
    tmpfs = dict(value.split(":", 1) for option, value in pairs(args) if option == "--tmpfs")
    assert set(tmpfs) == {"/work", "/tmp"}
    work = tmpfs["/work"].split(",")
    assert {"rw", "exec", "nosuid", "nodev", "size=64m", f"uid={SANDBOX_UID}"} <= set(work)
    tmp = tmpfs["/tmp"].split(",")
    assert {"noexec", "nosuid", "nodev", "size=32m"} <= set(tmp)
    assert "exec" not in tmp


def test_command_line_has_nothing_dangerous() -> None:
    args = DockerSandbox().docker_run_args(NAME)
    for option in (
        "-v",
        "--volume",
        "--mount",
        "-e",
        "--env",
        "--env-file",
        "--privileged",
        "--init",
        "--cap-add",
        "--device",
        "-p",
        "--publish",
        "--runtime",
    ):
        assert option not in args
    assert not any(arg.startswith(("--security-opt=", "seccomp", "apparmor")) for arg in args)


def test_settings_change_the_command_line() -> None:
    settings = SandboxSettings(
        docker="podman",
        image="example/sandbox:1",
        runtime="runsc",
        memory_mb=1024,
        cpus=0.5,
        pids_limit=32,
        work_tmpfs_mb=16,
        tmp_tmpfs_mb=8,
        sysctls={},
    )
    args = DockerSandbox(settings).docker_run_args(NAME)
    assert args[0] == "podman"
    assert args[-1] == "example/sandbox:1"
    assert {
        ("--runtime", "runsc"),
        ("--memory", "1024m"),
        ("--memory-swap", "1024m"),
        ("--cpus", "0.5"),
        ("--pids-limit", "32"),
    } <= pairs(args)
    assert "--sysctl" not in args
    assert any(arg.startswith("/work:") and "size=16m" in arg for arg in args)
    assert any(arg.startswith("/tmp:") and "size=8m" in arg for arg in args)


def test_settings_are_strict() -> None:
    with pytest.raises(ValueError, match="extra"):
        SandboxSettings(unknown=1)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="greater than or equal"):
        SandboxSettings(memory_mb=8)
    with pytest.raises(ValueError, match="frozen"):
        SandboxSettings().memory_mb = 1  # type: ignore[misc]


# -- deadlines ----------------------------------------------------------------------------


def test_deadline_covers_every_step() -> None:
    overhead = 15.0
    analysis_only = Job(files={"a.c": ""}, analysis=Analysis(file="a.c"))
    assert job_deadline_s(analysis_only, overhead) == pytest.approx(15 + 20 + 2)

    tests = [TestCase(id="1"), TestCase(id="2")]
    limits = Limits(wall_time_ms=4000)
    built = small_job(tests=tests, limits=limits)
    # build: 10 s + 2; each test: 4 s + 2
    assert job_deadline_s(built, overhead) == pytest.approx(15 + 12 + 2 * 6)

    counted = small_job(tests=tests, limits=limits, count_instructions=True)
    # plus, per test, valgrind: 5 s + 20 * 4 s + 2
    assert job_deadline_s(counted, overhead) == pytest.approx(15 + 12 + 2 * (6 + 87))

    sandbox = DockerSandbox(SandboxSettings(startup_overhead_s=1.0))
    assert sandbox.deadline_for(built) == pytest.approx(1 + 12 + 2 * 6)


# -- failures before or around the container ----------------------------------------------


async def test_oversized_job_is_rejected_before_anything_runs() -> None:
    # If it tried to start a container, the missing binary would raise a different error.
    sandbox = DockerSandbox(SandboxSettings(docker="/nonexistent/docker", max_job_bytes=1000))
    job = small_job(files={"main.c": "x" * 2000})
    with pytest.raises(JobTooLarge, match="more than the allowed 1000"):
        await sandbox.run(job)


async def test_missing_docker_binary() -> None:
    sandbox = DockerSandbox(SandboxSettings(docker="/nonexistent/docker"))
    with pytest.raises(SandboxError, match="cannot run '/nonexistent/docker'") as info:
        await sandbox.run(small_job())
    assert not isinstance(info.value, (JobTooLarge, SandboxTimeout))


async def test_failing_container_cli() -> None:
    false = shutil.which("false")
    assert false is not None
    sandbox = DockerSandbox(SandboxSettings(docker=false))
    with pytest.raises(SandboxError, match="exited with code 1 without a report"):
        await sandbox.run(small_job())


async def test_garbage_instead_of_a_report() -> None:
    echo = shutil.which("echo")
    assert echo is not None  # `echo run --rm ...` prints its arguments and exits 0
    sandbox = DockerSandbox(SandboxSettings(docker=echo))
    with pytest.raises(SandboxError, match="not a valid report"):
        await sandbox.run(small_job())


async def test_report_of_an_image_built_before_a_protocol_change(tmp_path: Path) -> None:
    fake = tmp_path / "docker"
    fake.write_text(
        "#!/bin/sh\ncat >/dev/null\n"
        """echo '{"version": 1, "error": "unsupported protocol version"}'\n"""
    )
    fake.chmod(0o755)
    sandbox = DockerSandbox(SandboxSettings(docker=str(fake)))
    with pytest.raises(SandboxError, match=r"protocol version 1.*rebuild the sandbox image"):
        await sandbox.run(small_job())


async def test_report_size_is_capped() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(b"x" * 100)
    reader.feed_eof()
    with pytest.raises(SandboxError, match="more than 64 bytes"):
        await _read_capped(reader, 64, strict=True)

    reader = asyncio.StreamReader()
    reader.feed_data(b"y" * 100)
    reader.feed_eof()
    assert await _read_capped(reader, 64, strict=False) == b"y" * 64


def test_timeout_is_a_sandbox_error() -> None:
    assert issubclass(SandboxTimeout, SandboxError)
    assert issubclass(JobTooLarge, SandboxError)


def test_docker_sandbox_is_a_sandbox() -> None:
    assert isinstance(DockerSandbox(), Sandbox)


def test_presets() -> None:
    assert DEFAULT_FLAGS == ("-std=c99", "-Wall", "-Wextra", "-pedantic", "-O2")
    for flag in (
        "-O0",
        "-g",
        "-fsanitize=address,undefined",
        "-fno-sanitize-recover=all",
        "-fno-omit-frame-pointer",
    ):
        assert flag in SANITIZE_FLAGS
    assert "-O2" not in SANITIZE_FLAGS
