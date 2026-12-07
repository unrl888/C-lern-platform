"""Settings of the desktop application, read from `CLERN_DESKTOP_*` environment variables.

The defaults are what the application uses; the variables exist for tests and for running
a second copy next to the installed one.
"""

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from clern.desktop.paths import Paths

type EngineKind = Literal["auto", "colima", "docker-desktop", "external", "none"]


def _library(*parts: str) -> Path:
    return Path.home().joinpath("Library", *parts)


def _checkout() -> Path:
    # src/clern/desktop/settings.py -> the directory that holds `src`.
    return Path(__file__).resolve().parents[3]


class DesktopSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CLERN_DESKTOP_", extra="ignore", frozen=True)

    home: Path = Field(default_factory=lambda: _library("Application Support", "C-lern"))
    logs: Path = Field(default_factory=lambda: _library("Logs", "C-lern"))
    project: Path = Field(default_factory=_checkout)

    web_port: int = Field(default=8766, ge=1, le=65535)
    """The port the pages are served on. Kept the same between launches: the browser's
    stored data (cookies, drafts) belongs to the address. Taken by another program: a
    free one is used for this launch."""

    postgres_port: int = Field(default=54330, ge=1, le=65535)
    """Preferred port of the application's own PostgreSQL, on 127.0.0.1 only."""
    postgres_bin: Path | None = None
    """Directory with `initdb`, `pg_ctl` and `pg_dump`. Unset: Homebrew's PostgreSQL."""

    engine: EngineKind = "auto"
    """What runs the sandbox containers. `auto`: Colima when it is installed, otherwise
    Docker Desktop. `external`: whatever `docker` already talks to; it is neither started
    nor stopped. `none`: no sandbox, code is not checked."""
    colima_profile: str = "clern"
    """The application's own Colima machine; other profiles are never touched."""
    colima_cpus: int = Field(default=2, ge=1)
    colima_memory_gb: int = Field(default=2, ge=1)
    colima_disk_gb: int = Field(default=10, ge=5)

    backup_interval_h: float = Field(default=24.0, gt=0)
    """A database dump is made when the newest one is older than this."""
    backup_keep: int = Field(default=14, ge=1)
    """Dumps kept; older ones are deleted."""

    @property
    def paths(self) -> Paths:
        return Paths(home=self.home, logs=self.logs, project=self.project)
