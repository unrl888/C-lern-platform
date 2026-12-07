"""File locks: one supervisor at a time, and a shared lock for everyone using the services."""

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from signal import SIGKILL

import pytest

from clern.desktop.locks import FileLock

# argv: <lock file> <exclusive|shared> [child]. With `child`, once it holds the lock it starts
# a program that inherits every descriptor it can, as the supervisor starts the web server.
HOLDER = """
import subprocess, sys, time
from pathlib import Path
from clern.desktop.locks import FileLock

lock = FileLock(Path(sys.argv[1]))
assert lock.try_acquire(shared=sys.argv[2] == "shared")
if sys.argv[3:] == ["child"]:
    inner = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], close_fds=False
    )
    print(inner.pid, flush=True)
print("locked", flush=True)
time.sleep(60)
"""


type Holder = subprocess.Popen[str]


@contextmanager
def holder(path: Path, mode: str, *, child: bool = False) -> Iterator[tuple[Holder, int | None]]:
    """Another process holding the lock, and the pid of the program it started."""
    argv = [sys.executable, "-c", HOLDER, str(path), mode, *(["child"] if child else [])]
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
    inner: int | None = None
    try:
        assert process.stdout is not None
        if child:
            inner = int(process.stdout.readline())
        assert process.stdout.readline().strip() == "locked"
        yield process, inner
    finally:
        kill(process)
        if inner is not None:
            with suppress(ProcessLookupError):
                os.kill(inner, SIGKILL)


def kill(process: Holder) -> None:
    process.kill()
    process.wait(timeout=10)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "home" / "supervisor.lock"


def test_one_exclusive_holder_at_a_time(path: Path) -> None:
    first, second = FileLock(path), FileLock(path)
    assert first.try_acquire()
    assert not second.try_acquire()
    assert not second.try_acquire(shared=True)
    assert first.holder_pid() == second.holder_pid() == os.getpid()
    first.release()
    assert second.try_acquire()
    second.release()


def test_shared_holders_keep_an_exclusive_one_out(path: Path) -> None:
    first, second, exclusive = FileLock(path), FileLock(path), FileLock(path)
    assert first.try_acquire(shared=True)
    assert second.try_acquire(shared=True)
    assert not exclusive.try_acquire()
    assert exclusive.holder_pid() is None  # nobody holds it exclusively
    first.release()
    assert not exclusive.try_acquire()
    second.release()
    assert exclusive.try_acquire()
    exclusive.release()


def test_a_release_clears_the_pid_and_can_be_repeated(path: Path) -> None:
    lock = FileLock(path)
    assert lock.try_acquire()
    with pytest.raises(RuntimeError, match="already held"):
        lock.try_acquire()
    lock.release()
    lock.release()
    assert lock.holder_pid() is None
    assert path.read_text() == ""  # the file stays: another process may be waiting on it


async def test_acquire_waits_for_the_holder(path: Path) -> None:
    holding, waiting = FileLock(path), FileLock(path)
    assert holding.try_acquire()
    asyncio.get_running_loop().call_later(0.2, holding.release)
    assert await waiting.acquire(timeout_s=10)
    waiting.release()


async def test_acquire_gives_up_after_its_timeout(path: Path) -> None:
    holding, waiting = FileLock(path), FileLock(path)
    assert holding.try_acquire(shared=True)
    started = time.monotonic()
    assert not await waiting.acquire(timeout_s=0.2)
    assert time.monotonic() - started >= 0.2
    assert await waiting.acquire(shared=True, timeout_s=0)
    waiting.release()
    holding.release()


def test_a_lock_held_by_another_process_and_released_by_its_death(path: Path) -> None:
    lock = FileLock(path)
    with holder(path, "exclusive") as (process, _):
        assert not lock.try_acquire()
        assert not lock.try_acquire(shared=True)
        assert lock.holder_pid() == process.pid
        kill(process)
        assert lock.holder_pid() is None  # the file still names it, but it holds nothing
        assert lock.try_acquire()
    assert lock.holder_pid() == os.getpid()
    lock.release()


def test_a_shared_lock_in_another_process(path: Path) -> None:
    lock = FileLock(path)
    with holder(path, "shared"):
        assert not lock.try_acquire()
        assert lock.try_acquire(shared=True)
        assert lock.holder_pid() is None
        lock.release()


def test_programs_started_by_the_holder_do_not_keep_its_lock(path: Path) -> None:
    lock = FileLock(path)
    with holder(path, "exclusive", child=True) as (process, inner):
        assert inner is not None
        kill(process)
        os.kill(inner, 0)  # still running, and still not holding the lock
        assert lock.try_acquire()
        lock.release()
