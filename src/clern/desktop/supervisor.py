"""The supervisor: brings everything the platform needs up, keeps it running, takes it down.

In order: the database, its migrations, the web server; from then on the pages can be
opened. The sandbox engine and the runner come up in the background, because the engine may
take minutes (a virtual machine, an image build) and the pages that need no code work
without it. While running, a child that exits is restarted, the database and the engine are
checked regularly, and a backup is offered the chance to run. When the caller sets the stop
event, everything is stopped: the runner first, then the web server, the engine, and the
database last.

The database and the engine are behind small protocols, and the commands that are run and
every interval are parameters: the tests drive the whole thing with fakes.
"""

import asyncio
import os
import signal
import socket
import sys
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import unquote, urlsplit

from clern.desktop.paths import Paths
from clern.desktop.procs import CHILDREN_FILE, Child, PidFile, StopSteps
from clern.desktop.settings import DesktopSettings
from clern.desktop.state import SandboxState, State
from clern.log import get_logger

HOST = "127.0.0.1"

_STARTING_DATABASE = "Запускается база данных"
_MIGRATING = "Обновляется база данных"
_STARTING_WEB = "Запускается сервер"
_DATABASE_FAILED = "Не удалось запустить базу данных"
_MIGRATIONS_FAILED = "Не удалось обновить базу данных"
_WEB_FAILED = "Не удалось запустить сервер"
_SUPERVISOR_FAILED = "Не удалось запустить приложение"
_SUPERVISOR_CRASHED = "Внутренняя ошибка: приложение остановлено"
_SANDBOX_FAILED = "Песочница не запустилась: проверка кода недоступна"
_STOPPING = "Приложение останавливается"
_STOPPED = "Приложение остановлено"

_MASK = "***"
# Shorter passwords are not scrubbed on their own: they would mangle ordinary words. The
# application's password is long and random; the URL as a whole is always scrubbed.
_MIN_SECRET_LENGTH = 8


class Database(Protocol):
    """The application's PostgreSQL."""

    async def start(self) -> None:
        """Idempotent: the database runs and accepts connections when this returns."""

    async def healthy(self) -> bool: ...

    async def stop(self) -> None: ...

    @property
    def url(self) -> str:
        """SQLAlchemy URL with the password; valid after `start()`."""


class SandboxEngine(Protocol):
    """What runs the sandbox containers: a virtual machine with a Docker daemon, say."""

    async def start(self) -> None:
        """The engine runs and `docker` answers when this returns."""

    async def ensure_image(self) -> None:
        """Build the sandbox image when it is missing or stale; may take minutes."""

    async def healthy(self) -> bool: ...

    async def stop(self) -> None: ...

    def env(self) -> dict[str, str]:
        """Extra environment for the runner, such as `DOCKER_HOST`."""


@dataclass(frozen=True)
class Commands:
    """The programs the supervisor runs."""

    migrate: tuple[str, ...] = (sys.executable, "-m", "alembic", "upgrade", "head")
    web: tuple[str, ...] = (sys.executable, "-m", "clern.web")
    runner: tuple[str, ...] = (sys.executable, "-m", "clern.runner")


@dataclass(frozen=True)
class Timings:
    """Every interval and timeout of the supervisor, in seconds."""

    web_ready_timeout_s: float = 60.0
    """The web server must answer `/readyz` with 200 within this long after it starts."""
    ready_poll_s: float = 0.2
    probe_timeout_s: float = 5.0
    """One readiness request; `/readyz` itself waits up to 3 s for the database."""
    restart_backoff_s: float = 1.0
    """Delay before restarting a child that exited; doubled after each restart."""
    restart_backoff_max_s: float = 30.0
    stable_after_s: float = 60.0
    """A child that ran this long before exiting is restarted after the first delay again."""
    health_interval_s: float = 15.0
    health_timeout_s: float = 10.0
    """One `healthy()` call; a call that takes longer counts as unhealthy."""
    database_restart_timeout_s: float = 60.0
    """`database.start()` called again after an unhealthy check."""
    engine_retry_s: float = 60.0
    """Delay before trying the sandbox again after it failed to start."""
    backup_interval_s: float = 3600.0
    runner_grace_s: float = 20.0
    """After the first SIGTERM the runner finishes the job in hand."""
    abandon_grace_s: float = 5.0
    """After the second SIGTERM the runner abandons the job; then it is killed."""
    stop_grace_s: float = 5.0
    """SIGTERM to SIGKILL for every other child."""
    kill_wait_s: float = 5.0
    service_stop_timeout_s: float = 60.0
    """`engine.stop()` and `database.stop()` each."""


class _Failure(Exception):
    """The pages cannot be served: what to tell the learner, and the technical cause."""

    def __init__(self, message: str, detail: str) -> None:
        super().__init__(detail)
        self.message = message
        self.detail = detail


class Supervisor:
    """Runs the platform until stopped. `run` is meant to be called once."""

    def __init__(
        self,
        paths: Paths,
        settings: DesktopSettings,
        database: Database,
        engine: SandboxEngine | None,
        *,
        emit: Callable[[State], None],
        commands: Commands = Commands(),
        timings: Timings = Timings(),
        backup: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        self._paths = paths
        self._settings = settings
        self._database = database
        self._engine = engine
        self._emit = emit
        self._commands = commands
        self._timings = timings
        self._backup = backup
        # A logger of its own, bound on first use: tests capture the log of one supervisor.
        self._log = get_logger("clern.desktop.supervisor")
        self._pids = PidFile(paths.home / CHILDREN_FILE)

        self._state: State | None = None
        self._env: dict[str, str] = {}  # of the web server and the runner
        self._url: str | None = None
        self._migration: Child | None = None
        self._web: Child | None = None
        self._runner: Child | None = None
        self._database_used = False
        self._engine_used = False
        self._engine_lost = asyncio.Event()
        self._startup: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._torn_down = False

    # -- the whole run ---------------------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> int:
        """Start everything and keep it running until `stop` is set; 0 after a clean stop,
        1 when the pages could not be served."""
        stop_requested = asyncio.create_task(stop.wait())
        self._startup = asyncio.create_task(self._start())
        try:
            await asyncio.wait({self._startup, stop_requested}, return_when=asyncio.FIRST_COMPLETED)
            if not self._startup.done():
                return await self._stop()
            error = self._startup.exception()
            if error is not None:
                return await self._fail(error)

            self._enter_running()
            while True:
                done, _ = await asyncio.wait(
                    {stop_requested, *self._tasks}, return_when=asyncio.FIRST_COMPLETED
                )
                if stop_requested in done:
                    return await self._stop()
                # The background tasks loop until cancelled: one that ended is a bug, and a
                # supervisor that no longer supervises should say so rather than go on.
                ended = done.pop()
                crash = None if ended.cancelled() else ended.exception()
                detail = self._describe(crash or RuntimeError(f"{ended.get_name()} ended"))
                return await self._fail(_Failure(_SUPERVISOR_CRASHED, detail))
        finally:
            stop_requested.cancel()
            if not self._torn_down:  # run() itself was cancelled
                await self._tear_down()

    async def _stop(self) -> int:
        self._log.info("stopping")
        self._show(State(phase="stopping", message=_STOPPING))
        await self._tear_down()
        self._show(State(phase="stopped", message=_STOPPED))
        self._log.info("stopped")
        return 0

    async def _fail(self, error: BaseException) -> int:
        if isinstance(error, _Failure):
            failure = error
        else:
            failure = _Failure(_SUPERVISOR_FAILED, self._describe(error))
        self._log.error("failed", reason=failure.message, detail=failure.detail)
        self._show(State(phase="failed", message=failure.message, detail=failure.detail))
        await self._tear_down()
        return 1

    # -- start-up: steps 1 to 3 --------------------------------------------------------------

    async def _start(self) -> None:
        self._show(State(phase="starting", message=_STARTING_DATABASE))
        await self._clean_up_leftovers()
        self._database_used = True
        try:
            await self._database.start()
        except Exception as error:
            raise _Failure(_DATABASE_FAILED, self._describe(error)) from error
        self._log.info("database started")
        await self._migrate()
        await self._start_web()

    async def _clean_up_leftovers(self) -> None:
        try:
            await self._pids.terminate_leftovers(self._steps, self._timings.kill_wait_s, self._log)
        except Exception as error:
            # Best effort: at worst a leftover web server keeps the port and another is used.
            self._log.error("could not clean up after a previous run", error=self._describe(error))

    async def _migrate(self) -> None:
        self._show(State(phase="starting", message=_MIGRATING))
        env = {**os.environ, "CLERN_DATABASE_URL": self._database.url}
        migration = self._migration = self._child(
            "migrate", self._commands.migrate, env, log_name="supervisor", relay=True
        )
        try:
            await migration.start()
        except OSError as error:
            raise _Failure(_MIGRATIONS_FAILED, self._describe(error)) from error
        code = await migration.wait()
        if code != 0:
            detail = f"the migrations exited with code {code}"
            raise _Failure(_MIGRATIONS_FAILED, self._with_tail(detail, migration))
        self._log.info("database migrated")

    async def _start_web(self) -> None:
        self._show(State(phase="starting", message=_STARTING_WEB))
        preferred = self._settings.web_port
        try:
            port = await asyncio.to_thread(_choose_port, preferred)
        except OSError as error:
            raise _Failure(_WEB_FAILED, self._describe(error)) from error
        if port != preferred:
            self._log.warning("the usual port is taken; using another", wanted=preferred, port=port)
        self._url = f"http://{HOST}:{port}/"
        self._env = {
            **os.environ,
            "CLERN_DATABASE_URL": self._database.url,
            "CLERN_HOST": HOST,
            "CLERN_PORT": str(port),
        }
        web = self._web = self._child("web", self._commands.web, self._env)
        try:
            await web.start()
        except OSError as error:
            raise _Failure(_WEB_FAILED, self._describe(error)) from error

        exited = asyncio.create_task(web.wait())
        ready = asyncio.create_task(self._until_ready(port))
        try:
            done, _ = await asyncio.wait(
                {exited, ready},
                timeout=self._timings.web_ready_timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (exited, ready):
                task.cancel()
            await asyncio.gather(exited, ready, return_exceptions=True)
        if ready in done:
            self._log.info("web server ready", port=port)
            return
        if exited in done:
            detail = f"the web server exited with code {exited.result()} before it was ready"
        else:
            timeout = self._timings.web_ready_timeout_s
            detail = f"the web server did not answer GET /readyz with 200 within {timeout:g} s"
        raise _Failure(_WEB_FAILED, self._with_tail(detail, web))

    async def _until_ready(self, port: int) -> None:
        # Polled: nothing tells us when the server becomes ready.
        while True:
            if await _answers_ready(port, self._timings.probe_timeout_s):
                return
            await asyncio.sleep(self._timings.ready_poll_s)

    # -- running: steps 4 to 6 ---------------------------------------------------------------

    def _enter_running(self) -> None:
        sandbox: SandboxState = "off" if self._engine is None else "starting"
        self._show(State(phase="running", url=self._url, sandbox=sandbox))
        self._log.info("running", url=self._url)
        assert self._web is not None
        self._spawn(self._keep(self._web), "keep the web server")
        if self._engine is not None:
            self._spawn(self._keep_sandbox(self._engine), "keep the sandbox")
        self._spawn(self._watch_health(), "watch health")
        if self._backup is not None:
            self._spawn(self._back_up(self._backup), "back up")

    def _spawn(self, work: Coroutine[object, object, None], name: str) -> None:
        self._tasks.add(asyncio.create_task(work, name=name))

    async def _keep(self, child: Child) -> None:
        """Restart `child` whenever it exits, waiting longer after each quick exit."""
        timings = self._timings
        loop = asyncio.get_running_loop()
        delay = timings.restart_backoff_s
        while True:
            code = await child.wait()
            uptime = loop.time() - child.started_at
            if uptime >= timings.stable_after_s:
                delay = timings.restart_backoff_s
            self._log.warning(
                "process exited; restarting it",
                process=child.name,
                code=code,
                uptime_s=round(uptime, 1),
                restart_in_s=delay,
                log=self._scrub(child.tail()),
            )
            while True:
                await asyncio.sleep(delay)
                delay = min(delay * 2, timings.restart_backoff_max_s)
                try:
                    await child.start()
                except OSError as error:
                    self._log.error(
                        "process did not start", process=child.name, error=self._describe(error)
                    )
                else:
                    break

    async def _keep_sandbox(self, engine: SandboxEngine) -> None:
        """Bring the sandbox up and keep the runner on it; start over when the engine is lost."""
        while True:
            self._engine_lost.clear()
            self._show_sandbox("starting")
            runner = await self._start_sandbox(engine)
            if runner is None:
                await asyncio.sleep(self._timings.engine_retry_s)
                continue
            self._show_sandbox("ready")
            self._log.info("sandbox ready")
            await self._keep_until_engine_lost(runner)
            self._show_sandbox("starting")
            await self._stop_child(runner)

    async def _start_sandbox(self, engine: SandboxEngine) -> Child | None:
        """The runner, started on a working engine; None after a failure, which is shown."""
        self._engine_used = True
        try:
            await engine.start()
            await engine.ensure_image()
            runner = self._runner = self._child(
                "runner", self._commands.runner, {**self._env, **engine.env()}
            )
            await runner.start()
        except Exception as error:
            detail = self._describe(error)
            retry = self._timings.engine_retry_s
            self._log.error("sandbox did not start", error=detail, retry_in_s=retry)
            self._show_sandbox("failed", message=_SANDBOX_FAILED, detail=detail)
            return None
        return runner

    async def _keep_until_engine_lost(self, runner: Child) -> None:
        keeper = asyncio.create_task(self._keep(runner))
        lost = asyncio.create_task(self._engine_lost.wait())
        try:
            done, _ = await asyncio.wait({keeper, lost}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (keeper, lost):
                task.cancel()
            await asyncio.gather(keeper, lost, return_exceptions=True)
        if keeper in done:
            keeper.result()  # it only ends by crashing: let the crash through

    async def _watch_health(self) -> None:
        timings = self._timings
        while True:
            await asyncio.sleep(timings.health_interval_s)
            if not await self._healthy("database", self._database.healthy):
                self._log.warning("database is not healthy; starting it again")
                await self._guarded(
                    "database start", self._database.start, timings.database_restart_timeout_s
                )
            engine = self._engine
            if (
                engine is not None
                and self._state is not None
                and self._state.sandbox == "ready"
                and not self._engine_lost.is_set()
                and not await self._healthy("sandbox engine", engine.healthy)
            ):
                self._log.warning("sandbox engine is not healthy; starting the sandbox again")
                self._engine_lost.set()

    async def _healthy(self, what: str, check: Callable[[], Awaitable[bool]]) -> bool:
        try:
            async with asyncio.timeout(self._timings.health_timeout_s):
                return await check()
        except Exception as error:
            self._log.warning("health check failed", service=what, error=self._describe(error))
            return False

    async def _back_up(self, backup: Callable[[], Awaitable[object]]) -> None:
        while True:
            try:
                await backup()
            except Exception as error:
                self._log.error("backup failed", error=self._describe(error))
            await asyncio.sleep(self._timings.backup_interval_s)

    # -- stopping: step 7 --------------------------------------------------------------------

    async def _tear_down(self) -> None:
        """Stop whatever was started: the runner, the web server (or the migrations), the
        engine, the database. Every step is guarded: a failure is logged and the rest still
        happens."""
        self._torn_down = True
        tasks = [*self._tasks, *([self._startup] if self._startup is not None else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

        for child in (self._runner, self._web, self._migration):
            if child is not None:
                await self._stop_child(child)
        timeout = self._timings.service_stop_timeout_s
        if self._engine is not None and self._engine_used:
            await self._guarded("sandbox engine stop", self._engine.stop, timeout)
        if self._database_used:
            await self._guarded("database stop", self._database.stop, timeout)

    async def _stop_child(self, child: Child) -> None:
        try:
            await child.stop(self._steps(child.name), self._timings.kill_wait_s)
        except Exception as error:
            self._log.error(
                "could not stop process", process=child.name, error=self._describe(error)
            )

    def _steps(self, name: str) -> StopSteps:
        timings = self._timings
        if name == "runner":
            return (
                (signal.SIGTERM, timings.runner_grace_s),
                (signal.SIGTERM, timings.abandon_grace_s),
            )
        return ((signal.SIGTERM, timings.stop_grace_s),)

    async def _guarded(
        self, what: str, call: Callable[[], Awaitable[object]], timeout_s: float
    ) -> None:
        try:
            async with asyncio.timeout(timeout_s):
                await call()
        except TimeoutError:
            self._log.error("did not finish in time", step=what, timeout_s=timeout_s)
        except Exception as error:
            self._log.error("failed", step=what, error=self._describe(error))

    # -- helpers -----------------------------------------------------------------------------

    def _child(
        self,
        name: str,
        argv: tuple[str, ...],
        env: Mapping[str, str],
        *,
        log_name: str | None = None,
        relay: bool = False,
    ) -> Child:
        return Child(
            name,
            argv,
            cwd=self._paths.project,
            env=env,
            log_path=self._paths.log(log_name or name),
            pids=self._pids,
            log=self._log,
            # The migrations write into the supervisor's log, which another writer may keep
            # open: it is filtered line by line and never moved aside.
            relay=self._scrub if relay else None,
            rotate=not relay,
        )

    def _show(self, state: State) -> None:
        if state == self._state:
            return
        self._state = state
        try:
            self._emit(state)
        except Exception:
            self._log.exception("could not report the status")

    def _show_sandbox(
        self, sandbox: SandboxState, *, message: str | None = None, detail: str | None = None
    ) -> None:
        # Once stopping or failed, late news from a background task is not news any more.
        if self._state is None or self._state.phase != "running":
            return
        self._show(
            State(phase="running", url=self._url, sandbox=sandbox, message=message, detail=detail)
        )

    def _with_tail(self, detail: str, child: Child) -> str:
        tail = child.tail()
        return self._scrub(f"{detail}:\n{tail}" if tail else detail)

    def _describe(self, error: BaseException) -> str:
        return self._scrub(str(error) or type(error).__name__)

    def _scrub(self, text: str) -> str:
        """`text` without the database URL and its password."""
        for secret in self._secrets():
            text = text.replace(secret, _MASK)
        return text

    def _secrets(self) -> list[str]:
        try:
            url = self._database.url
        except Exception:
            return []  # not known before the database has started
        if not url:
            return []
        found = {url}
        try:
            password = urlsplit(url).password
        except ValueError:
            password = None
        if password:
            found |= {password, unquote(password)}
        long_enough = {secret for secret in found if len(secret) >= _MIN_SECRET_LENGTH}
        return sorted(long_enough | {url}, key=len, reverse=True)


def _choose_port(preferred: int) -> int:
    """`preferred` when it is free, otherwise a free port chosen by the system."""
    if _port_is_free(preferred):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        port: int = probe.getsockname()[1]
        return port


def _port_is_free(port: int) -> bool:
    # A program listening on the wildcard address would not stop a bind to 127.0.0.1 on
    # macOS, yet it would take some of the connections: whatever answers counts as taken.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        if probe.connect_ex((HOST, port)) == 0:
            return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # As on the web server's own socket: connections the previous launch left in
        # TIME_WAIT do not make the port taken.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((HOST, port))
        except OSError:
            return False
    return True


async def _answers_ready(port: int, timeout_s: float) -> bool:
    """Whether `GET /readyz` on the web server answers 200."""
    request = (f"GET /readyz HTTP/1.1\r\nHost: {HOST}:{port}\r\nConnection: close\r\n\r\n").encode()
    try:
        async with asyncio.timeout(timeout_s):
            reader, writer = await asyncio.open_connection(HOST, port)
            try:
                writer.write(request)
                await writer.drain()
                status = await reader.readline()
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
    except (OSError, TimeoutError):
        return False
    parts = status.split()
    return len(parts) >= 2 and parts[1] == b"200"
