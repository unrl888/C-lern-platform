"""Where the desktop application keeps its files.

Everything it writes lives in two directories of the user's Library: data that must survive
(the database, its password, backups) and logs. The checkout the application runs from is
only read.
"""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    home: Path
    """Data that must survive, and the lock and state files of the running application."""
    logs: Path
    project: Path
    """The checkout the application runs from: `alembic.ini`, `sandbox-image/`, `content/`."""

    @property
    def postgres_data(self) -> Path:
        """The database cluster."""
        return self.home / "postgres"

    @property
    def postgres_password(self) -> Path:
        """The password of the database role, readable by the user only."""
        return self.home / "postgres.password"

    @property
    def backups(self) -> Path:
        return self.home / "backups"

    @property
    def supervisor_lock(self) -> Path:
        """Held by the one running supervisor."""
        return self.home / "supervisor.lock"

    @property
    def users_lock(self) -> Path:
        """Held, shared, by every process that uses the database or the sandbox engine."""
        return self.home / "users.lock"

    @property
    def state(self) -> Path:
        """The supervisor's latest status, the same object it prints (`clern.desktop.state`)."""
        return self.home / "state.json"

    def log(self, name: str) -> Path:
        return self.logs / f"{name}.log"

    def ensure(self) -> None:
        """Create the directories. The data directory is private to the user."""
        self.home.mkdir(parents=True, exist_ok=True)
        self.home.chmod(0o700)
        self.backups.mkdir(exist_ok=True)
        self.logs.mkdir(parents=True, exist_ok=True)
