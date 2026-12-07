"""The command line of the desktop back end: its small parts, and whole runs as a subprocess."""

import asyncio
import contextlib
import io
import json
import os
import socket
import sys
import urllib.request
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from clern.desktop.__main__ import Reporter, Users, parser
from clern.desktop.paths import Paths
from clern.desktop.postgres import PostgresError, find_binaries
from clern.desktop.state import State

REPO_ROOT = Path(__file__).resolve().parents[2]
STEP_TIMEOUT_S = 60.0


def paths_in(root: Path) -> Paths:
    paths = Paths(home=root / "home dir", logs=root / "logs", project=REPO_ROOT)
    paths.ensure()
    return paths


# -- the parts ---------------------------------------------------------------------------


async def test_the_last_user_out_is_told_so_and_only_the_last(tmp_path: Path) -> None:
    paths = paths_in(tmp_path)
    first, second = Users(paths), Users(paths)
    await first.join()
    await second.join()
    assert first.leaving_last() is False
    assert first.leaving_last() is False  # asked again: the same answer, nothing retaken
    first.done()
    assert second.leaving_last() is True
    # While the last one is stopping the services, a newcomer cannot join.
    third = Users(paths)
    joining = asyncio.create_task(third.join())
    await asyncio.sleep(0.3)
    assert not joining.done()
    second.done()
    await asyncio.wait_for(joining, timeout=5)
    third.done()


def test_each_status_goes_to_the_window_and_to_the_state_file(tmp_path: Path) -> None:
    paths = paths_in(tmp_path)
    out = io.StringIO()
    stop = asyncio.Event()
    report = Reporter(paths, out, stop)
    report(State(phase="starting", message="Запускается сервер"))
    state = State(phase="running", url="http://127.0.0.1:8766/", sandbox="starting")
    report(state)
    lines = out.getvalue().splitlines()
    assert [json.loads(line)["phase"] for line in lines] == ["starting", "running"]
    assert State.model_validate_json(paths.state.read_text(encoding="utf-8")) == state
    assert not stop.is_set()


def test_a_window_that_went_away_stops_the_supervisor(tmp_path: Path) -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)  # the window has quit
    out = os.fdopen(write_end, "w", encoding="utf-8")
    paths = paths_in(tmp_path)
    stop = asyncio.Event()
    report = Reporter(paths, out, stop)
    report(State(phase="starting"))
    assert stop.is_set()
    # The stream is given up, so nothing is written to it again, here or on exit.
    assert out.closed
    report(State(phase="stopped"))
    assert State.model_validate_json(paths.state.read_text(encoding="utf-8")).phase == "stopped"


def test_everything_after_the_dashes_is_the_command() -> None:
    arguments = parser().parse_args(["exec", "--sandbox", "--", "python", "-m", "x", "--check"])
    assert arguments.sandbox is True
    assert [word for word in arguments.argv if word != "--"] == ["python", "-m", "x", "--check"]


# -- whole runs --------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@pytest.fixture
def environment(tmp_path: Path) -> dict[str, str]:
    """Environment of a desktop back end that lives entirely under `tmp_path`."""
    try:
        asyncio.run(find_binaries(None))
    except PostgresError as error:
        pytest.skip(f"no local PostgreSQL: {error}")
    return {
        **os.environ,
        "CLERN_DESKTOP_HOME": str(tmp_path / "home dir"),
        "CLERN_DESKTOP_LOGS": str(tmp_path / "logs"),
        "CLERN_DESKTOP_ENGINE": "none",
        "CLERN_DESKTOP_WEB_PORT": str(free_port()),
        "CLERN_DESKTOP_POSTGRES_PORT": str(free_port()),
    }


async def desktop(
    environment: dict[str, str], *arguments: str, stdin: int | None = None
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "clern.desktop",
        *arguments,
        cwd=REPO_ROOT,
        env=environment,
        stdin=stdin if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def finished(process: asyncio.subprocess.Process) -> tuple[int, str, str]:
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=STEP_TIMEOUT_S)
    assert process.returncode is not None
    return process.returncode, stdout.decode(), stderr.decode()


async def next_state(process: asyncio.subprocess.Process) -> State:
    assert process.stdout is not None
    line = await asyncio.wait_for(process.stdout.readline(), timeout=STEP_TIMEOUT_S)
    assert line, "the supervisor ended without another status"
    return State.model_validate_json(line)


def answers(url: str) -> int:
    with urllib.request.urlopen(url, timeout=10) as response:
        status: int = response.status
        return status


@contextlib.asynccontextmanager
async def running(environment: dict[str, str]) -> AsyncIterator[asyncio.subprocess.Process]:
    """A supervisor started the way the window starts it; nothing of it outlives the test."""
    process = await desktop(environment, "run", "--watch-stdin", stdin=asyncio.subprocess.PIPE)
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
            # Killed, it stopped nothing: the last one out does.
            await finished(await desktop(environment, "exec", "--", "true"))


def cluster_runs(environment: dict[str, str]) -> bool:
    return (Path(environment["CLERN_DESKTOP_HOME"]) / "postgres" / "postmaster.pid").exists()


def size_of(path: Path) -> int:
    return path.stat().st_size


async def test_a_run_serves_the_pages_until_its_standard_input_ends(
    environment: dict[str, str],
) -> None:
    async with running(environment) as supervisor:
        await served_until_standard_input_ended(environment, supervisor)
    assert not cluster_runs(environment)

    code, stdout, _ = await finished(await desktop(environment, "status"))
    assert (code, json.loads(stdout)["running"]) == (0, False)


async def served_until_standard_input_ended(
    environment: dict[str, str], supervisor: asyncio.subprocess.Process
) -> None:
    state = await next_state(supervisor)
    assert state.phase == "starting"
    while state.phase == "starting":
        # Standard output carries status lines and nothing else: every line parses.
        state = await next_state(supervisor)
    assert state.phase == "running", state
    assert state.url == f"http://127.0.0.1:{environment['CLERN_DESKTOP_WEB_PORT']}/"
    assert state.sandbox == "off"
    assert await asyncio.to_thread(answers, f"{state.url}readyz") == 200

    code, stdout, _ = await finished(await desktop(environment, "status"))
    report = json.loads(stdout)
    assert (code, report["running"], report["pid"]) == (0, True, supervisor.pid)
    assert report["state"]["phase"] == "running"

    # A command run next to the application uses its database and leaves it running.
    show = "import os; print(os.environ['CLERN_DATABASE_URL'].rsplit('@', 1)[1])"
    code, stdout, _ = await finished(
        await desktop(environment, "exec", "--", sys.executable, "-c", show)
    )
    assert code == 0
    assert stdout.strip() == f"127.0.0.1:{environment['CLERN_DESKTOP_POSTGRES_PORT']}/clern"
    assert await asyncio.to_thread(answers, f"{state.url}readyz") == 200

    # Restoring would cut the running application off from its database: refused.
    code, _, stderr = await finished(await desktop(environment, "restore", "any.dump"))
    assert code == 1
    assert "close the application" in stderr

    assert supervisor.stdin is not None
    supervisor.stdin.close()  # the window has gone
    seen = [state.phase]
    while seen[-1] != "stopped":
        seen.append((await next_state(supervisor)).phase)
    assert seen == ["running", "stopping", "stopped"]
    assert await asyncio.wait_for(supervisor.wait(), timeout=STEP_TIMEOUT_S) == 0


async def test_exec_alone_starts_the_database_and_stops_it_afterwards(
    environment: dict[str, str],
) -> None:
    program = (
        "import os, sys; print('url' if 'CLERN_DATABASE_URL' in os.environ else 'none');"
        " sys.exit(3)"
    )
    code, stdout, stderr = await finished(
        await desktop(environment, "exec", "--", sys.executable, "-c", program)
    )
    # The command's own output and exit code, with our log lines kept out of them.
    assert (code, stdout) == (3, "url\n")
    assert "postgres started" in stderr
    assert not cluster_runs(environment)

    code, stdout, _ = await finished(await desktop(environment, "backup"))
    assert code == 0
    dump = Path(stdout.strip())
    assert dump.parent == Path(environment["CLERN_DESKTOP_HOME"]) / "backups"
    assert size_of(dump) > 0
    assert not cluster_runs(environment)

    code, stdout, _ = await finished(await desktop(environment, "restore", str(dump)))
    assert code == 0
    assert stdout.startswith(f"restored {dump}; what the database held before: ")
    assert not cluster_runs(environment)
    code, _, stderr = await finished(await desktop(environment, "restore", "missing.dump"))
    assert (code, "no such file" in stderr) == (1, True)
