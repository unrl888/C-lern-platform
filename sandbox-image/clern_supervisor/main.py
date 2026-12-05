"""Job orchestration: analysis, build, test runs and the report.

Layout of the work tmpfs (the only writable, executable place in the container):

    /work/src/      the job's files; analysis and compilation run here
    /work/out/      the compiled binary
    /work/run/      a fresh directory per test run, holding a fresh copy of the binary

Before every test run all of /work and /tmp is wiped, so nothing a program leaves
behind (files, a modified binary, a full disk) is visible to the next one. The binary
itself is kept in the supervisor's memory between runs.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import json
import math
import os
import re
import resource
import shutil
import signal
import stat
import sys
import traceback
from typing import Any

from .analysis import source_facts
from .job import Job, JobError, Limits, TestCase, parse_job
from .process import OutputSpec, ProcessResult, kill_and_reap_all, run_process

PROTOCOL_VERSION = 2

WORK_DIR = "/work"
SRC_DIR = "/work/src"
OUT_DIR = "/work/out"
RUN_DIR = "/work/run"
TMP_DIR = "/tmp"
BINARY_NAME = "program"
OUT_BINARY = f"{OUT_DIR}/{BINARY_NAME}"

COMPILERS = {"gcc": "/usr/bin/gcc", "clang": "/usr/bin/clang"}
CLANG = "/usr/bin/clang"
VALGRIND = "/usr/bin/valgrind"

MAX_JOB_BYTES = 64 * 1024 * 1024

ANALYSIS_TIMEOUT_MS = 20_000
"""Wall-clock limit for the clang AST dump (the job has no field for it). The host's
overall deadline (`clern.sandbox.docker`) allows for exactly this value."""
AST_CAP = 48 * 1024 * 1024
"""Largest JSON AST we are willing to parse (a file including every common header
produces about 6 MB)."""
ANALYSIS_ERROR_CAP = 16 * 1024

COMPILE_OUTPUT_CAP = 64 * 1024
COMPILE_FILE_SIZE = 128 * 1024 * 1024
"""RLIMIT_FSIZE for the compiler (the work tmpfs is smaller anyway)."""

VALGRIND_TIMEOUT_BASE_MS = 5_000
VALGRIND_TIMEOUT_FACTOR = 20
"""Wall-clock limit of an instruction-counting run: base + factor * wall_time_ms. The
host's overall deadline uses the same formula."""
VALGRIND_LOG_CAP = 64 * 1024
VALGRIND_LOG_FD = 4

RUN_NOFILE = 64

TOOL_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "TMPDIR": TMP_DIR, "HOME": WORK_DIR}
"""Environment of clang and the compiler (ASCII diagnostics)."""
RUN_ENV = {"PATH": "/usr/bin:/bin", "HOME": RUN_DIR, "LANG": "C.UTF-8"}
"""Fixed base environment of every test run; `Job.run_env` is added on top."""

PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3


# --------------------------------------------------------------------------------------
# Self-protection
# --------------------------------------------------------------------------------------


def harden_self() -> None:
    """Refuse to run where the design's guarantees do not hold, then lock ourselves.

    Untrusted programs run as our own uid. Making ourselves non-dumpable keeps them
    from ptrace-attaching to us and from opening /proc/1/{mem,fd,environ,...}, e.g.
    to write a forged report into our stdout.
    """
    if os.getpid() != 1:
        raise RuntimeError("the supervisor must be PID 1 of its container (no --init)")
    if os.getuid() == 0 or os.geteuid() == 0:
        raise RuntimeError("refusing to run as root")
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("CapEff:") and int(line.split()[1], 16) != 0:
                raise RuntimeError("refusing to run with capabilities")
    # Init only receives signals it has a handler for: keep the defaults everywhere
    # (Python installs one for SIGINT).
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    if libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise RuntimeError("cannot make the supervisor non-dumpable")


# --------------------------------------------------------------------------------------
# Workspace
# --------------------------------------------------------------------------------------


def wipe_contents(directory: str) -> None:
    """Delete everything inside `directory`, whatever a program did to permissions."""
    os.chmod(directory, 0o700)
    for root, dirs, _ in os.walk(directory):
        for name in dirs:
            path = os.path.join(root, name)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
    for entry in os.scandir(directory):
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)


def fresh_workspace() -> None:
    wipe_contents(WORK_DIR)
    wipe_contents(TMP_DIR)


def write_file(path: str, data: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, mode)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
    finally:
        os.close(fd)


def prepare_sources(job: Job) -> None:
    fresh_workspace()
    os.mkdir(SRC_DIR, 0o700)
    for name, text in job.files.items():
        write_file(os.path.join(SRC_DIR, name), text.encode("utf-8"), 0o600)


# --------------------------------------------------------------------------------------
# Limits
# --------------------------------------------------------------------------------------


def _seconds(milliseconds: int) -> int:
    return max(1, math.ceil(milliseconds / 1000))


def tool_rlimits(timeout_ms: int, file_size: int) -> list[tuple[int, int, int]]:
    cpu = _seconds(timeout_ms) + 1
    return [
        (resource.RLIMIT_CPU, cpu, cpu + 1),
        (resource.RLIMIT_FSIZE, file_size, file_size),
        (resource.RLIMIT_CORE, 0, 0),
    ]


def run_rlimits(
    limits: Limits, cpu_ms: int, nofile: int = RUN_NOFILE
) -> list[tuple[int, int, int]]:
    """Limits of a test run. RLIMIT_CPU is only a backstop above the real limit, so
    that exceeding it is measured from rusage; RLIMIT_AS is deliberately not set (it
    breaks AddressSanitizer) and RLIMIT_NPROC is per uid across the host, so the
    process count is left to the container's pids cgroup."""
    cpu = _seconds(cpu_ms) + 1
    stack = limits.stack_kb * 1024
    fsize = limits.file_size_kb * 1024
    return [
        (resource.RLIMIT_CPU, cpu, cpu + 1),
        (resource.RLIMIT_STACK, stack, stack),
        (resource.RLIMIT_FSIZE, fsize, fsize),
        (resource.RLIMIT_CORE, 0, 0),
        (resource.RLIMIT_NOFILE, nofile, nofile),
        (resource.RLIMIT_MSGQUEUE, 0, 0),
    ]


def valgrind_timeout_ms(limits: Limits) -> int:
    return VALGRIND_TIMEOUT_BASE_MS + VALGRIND_TIMEOUT_FACTOR * limits.wall_time_ms


# --------------------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------------------


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n[... truncated]"


def _describe_exit(result: ProcessResult) -> str:
    if result.signal is not None:
        return f"was killed by signal {result.signal}"
    return f"exited with code {result.exit_code}"


def source_argument(name: str) -> str:
    """A job file name as a compiler argument: `-x.c` would be read as an option."""
    return f"./{name}" if name.startswith("-") else name


def run_analysis(job: Job) -> dict[str, Any]:
    analysis = job.analysis
    assert analysis is not None
    with open(os.path.join(SRC_DIR, analysis.file), "rb") as source_file:
        source = source_file.read()
    file_argument = source_argument(analysis.file)  # clang's AST spells it this way
    argv = ["clang", *analysis.flags, "-fsyntax-only", "-Xclang", "-ast-dump=json", file_argument]
    result = run_process(
        CLANG,
        argv,
        cwd=SRC_DIR,
        env=TOOL_ENV,
        stdin=b"",
        rlimits=tool_rlimits(ANALYSIS_TIMEOUT_MS, COMPILE_FILE_SIZE),
        wall_timeout_s=ANALYSIS_TIMEOUT_MS / 1000,
        outputs=[
            OutputSpec(fds=(1,), cap=AST_CAP, kill_on_overflow=True),
            OutputSpec(fds=(2,), cap=ANALYSIS_ERROR_CAP, kill_on_overflow=False),
        ],
    )
    ast_output, diagnostics = result.outputs
    diagnostic_text = diagnostics.data.decode("utf-8", errors="replace")

    def failure(error: str) -> dict[str, Any]:
        return {"ok": False, "facts": None, "error": _truncate(error, ANALYSIS_ERROR_CAP)}

    if result.timed_out:
        return failure(f"clang did not finish within {ANALYSIS_TIMEOUT_MS} ms")
    if ast_output.overflowed:
        return failure(f"the AST is larger than {AST_CAP} bytes")
    if result.exit_code != 0:
        return failure(diagnostic_text or f"clang {_describe_exit(result)}")
    try:
        ast = json.loads(ast_output.data)
    except (ValueError, RecursionError) as exc:
        return failure(f"cannot parse clang's AST: {exc}")
    if not isinstance(ast, dict):
        return failure("unexpected AST format")
    try:
        facts = source_facts(ast, file_argument, source)
    except RecursionError:
        return failure("the AST is nested too deeply")
    return {"ok": True, "facts": facts, "error": ""}


# --------------------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------------------


def run_build(job: Job) -> tuple[dict[str, Any], bytes | None]:
    build = job.build
    assert build is not None
    os.mkdir(OUT_DIR, 0o700)
    sources = [source_argument(name) for name in build.sources]
    argv = [build.compiler, *build.flags, *sources, "-o", OUT_BINARY, *build.link_flags]
    result = run_process(
        COMPILERS[build.compiler],
        argv,
        cwd=SRC_DIR,
        env=TOOL_ENV,
        stdin=b"",
        rlimits=tool_rlimits(build.timeout_ms, COMPILE_FILE_SIZE),
        wall_timeout_s=build.timeout_ms / 1000,
        outputs=[OutputSpec(fds=(1, 2), cap=COMPILE_OUTPUT_CAP, kill_on_overflow=False)],
    )
    output = result.outputs[0]
    binary: bytes | None = None
    if not result.timed_out and result.exit_code == 0:
        try:
            if stat.S_ISREG(os.lstat(OUT_BINARY).st_mode):
                with open(OUT_BINARY, "rb") as binary_file:
                    binary = binary_file.read()
        except FileNotFoundError:
            binary = None
    compile_result = {
        "ok": binary is not None,
        "exit_code": result.exit_code,
        "timed_out": result.timed_out,
        "duration_ms": round(result.wall_ms, 3),
        "output": output.data.decode("utf-8", errors="replace"),
        "output_truncated": output.overflowed,
        "binary_size": len(binary) if binary is not None else None,
    }
    return compile_result, binary


# --------------------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------------------


def _prepare_run(binary: bytes) -> str:
    fresh_workspace()
    os.mkdir(RUN_DIR, 0o700)
    path = os.path.join(RUN_DIR, BINARY_NAME)
    write_file(path, binary, 0o700)
    return path


def _status(result: ProcessResult, limits: Limits) -> str:
    if result.killed_for_output or any(output.overflowed for output in result.outputs[:2]):
        return "output_limit"
    if result.timed_out or result.cpu_ms > limits.cpu_time_ms or result.signal == signal.SIGXCPU:
        return "time_limit"
    if result.oom_kills > 0 or result.max_rss_kb > limits.memory_kb:
        return "memory_limit"
    if result.signal is not None:
        return "signaled"
    return "exited"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii")


def run_test(job: Job, test: TestCase, binary: bytes) -> dict[str, Any]:
    limits = job.limits
    path = _prepare_run(binary)
    result = run_process(
        path,
        [f"./{BINARY_NAME}", *test.args],
        cwd=RUN_DIR,
        env={**RUN_ENV, **job.run_env},
        stdin=test.stdin,
        rlimits=run_rlimits(limits, limits.cpu_time_ms),
        wall_timeout_s=limits.wall_time_ms / 1000,
        outputs=[
            OutputSpec(fds=(1,), cap=limits.output_bytes, kill_on_overflow=True),
            OutputSpec(fds=(2,), cap=limits.output_bytes, kill_on_overflow=True),
        ],
    )
    status = _status(result, limits)
    stdout, stderr = result.outputs
    instructions = None
    if job.count_instructions and status == "exited":
        instructions = count_instructions(job, test, binary)
    return {
        "id": test.id,
        "status": status,
        "exit_code": result.exit_code if status == "exited" else None,
        "signal": result.signal if status == "signaled" else None,
        "cpu_time_ms": round(result.cpu_ms, 3),
        "wall_time_ms": round(result.wall_ms, 3),
        "max_rss_kb": result.max_rss_kb,
        "stdout": _b64(stdout.data),
        "stderr": _b64(stderr.data),
        "stdout_truncated": stdout.overflowed,
        "stderr_truncated": stderr.overflowed,
        "instructions": instructions,
    }


_INSTRUCTIONS = re.compile(rb"^==(\d+)== I\s+refs:\s+([\d,]+)\s*$", re.M)


def count_instructions(job: Job, test: TestCase, binary: bytes) -> int | None:
    """Executed instructions of one more run under cachegrind; None if that fails.

    Valgrind writes its log to a descriptor of its own (it moves it out of the client's
    reach), so the program cannot forge the count on stdout or stderr.
    """
    limits = job.limits
    timeout_ms = valgrind_timeout_ms(limits)
    try:
        path = _prepare_run(binary)
        result = run_process(
            VALGRIND,
            [
                "valgrind",
                "--tool=cachegrind",
                "--cache-sim=no",
                "--cachegrind-out-file=/dev/null",
                "--vgdb=no",
                f"--log-fd={VALGRIND_LOG_FD}",
                path,
                *test.args,
            ],
            cwd=RUN_DIR,
            env={**RUN_ENV, **job.run_env},
            stdin=test.stdin,
            rlimits=run_rlimits(limits, timeout_ms),
            wall_timeout_s=timeout_ms / 1000,
            outputs=[
                OutputSpec(fds=(1,), cap=limits.output_bytes, kill_on_overflow=True),
                OutputSpec(fds=(2,), cap=limits.output_bytes, kill_on_overflow=True),
                OutputSpec(fds=(VALGRIND_LOG_FD,), cap=VALGRIND_LOG_CAP, kill_on_overflow=False),
            ],
        )
    except Exception:  # an optional measurement must never fail the job
        return None
    if result.timed_out or result.killed_for_output or result.exit_code is None:
        return None
    for match in _INSTRUCTIONS.finditer(result.outputs[2].data):
        if int(match.group(1)) == result.pid:
            return int(match.group(2).replace(b",", b""))
    return None


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


def run_job(job: Job, report: dict[str, Any]) -> None:
    prepare_sources(job)
    if job.analysis is not None:
        report["analysis"] = run_analysis(job)
    if job.build is None:
        return
    compile_result, binary = run_build(job)
    report["compile"] = compile_result
    if binary is None:
        return
    tests: list[dict[str, Any]] = report["tests"]
    for test in job.tests:
        tests.append(run_test(job, test, binary))


def read_job_bytes() -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(0, 1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_JOB_BYTES:
            raise JobError(f"the job is larger than {MAX_JOB_BYTES} bytes")
        chunks.append(chunk)
    # Children never get our stdin; park /dev/null on it to keep descriptor 0 taken.
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    return b"".join(chunks)


def write_report(report: dict[str, Any]) -> None:
    data = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
    view = memoryview(data.encode("utf-8", errors="replace"))
    while view:
        view = view[os.write(1, view) :]


def main() -> int:
    report: dict[str, Any] = {
        "version": PROTOCOL_VERSION,
        "analysis": None,
        "compile": None,
        "tests": [],
        "error": None,
    }
    try:
        harden_self()
        raw = read_job_bytes()
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise JobError(f"not valid JSON: {exc}") from None
        run_job(parse_job(document), report)
    except JobError as exc:
        report["error"] = f"invalid job: {exc}"
    except BaseException as exc:  # whatever happens, answer with a report
        details = "".join(traceback.format_exception(exc, limit=-3))
        report["error"] = _truncate(f"internal error: {type(exc).__name__}: {exc}\n{details}", 8192)
    finally:
        if os.getpid() == 1:
            with contextlib.suppress(BaseException):
                kill_and_reap_all()
    with contextlib.suppress(BaseException):  # nothing more we could do
        write_report(report)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
