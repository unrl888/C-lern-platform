"""Child processes of the supervisor: logs, output relayed through a filter, stopping a whole
process group, and the record of running children."""

import asyncio
import os
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from clern.desktop import procs
from clern.desktop.procs import LOG_LIMIT_BYTES, Child, PidFile, open_log
from clern.log import get_logger

log = get_logger("tests.desktop.procs")


async def until(predicate: Callable[[], object], what: str, within_s: float = 10.0) -> None:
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


def child(tmp_path: Path, code: str, **options: Any) -> Child:
    return Child(
        "test",
        (sys.executable, "-c", code),
        cwd=tmp_path,
        env=os.environ,
        log_path=tmp_path / "logs" / "test.log",
        pids=PidFile(tmp_path / "children.json"),
        log=log,
        **options,
    )


def test_a_log_over_the_limit_is_moved_aside(tmp_path: Path) -> None:
    path = tmp_path / "web.log"
    old = path.with_name("web.log.1")
    old.write_text("the oldest run\n")
    path.write_bytes(b"x" * (LOG_LIMIT_BYTES + 1))
    with open_log(path) as handle:
        handle.write(b"a new run\n")
    assert path.read_bytes() == b"a new run\n"
    assert old.stat().st_size == LOG_LIMIT_BYTES + 1  # one old copy: the oldest is gone

    with open_log(path) as handle:  # small: appended to
        handle.write(b"and another\n")
    assert path.read_bytes() == b"a new run\nand another\n"


def test_a_log_that_must_stay_put_is_never_moved(tmp_path: Path) -> None:
    path = tmp_path / "supervisor.log"
    path.write_bytes(b"x" * (LOG_LIMIT_BYTES + 1))
    with open_log(path, rotate=False) as handle:
        handle.write(b"!")
    assert path.stat().st_size == LOG_LIMIT_BYTES + 2
    assert not path.with_name("supervisor.log.1").exists()


async def test_the_tail_is_the_output_of_the_latest_run(tmp_path: Path) -> None:
    program = child(tmp_path, "print('run')")
    await program.start()
    assert await program.wait() == 0
    await program.start()
    assert await program.wait() == 0
    assert program.log_path.read_text() == "run\nrun\n"
    assert program.tail() == "run"
    assert not (tmp_path / "children.json").exists()  # nothing runs


async def test_relayed_output_is_filtered_line_by_line(tmp_path: Path) -> None:
    code = "print('connect to secret-value now'); print('x' * 100000, end='')"
    program = child(
        tmp_path, code, relay=lambda line: line.replace("secret-value", "***"), rotate=False
    )
    await program.start()
    assert await program.wait() == 0
    written = program.log_path.read_text()
    assert written.startswith("connect to *** now\n")
    assert written.replace("\n", "").endswith("x" * 100000)  # a long line is cut, not lost
    assert "secret-value" not in written
    assert program.tail().startswith("connect to *** now")


async def test_a_child_that_will_not_stop_is_killed_with_everything_it_started(
    tmp_path: Path,
) -> None:
    code = (
        "import signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "inner = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(inner.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    program = child(tmp_path, code)
    await program.start()
    assert program.pid is not None
    recorded = PidFile(tmp_path / "children.json")
    assert "test" in recorded.path.read_text()
    await until(lambda: program.log_path.read_text().strip(), "the inner program")
    inner = int(program.log_path.read_text())
    try:
        await program.stop(((signal.SIGTERM, 0.2),), kill_wait_s=5)
        assert not program.running
        await until(lambda: not alive(inner), "the inner program to be killed too")
    finally:
        if alive(inner):
            os.kill(inner, signal.SIGKILL)
    assert not recorded.path.exists()


async def test_a_damaged_record_is_ignored(tmp_path: Path) -> None:
    pids = PidFile(tmp_path / "children.json")
    for damaged in ("{not json", "[]", '{"web": 5}', '{"web": {"pid": "x", "argv": []}}'):
        pids.path.write_text(damaged)
        await pids.terminate_leftovers(lambda _: (), kill_wait_s=1, log=log)
        assert not pids.path.exists()


async def test_a_record_of_a_process_that_is_gone_is_dropped(tmp_path: Path) -> None:
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
    await process.wait()
    pids = PidFile(tmp_path / "children.json")
    await pids.record("web", process.pid, (sys.executable, "-c", "pass"))
    await pids.terminate_leftovers(lambda _: ((signal.SIGTERM, 1),), kill_wait_s=1, log=log)
    assert not pids.path.exists()


def test_a_command_is_known_by_its_arguments_whatever_the_interpreter_path() -> None:
    argv = ("/checkout/.venv/bin/python3", "-m", "clern.web")
    same = procs._same_command
    assert same("/checkout/.venv/bin/python3 -m clern.web", argv)
    # A framework build of Python shows the interpreter inside Python.app.
    assert same(
        "/opt/Python.framework/Resources/Python.app/Contents/MacOS/Python -m clern.web", argv
    )
    assert not same("/checkout/.venv/bin/python3 -m clern.runner", argv)
    assert not same("/checkout/.venv/bin/python3 -m clern.web --reload", argv)
    assert same("/bin/sleep", ("/bin/sleep",))
    assert not same("/bin/other", ("/bin/sleep",))
