"""`python -m clern.desktop`: the command line of the Mac application's back end.

    run [--watch-stdin]        start everything and keep it running until told to stop
    exec [--sandbox] -- CMD    run CMD with the application's database (and sandbox) up
    status                     what a running supervisor last reported
    stop                       ask a running supervisor to stop, and wait for it
    backup                     dump the database now
    restore FILE               replace the database with a dump (application closed)

`run` is what the window starts. `exec` is for everything else that needs the same
database: importing a course, reading the learner's feedback, running the tests.
"""

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from clern.config import get_settings
from clern.desktop.backup import backup_if_due, latest_backup
from clern.desktop.engine import Engine, build_engine
from clern.desktop.locks import FileLock
from clern.desktop.paths import Paths
from clern.desktop.postgres import Postgres
from clern.desktop.settings import DesktopSettings
from clern.desktop.state import State
from clern.desktop.supervisor import Commands, Supervisor
from clern.log import configure_logging, get_logger

log = get_logger("clern.desktop")

PREVIOUS_RUN_TIMEOUT_S = 90.0
"""How long a new supervisor waits for the previous one to finish shutting down."""
JOIN_TIMEOUT_S = 180.0
"""How long to wait while the last user of the services is stopping them."""


class Users:
    """Who is using the database and the sandbox engine: the last one out stops them.

    The supervisor and every `exec` hold the users' lock shared. On the way out each gives
    it up and tries to take it alone: whoever succeeds is the last and stops the services,
    keeping newcomers waiting until that is done.
    """

    def __init__(self, paths: Paths) -> None:
        self._lock = FileLock(paths.users_lock)
        self._last: bool | None = None

    async def join(self) -> None:
        if not await self._lock.acquire(shared=True, timeout_s=JOIN_TIMEOUT_S):
            raise RuntimeError("the application's services are being stopped by another process")

    def leaving_last(self) -> bool:
        """Give up our share; True when nobody else is left. Asked more than once: the same."""
        if self._last is None:
            self._lock.release()
            self._last = self._lock.try_acquire()
        return self._last

    def done(self) -> None:
        self._lock.release()


class SharedDatabase:
    """The database as the supervisor sees it: stopped only when nobody else uses it."""

    def __init__(self, postgres: Postgres, users: Users) -> None:
        self._postgres = postgres
        self._users = users

    @property
    def url(self) -> str:
        return self._postgres.url

    async def start(self) -> None:
        await self._postgres.start()

    async def healthy(self) -> bool:
        return await self._postgres.healthy()

    async def stop(self) -> None:
        if self._users.leaving_last():
            await self._postgres.stop()


class SharedEngine:
    """The sandbox engine as the supervisor sees it: stopped only when nobody else uses it."""

    def __init__(self, engine: Engine, users: Users) -> None:
        self._engine = engine
        self._users = users

    def env(self) -> dict[str, str]:
        return self._engine.env()

    async def start(self) -> None:
        await self._engine.start()

    async def ensure_image(self) -> None:
        await self._engine.ensure_image()

    async def healthy(self) -> bool:
        return await self._engine.healthy()

    async def stop(self) -> None:
        if self._users.leaving_last():
            await self._engine.stop()


def sandbox_image() -> str:
    """The image the runner will ask for."""
    from clern.runner.sandbox import sandbox_settings

    return sandbox_settings(get_settings()).image


def reserve_stdout() -> TextIO:
    """Keep standard output for results and send everything else to standard error.

    The project's logging writes to standard output, and so may anything a library prints.
    But what this command line prints there has readers: the window reads the status
    lines, a shell reads the output of `exec`. So the real standard output is set aside
    and returned, and descriptor 1 is pointed at standard error.
    """
    sys.stdout.flush()
    results = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    return results


class Reporter:
    """Prints each status for the window and keeps the latest in the state file."""

    def __init__(self, paths: Paths, out: TextIO, stop: asyncio.Event) -> None:
        self._paths = paths
        self._out = out
        self._stop = stop

    def __call__(self, state: State) -> None:
        line = state.line()
        scratch = self._paths.state.with_suffix(".tmp")
        scratch.write_text(line + "\n", encoding="utf-8")
        os.replace(scratch, self._paths.state)
        if self._out.closed:
            return
        try:
            self._out.write(line + "\n")
            self._out.flush()
        except OSError:
            # The window is gone: nobody is reading, so there is nobody to run for.
            self._stop.set()
            # Closing drops what could not be written; left open, the interpreter would
            # try once more on exit and complain.
            with contextlib.suppress(OSError):
                self._out.close()


def watch_stdin(stop: asyncio.Event) -> None:
    """Stop when standard input ends: the window holds its other end and has gone away."""
    loop = asyncio.get_running_loop()
    fd = sys.stdin.fileno()

    def readable() -> None:
        try:
            ended = os.read(fd, 4096) == b""
        except OSError:
            ended = True
        if ended:
            loop.remove_reader(fd)
            log.info("standard input ended; stopping")
            stop.set()

    loop.add_reader(fd, readable)


async def run(settings: DesktopSettings, out: TextIO, *, stdin_ends_it: bool) -> int:
    paths = settings.paths
    paths.ensure()
    stop = asyncio.Event()
    report = Reporter(paths, out, stop)
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    if stdin_ends_it:
        watch_stdin(stop)

    only_one = FileLock(paths.supervisor_lock)
    if not only_one.try_acquire():
        report(State(phase="starting", message="Завершается предыдущий запуск"))
        if not await only_one.acquire(timeout_s=PREVIOUS_RUN_TIMEOUT_S):
            report(
                State(
                    phase="failed",
                    message="C-lern уже запущен",
                    detail=f"another supervisor is running (pid {only_one.holder_pid()})",
                )
            )
            return 1
    users = Users(paths)
    try:
        await users.join()
        postgres = Postgres(paths, settings)
        engine = build_engine(paths, settings, image=sandbox_image())

        async def backup() -> None:
            await backup_if_due(postgres, paths, settings)

        supervisor = Supervisor(
            paths,
            settings,
            SharedDatabase(postgres, users),
            SharedEngine(engine, users) if engine is not None else None,
            emit=report,
            backup=backup,
        )
        return await supervisor.run(stop)
    finally:
        users.done()
        only_one.release()


async def execute(
    settings: DesktopSettings, out: TextIO, command: Sequence[str], *, sandbox: bool
) -> int:
    """Run `command` with the application's database (and sandbox engine) available.

    The command writes to the real standard output; what we log on the way goes to
    standard error.
    """
    paths = settings.paths
    paths.ensure()
    users = Users(paths)
    await users.join()
    postgres = Postgres(paths, settings)
    engine = build_engine(paths, settings, image=sandbox_image()) if sandbox else None
    try:
        await postgres.start()
        environment = {**os.environ, "CLERN_DATABASE_URL": postgres.url}
        migrate = await asyncio.create_subprocess_exec(
            *Commands().migrate,
            cwd=paths.project,
            env=environment,
            stdout=asyncio.subprocess.DEVNULL,
        )
        if await migrate.wait() != 0:
            print("clern.desktop: the database could not be migrated", file=sys.stderr)
            return 1
        if engine is not None:
            await engine.start()
            await engine.ensure_image()
            environment.update(engine.env())
        process = await asyncio.create_subprocess_exec(*command, env=environment, stdout=out)
        loop = asyncio.get_running_loop()
        # Ctrl+C reaches the command too (same terminal); we wait for it to finish.
        loop.add_signal_handler(signal.SIGINT, lambda: None)
        loop.add_signal_handler(signal.SIGTERM, process.terminate)
        return await process.wait()
    finally:
        if users.leaving_last():
            if engine is not None:
                with contextlib.suppress(Exception):
                    await engine.stop()
            with contextlib.suppress(Exception):
                await postgres.stop()
        users.done()


def status(settings: DesktopSettings, out: TextIO) -> int:
    paths = settings.paths
    lock = FileLock(paths.supervisor_lock)
    running = True
    if paths.home.is_dir() and lock.try_acquire():
        running = False
        lock.release()
    elif not paths.home.is_dir():
        running = False
    state = None
    if running and paths.state.is_file():
        with contextlib.suppress(ValueError):
            state = json.loads(paths.state.read_text(encoding="utf-8"))
    backup = latest_backup(paths) if paths.backups.is_dir() else None
    report = {
        "running": running,
        "pid": lock.holder_pid() if running else None,
        "state": state,
        "data": str(paths.home),
        "logs": str(paths.logs),
        "latest_backup": str(backup) if backup is not None else None,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2), file=out)
    return 0


async def stop_running(settings: DesktopSettings) -> int:
    paths = settings.paths
    if not paths.home.is_dir():
        return 0
    lock = FileLock(paths.supervisor_lock)
    if lock.try_acquire():
        lock.release()
        return 0
    pid = lock.holder_pid()
    if pid is None:
        print("clern.desktop: a supervisor is running, but its pid is unknown", file=sys.stderr)
        return 1
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    if not await lock.acquire(timeout_s=PREVIOUS_RUN_TIMEOUT_S):
        print(f"clern.desktop: the supervisor (pid {pid}) did not stop", file=sys.stderr)
        return 1
    lock.release()
    return 0


async def dump_now(postgres: Postgres, settings: DesktopSettings) -> Path | None:
    # An interval of nothing makes a dump due whatever the age of the last one.
    always = settings.model_copy(update={"backup_interval_h": 0.0})
    return await backup_if_due(postgres, settings.paths, always)


async def backup_now(settings: DesktopSettings, out: TextIO) -> int:
    paths = settings.paths
    paths.ensure()
    users = Users(paths)
    await users.join()
    postgres = Postgres(paths, settings)
    try:
        await postgres.start()
        print(await dump_now(postgres, settings), file=out)
        return 0
    finally:
        if users.leaving_last():
            with contextlib.suppress(Exception):
                await postgres.stop()
        users.done()


async def restore(settings: DesktopSettings, out: TextIO, source: Path) -> int:
    """Replace the database with `source`, keeping a dump of what it held before."""
    paths = settings.paths
    paths.ensure()
    only_one = FileLock(paths.supervisor_lock)
    if not only_one.try_acquire():
        # The web server and the runner would be cut off in the middle of their work.
        print("clern.desktop: close the application before restoring", file=sys.stderr)
        return 1
    users = Users(paths)
    try:
        if not await asyncio.to_thread(source.is_file):
            print(f"clern.desktop: no such file: {source}", file=sys.stderr)
            return 1
        await users.join()
        postgres = Postgres(paths, settings)
        try:
            await postgres.start()
            previous = await dump_now(postgres, settings)
            await postgres.restore(source)
            print(f"restored {source}; what the database held before: {previous}", file=out)
            return 0
        finally:
            if users.leaving_last():
                with contextlib.suppress(Exception):
                    await postgres.stop()
    finally:
        users.done()
        only_one.release()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="python -m clern.desktop", description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    run_command = commands.add_parser("run", help="start everything and keep it running")
    run_command.add_argument(
        "--watch-stdin",
        action="store_true",
        help="stop when standard input ends (the window passes this)",
    )
    exec_command = commands.add_parser("exec", help="run a command with the database up")
    exec_command.add_argument(
        "--sandbox", action="store_true", help="also start the sandbox engine"
    )
    exec_command.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- CMD")
    commands.add_parser("status", help="what a running supervisor last reported")
    commands.add_parser("stop", help="ask a running supervisor to stop")
    commands.add_parser("backup", help="dump the database now")
    restore_command = commands.add_parser("restore", help="replace the database with a dump")
    restore_command.add_argument("file", type=Path, help="a dump from the backups folder")
    return root


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    settings = DesktopSettings()
    out = reserve_stdout()
    app = get_settings()
    configure_logging(level=app.log_level, json=app.log_json)
    if arguments.command == "run":
        return asyncio.run(run(settings, out, stdin_ends_it=arguments.watch_stdin))
    if arguments.command == "exec":
        command = list(arguments.argv)
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            parser().error("exec needs a command: exec [--sandbox] -- CMD ...")
        return asyncio.run(execute(settings, out, command, sandbox=arguments.sandbox))
    if arguments.command == "status":
        return status(settings, out)
    if arguments.command == "stop":
        return asyncio.run(stop_running(settings))
    if arguments.command == "restore":
        return asyncio.run(restore(settings, out, arguments.file))
    return asyncio.run(backup_now(settings, out))


if __name__ == "__main__":
    sys.exit(main())
