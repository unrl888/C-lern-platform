"""Dumps of the database in the application's data directory.

The supervisor calls `backup_if_due` now and then: when the newest dump is older than
`DesktopSettings.backup_interval_h`, a new one is made and all but the newest `backup_keep`
are deleted. A dump is pg_dump's custom format and is restored with `pg_restore`.

The time a dump was made is in its name, in UTC (`clern-20261207-101500.dump`): names, not
file times, order the dumps, so copying the folder keeps them right. Files with any other
name are never touched.
"""

import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Protocol

from clern.desktop.paths import Paths
from clern.desktop.settings import DesktopSettings

_NAME: Final = re.compile(r"clern-(\d{8}-\d{6})\.dump")
_TIME: Final = "%Y%m%d-%H%M%S"


class Dumper(Protocol):
    async def dump(self, target: Path) -> None:
        """Write a dump of the database to `target`."""
        ...


def backup_name(moment: datetime) -> str:
    """The file name of a dump made at `moment` (an aware datetime)."""
    return f"clern-{moment.astimezone(UTC).strftime(_TIME)}.dump"


def _backups(paths: Paths) -> list[tuple[datetime, Path]]:
    """Our dumps with the times they were made, oldest first."""
    try:
        entries = list(paths.backups.iterdir())
    except FileNotFoundError:
        return []
    found: list[tuple[datetime, Path]] = []
    for path in entries:
        match = _NAME.fullmatch(path.name)
        if match is None or not path.is_file():
            continue
        try:
            made = datetime.strptime(match.group(1), _TIME).replace(tzinfo=UTC)
        except ValueError:
            continue  # looks like ours but is no time (month 13): not ours to judge
        found.append((made, path))
    found.sort()
    return found


def latest_backup(paths: Paths) -> Path | None:
    """The newest dump, or None when there is none."""
    dumps = _backups(paths)
    return dumps[-1][1] if dumps else None


async def backup_if_due(
    database: Dumper,
    paths: Paths,
    settings: DesktopSettings,
    *,
    now: datetime | None = None,
) -> Path | None:
    """Make a dump when none is recent enough, then delete the oldest beyond
    `settings.backup_keep`. Returns the new dump, or None when none was due.

    A failed dump raises, leaves no file behind and deletes nothing.
    """
    if now is None:
        now = datetime.now(UTC)
    elif now.tzinfo is None:
        raise ValueError("`now` must be an aware datetime")
    now = now.astimezone(UTC).replace(microsecond=0)

    dumps = _backups(paths)
    if dumps:
        age = now - dumps[-1][0]
        # A dump "from the future" (the clock was wrong when it was made) does not count as
        # recent: otherwise no dump would be made until the clock caught up with it.
        if timedelta(0) <= age < timedelta(hours=settings.backup_interval_h):
            return None

    paths.ensure()
    target = paths.backups / backup_name(now)
    # Written under a name that is not a dump's, so that an interrupted dump is never taken
    # for the newest one.
    partial = target.with_name(f".{target.name}.partial")
    try:
        await database.dump(partial)
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    _sync_directory(paths.backups)

    for _, old in _backups(paths)[: -settings.backup_keep]:
        old.unlink(missing_ok=True)
    return target


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
