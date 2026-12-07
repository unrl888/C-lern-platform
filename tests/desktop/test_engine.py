"""The sandbox engines, driven through fake `colima` and `docker` commands."""

import os
import shutil
import stat
from pathlib import Path

import pytest

from clern.desktop import engine as engine_module
from clern.desktop.engine import (
    SOURCE_LABEL,
    Colima,
    DockerDesktop,
    Engine,
    EngineError,
    Missing,
    build_engine,
    source_digest,
)
from clern.desktop.paths import Paths
from clern.desktop.settings import DesktopSettings

# Both fakes append their command line to $FAKE_LOG and keep their state as files in
# $FAKE_STATE: `daemon-up` (docker answers), `image-label` (the image and its label),
# `fail-start` (a number: that many `colima start` calls fail), `fail-build`.
FAKE_DOCKER = """#!/bin/sh
echo "docker[$DOCKER_HOST] $*" >> "$FAKE_LOG"
case "$1 $2" in
  "version "*) test -e "$FAKE_STATE/daemon-up" ;;
  "image inspect") test -e "$FAKE_STATE/image-label" && cat "$FAKE_STATE/image-label" ;;
  "build "*)
    if test -e "$FAKE_STATE/fail-build"; then echo "no space left on device"; exit 1; fi
    echo "$3" | sed 's/^[^=]*=//' > "$FAKE_STATE/image-label" ;;
  "desktop start") touch "$FAKE_STATE/daemon-up" ;;
  *) exit 64 ;;
esac
"""
FAKE_COLIMA = """#!/bin/sh
echo "colima $*" >> "$FAKE_LOG"
case "$1" in
  start)
    left=$(cat "$FAKE_STATE/fail-start" 2>/dev/null || echo 0)
    if test "$left" -gt 0; then
      echo $((left - 1)) > "$FAKE_STATE/fail-start"
      echo "vz driver is busy"
      exit 1
    fi
    touch "$FAKE_STATE/daemon-up" ;;
  stop) rm -f "$FAKE_STATE/daemon-up" ;;
  *) exit 64 ;;
esac
"""


class Fakes:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.bin = root / "bin"
        self.state = root / "state"
        self.log = root / "commands.log"
        self.bin.mkdir()
        self.state.mkdir()
        self.log.touch()
        self.install("docker", FAKE_DOCKER)
        self.install("colima", FAKE_COLIMA)
        # The fakes need a few tools, but the system's directories may hold a real `docker`
        # (they do on CI): the search path gets links to those tools and nothing else.
        tools = root / "tools"
        tools.mkdir()
        for tool in ("cat", "sed", "touch", "rm"):
            found = shutil.which(tool)
            assert found is not None, tool
            (tools / tool).symlink_to(found)
        monkeypatch.setenv("PATH", f"{self.bin}:{tools}")
        monkeypatch.setenv("FAKE_LOG", str(self.log))
        monkeypatch.setenv("FAKE_STATE", str(self.state))
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        monkeypatch.delenv("COLIMA_HOME", raising=False)
        # The tests may themselves run under the application (`clern.desktop exec`).
        for name in [name for name in os.environ if name.startswith("CLERN_DESKTOP_")]:
            monkeypatch.delenv(name)

    def install(self, name: str, script: str) -> None:
        path = self.bin / name
        path.write_text(script)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def remove(self, name: str) -> None:
        (self.bin / name).unlink()

    def set(self, name: str, value: str = "") -> None:
        (self.state / name).write_text(value)

    def commands(self, prefix: str = "") -> list[str]:
        lines = self.log.read_text().splitlines()
        return [line for line in lines if line.startswith(prefix)]


@pytest.fixture
def fakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fakes:
    return Fakes(tmp_path, monkeypatch)


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    project = tmp_path / "project"
    source = project / "sandbox-image"
    (source / "clern_supervisor").mkdir(parents=True)
    (source / "Dockerfile").write_text("FROM scratch\n")
    (source / "clern_supervisor" / "main.py").write_text("print('job')\n")
    return Paths(home=tmp_path / "home dir", logs=tmp_path / "logs", project=project)


def settings(**values: object) -> DesktopSettings:
    return DesktopSettings.model_validate(values)


# -- Colima ------------------------------------------------------------------------------


async def test_colima_starts_its_own_machine_and_leaves_the_mac_alone(
    fakes: Fakes, paths: Paths
) -> None:
    colima = Colima(paths, settings(colima_cpus=3, colima_memory_gb=4, colima_disk_gb=12))
    assert not await colima.healthy()
    await colima.start()
    assert await colima.healthy()
    (start,) = fakes.commands("colima start")
    words = start.split()
    assert words[2] == "clern"
    # Neither the `docker` command's default nor the SSH configuration changes, nothing
    # of the Mac is mounted and no port is published.
    assert {"--activate=false", "--ssh-config=false", "--binfmt=false"} <= set(words)
    assert "--mount none" in start
    assert "--port-forwarder none" in start
    assert "--cpus 3 --memory 4 --disk 12" in start


async def test_docker_is_pointed_at_the_profiles_socket(
    fakes: Fakes, paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    colima = Colima(paths, settings(colima_profile="lessons"))
    host = f"unix://{Path.home()}/.colima/lessons/docker.sock"
    assert colima.env() == {"DOCKER_HOST": host}
    await colima.healthy()
    assert fakes.commands("docker")[-1].startswith(f"docker[{host}] version")
    monkeypatch.setenv("COLIMA_HOME", "/elsewhere")
    assert colima.env() == {"DOCKER_HOST": "unix:///elsewhere/lessons/docker.sock"}


async def test_a_running_machine_is_not_started_again(fakes: Fakes, paths: Paths) -> None:
    fakes.set("daemon-up")
    await Colima(paths, settings()).start()
    assert fakes.commands("colima") == []


async def test_a_machine_that_refuses_to_start_is_stopped_and_started_once_more(
    fakes: Fakes, paths: Paths
) -> None:
    fakes.set("fail-start", "1")
    await Colima(paths, settings()).start()
    verbs = [line.split()[1] for line in fakes.commands("colima")]
    assert verbs == ["start", "stop", "start"]
    assert fakes.commands("colima stop") == ["colima stop clern --force"]


async def test_a_machine_that_keeps_failing_is_reported_with_its_output(
    fakes: Fakes, paths: Paths
) -> None:
    fakes.set("fail-start", "2")
    with pytest.raises(EngineError, match="vz driver is busy"):
        await Colima(paths, settings()).start()
    assert "colima start clern" in paths.log("engine").read_text()


async def test_stopping_stops_only_the_applications_machine(fakes: Fakes, paths: Paths) -> None:
    fakes.set("daemon-up")
    colima = Colima(paths, settings())
    await colima.stop()
    assert fakes.commands("colima") == ["colima stop clern"]
    assert not await colima.healthy()


async def test_without_colima_the_error_says_what_to_install(fakes: Fakes, paths: Paths) -> None:
    fakes.remove("colima")
    with pytest.raises(EngineError, match="brew install colima"):
        await Colima(paths, settings()).start()


# -- the image ---------------------------------------------------------------------------


async def test_the_image_is_built_once_and_again_when_its_sources_change(
    fakes: Fakes, paths: Paths
) -> None:
    fakes.set("daemon-up")
    engine = Colima(paths, settings())
    source = paths.project / "sandbox-image"

    await engine.ensure_image()
    (build,) = fakes.commands("docker[unix://")[1:]
    digest = source_digest(source)
    assert f"build --label {SOURCE_LABEL}={digest} --tag clern-sandbox:dev {source}" in build

    await engine.ensure_image()
    assert len([line for line in fakes.commands("docker") if " build " in line]) == 1

    (source / "clern_supervisor" / "main.py").write_text("print('changed')\n")
    await engine.ensure_image()
    builds = [line for line in fakes.commands("docker") if " build " in line]
    assert len(builds) == 2
    assert source_digest(source) in builds[1]


async def test_an_image_built_by_hand_has_no_label_and_is_rebuilt(
    fakes: Fakes, paths: Paths
) -> None:
    fakes.set("daemon-up")
    fakes.set("image-label", "\n")
    await Engine(paths, settings()).ensure_image()
    assert any(" build " in line for line in fakes.commands("docker"))


async def test_a_failed_build_is_reported_with_its_output(fakes: Fakes, paths: Paths) -> None:
    fakes.set("daemon-up")
    fakes.set("fail-build")
    with pytest.raises(EngineError, match="no space left on device"):
        await Engine(paths, settings()).ensure_image()


def test_the_digest_follows_names_and_contents_but_not_caches(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("one")
    first = source_digest(tmp_path)
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "a.pyc").write_bytes(b"\0")
    assert source_digest(tmp_path) == first
    (tmp_path / "a.py").write_text("two")
    second = source_digest(tmp_path)
    assert second != first
    (tmp_path / "a.py").rename(tmp_path / "b.py")
    assert source_digest(tmp_path) not in (first, second)


# -- the other engines -------------------------------------------------------------------


async def test_docker_desktop_is_started_but_never_stopped(fakes: Fakes, paths: Paths) -> None:
    desktop = DockerDesktop(paths, settings())
    host = f"unix://{Path.home()}/.docker/run/docker.sock"
    assert desktop.env() == {"DOCKER_HOST": host}
    await desktop.start()
    assert f"docker[{host}] desktop start" in fakes.commands("docker")
    before = fakes.commands()
    await desktop.stop()
    assert fakes.commands() == before
    assert await desktop.healthy()


async def test_an_external_engine_is_used_as_it_is(fakes: Fakes, paths: Paths) -> None:
    external = Engine(paths, settings())
    assert external.env() == {}
    with pytest.raises(EngineError, match="docker does not answer"):
        await external.start()
    fakes.set("daemon-up")
    await external.start()
    await external.stop()
    assert all(" version " in line for line in fakes.commands())


async def test_without_the_docker_command_nothing_is_healthy(fakes: Fakes, paths: Paths) -> None:
    fakes.remove("docker")
    external = Engine(paths, settings())
    assert not await external.healthy()
    with pytest.raises(EngineError):
        await external.start()


async def test_no_engine_at_all_says_what_to_install(fakes: Fakes, paths: Paths) -> None:
    missing = Missing(paths, settings())
    assert not await missing.healthy()
    with pytest.raises(EngineError, match="brew install colima"):
        await missing.start()


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("colima", Colima), ("docker-desktop", DockerDesktop), ("external", Engine)],
)
def test_the_setting_names_the_engine(
    fakes: Fakes, paths: Paths, kind: str, expected: type[Engine]
) -> None:
    built = build_engine(paths, settings(engine=kind), image="clern-sandbox:test")
    assert type(built) is expected
    assert built is not None
    assert built.image == "clern-sandbox:test"


def test_no_sandbox_means_no_engine(fakes: Fakes, paths: Paths) -> None:
    assert build_engine(paths, settings(engine="none")) is None


def test_auto_prefers_colima_then_docker_desktop(
    fakes: Fakes, paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "Docker.app"
    monkeypatch.setattr(engine_module, "DOCKER_DESKTOP_APP", app)
    assert type(build_engine(paths, settings())) is Colima
    fakes.remove("colima")
    assert type(build_engine(paths, settings())) is Missing
    app.mkdir()
    assert type(build_engine(paths, settings())) is DockerDesktop
