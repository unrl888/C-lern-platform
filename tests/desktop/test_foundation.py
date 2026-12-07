"""Paths, settings and the status object of the desktop application."""

import json
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from clern.desktop.paths import Paths
from clern.desktop.settings import DesktopSettings
from clern.desktop.state import State

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_the_data_directory_is_private_and_everything_else_is_created(tmp_path: Path) -> None:
    paths = Paths(home=tmp_path / "data" / "C-lern", logs=tmp_path / "logs", project=tmp_path)
    paths.ensure()
    paths.ensure()  # a second launch finds them in place
    assert stat.S_IMODE(paths.home.stat().st_mode) == 0o700
    assert paths.backups.is_dir()
    assert paths.logs.is_dir()
    assert paths.log("web") == tmp_path / "logs" / "web.log"
    inside = (paths.postgres_data, paths.postgres_password, paths.supervisor_lock, paths.state)
    assert all(path.parent == paths.home for path in inside)


def test_the_defaults_point_at_the_library_and_this_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("HOME", "LOGS", "PROJECT", "ENGINE", "WEB_PORT", "POSTGRES_PORT"):
        monkeypatch.delenv(f"CLERN_DESKTOP_{name}", raising=False)
    settings = DesktopSettings()
    assert settings.home == tmp_path / "Library" / "Application Support" / "C-lern"
    assert settings.logs == tmp_path / "Library" / "Logs" / "C-lern"
    assert settings.project == REPO_ROOT
    assert settings.engine == "auto"
    assert settings.web_port != settings.postgres_port
    assert settings.paths == Paths(settings.home, settings.logs, settings.project)


def test_the_environment_overrides_the_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CLERN_DESKTOP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLERN_DESKTOP_ENGINE", "none")
    monkeypatch.setenv("CLERN_DESKTOP_WEB_PORT", "9001")
    settings = DesktopSettings()
    assert (settings.home, settings.engine, settings.web_port) == (tmp_path / "home", "none", 9001)
    monkeypatch.setenv("CLERN_DESKTOP_ENGINE", "kubernetes")
    with pytest.raises(ValidationError):
        DesktopSettings()


def test_the_status_is_one_line_of_json() -> None:
    state = State(phase="running", url="http://127.0.0.1:8766/", sandbox="starting")
    line = state.line()
    assert "\n" not in line
    assert json.loads(line) == {
        "version": 1,
        "phase": "running",
        "url": "http://127.0.0.1:8766/",
        "sandbox": "starting",
        "message": None,
        "detail": None,
    }
    assert State.model_validate_json(line) == state
    with pytest.raises(ValidationError):
        State(phase="paused")  # type: ignore[arg-type]
