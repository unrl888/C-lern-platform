"""Application settings, read from `CLERN_*` environment variables and an optional `.env` file.

Defaults are meant for local development only: the service listens on loopback and talks to
the PostgreSQL started by `compose.yaml`.
"""

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

type Environment = Literal["dev", "prod"]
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
    # Contains a password: kept out of repr so it does not leak into logs or tracebacks.
    database_url: str = Field(
        default="postgresql+asyncpg://clern:clern@127.0.0.1:54329/clern", repr=False
    )
    log_level: LogLevel = "INFO"
    # Declared after `env` on purpose: the default factory reads the validated `env`.
    log_json: bool = Field(default_factory=_default_log_json)
    content_dir: Path = Path("content")

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, read once. Tests call `get_settings.cache_clear()`."""
    return Settings()
