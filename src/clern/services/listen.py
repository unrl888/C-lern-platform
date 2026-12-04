"""PostgreSQL `LISTEN` on a dedicated connection, and waiting for finished submissions.

`Listener` owns one asyncpg connection outside SQLAlchemy's pool: a listening connection
must stay open and must not be handed to anyone else. The runner also takes its
session-level advisory locks on it (see `clern.services.queue`).

`CompletionWatcher` is the web side: requests that wait for a submission register here
and are woken when the runner announces it finished. It connects lazily and never fails a
request: without a connection, waiters simply re-read the table every few seconds.
"""

import asyncio
import contextlib
from collections.abc import Callable, Iterator, Sequence
from typing import Any, Final

import asyncpg
from sqlalchemy import make_url

from clern.log import get_logger
from clern.services.queue import FINISHED_CHANNEL

CONNECT_TIMEOUT_S: Final = 5.0
CLOSE_TIMEOUT_S: Final = 5.0
RECONNECT_DELAY_S: Final = 5.0
"""After a failed connection attempt the watcher waits this long before trying again."""

log = get_logger(__name__)

type NotificationCallback = Callable[[str, str], None]
"""Called with (channel, payload) for every notification."""


def driver_dsn(database_url: str) -> str:
    """The SQLAlchemy URL (`postgresql+asyncpg://...`) as a plain libpq DSN for asyncpg."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


class Listener:
    """One dedicated asyncpg connection listening on `channels`."""

    def __init__(
        self,
        database_url: str,
        channels: Sequence[str],
        callback: NotificationCallback,
        *,
        application_name: str = "clern-listener",
    ) -> None:
        self._dsn = driver_dsn(database_url)
        self._channels = tuple(channels)
        self._callback = callback
        self._application_name = application_name
        self._connection: Any = None

    @property
    def connected(self) -> bool:
        return self._connection is not None and not self._connection.is_closed()

    @property
    def connection(self) -> Any:
        """The asyncpg connection; raises `ConnectionError` when not connected."""
        if not self.connected:
            raise ConnectionError("the listening connection is not open")
        return self._connection

    async def connect(self) -> None:
        """Open the connection and listen; a previous connection is dropped first."""
        await self.close()
        connection = await asyncpg.connect(
            self._dsn,
            timeout=CONNECT_TIMEOUT_S,
            server_settings={"application_name": self._application_name},
        )
        try:
            for channel in self._channels:
                await connection.add_listener(channel, self._dispatch)
        except BaseException:
            connection.terminate()
            raise
        self._connection = connection

    async def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is None or connection.is_closed():
            return
        try:
            await asyncio.wait_for(connection.close(), CLOSE_TIMEOUT_S)
        except Exception:
            connection.terminate()

    def _dispatch(self, _connection: Any, _pid: int, channel: str, payload: str) -> None:
        try:
            self._callback(channel, payload)
        except Exception:
            log.exception("notification callback failed", channel=channel)


class CompletionWatcher:
    """Wakes requests waiting for a submission when the runner announces it finished."""

    def __init__(self, database_url: str) -> None:
        self._listener = Listener(
            database_url, [FINISHED_CHANNEL], self._on_notify, application_name="clern-web"
        )
        self._waiters: dict[int, set[asyncio.Event]] = {}
        self._connecting = asyncio.Lock()
        self._retry_at = 0.0

    @property
    def listening(self) -> bool:
        return self._listener.connected

    async def ensure_listening(self) -> bool:
        """Connect if needed; False (without raising) when the database cannot be reached."""
        if self._listener.connected:
            return True
        async with self._connecting:
            if self._listener.connected:
                return True
            loop = asyncio.get_running_loop()
            if loop.time() < self._retry_at:
                return False
            try:
                await self._listener.connect()
            except Exception as exc:
                self._retry_at = loop.time() + RECONNECT_DELAY_S
                log.warning(
                    "cannot listen for finished submissions; polling instead",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                return False
            return True

    @contextlib.contextmanager
    def watch(self, submission_id: int) -> Iterator[asyncio.Event]:
        """An event set whenever `submission_id` is announced as finished while inside."""
        event = asyncio.Event()
        self._waiters.setdefault(submission_id, set()).add(event)
        try:
            yield event
        finally:
            waiters = self._waiters.get(submission_id)
            if waiters is not None:
                waiters.discard(event)
                if not waiters:
                    del self._waiters[submission_id]

    async def close(self) -> None:
        await self._listener.close()

    def _on_notify(self, _channel: str, payload: str) -> None:
        try:
            submission_id = int(payload)
        except ValueError:
            return
        for event in self._waiters.get(submission_id, ()):
            event.set()
