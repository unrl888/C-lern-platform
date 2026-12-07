"""Application settings, read from `CLERN_*` environment variables and an optional `.env` file.

Defaults are meant for local development only: the service listens on loopback and talks to
the PostgreSQL started by `compose.yaml`.
"""

from datetime import tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

type Environment = Literal["dev", "prod"]
DEFAULT_BACKDROPS_DIR = Path("local/backdrops")
type LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


def _default_log_json(data: dict[str, Any]) -> bool:
    # JSON lines in production, a readable console format everywhere else.
    return bool(data.get("env") == "prod")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CLERN_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    env: Environment = "dev"
    debug: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    allowed_hosts: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("127.0.0.1", "localhost", "[::1]"), min_length=1
    )
    """Host names the application answers to, without ports; in the environment a
    comma-separated list. Requests for any other host are refused, which stops DNS
    rebinding. `*` allows every host: only behind a proxy that checks the host itself."""
    # Contains a password: kept out of repr so it does not leak into logs or tracebacks.
    database_url: str = Field(
        default="postgresql+asyncpg://clern:clern@127.0.0.1:54329/clern", repr=False
    )
    log_level: LogLevel = "INFO"
    # Declared after `env` on purpose: the default factory reads the validated `env`.
    log_json: bool = Field(default_factory=_default_log_json)
    content_dir: Path = Path("content")
    timezone: str | None = None
    """IANA name of the learner's time zone (`Europe/Berlin`): study days, and with them the
    review schedule and the statistics, follow its calendar. Unset or empty: the system's
    local zone."""
    learner_name: str = Field(default="", max_length=60)
    """How the interface addresses the learner (`Привет, Алекс`). Empty: by no name."""
    picture: Path | None = None
    """A picture of one's own (PNG, JPEG or WebP) for the cover of the profile; a relative
    path counts from the working directory. Unset or empty: the cover shows what is
    behind the pages. See `clern.web.ui.picture`."""
    backdrops_dir: Path = DEFAULT_BACKDROPS_DIR
    """The folder of photos to put behind the pages instead of the valley, and of the
    choice among them, which is made on the settings page; a relative path counts from
    the working directory. It need not exist: the first photo added creates it. See
    `clern.web.ui.backdrops`."""

    # -- submissions, the JSON API and the runner ---------------------------------------
    queue_limit: int = Field(default=5, ge=1)
    """Most submissions and runs queued or running at once; further ones are refused."""
    api_max_body_bytes: int = Field(default=4 * 1024 * 1024, ge=1024)
    """Largest request body the JSON API reads (a run carries up to 1 MB of input)."""
    api_max_wait_s: float = Field(default=30.0, ge=0, le=300)
    """Longest a request may wait for a submission to finish."""
    runner_poll_interval_s: float = Field(default=30.0, gt=0)
    """The runner re-checks the queue this often even without a notification."""
    runner_job_timeout_s: float = Field(default=900.0, gt=0)
    """Safety net: a judge call taking longer is abandoned and the submission fails."""

    # -- the sandbox, used by the runner only --------------------------------------------
    # None keeps the default of `clern.sandbox.docker.SandboxSettings`. This module does
    # not import the sandbox: the web process never touches it.
    sandbox_docker: str | None = None
    """Container CLI: `docker` or a compatible one such as `podman`."""
    sandbox_image: str | None = None
    sandbox_runtime: str | None = None
    """OCI runtime, e.g. `runsc` for gVisor."""
    sandbox_memory_mb: int | None = None
    sandbox_cpus: float | None = None
    sandbox_pids_limit: int | None = None
    sandbox_work_tmpfs_mb: int | None = None
    sandbox_tmp_tmpfs_mb: int | None = None
    sandbox_startup_overhead_s: float | None = None

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def _split_hosts(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(part.strip() for part in value.split(",") if part.strip())
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("learner_name", mode="before")
    @classmethod
    def _trimmed_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("picture", mode="before")
    @classmethod
    def _picture_path(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            return Path(value).expanduser() if value else None
        return value

    @field_validator("backdrops_dir", mode="before")
    @classmethod
    def _backdrops_path(cls, value: object) -> object:
        # Empty is the default, not the working directory.
        if isinstance(value, str):
            value = value.strip()
            return Path(value).expanduser() if value else DEFAULT_BACKDROPS_DIR
        return value

    @field_validator("timezone", mode="before")
    @classmethod
    def _known_timezone(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip() or None
        if isinstance(value, str):
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError(f"unknown time zone {value!r}; use an IANA name") from None
        return value

    @property
    def zone(self) -> tzinfo | None:
        """The configured time zone; None stands for the system's local zone."""
        return ZoneInfo(self.timezone) if self.timezone is not None else None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, read once. Tests call `get_settings.cache_clear()`."""
    return Settings()
