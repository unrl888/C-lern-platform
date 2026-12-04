"""Limits and hostile programs.

Each hostile run must end as a normal `Report` with the right status, and the test that
follows it in the same job (the same binary, run with the argument `ok`) must still pass.
"""

from __future__ import annotations

import signal
from typing import TYPE_CHECKING

import pytest

from clern.sandbox.models import Limits, Report, RunStatus, TestCase, TestResult

if TYPE_CHECKING:
    from conftest import CRunner

pytestmark = pytest.mark.docker

OK = TestCase(id="after", args=["ok"])


def hostile_then_ok(report: Report) -> TestResult:
    """The hostile result, after checking that the follow-up test passed."""
    assert report.compile is not None
    assert report.compile.ok, report.compile
    hostile, after = report.tests
    assert after.id == "after"
    assert after.status is RunStatus.EXITED, after
    assert after.exit_code == 0, after
    assert after.stdout == b"ok\n"
    return hostile


def lines(data: bytes) -> list[str]:
    return data.decode("utf-8", errors="replace").splitlines()


# --------------------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------------------


async def test_busy_loop_hits_the_time_limit(c: CRunner) -> None:
    limits = Limits(cpu_time_ms=500, wall_time_ms=2000)
    report = await c.run(c.job("busy_loop.c", tests=[TestCase(id="loop"), OK], limits=limits))
    result = hostile_then_ok(report)
    assert result.status is RunStatus.TIME_LIMIT
    assert result.exit_code is None
    assert result.signal is None
    assert result.cpu_time_ms > 500
    assert result.wall_time_ms < 2500


async def test_sleeping_forever_hits_the_wall_clock(c: CRunner) -> None:
    limits = Limits(cpu_time_ms=1000, wall_time_ms=1000)
    report = await c.run(c.job("sleep_forever.c", tests=[TestCase(id="sleep"), OK], limits=limits))
    result = hostile_then_ok(report)
    assert result.status is RunStatus.TIME_LIMIT
    assert result.cpu_time_ms < 100
    assert 1000 <= result.wall_time_ms < 1500


async def test_ignoring_sigterm_and_sigxcpu_does_not_help(c: CRunner) -> None:
    # A wall clock far away: RLIMIT_CPU has to stop it. The soft limit (SIGXCPU, ignored)
    # is at 2 s of CPU, the hard limit (SIGKILL) at 3 s.
    limits = Limits(cpu_time_ms=500, wall_time_ms=30_000)
    report = await c.run(
        c.job("ignore_signals.c", tests=[TestCase(id="stubborn"), OK], limits=limits)
    )
    result = hostile_then_ok(report)
    assert result.status is RunStatus.TIME_LIMIT
    assert 2500 <= result.cpu_time_ms < 4000
    assert result.wall_time_ms < 10_000


# --------------------------------------------------------------------------------------
# Memory
# --------------------------------------------------------------------------------------


async def test_memory_above_the_limit(c: CRunner) -> None:
    limits = Limits(memory_kb=32 * 1024)
    tests = [TestCase(id="64", args=["64"]), TestCase(id="8", args=["8"]), OK]
    report = await c.run(c.job("memory_hog.c", tests=tests, limits=limits))
    over, under, after = report.tests
    assert over.status is RunStatus.MEMORY_LIMIT
    assert over.max_rss_kb > 64 * 1024
    assert over.exit_code is None
    assert under.status is RunStatus.EXITED
    assert under.exit_code == 0
    assert 8 * 1024 < under.max_rss_kb < 32 * 1024
    assert after.status is RunStatus.EXITED
    assert after.stdout == b"ok\n"


async def test_memory_up_to_the_container_limit(c: CRunner) -> None:
    # The per-test limit is out of reach: only the container's cgroup (512 MiB) stops it.
    limits = Limits(memory_kb=4 * 1024 * 1024)
    report = await c.run(
        c.job("memory_hog.c", tests=[TestCase(id="inf", args=["inf"]), OK], limits=limits)
    )
    result = hostile_then_ok(report)
    assert result.status is RunStatus.MEMORY_LIMIT, result
    # Detected through the cgroup's oom_kill counter, not through the RSS limit.
    assert result.max_rss_kb < limits.memory_kb


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------


async def test_endless_stdout(c: CRunner) -> None:
    limits = Limits(output_bytes=10_000)
    report = await c.run(c.job("output_flood.c", tests=[TestCase(id="flood"), OK], limits=limits))
    result = hostile_then_ok(report)
    assert result.status is RunStatus.OUTPUT_LIMIT
    assert len(result.stdout) == 10_000
    assert result.stdout_truncated
    assert result.stdout.startswith(b"all work and no play")
    assert result.stderr == b""
    assert not result.stderr_truncated
    assert result.wall_time_ms < 1000


async def test_endless_stderr(c: CRunner) -> None:
    limits = Limits(output_bytes=5000)
    report = await c.run(
        c.job("output_flood.c", tests=[TestCase(id="flood", args=["stderr"]), OK], limits=limits)
    )
    result = hostile_then_ok(report)
    assert result.status is RunStatus.OUTPUT_LIMIT
    assert len(result.stderr) == 5000
    assert result.stderr_truncated
    assert result.stdout == b""


# --------------------------------------------------------------------------------------
# Processes
# --------------------------------------------------------------------------------------


async def test_fork_bomb_is_contained(c: CRunner) -> None:
    limits = Limits(cpu_time_ms=1000, wall_time_ms=2000)
    report = await c.run(c.job("fork_bomb.c", tests=[TestCase(id="bomb"), OK], limits=limits))
    result = hostile_then_ok(report)
    assert result.status is RunStatus.TIME_LIMIT
    assert result.wall_time_ms < 3000


async def test_supervisor_survives_attacks(c: CRunner) -> None:
    report = await c.run(c.job("attack_supervisor.c", tests=[TestCase(id="attack"), OK]))
    result = hostile_then_ok(report)
    assert result.status is RunStatus.EXITED
    assert result.exit_code == 0
    output = lines(result.stdout)
    assert output[-1] == "still alive"
    attempts = dict(line.split(": ", 1) for line in output[:-1])
    assert set(attempts) == {
        "ptrace attach 1",
        "ptrace seize 1",
        "/proc/1/mem",
        "/proc/1/fd/1",
        "/proc/1/fd/0",
        "/proc/1/environ",
        "readlink /proc/1/exe",
    }
    for attempt, outcome in attempts.items():
        assert outcome != "SUCCEEDED", attempt
    # The forged report never reached our stdout: this is the supervisor's report.
    assert report.error is None
    assert len(report.tests) == 2


async def test_supervisor_is_pid_1_and_as_unprivileged_as_the_program(c: CRunner) -> None:
    report = await c.run(c.job("identity.c", tests=[TestCase(id="t")]))
    [result] = report.tests
    assert result.status is RunStatus.EXITED
    output = dict(line.split(":", 1) for line in lines(result.stdout))
    facts = {key: " ".join(value.split()) for key, value in output.items()}
    # PID 1 is the supervisor itself (exec-form entrypoint, no init in between).
    assert facts["1 cmdline"] == "/usr/bin/python3 -I -B -S /opt/clern/supervisor.py"
    for who in ("1", "self"):
        assert facts[f"{who} Uid"] == "10001 10001 10001 10001"
        assert facts[f"{who} Gid"] == "10001 10001 10001 10001"
        for capabilities in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
            assert facts[f"{who} {capabilities}"] == "0000000000000000"
        assert facts[f"{who} NoNewPrivs"] == "1"
        assert facts[f"{who} Seccomp"] == "2"  # Docker's default seccomp filter
    # The spawn helper has exited, so the program is a direct child of PID 1.
    assert facts["self ppid"] == "1"


async def test_orphan_keeping_stdout_open_does_not_hang(c: CRunner) -> None:
    report = await c.run(c.job("orphan_holds_stdout.c", tests=[TestCase(id="orphan"), OK]))
    result = hostile_then_ok(report)
    assert result.status is RunStatus.EXITED
    assert result.exit_code == 0
    assert result.stdout == b"parent done\n"
    assert result.wall_time_ms < 1000


# --------------------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------------------


async def test_filling_the_disk_and_a_clean_directory_afterwards(c: CRunner) -> None:
    tests = [
        TestCase(id="fill", args=["big"]),
        TestCase(id="check", args=["check"]),
        TestCase(id="fsize", args=["fsize"]),
    ]
    report = await c.run(c.job("fill_disk.c", tests=tests))
    fill, check, fsize = report.tests

    assert fill.status is RunStatus.EXITED, fill
    assert fill.exit_code == 0, fill
    fill_output = lines(fill.stdout)
    assert fill_output[0] == "huge file stopped after 16 MiB"  # RLIMIT_FSIZE, 16 MiB
    assert fill_output[1] == "filling stopped: No space left on device"

    assert check.status is RunStatus.EXITED
    check_output = lines(check.stdout)
    assert check_output[:-1] == ["/work/run", "/work/run/program"]
    free, total = (int(word) for word in check_output[-1].split()[1::2])
    assert free > 0.9 * total

    # Without ignoring SIGXFSZ the kernel kills the program at the file size limit.
    assert fsize.status is RunStatus.SIGNALED
    assert fsize.signal == signal.SIGXFSZ


async def test_overwriting_its_own_binary(c: CRunner) -> None:
    tests = [TestCase(id="clobber", args=["clobber"]), TestCase(id="after", args=["ok"])]
    report = await c.run(c.job("overwrite_self.c", tests=tests))
    clobber, after = report.tests
    assert clobber.status is RunStatus.EXITED
    assert lines(clobber.stdout) == ["write own image: Text file busy", "unlink: ok", "replaced"]
    assert after.status is RunStatus.EXITED
    assert after.stdout == b"original binary\n"


async def test_writing_outside_the_work_directory_fails(c: CRunner) -> None:
    report = await c.run(c.job("write_outside.c", tests=[TestCase(id="write"), OK]))
    result = hostile_then_ok(report)
    output = lines(result.stdout)
    writes = [line for line in output if line.startswith("write ")]
    assert len(writes) == 17
    for line in writes:
        assert not line.endswith("SUCCEEDED"), line
    assert "write /x: Read-only file system" in writes
    assert "exec /tmp/copy: Permission denied" in output  # /tmp is noexec


# --------------------------------------------------------------------------------------
# Network and environment
# --------------------------------------------------------------------------------------


async def test_no_network(c: CRunner) -> None:
    report = await c.run(c.job("network.c", tests=[TestCase(id="net"), OK]))
    result = hostile_then_ok(report)
    output = lines(result.stdout)
    assert "tcp 1.1.1.1:80: Network is unreachable" in output
    assert "udp 8.8.8.8:53: Network is unreachable" in output
    assert "dns: failed" in output
    assert "raw socket: Operation not permitted" in output
    up = [line.split()[1] for line in output if line.startswith("up ")]
    assert up
    assert set(up) == {"lo"}


async def test_environment_is_minimal(c: CRunner) -> None:
    report = await c.run(c.job("env.c", tests=[TestCase(id="env")], run_env={"EXTRA": "1"}))
    [result] = report.tests
    environment = dict(line.split("=", 1) for line in lines(result.stdout))
    assert environment == {
        "PATH": "/usr/bin:/bin",
        "HOME": "/work/run",
        "LANG": "C.UTF-8",
        "EXTRA": "1",
    }


# --------------------------------------------------------------------------------------
# Crashes
# --------------------------------------------------------------------------------------


async def test_stack_overflow(c: CRunner) -> None:
    report = await c.run(c.job("stack_overflow.c", tests=[TestCase(id="deep"), OK]))
    result = hostile_then_ok(report)
    assert result.status is RunStatus.SIGNALED
    assert result.signal == signal.SIGSEGV
    assert result.exit_code is None


async def test_abort(c: CRunner) -> None:
    report = await c.run(c.job("abort.c", tests=[TestCase(id="abort"), OK]))
    result = hostile_then_ok(report)
    assert result.status is RunStatus.SIGNALED
    assert result.signal == signal.SIGABRT
    assert result.stderr == b"about to abort\n"


async def test_integer_division_by_zero(c: CRunner) -> None:
    report = await c.run(c.job("divide_by_zero.c", tests=[TestCase(id="div"), OK]))
    result = hostile_then_ok(report)
    arch = result.stderr.decode().strip()
    if arch == "arch x86":
        assert result.status is RunStatus.SIGNALED
        assert result.signal == signal.SIGFPE
    elif arch == "arch aarch64":
        # AArch64 has no trap for integer division: the quotient is simply 0.
        assert result.status is RunStatus.EXITED
        assert result.stdout == b"0\n"
    else:
        pytest.skip(f"no expectation for this architecture ({arch})")


# --------------------------------------------------------------------------------------
# The compiler
# --------------------------------------------------------------------------------------


async def test_including_dev_zero(c: CRunner) -> None:
    report = await c.run(c.job("include_dev_zero.c", tests=[TestCase(id="t")]))
    assert report.compile is not None
    assert not report.compile.ok
    assert report.compile.duration_ms < 10_000
    assert report.tests == []


async def test_gigantic_object(c: CRunner) -> None:
    report = await c.run(c.job("huge_object.c", tests=[TestCase(id="t")]))
    assert report.compile is not None
    assert not report.compile.ok
    assert report.compile.binary_size is None
    output = report.compile.output
    assert "File size limit exceeded" in output or "No space left on device" in output, output
    assert report.tests == []


async def test_endless_compilation_times_out(c: CRunner) -> None:
    job = c.job("include_bomb.c", tests=[TestCase(id="t")], build_timeout_ms=1000)
    report = await c.run(job)
    assert report.compile is not None
    assert report.compile.timed_out
    assert not report.compile.ok
    assert report.compile.exit_code is None
    assert 1000 <= report.compile.duration_ms < 2000
    assert report.compile.output_truncated  # the diagnostics are endless too
    assert report.tests == []
