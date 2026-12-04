"""Running one process tree with limits, captured output and complete cleanup.

The supervisor is PID 1 of the container's PID namespace and runs as the same
unprivileged user as everything it starts. That gives it two guarantees that the
whole design relies on:

* processes inside the namespace cannot deliver SIGKILL or SIGSTOP to it (and no other
  signal either, as long as it keeps the default disposition), so a hostile program
  calling `kill(-1, SIGKILL)` cannot take it down;
* `kill(-1, SIGKILL)` from it reaches every other process in the container, and as
  init it inherits every orphan, so after each step it can kill and reap everything.

Programs are started through the tiny `clern-spawn` helper (see `spawn.c`) so that the
rusage of the program is its own and not inflated by the supervisor's memory.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import resource
import selectors
import signal
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

SPAWN_HELPER = "/opt/clern/clern-spawn"
STATUS_FD = 3
"""File descriptor on which the spawn helper reports the program's pid."""

MEMORY_EVENTS = "/sys/fs/cgroup/memory.events"

READ_CHUNK = 65_536
SPAWN_TIMEOUT_S = 10.0
"""How long the helper may take to fork and exec the program."""
REAP_TIMEOUT_S = 10.0
"""How long killed processes may take to disappear before we give up."""
DRAIN_TIMEOUT_S = 2.0
"""How long to wait for the last bytes in the pipes after everything is dead."""
POLL_INTERVAL_S = 0.005
"""Exit polling interval when pidfd_open is unavailable (e.g. some gVisor versions)."""


class SpawnError(Exception):
    """The program could not be started; an infrastructure problem, not a verdict."""


@dataclass(frozen=True)
class OutputSpec:
    """One pipe to capture: which descriptors of the child it is connected to."""

    fds: tuple[int, ...]
    cap: int
    """Bytes kept; anything beyond is counted and discarded."""
    kill_on_overflow: bool
    """Kill the whole process tree as soon as more than `cap` bytes arrive."""


@dataclass
class Captured:
    data: bytes
    total: int
    """Bytes the process wrote, including the discarded ones."""
    cap: int

    @property
    def overflowed(self) -> bool:
        return self.total > self.cap


@dataclass(frozen=True)
class ProcessResult:
    pid: int
    exit_code: int | None
    signal: int | None
    timed_out: bool
    """Killed by us because the wall-clock limit ran out."""
    killed_for_output: bool
    """Killed by us because a stream with `kill_on_overflow` exceeded its cap."""
    wall_ms: float
    cpu_ms: float
    max_rss_kb: int
    oom_kills: int
    """Processes the kernel OOM-killed in the container while this one ran."""
    outputs: list[Captured] = field(default_factory=list)


# --------------------------------------------------------------------------------------
# Killing and reaping
# --------------------------------------------------------------------------------------


def kill_everything() -> None:
    """SIGKILL every process in the container except ourselves (PID 1)."""
    if os.getpid() != 1:
        # Outside a container's PID namespace this would kill every process of the user.
        raise RuntimeError("refusing kill(-1): the supervisor is not PID 1")
    with contextlib.suppress(ProcessLookupError):  # nobody left
        os.kill(-1, signal.SIGKILL)


def kill_and_reap_all(timeout_s: float = REAP_TIMEOUT_S) -> None:
    """Kill every other process and reap them all, orphans included.

    Every process in the namespace descends from us, so once `waitpid` reports that we
    have no children left, nothing else is running.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        kill_everything()
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            if pid == 0:
                break
        if time.monotonic() > deadline:
            raise RuntimeError("processes survived SIGKILL and could not be reaped")
        time.sleep(0.001)


def read_oom_kills() -> int | None:
    """The cgroup's `oom_kill` counter, or None where it cannot be read."""
    try:
        with open(MEMORY_EVENTS, encoding="ascii") as events:
            for line in events:
                key, _, value = line.partition(" ")
                if key == "oom_kill":
                    return int(value)
    except (OSError, ValueError):
        return None
    return None


# --------------------------------------------------------------------------------------
# Capturing
# --------------------------------------------------------------------------------------


class _Stream:
    def __init__(self, read_fd: int, spec: OutputSpec) -> None:
        self.fd = read_fd
        self.spec = spec
        self.buffer = bytearray()
        self.total = 0
        self.open = True

    def read_available(self) -> None:
        """Read what is there without blocking; mark the stream closed at EOF."""
        while self.open:
            try:
                chunk = os.read(self.fd, READ_CHUNK)
            except BlockingIOError:
                return
            except InterruptedError:
                continue
            if not chunk:
                self.open = False
                return
            self.total += len(chunk)
            room = self.spec.cap - len(self.buffer)
            if room > 0:
                self.buffer += chunk[:room]
            if self.spec.kill_on_overflow and self.total > self.spec.cap:
                return

    @property
    def must_kill(self) -> bool:
        return self.spec.kill_on_overflow and self.total > self.spec.cap

    def result(self) -> Captured:
        return Captured(data=bytes(self.buffer), total=self.total, cap=self.spec.cap)


def _drain(streams: Sequence[_Stream]) -> None:
    """Read the rest of every pipe. Called only after all writers are dead."""
    deadline = time.monotonic() + DRAIN_TIMEOUT_S
    with selectors.DefaultSelector() as selector:
        for stream in streams:
            if stream.open:
                selector.register(stream.fd, selectors.EVENT_READ, stream)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            for key, _ in selector.select(remaining):
                stream = key.data
                assert isinstance(stream, _Stream)
                stream.read_available()
                if not stream.open:
                    selector.unregister(stream.fd)


# --------------------------------------------------------------------------------------
# Starting
# --------------------------------------------------------------------------------------


def _stdin_fd(data: bytes) -> int:
    """A readable, seekable descriptor holding `data`, like `prog < file`."""
    try:
        fd = os.memfd_create("stdin", os.MFD_CLOEXEC)
    except (AttributeError, OSError):
        # Fallback for runtimes without memfd: an unlinked file in /tmp.
        fd = os.open("/tmp", os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600)
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


def _child(
    path: str,
    argv: Sequence[str],
    cwd: str,
    env: Mapping[str, str],
    rlimits: Sequence[tuple[int, int, int]],
    fd_map: Mapping[int, int],
    status_fd: int,
) -> None:
    """Runs in the forked child: set everything up and exec the spawn helper."""
    try:
        os.setsid()
        # Dispositions set to SIG_IGN survive exec; Python ignores SIGPIPE and SIGXFSZ.
        for signum in signal.valid_signals():
            if signum in (signal.SIGKILL, signal.SIGSTOP):
                continue
            try:
                if signal.getsignal(signum) is not signal.SIG_DFL:
                    signal.signal(signum, signal.SIG_DFL)
            except (OSError, ValueError):
                pass
        signal.pthread_sigmask(signal.SIG_SETMASK, set())
        # Make the program, not the supervisor, the cgroup OOM killer's choice.
        try:
            with open("/proc/self/oom_score_adj", "w", encoding="ascii") as adj:
                adj.write("1000")
        except OSError:
            pass
        # Move every source out of the way first so that no dup2 clobbers another
        # source. This must happen before RLIMIT_NOFILE is lowered. Everything else the
        # supervisor has open is close-on-exec (PEP 446), so only the targets survive.
        parked = {
            target: fcntl.fcntl(source, fcntl.F_DUPFD_CLOEXEC, 100)
            for target, source in fd_map.items()
        }
        for target, source in parked.items():
            os.dup2(source, target, inheritable=True)
        os.chdir(cwd)
        for which, soft, hard in rlimits:
            resource.setrlimit(which, (soft, hard))
        os.execve(SPAWN_HELPER, [SPAWN_HELPER, str(STATUS_FD), path, *argv], dict(env))
    except BaseException as exc:  # nothing may escape from a forked child
        try:
            os.write(status_fd, f"F{type(exc).__name__}: {exc}\n".encode(errors="replace"))
        finally:
            os._exit(126)


def _read_status(read_fd: int) -> tuple[bytes, float]:
    """Read the helper's status pipe until EOF (= the program exec'd or failed).

    Also returns when the first bytes arrived: the helper reports the pid just before
    it exits and thereby releases the program, so that is when the program starts.
    """
    deadline = time.monotonic() + SPAWN_TIMEOUT_S
    data = bytearray()
    first_data_at: float | None = None
    with selectors.DefaultSelector() as selector:
        selector.register(read_fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SpawnError("the program did not start in time")
            if not selector.select(remaining):
                continue
            try:
                chunk = os.read(read_fd, 4096)
            except BlockingIOError:
                continue
            if not chunk:
                return bytes(data), first_data_at if first_data_at is not None else time.monotonic()
            if first_data_at is None:
                first_data_at = time.monotonic()
            data += chunk
            if len(data) > 4096:
                raise SpawnError("garbled spawn status")


def _parse_status(status: bytes) -> int:
    pid: int | None = None
    for line in status.decode("ascii", errors="replace").splitlines():
        tag, value = line[:1], line[1:]
        if tag == "P" and value.isdigit():
            pid = int(value)
        elif tag == "E":
            message = os.strerror(int(value)) if value.isdigit() else value
            raise SpawnError(f"cannot start the program: {message}")
        elif tag == "F":
            raise SpawnError(f"cannot prepare the program: {value}")
    if pid is None:
        raise SpawnError("the spawn helper did not report a pid")
    return pid


# --------------------------------------------------------------------------------------
# The main entry point
# --------------------------------------------------------------------------------------


def run_process(
    path: str,
    argv: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    stdin: bytes,
    rlimits: Sequence[tuple[int, int, int]],
    wall_timeout_s: float,
    outputs: Sequence[OutputSpec],
) -> ProcessResult:
    """Run `path` with `argv` and wait for it, enforcing the wall-clock limit.

    When the program ends (or is killed for time or output), every other process in
    the container is killed and reaped before the remaining output is drained, so a
    background child that keeps a pipe open cannot hang us.
    """
    stdin_fd = _stdin_fd(stdin)
    status_read, status_write = os.pipe2(os.O_CLOEXEC)
    pipes: list[tuple[int, int]] = []
    streams: list[_Stream] = []
    pidfd: int | None = None
    try:
        fd_map: dict[int, int] = {0: stdin_fd, STATUS_FD: status_write}
        for spec in outputs:
            read_end, write_end = os.pipe2(os.O_CLOEXEC)
            pipes.append((read_end, write_end))
            streams.append(_Stream(read_end, spec))
            for target in spec.fds:
                fd_map[target] = write_end

        oom_before = read_oom_kills()
        helper = os.fork()
        if helper == 0:  # pragma: no cover - runs in the child
            _child(path, argv, cwd, env, rlimits, fd_map, status_write)

        # The child holds its own copies now.
        os.close(status_write)
        status_write = -1
        for _, write_end in pipes:
            os.close(write_end)
        pipes = [(read_end, -1) for read_end, _ in pipes]
        os.close(stdin_fd)
        stdin_fd = -1

        try:
            status, started = _read_status(status_read)
            pid = _parse_status(status)
        except BaseException:
            kill_and_reap_all()  # the helper, and the program if it got that far
            raise
        # EOF on the status pipe means the helper is gone and the program has exec'd.
        os.waitpid(helper, 0)
        deadline = started + wall_timeout_s

        try:
            pidfd = os.pidfd_open(pid)
        except (AttributeError, OSError):
            pidfd = None

        exited = timed_out = killed_for_output = False
        with selectors.DefaultSelector() as selector:
            for stream in streams:
                os.set_blocking(stream.fd, False)
                selector.register(stream.fd, selectors.EVENT_READ, stream)
            if pidfd is not None:
                selector.register(pidfd, selectors.EVENT_READ, None)
            while not exited:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                timeout = remaining if pidfd is not None else min(remaining, POLL_INTERVAL_S)
                for key, _ in selector.select(timeout):
                    if key.data is None:
                        exited = True
                        continue
                    stream = key.data
                    assert isinstance(stream, _Stream)
                    stream.read_available()
                    if not stream.open:
                        selector.unregister(stream.fd)
                    if stream.must_kill:
                        killed_for_output = True
                if killed_for_output:
                    break
                if pidfd is None and not exited:
                    exited = (
                        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
                    )
        ended = time.monotonic()

        if not exited:
            kill_everything()
        _, wait_status, usage = os.wait4(pid, 0)
        kill_and_reap_all()
        _drain(streams)
        oom_after = read_oom_kills()

        exit_code = os.waitstatus_to_exitcode(wait_status)
        return ProcessResult(
            pid=pid,
            exit_code=exit_code if exit_code >= 0 else None,
            signal=-exit_code if exit_code < 0 else None,
            timed_out=timed_out,
            killed_for_output=killed_for_output,
            wall_ms=(ended - started) * 1000.0,
            cpu_ms=(usage.ru_utime + usage.ru_stime) * 1000.0,
            max_rss_kb=usage.ru_maxrss,
            oom_kills=(oom_after - oom_before)
            if oom_before is not None and oom_after is not None
            else 0,
            outputs=[stream.result() for stream in streams],
        )
    finally:
        for fd in (stdin_fd, status_read, status_write, pidfd):
            if fd is not None and fd >= 0:
                os.close(fd)
        for read_end, write_end in pipes:
            for fd in (read_end, write_end):
                if fd >= 0:
                    os.close(fd)
