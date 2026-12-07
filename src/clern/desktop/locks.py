"""Advisory file locks between the processes of the desktop application.

`flock` locks belong to an open file description, not to a process: two `FileLock`s on one
path conflict even inside one process, the kernel drops a lock when its holder dies however
it dies, and the descriptor is not inherited by programs the holder starts (a web server
started by the supervisor must not keep the supervisor's lock after the supervisor is gone).

An exclusive holder writes its pid into the file, so that whoever is refused can say who has
it. The file itself is never deleted: a process may already have it open to wait for it.
"""

import asyncio
import fcntl
import os
from pathlib import Path

_POLL_S = 0.05


class FileLock:
    """A lock on a file, held exclusively by one process or shared by several."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None
        self._shared = False

    def try_acquire(self, *, shared: bool = False) -> bool:
        """Take the lock if it is free; True when taken. Never waits."""
        if self._fd is not None:
            raise RuntimeError(f"{self.path} is already held by this lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        if not shared:
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()}\n".encode(), 0)
        self._fd, self._shared = fd, shared
        return True

    async def acquire(self, *, shared: bool = False, timeout_s: float) -> bool:
        """Take the lock, waiting up to `timeout_s` for it to become free; True when taken."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while not self.try_acquire(shared=shared):
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(_POLL_S, remaining))
        return True

    def release(self) -> None:
        """Give the lock up. Does nothing when it is not held."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if not self._shared:
                os.ftruncate(fd, 0)  # the pid in it is no longer the holder's
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def holder_pid(self) -> int | None:
        """The pid of the process that holds the lock exclusively, if one does."""
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return None
        try:
            pid = int(text.strip())
        except ValueError:
            return None
        if self._fd is not None and not self._shared:
            return pid  # it is us
        # The file keeps the pid of a holder that was killed: only a lock still held makes
        # it current. A shared lock is refused exactly when someone holds it exclusively.
        fd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return pid
        finally:
            os.close(fd)  # closing also drops the probe's own lock
        return None
