"""How the runner is wired: the real judge's settings, the process boundary between web and
the sandbox, and `python -m clern.runner` itself (started for real, with an empty queue, so
no container is ever started)."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from clern.config import Settings
from clern.judge.pipeline import SandboxJudge
from clern.runner.sandbox import build_judge, sandbox_settings
from clern.sandbox.docker import DockerSandbox, SandboxSettings

SRC = Path(__file__).resolve().parents[2] / "src" / "clern"

# Modules that can start containers. The web process must not import them.
RUNNER_ONLY = ("clern.judge.pipeline", "clern.runner", "clern.sandbox.docker")


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)


# --------------------------------------------------------------------------------------
# The real judge
# --------------------------------------------------------------------------------------


def test_unset_sandbox_settings_keep_the_sandbox_defaults() -> None:
    assert sandbox_settings(settings()) == SandboxSettings()


def test_sandbox_settings_are_passed_through() -> None:
    mapped = sandbox_settings(
        settings(
            sandbox_docker="podman",
            sandbox_image="clern-sandbox:test",
            sandbox_runtime="runsc",
            sandbox_memory_mb=256,
            sandbox_cpus=0.5,
            sandbox_pids_limit=32,
            sandbox_work_tmpfs_mb=16,
            sandbox_tmp_tmpfs_mb=8,
            sandbox_startup_overhead_s=5.0,
        )
    )
    assert mapped == SandboxSettings(
        docker="podman",
        image="clern-sandbox:test",
        runtime="runsc",
        memory_mb=256,
        cpus=0.5,
        pids_limit=32,
        work_tmpfs_mb=16,
        tmp_tmpfs_mb=8,
        startup_overhead_s=5.0,
    )


def test_sandbox_settings_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLERN_SANDBOX_IMAGE", "clern-sandbox:env")
    monkeypatch.setenv("CLERN_SANDBOX_MEMORY_MB", "128")
    mapped = sandbox_settings(settings())
    assert (mapped.image, mapped.memory_mb) == ("clern-sandbox:env", 128)


def test_invalid_sandbox_settings_are_refused() -> None:
    with pytest.raises(ValueError, match="memory_mb"):
        sandbox_settings(settings(sandbox_memory_mb=1))


def test_the_real_judge_uses_a_docker_sandbox() -> None:
    judge = build_judge(settings(sandbox_image="clern-sandbox:test"))
    assert isinstance(judge, SandboxJudge)
    assert isinstance(judge.sandbox, DockerSandbox)
    assert judge.sandbox.settings.image == "clern-sandbox:test"


# --------------------------------------------------------------------------------------
# The web process never reaches the sandbox
# --------------------------------------------------------------------------------------


def test_the_web_process_does_not_import_the_judge_pipeline_or_the_runner() -> None:
    probe = (
        "import json, sys\n"
        "from clern.config import Settings\n"
        "from clern.web.app import create_app\n"
        "import clern.services, clern.web.api\n"
        "create_app(Settings(_env_file=None))\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=60, check=True
    )
    loaded = json.loads(done.stdout.splitlines()[-1])
    leaked = [
        name for name in loaded if any(name == m or name.startswith(m + ".") for m in RUNNER_ONLY)
    ]
    assert leaked == []


def _imports(path: Path) -> list[tuple[str, list[str]]]:
    """(module, imported names) of every import statement in `path`."""
    found: list[tuple[str, list[str]]] = []
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            found += [(alias.name, []) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            found.append((node.module, [alias.name for alias in node.names]))
    return found


@pytest.mark.parametrize("area", ["web", "services"])
def test_web_and_services_code_never_names_the_sandbox(area: str) -> None:
    # `clern.sandbox` is imported for its data models; what must not appear is anything
    # that runs containers.
    offending = []
    for path in sorted((SRC / area).rglob("*.py")):
        for module, names in _imports(path):
            if module.startswith(RUNNER_ONLY):
                offending.append(f"{path.name}: {module}")
            if module == "clern.sandbox" and {"DockerSandbox", "SandboxSettings"} & set(names):
                offending.append(f"{path.name}: {module} {names}")
    assert offending == []


# --------------------------------------------------------------------------------------
# python -m clern.runner
# --------------------------------------------------------------------------------------


async def _read_until(
    stream: asyncio.StreamReader, event: str, seen: list[dict[str, Any]], within_s: float
) -> None:
    async with asyncio.timeout(within_s):
        while True:
            line = await stream.readline()
            if not line:
                raise AssertionError(f"the runner exited before logging {event!r}: {seen}")
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                seen.append({"raw": line.decode(errors="replace")})
                continue
            seen.append(entry)
            if entry.get("event") == event:
                return


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
async def test_the_runner_starts_waits_and_stops_on_a_signal(
    db_engine: AsyncEngine, app_database_url: str, signum: signal.Signals
) -> None:
    env = {
        **os.environ,
        "CLERN_DATABASE_URL": app_database_url,
        "CLERN_LOG_JSON": "true",
        "CLERN_LOG_LEVEL": "INFO",
        # An image that does not exist: proves nothing tries to start a container.
        "CLERN_SANDBOX_IMAGE": "clern-sandbox:never-started",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "clern.runner",
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    seen: list[dict[str, Any]] = []
    try:
        assert process.stdout is not None
        await _read_until(process.stdout, "waiting for submissions", seen, within_s=30)
        process.send_signal(signum)
        await _read_until(process.stdout, "runner stopped", seen, within_s=15)
        rest = await asyncio.wait_for(process.stdout.read(), 15)
        code = await asyncio.wait_for(process.wait(), 15)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert code == 0, (seen, rest)
    events = [entry.get("event") for entry in seen]
    assert events[0] == "runner started"
    assert seen[0]["sandbox_image"] == "clern-sandbox:never-started"
    assert "stopping after the current job" in events
    assert not any(entry.get("level") in ("error", "critical") for entry in seen)
    assert b"Traceback" not in rest
