"""The supervisor's child processes: starting and stopping them, their logs, and the file that
lets the next supervisor clean up after one that was killed.

Every child runs in its own session, so a Ctrl+C in a terminal reaches only the supervisor,
which then stops the children in order. A child is asked to stop with SIGTERM sent to it
alone: the runner counts them (the first lets it finish the job in hand, the second abandons
it), and the programs it runs itself must not see them. Only SIGKILL goes to the whole process
group, so that nothing a stuck child started outlives it.
"""

import asyncio
import json
import os
import signal
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from structlog.stdlib import BoundLogger

LOG_LIMIT_BYTES = 5 * 1024 * 1024
"""A log larger than this is moved aside to `<name>.log.1` before it is opened again."""
CHILDREN_FILE = "children.json"
"""Name of the file, in the data directory, that records the running children."""

TAIL_LINES = 30
_TAIL_BYTES = 16 * 1024
_LONG_LINE_BYTES = 64 * 1024  # relayed output without a newline is cut into pieces this long
_DRAIN_S = 5.0  # how long the end of a relayed output may lag behind the exit of its program
_POLL_S = 0.05

type StopSteps = Sequence[tuple[signal.Signals, float]]
"""How a child is asked to exit: each signal, and how long to wait for it to work."""


def open_log(path: Path, *, rotate: bool = True) -> BinaryIO:
    """Open a log for appending; with `rotate`, one over `LOG_LIMIT_BYTES` is moved to
    `<name>.log.1` first (one old copy is kept)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if rotate:
        with suppress(FileNotFoundError):
            if path.stat().st_size > LOG_LIMIT_BYTES:
                path.replace(path.with_name(path.name + ".1"))
    return path.open("ab")


def _tail(text: str, lines: int = TAIL_LINES) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


class Child:
    """One program the supervisor runs: started in its own session, its output in a log.

    Output goes straight into the log file, so a child keeps logging whatever happens to the
    supervisor. With `relay`, it is passed through the supervisor instead and every line is
    filtered by `relay` on the way: for short programs whose output must not reach the log
    as it is.
    """

    def __init__(
        self,
        name: str,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        log_path: Path,
        pids: "PidFile",
        log: BoundLogger,
        relay: Callable[[str], str] | None = None,
        rotate: bool = True,
    ) -> None:
        self.name = name
        self.argv = tuple(argv)
        self.cwd = cwd
        self.env = dict(env)
        self.log_path = log_path
        self._pids = pids
        self._log = log
        self._relay = relay
        self._rotate = rotate
        self._process: asyncio.subprocess.Process | None = None
        self._pump: asyncio.Task[None] | None = None
        self._offset = 0  # size of the log when the latest run started
        self._lines: deque[str] = deque(maxlen=TAIL_LINES)
        self.started_at = 0.0
        """Event-loop time of the latest start."""

    @property
    def pid(self) -> int | None:
        return None if self._process is None else self._process.pid

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def start(self) -> None:
        """Start the program (again). Raises OSError when it cannot be executed."""
        if self.running:
            raise RuntimeError(f"{self.name} is already running")
        out = open_log(self.log_path, rotate=self._rotate)
        try:
            self._offset = os.fstat(out.fileno()).st_size
            self._lines.clear()
            self._pump = None
            self._process = await asyncio.create_subprocess_exec(
                *self.argv,
                cwd=self.cwd,
                env=self.env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=out if self._relay is None else asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except BaseException:
            out.close()
            raise
        if self._relay is None:
            out.close()  # the child has its own copy of the descriptor
        else:
            assert self._process.stdout is not None
            self._pump = asyncio.create_task(self._copy_output(self._process.stdout, out))
        self.started_at = asyncio.get_running_loop().time()
        self._log.info("process started", process=self.name, pid=self._process.pid)
        await self._pids.record(self.name, self._process.pid, self.argv)

    async def wait(self) -> int:
        """Wait until the program exits; return its exit status (negative: killed by a signal)."""
        if self._process is None:
            raise RuntimeError(f"{self.name} was never started")
        code = await self._process.wait()
        if self._pump is not None:
            # asyncio.wait, unlike awaiting the task, does not cancel it when we are cancelled.
            await asyncio.wait({self._pump}, timeout=_DRAIN_S)
        self._pids.forget(self.name)
        return code

    def tail(self) -> str:
        """The last lines the program printed since its latest start."""
        if self._relay is not None:
            return "\n".join(self._lines)
        try:
            with self.log_path.open("rb") as log:
                size = log.seek(0, os.SEEK_END)
                log.seek(max(self._offset, size - _TAIL_BYTES))
                data = log.read()
        except OSError:
            return ""
        return _tail(data.decode(errors="replace"))

    async def stop(self, steps: StopSteps, kill_wait_s: float) -> None:
        """Ask the program to exit, one step after another, and kill its process group when
        it will not. Returns at once when it is not running."""
        process = self._process
        if process is None:
            return
        if process.returncode is None:
            for signum, wait_s in steps:
                self._log.info(
                    "stopping process", process=self.name, pid=process.pid, signal=signum.name
                )
                with suppress(ProcessLookupError):
                    process.send_signal(signum)
                if await _exits_within(process, wait_s):
                    break
            else:
                self._log.warning("process did not stop; killing it", process=self.name)
                if process.returncode is None:
                    with suppress(ProcessLookupError, PermissionError):
                        os.killpg(process.pid, signal.SIGKILL)
                if not await _exits_within(process, kill_wait_s):
                    # Its record stays, so the next supervisor tries again.
                    self._log.error("process survived SIGKILL", process=self.name)
                    return
        await self.wait()

    async def _copy_output(self, stream: asyncio.StreamReader, out: BinaryIO) -> None:
        try:
            pending = b""
            while chunk := await stream.read(65536):
                *lines, pending = (pending + chunk).split(b"\n")
                if len(pending) > _LONG_LINE_BYTES:
                    lines.append(pending)
                    pending = b""
                for line in lines:
                    self._write_line(out, line)
            if pending:
                self._write_line(out, pending)
        finally:
            out.close()

    def _write_line(self, out: BinaryIO, raw: bytes) -> None:
        text = raw.decode(errors="replace")
        if self._relay is not None:
            text = self._relay(text)
        out.write(text.encode() + b"\n")
        out.flush()
        self._lines.append(text)


async def _exits_within(process: asyncio.subprocess.Process, wait_s: float) -> bool:
    try:
        await asyncio.wait_for(process.wait(), wait_s)
    except TimeoutError:
        return False
    return True


# --------------------------------------------------------------------------------------
# Leftovers of a supervisor that was killed
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    pid: int
    argv: tuple[str, ...]
    started: str | None
    """Start time as `ps` shows it: with the command line, it tells our process from a
    later one that got the same pid."""


async def _ps(pid: int, column: str) -> str | None:
    """One column of `ps` for `pid`; None when there is no such process."""
    try:
        process = await asyncio.create_subprocess_exec(
            "ps",
            "-ww",
            "-o",
            f"{column}=",
            "-p",
            str(pid),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C"},  # a start time in a fixed format
        )
    except OSError:
        return None
    out, _ = await process.communicate()
    text = out.decode(errors="replace").strip()
    return text if process.returncode == 0 and text else None


def _same_command(shown: str, argv: Sequence[str]) -> bool:
    if shown == " ".join(argv):
        return True
    # A framework build of Python re-executes itself from inside Python.app, so `ps` may show
    # another path for the interpreter; the arguments after it still name the program.
    rest = " ".join(argv[1:])
    return bool(rest) and shown.endswith(" " + rest)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _gone_within(pid: int, wait_s: float) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    while _alive(pid):
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_POLL_S)
    return True


class PidFile:
    """The children that are running, kept in a file.

    A supervisor killed with SIGKILL cannot stop its children: the next one reads this file
    and stops those that are still running, so that, say, an orphaned web server does not
    keep holding the port. A recorded pid alone is never trusted: the process must still show
    the recorded command line and start time.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    async def record(self, name: str, pid: int, argv: Sequence[str]) -> None:
        started = await _ps(pid, "lstart")
        entries = self._read()
        entries[name] = _Entry(pid, tuple(argv), started)
        self._write(entries)

    def forget(self, name: str) -> None:
        entries = self._read()
        if entries.pop(name, None) is not None:
            self._write(entries)

    async def terminate_leftovers(
        self,
        steps: Callable[[str], StopSteps],
        kill_wait_s: float,
        log: BoundLogger,
    ) -> None:
        """Stop every recorded process that is still running and still is what was started,
        the runner first, the same way the supervisor stops its own children."""
        entries = self._read()
        survivors: dict[str, _Entry] = {}
        for name in sorted(entries, key=lambda name: name != "runner"):
            entry = entries[name]
            if not await self._is_ours(entry):
                log.info("recorded process is gone", process=name, pid=entry.pid)
                continue
            log.warning("stopping a process left by a previous run", process=name, pid=entry.pid)
            if not await self._terminate(entry, steps(name), kill_wait_s):
                log.error("process left by a previous run survived SIGKILL", process=name)
                survivors[name] = entry
        self._write(survivors)

    async def _is_ours(self, entry: _Entry) -> bool:
        if not _alive(entry.pid):
            return False
        command = await _ps(entry.pid, "command")
        if command is None or not _same_command(command, entry.argv):
            return False
        return entry.started is None or await _ps(entry.pid, "lstart") == entry.started

    async def _terminate(self, entry: _Entry, steps: StopSteps, kill_wait_s: float) -> bool:
        for signum, wait_s in steps:
            with suppress(ProcessLookupError):
                os.kill(entry.pid, signum)
            if await _gone_within(entry.pid, wait_s):
                return True
        with suppress(ProcessLookupError, PermissionError):
            # We started it in its own session: its process group carries its pid.
            if os.getpgid(entry.pid) == entry.pid:
                os.killpg(entry.pid, signal.SIGKILL)
            else:
                os.kill(entry.pid, signal.SIGKILL)
        return await _gone_within(entry.pid, kill_wait_s)

    def _read(self) -> dict[str, _Entry]:
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}  # missing, or damaged: nothing in it can be trusted
        entries: dict[str, _Entry] = {}
        for name, item in raw.items() if isinstance(raw, dict) else ():
            if not isinstance(item, dict):
                continue
            pid, argv, started = item.get("pid"), item.get("argv"), item.get("started")
            valid_argv = isinstance(argv, list) and all(isinstance(arg, str) for arg in argv)
            if isinstance(pid, int) and pid > 1 and valid_argv and argv:
                started = started if isinstance(started, str) else None
                entries[name] = _Entry(pid, tuple(argv), started)
        return entries

    def _write(self, entries: Mapping[str, _Entry]) -> None:
        if not entries:
            self.path.unlink(missing_ok=True)
            return
        data = {
            name: {"pid": entry.pid, "argv": list(entry.argv), "started": entry.started}
            for name, entry in entries.items()
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(json.dumps(data, indent=2) + "\n")
        temporary.replace(self.path)
