"""The supervisor, driven with fake services and tiny fake programs.

The database and the sandbox engine are fakes in this process. The web server, the runner and
the migrations are small Python programs that note what happens to them (start, environment,
signals) as JSON lines in one events file; the fakes in this process write to the same file,
so its order is the order things happened in. Every interval is shrunk through `Timings`,
and every wait is for a condition, with a timeout.
"""

import asyncio
import itertools
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from clern.desktop.paths import Paths
from clern.desktop.procs import CHILDREN_FILE, PidFile
from clern.desktop.settings import DesktopSettings
from clern.desktop.state import State
from clern.desktop.supervisor import Commands, Supervisor, Timings

PASSWORD = "pw-Zq81xLs0-not-for-logs"
URL = f"postgresql+asyncpg://clern:{PASSWORD}@127.0.0.1:5999/clern"
DOCKER_HOST = "unix:///nonexistent/fake-engine.sock"

FAST = Timings(
    web_ready_timeout_s=15,
    ready_poll_s=0.02,
    probe_timeout_s=2,
    restart_backoff_s=0.05,
    restart_backoff_max_s=0.2,
    health_interval_s=0.05,
    health_timeout_s=2,
    database_restart_timeout_s=2,
    engine_retry_s=0.05,
    # The fake runner exits on the first SIGTERM unless told otherwise: generous limits cost
    # nothing and keep a slow machine from turning a stop into a kill.
    runner_grace_s=10,
    abandon_grace_s=10,
    stop_grace_s=10,
    kill_wait_s=10,
    service_stop_timeout_s=5,
)

# Shared by the fake programs: argv is <events file> <who> <mode>.
PRELUDE = """
import json, os, signal, sys, time
EVENTS, WHO, MODE = sys.argv[1], sys.argv[2], sys.argv[3]
SEEN = ("CLERN_DATABASE_URL", "CLERN_HOST", "CLERN_PORT", "DOCKER_HOST")

def note(event, **extra):
    line = json.dumps(
        {"who": WHO, "event": event, "pid": os.getpid(), "time": time.time(), **extra}
    )
    with open(EVENTS, "a") as events:
        events.write(line + "\\n")

note("start", env={name: os.environ.get(name) for name in SEEN}, cwd=os.getcwd())
"""

FAKE_WEB = (
    PRELUDE
    + """
import http.server

if MODE == "crash":
    print("web: cannot start, the port is cursed", flush=True)
    sys.exit(3)

def on_term(signum, frame):
    note("term")
    os._exit(0)

signal.signal(signal.SIGTERM, on_term)

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if MODE == "ready" and self.path == "/readyz" else 503)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass

server = http.server.HTTPServer(("127.0.0.1", int(os.environ["CLERN_PORT"])), Handler)
note("listening")
server.serve_forever()
"""
)

# Like the real runner: the first SIGTERM lets it finish the job in hand, the second makes it
# abandon the job. "busy" has a job that outlasts the grace period; "deaf" ignores both.
FAKE_RUNNER = (
    PRELUDE
    + """
if MODE == "quit":
    sys.exit(1)

terms = 0

def on_term(signum, frame):
    global terms
    terms += 1
    note(f"term{terms}")
    if MODE == "deaf" or (MODE == "busy" and terms == 1):
        return
    note("exit")
    os._exit(0)

signal.signal(signal.SIGTERM, on_term)
note("waiting")
while True:
    time.sleep(1)
"""
)

FAKE_MIGRATE = (
    PRELUDE
    + """
from urllib.parse import urlsplit

url = os.environ["CLERN_DATABASE_URL"]
print("upgrading", url, flush=True)
if MODE == "hang":
    time.sleep(60)
if MODE == "fail":
    print('ProgrammingError: relation "tasks" already exists', flush=True)
    print("the password was", urlsplit(url).password, flush=True)
    sys.exit(1)
"""
)


# --------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------


class Events:
    """The events file: one JSON object per line."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.touch()

    def add(self, who: str, event: str) -> None:
        with self.path.open("a") as events:
            events.write(json.dumps({"who": who, "event": event}) + "\n")

    def all(self) -> list[dict[str, Any]]:
        found = []
        for line in self.path.read_text().splitlines():
            with suppress(ValueError):  # a line still being written
                found.append(json.loads(line))
        return found

    def of(self, who: str, event: str | None = None) -> list[dict[str, Any]]:
        return [e for e in self.all() if e["who"] == who and event in (None, e["event"])]

    def order(self) -> list[str]:
        return [f"{e['who']} {e['event']}" for e in self.all()]


class FakeDatabase:
    def __init__(self, events: Events) -> None:
        self.events = events
        self.url = URL
        self.calls: list[str] = []
        self.health = True
        self.hold_start: asyncio.Event | None = None
        self.start_error: Exception | None = None

    async def start(self) -> None:
        self.calls.append("start")
        self.events.add("database", "start")
        if self.hold_start is not None:
            await self.hold_start.wait()
        if self.start_error is not None:
            raise self.start_error
        self.health = True

    async def healthy(self) -> bool:
        return self.health

    async def stop(self) -> None:
        self.calls.append("stop")
        self.events.add("database", "stop")


class FakeEngine:
    def __init__(self, events: Events, *, failures: int = 0) -> None:
        self.events = events
        self.failures = failures
        self.error = "colima: the virtual machine did not boot"
        self.calls: list[str] = []
        self.health = True
        self.hold_start: asyncio.Event | None = None

    async def start(self) -> None:
        self.calls.append("start")
        self.events.add("engine", "start")
        if self.hold_start is not None:
            await self.hold_start.wait()
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError(self.error)
        self.health = True

    async def ensure_image(self) -> None:
        self.calls.append("ensure_image")

    async def healthy(self) -> bool:
        return self.health

    async def stop(self) -> None:
        self.calls.append("stop")
        self.events.add("engine", "stop")

    def env(self) -> dict[str, str]:
        return {"DOCKER_HOST": DOCKER_HOST}


@dataclass
class Harness:
    settings: DesktopSettings
    events: Events
    database: FakeDatabase
    engine: FakeEngine | None
    commands: Commands
    timings: Timings
    backup: Callable[[], Awaitable[object]] | None = None
    states: list[State] = field(default_factory=list)
    logs: list[dict[str, Any]] = field(default_factory=list)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[int] | None = None
    foreign: set[int] = field(default_factory=set)
    """Processes the test started itself and cleans up itself."""

    @property
    def paths(self) -> Paths:
        return self.settings.paths

    def start(self) -> None:
        supervisor = Supervisor(
            self.paths,
            self.settings,
            self.database,
            self.engine,
            emit=self.states.append,
            commands=self.commands,
            timings=self.timings,
            backup=self.backup,
        )
        self.task = asyncio.create_task(supervisor.run(self.stop))

    async def result(self) -> int:
        assert self.task is not None
        return await asyncio.wait_for(asyncio.shield(self.task), 30)

    async def finish(self) -> int:
        self.stop.set()
        return await self.result()

    async def until_state(self, **fields: Any) -> State:
        def matching() -> State | None:
            if self.task is not None and self.task.done():
                raise AssertionError(f"the supervisor ended: {self.states}")
            latest = self.states[-1] if self.states else None
            if latest is not None and all(getattr(latest, k) == v for k, v in fields.items()):
                return latest
            return None

        await until(matching, f"a state with {fields}; seen {self.states}")
        state = matching()
        assert state is not None
        return state

    async def until_up(self) -> State:
        """Running, the sandbox ready, and both programs past setting up their signals."""
        state = await self.until_state(sandbox="ready")
        await until(lambda: self.events.of("runner", "waiting"), "the runner to wait for jobs")
        return state

    def child_pids(self) -> set[int]:
        programs = ("web", "runner", "migrate")
        return {e["pid"] for e in self.events.all() if e["who"] in programs} - self.foreign


async def until(predicate: Callable[[], object], what: str, within_s: float = 15.0) -> None:
    deadline = time.monotonic() + within_s
    while True:
        if predicate():
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def real(path: str | Path) -> str:
    return os.path.realpath(path)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


def make_harness(
    tmp_path: Path,
    *,
    web: str = "ready",
    runner: str = "normal",
    migrate: str = "ok",
    engine: bool = True,
    engine_failures: int = 0,
    timings: Timings = FAST,
    port: int | None = None,
) -> Harness:
    programs = tmp_path / "programs"
    programs.mkdir()
    events = Events(tmp_path / "events.jsonl")
    for name, source in (("web", FAKE_WEB), ("runner", FAKE_RUNNER), ("migrate", FAKE_MIGRATE)):
        (programs / f"{name}.py").write_text(source)

    def command(name: str, mode: str) -> tuple[str, ...]:
        return (sys.executable, str(programs / f"{name}.py"), str(events.path), name, mode)

    project = tmp_path / "project"
    project.mkdir()
    settings = DesktopSettings(
        home=tmp_path / "home",
        logs=tmp_path / "logs",
        project=project,
        web_port=port if port is not None else free_port(),
    )
    settings.paths.ensure()
    return Harness(
        settings=settings,
        events=events,
        database=FakeDatabase(events),
        engine=FakeEngine(events, failures=engine_failures) if engine else None,
        commands=Commands(
            migrate=command("migrate", migrate),
            web=command("web", web),
            runner=command("runner", runner),
        ),
        timings=timings,
    )


@asynccontextmanager
async def supervised(
    tmp_path: Path, *, start: bool = True, **options: Any
) -> AsyncIterator[Harness]:
    """A supervisor with fakes; on the way out it is stopped, and no child may be left."""
    harness = make_harness(tmp_path, **options)
    with capture_logs() as logs:
        harness.logs = logs
        if start:
            harness.start()
        try:
            yield harness
        finally:
            if harness.task is not None and not harness.task.done():
                harness.stop.set()
                with suppress(Exception):
                    await asyncio.wait_for(harness.task, 30)
            leaked = sorted(pid for pid in harness.child_pids() if alive(pid))
            for pid in leaked:
                os.kill(pid, signal.SIGKILL)
    assert leaked == [], "child processes outlived the supervisor"
    assert not (harness.paths.home / CHILDREN_FILE).exists()


def status_of(url: str) -> int:
    with urllib.request.urlopen(url, timeout=5) as answer:
        status: int = answer.status
        return status


def url_of(port: int) -> str:
    return f"http://127.0.0.1:{port}/"


def port_of(state: State) -> int:
    assert state.url is not None
    return int(state.url.rstrip("/").rsplit(":", 1)[1])


# --------------------------------------------------------------------------------------
# Start, run, stop
# --------------------------------------------------------------------------------------


def test_the_default_commands_run_this_python() -> None:
    commands = Commands()
    assert commands.migrate == (sys.executable, "-m", "alembic", "upgrade", "head")
    assert commands.web == (sys.executable, "-m", "clern.web")
    assert commands.runner == (sys.executable, "-m", "clern.runner")


async def test_the_states_of_a_start_and_a_stop(tmp_path: Path) -> None:
    async with supervised(tmp_path) as h:
        await h.until_up()
        assert await h.finish() == 0
    url = url_of(h.settings.web_port)
    assert h.states == [
        State(phase="starting", message="Запускается база данных"),
        State(phase="starting", message="Обновляется база данных"),
        State(phase="starting", message="Запускается сервер"),
        State(phase="running", url=url, sandbox="starting"),
        State(phase="running", url=url, sandbox="ready"),
        State(phase="stopping", message="Приложение останавливается"),
        State(phase="stopped", message="Приложение остановлено"),
    ]
    assert all(a != b for a, b in itertools.pairwise(h.states))
    assert h.database.calls[0] == "start"
    assert h.database.calls[-1] == "stop"
    assert h.engine is not None
    assert h.engine.calls == ["start", "ensure_image", "stop"]
    logs = h.paths.logs
    assert "upgrading" in (logs / "supervisor.log").read_text()
    assert (logs / "web.log").exists()
    assert (logs / "runner.log").exists()


async def test_every_child_gets_its_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    async with supervised(tmp_path) as h:
        state = await h.until_up()
    port = str(port_of(state))
    [migrate] = h.events.of("migrate", "start")
    [web] = h.events.of("web", "start")
    [runner] = h.events.of("runner", "start")
    assert migrate["env"]["CLERN_DATABASE_URL"] == URL
    assert web["env"] == {
        "CLERN_DATABASE_URL": URL,
        "CLERN_HOST": "127.0.0.1",
        "CLERN_PORT": port,
        "DOCKER_HOST": None,
    }
    assert runner["env"] == {**web["env"], "DOCKER_HOST": DOCKER_HOST}
    assert {real(e["cwd"]) for e in (migrate, web, runner)} == {real(h.settings.project)}


async def test_without_an_engine_the_sandbox_is_off(tmp_path: Path) -> None:
    async with supervised(tmp_path, engine=False) as h:
        state = await h.until_state(phase="running")
        assert state.sandbox == "off"
        assert await h.finish() == 0
    assert h.events.of("runner") == []
    assert [s.phase for s in h.states][-2:] == ["stopping", "stopped"]
    assert {s.sandbox for s in h.states} == {"off"}


async def test_everything_stops_in_order(tmp_path: Path) -> None:
    async with supervised(tmp_path) as h:
        await h.until_up()
        assert await h.finish() == 0
    stops = [e for e in h.events.order() if e.split()[1] in ("term", "term1", "exit", "stop")]
    assert stops == ["runner term1", "runner exit", "web term", "engine stop", "database stop"]


@pytest.mark.parametrize("stage", ["database", "migrations", "web server", "sandbox"])
async def test_a_stop_during_the_start(tmp_path: Path, stage: str) -> None:
    options = {"migrations": {"migrate": "hang"}, "web server": {"web": "unready"}}
    async with supervised(tmp_path, start=False, **options.get(stage, {})) as h:
        assert h.engine is not None
        if stage == "database":
            h.database.hold_start = asyncio.Event()
        if stage == "sandbox":
            h.engine.hold_start = asyncio.Event()
        h.start()
        reached = {
            "database": lambda: h.database.calls,
            "migrations": lambda: h.events.of("migrate", "start"),
            "web server": lambda: h.events.of("web", "listening"),
            "sandbox": lambda: h.engine is not None and h.engine.calls,
        }[stage]
        await until(reached, stage)
        assert await h.finish() == 0
    phases = [s.phase for s in h.states]
    assert phases[-2:] == ["stopping", "stopped"]
    assert "failed" not in phases
    assert ("running" in phases) == (stage == "sandbox")
    assert h.database.calls[-1] == "stop"
    assert h.engine.calls == (["start", "stop"] if stage == "sandbox" else [])
    assert h.events.of("runner") == []


# --------------------------------------------------------------------------------------
# Failures while starting
# --------------------------------------------------------------------------------------


async def test_a_database_that_does_not_start(tmp_path: Path) -> None:
    async with supervised(tmp_path, start=False) as h:
        h.database.start_error = RuntimeError(f"initdb failed for {URL}")
        h.start()
        assert await h.result() == 1
    failed = h.states[-1]
    assert failed.phase == "failed"
    assert failed.message == "Не удалось запустить базу данных"
    assert failed.detail == "initdb failed for ***"
    assert h.database.calls == ["start", "stop"]
    assert h.events.of("migrate") == []


async def test_a_failed_migration(tmp_path: Path) -> None:
    async with supervised(tmp_path, migrate="fail") as h:
        assert await h.result() == 1
    assert [s.phase for s in h.states] == ["starting", "starting", "failed"]
    failed = h.states[-1]
    assert failed.message == "Не удалось обновить базу данных"
    assert failed.detail is not None
    assert failed.detail.startswith("the migrations exited with code 1:\n")
    assert 'relation "tasks" already exists' in failed.detail
    assert "the password was ***" in failed.detail
    assert PASSWORD not in failed.detail
    assert h.database.calls == ["start", "stop"]
    assert h.events.of("web") == []
    assert h.engine is not None
    assert h.engine.calls == []


async def test_a_web_server_that_never_gets_ready(tmp_path: Path) -> None:
    timings = replace(FAST, web_ready_timeout_s=0.5)
    async with supervised(tmp_path, web="unready", timings=timings) as h:
        assert await h.result() == 1
    failed = h.states[-1]
    assert (failed.phase, failed.message) == ("failed", "Не удалось запустить сервер")
    assert failed.detail is not None
    assert "did not answer GET /readyz with 200 within 0.5 s" in failed.detail
    assert [e["event"] for e in h.events.of("web")] == ["start", "listening", "term"]
    assert h.database.calls[-1] == "stop"


async def test_a_web_server_that_exits_while_starting(tmp_path: Path) -> None:
    async with supervised(tmp_path, web="crash") as h:
        assert await h.result() == 1
    failed = h.states[-1]
    assert (failed.phase, failed.message) == ("failed", "Не удалось запустить сервер")
    assert failed.detail is not None
    assert "exited with code 3 before it was ready" in failed.detail
    assert "the port is cursed" in failed.detail
    assert h.database.calls[-1] == "stop"


async def test_a_taken_port_is_replaced_by_a_free_one(tmp_path: Path) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        async with supervised(tmp_path, port=port) as h:
            state = await h.until_state(phase="running")
    assert port_of(state) != port
    [web] = h.events.of("web", "start")
    assert web["env"]["CLERN_PORT"] == str(port_of(state))


# --------------------------------------------------------------------------------------
# Keeping things running
# --------------------------------------------------------------------------------------


async def test_a_web_server_that_dies_is_restarted_on_its_port(tmp_path: Path) -> None:
    async with supervised(tmp_path) as h:
        state = await h.until_up()
        [first] = h.events.of("web", "start")
        os.kill(first["pid"], signal.SIGKILL)
        await until(lambda: len(h.events.of("web", "listening")) == 2, "a second web server")
        second = h.events.of("web", "start")[1]
        assert second["env"]["CLERN_PORT"] == first["env"]["CLERN_PORT"] == str(port_of(state))
        assert await asyncio.to_thread(status_of, f"{state.url}readyz") == 200
        assert h.states[-1] == state  # nothing the window needs to know
        recorded = json.loads((h.paths.home / CHILDREN_FILE).read_text())
        assert recorded["web"]["pid"] == second["pid"]


async def test_a_runner_that_dies_is_restarted(tmp_path: Path) -> None:
    async with supervised(tmp_path) as h:
        state = await h.until_up()
        [first] = h.events.of("runner", "start")
        os.kill(first["pid"], signal.SIGKILL)
        await until(lambda: len(h.events.of("runner", "start")) == 2, "a second runner")
        second = h.events.of("runner", "start")[1]
        assert second["env"]["DOCKER_HOST"] == DOCKER_HOST
        assert h.states[-1] == state


async def test_restarts_wait_longer_each_time(tmp_path: Path) -> None:
    timings = replace(FAST, restart_backoff_s=0.05, restart_backoff_max_s=0.2)
    async with supervised(tmp_path, runner="quit", timings=timings) as h:
        await until(lambda: len(h.events.of("runner", "start")) >= 5, "five runner starts")
    starts = [e["time"] for e in h.events.of("runner", "start")][:5]
    gaps = [later - earlier for earlier, later in itertools.pairwise(starts)]
    # Lower bounds only: each gap is the delay plus the time to start a program.
    assert gaps[0] >= 0.05
    assert gaps[1] >= 0.1
    assert gaps[2] >= 0.2
    assert gaps[3] >= 0.2


async def test_a_sandbox_that_does_not_start_is_tried_again(tmp_path: Path) -> None:
    async with supervised(tmp_path, engine_failures=1) as h:
        await h.until_up()
        assert h.engine is not None
        assert h.engine.calls == ["start", "start", "ensure_image"]
    sandbox = [(s.sandbox, s.message, s.detail) for s in h.states if s.phase == "running"]
    assert sandbox == [
        ("starting", None, None),
        (
            "failed",
            "Песочница не запустилась: проверка кода недоступна",
            "colima: the virtual machine did not boot",
        ),
        ("starting", None, None),
        ("ready", None, None),
    ]
    assert len(h.events.of("runner", "start")) == 1


async def test_a_lost_engine_takes_the_runner_down_until_it_is_back(tmp_path: Path) -> None:
    async with supervised(tmp_path) as h:
        assert h.engine is not None
        await h.until_up()
        h.engine.health = False  # its start() makes it healthy again
        await until(lambda: [s.sandbox for s in h.states].count("ready") == 2, "ready again")
        await until(lambda: len(h.events.of("runner", "waiting")) == 2, "a second runner")
        assert h.engine.calls.count("start") == 2
    sandboxes = [s.sandbox for s in h.states if s.phase == "running"]
    assert sandboxes == ["starting", "ready", "starting", "ready"]
    runner = [(e["event"], e["pid"]) for e in h.events.of("runner") if e["event"] != "waiting"]
    first, second = runner[0][1], runner[3][1]
    assert runner[:4] == [("start", first), ("term1", first), ("exit", first), ("start", second)]
    assert first != second


async def test_an_unhealthy_database_is_started_again(tmp_path: Path) -> None:
    async with supervised(tmp_path) as h:
        state = await h.until_up()
        h.database.health = False
        await until(lambda: h.database.calls.count("start") == 2, "a second database start")
        assert h.states[-1] == state
    assert any(e["event"] == "database is not healthy; starting it again" for e in h.logs)


async def test_backups_are_offered_and_their_failures_are_harmless(tmp_path: Path) -> None:
    timings = replace(FAST, backup_interval_s=0.05)
    seen: list[str] = []
    async with supervised(tmp_path, start=False, timings=timings) as h:

        async def backup() -> None:
            seen.append(h.states[-1].phase)
            if len(seen) == 1:
                raise OSError("pg_dump: disk full")

        h.backup = backup
        h.start()
        await until(lambda: len(seen) >= 3, "three backups")
        assert h.states[-1].phase == "running"
        assert await h.finish() == 0
    assert seen[0] == "running"
    assert [e["error"] for e in h.logs if e["event"] == "backup failed"] == ["pg_dump: disk full"]


class Bug(BaseException):
    """Gets past every `except Exception`, as a bug in the supervisor itself might."""


async def test_a_supervisor_that_cannot_supervise_any_more_gives_up(tmp_path: Path) -> None:
    async with supervised(tmp_path, start=False) as h:

        async def backup() -> None:
            raise Bug("the backup loop broke")

        h.backup = backup
        h.start()
        assert await h.result() == 1
    failed = h.states[-1]
    assert failed.phase == "failed"
    assert failed.message == "Внутренняя ошибка: приложение остановлено"
    assert failed.detail == "the backup loop broke"
    assert h.database.calls[-1] == "stop"


# --------------------------------------------------------------------------------------
# Stopping the runner
# --------------------------------------------------------------------------------------


async def test_a_busy_runner_gets_a_second_sigterm(tmp_path: Path) -> None:
    timings = replace(FAST, runner_grace_s=0.3)
    async with supervised(tmp_path, runner="busy", timings=timings) as h:
        await h.until_up()
        assert await h.finish() == 0
    events = ["start", "waiting", "term1", "term2", "exit"]
    assert [e["event"] for e in h.events.of("runner")] == events


async def test_a_runner_that_ignores_sigterm_is_killed(tmp_path: Path) -> None:
    timings = replace(FAST, runner_grace_s=0.2, abandon_grace_s=0.2)
    async with supervised(tmp_path, runner="deaf", timings=timings) as h:
        await h.until_up()
        assert await h.finish() == 0
    assert [e["event"] for e in h.events.of("runner")] == ["start", "waiting", "term1", "term2"]
    assert any(e["event"] == "process did not stop; killing it" for e in h.logs)
    assert h.events.order()[-3:] == ["web term", "engine stop", "database stop"]


# --------------------------------------------------------------------------------------
# Leftovers of a supervisor that was killed
# --------------------------------------------------------------------------------------


def orphan(argv: tuple[str, ...], env: dict[str, str]) -> int:
    """Start `argv` the way a supervisor killed with SIGKILL leaves its children: in a
    session of its own, with a parent that is gone."""
    launcher = (
        "import subprocess, sys\n"
        "child = subprocess.Popen(sys.argv[1:], start_new_session=True,"
        " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "print(child.pid)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", launcher, *argv],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return int(done.stdout)


async def test_leftovers_of_a_killed_supervisor_are_stopped(tmp_path: Path) -> None:
    async with supervised(tmp_path, start=False, engine=False) as h:
        env = {**os.environ, "CLERN_PORT": str(h.settings.web_port)}
        # A web server of the previous run, still holding the port.
        leftover = orphan(h.commands.web, env)
        # The runner's command line, but a later process than the one recorded (pid reuse).
        impostor = orphan(h.commands.runner, env)
        # Another program altogether behind a recorded pid.
        stranger = orphan((sys.executable, "-c", "import time; time.sleep(60)"), env)
        h.foreign |= {impostor, stranger}
        try:
            await until(lambda: h.events.of("web", "listening"), "the leftover web server")
            await until(lambda: h.events.of("runner", "start"), "the impostor")
            pids = PidFile(h.paths.home / CHILDREN_FILE)
            await pids.record("web", leftover, h.commands.web)
            await pids.record("runner", impostor, h.commands.runner)
            await pids.record("migrate", stranger, h.commands.migrate)
            recorded = json.loads(pids.path.read_text())
            recorded["runner"]["started"] = "Thu Jan  1 00:00:00 1970"
            pids.path.write_text(json.dumps(recorded))

            h.start()
            state = await h.until_state(phase="running")
            assert port_of(state) == h.settings.web_port  # the leftover gave the port back
            await until(lambda: not alive(leftover), "the leftover to be gone")
            assert [e["pid"] for e in h.events.of("web", "term")] == [leftover]
            assert alive(impostor)
            assert alive(stranger)
            assert await h.finish() == 0
        finally:
            for pid in (impostor, stranger):
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
    assert any(e["event"] == "stopping a process left by a previous run" for e in h.logs)


# --------------------------------------------------------------------------------------
# The database URL stays secret
# --------------------------------------------------------------------------------------


async def test_the_database_url_never_reaches_the_states_or_the_log(tmp_path: Path) -> None:
    async with supervised(tmp_path, engine_failures=1, start=False) as h:
        assert h.engine is not None
        h.engine.error = f"cannot reach the database at {URL}"
        h.start()
        await h.until_up()
        assert await h.finish() == 0
    failed = next(s for s in h.states if s.sandbox == "failed")
    assert failed.detail == "cannot reach the database at ***"
    assert all(PASSWORD not in state.line() for state in h.states)
    assert h.logs
    assert all(PASSWORD not in repr(entry) for entry in h.logs)
    supervisor_log = (h.paths.logs / "supervisor.log").read_text()
    assert "upgrading ***" in supervisor_log
    assert PASSWORD not in supervisor_log
