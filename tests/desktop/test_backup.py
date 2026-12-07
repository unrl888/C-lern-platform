"""Database dumps: when one is due, what they are called, which are kept."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from clern.desktop.backup import backup_if_due, latest_backup
from clern.desktop.paths import Paths
from clern.desktop.settings import DesktopSettings

NOW = datetime(2026, 12, 7, 10, 15, 30, tzinfo=UTC)


class FakeDumper:
    """Writes a few bytes where it is told to; can fail halfway through instead."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.targets: list[Path] = []

    async def dump(self, target: Path) -> None:
        self.targets.append(target)
        _write(target, b"PGDMP")
        if self.fail:
            raise RuntimeError("pg_dump failed")


def _write(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def _setup(
    tmp_path: Path, *, interval_h: float = 24, keep: int = 14
) -> tuple[Paths, DesktopSettings]:
    settings = DesktopSettings(
        home=tmp_path / "Application Support" / "C-lern",
        logs=tmp_path / "Logs",
        project=tmp_path,
        backup_interval_h=interval_h,
        backup_keep=keep,
    )
    return settings.paths, settings


def _put(paths: Paths, *names: str) -> None:
    paths.ensure()
    for name in names:
        (paths.backups / name).write_bytes(b"old")


def _names(paths: Paths) -> set[str]:
    return {path.name for path in paths.backups.iterdir()}


async def test_the_first_dump_is_made_at_once_and_named_by_its_time_in_utc(
    tmp_path: Path,
) -> None:
    paths, settings = _setup(tmp_path)
    assert latest_backup(paths) is None  # not even a folder yet

    dumper = FakeDumper()
    made = await backup_if_due(dumper, paths, settings, now=NOW)

    assert made == paths.backups / "clern-20261207-101530.dump"
    assert made.read_bytes() == b"PGDMP"
    assert latest_backup(paths) == made
    assert _names(paths) == {made.name}  # the dumper wrote elsewhere; nothing is left there
    assert len(dumper.targets) == 1
    assert dumper.targets[0].parent == paths.backups


async def test_the_name_is_in_utc_whatever_the_zone_of_now(tmp_path: Path) -> None:
    paths, settings = _setup(tmp_path)
    berlin = datetime(2026, 7, 1, 2, 30, 0, tzinfo=ZoneInfo("Europe/Berlin"))  # UTC+2
    made = await backup_if_due(FakeDumper(), paths, settings, now=berlin)
    assert made is not None
    assert made.name == "clern-20260701-003000.dump"


async def test_a_naive_now_is_refused(tmp_path: Path) -> None:
    paths, settings = _setup(tmp_path)
    with pytest.raises(ValueError, match="aware"):
        await backup_if_due(FakeDumper(), paths, settings, now=datetime(2026, 12, 7, 10, 0))


async def test_a_recent_dump_is_enough(tmp_path: Path) -> None:
    paths, settings = _setup(tmp_path, interval_h=24)
    _put(paths, "clern-20261206-101531.dump")  # 23 h 59 min 59 s before NOW

    dumper = FakeDumper()
    assert await backup_if_due(dumper, paths, settings, now=NOW) is None
    assert dumper.targets == []
    assert _names(paths) == {"clern-20261206-101531.dump"}


async def test_a_dump_as_old_as_the_interval_is_replaced(tmp_path: Path) -> None:
    paths, settings = _setup(tmp_path, interval_h=24)
    _put(paths, "clern-20261206-101530.dump")

    made = await backup_if_due(FakeDumper(), paths, settings, now=NOW)

    assert made is not None
    assert made.name == "clern-20261207-101530.dump"
    assert latest_backup(paths) == made
    assert _names(paths) == {"clern-20261206-101530.dump", made.name}


async def test_the_interval_can_be_shorter_than_a_day(tmp_path: Path) -> None:
    paths, settings = _setup(tmp_path, interval_h=0.5)
    _put(paths, "clern-20261207-094530.dump")  # exactly 30 minutes before NOW
    assert await backup_if_due(FakeDumper(), paths, settings, now=NOW) is not None
    assert (
        await backup_if_due(FakeDumper(), paths, settings, now=NOW + timedelta(minutes=29)) is None
    )


async def test_a_dump_from_the_future_does_not_stop_new_ones(tmp_path: Path) -> None:
    paths, settings = _setup(tmp_path)
    _put(paths, "clern-20300101-000000.dump")  # made while the clock was years ahead
    made = await backup_if_due(FakeDumper(), paths, settings, now=NOW)
    assert made is not None
    assert made.exists()


async def test_only_the_newest_dumps_are_kept_and_other_files_are_left_alone(
    tmp_path: Path,
) -> None:
    paths, settings = _setup(tmp_path, keep=3)
    ours = [
        "clern-20261201-101530.dump",
        "clern-20261202-101530.dump",
        "clern-20261203-101530.dump",
        "clern-20261204-101530.dump",
    ]
    others = [
        "notes.txt",
        "clern-latest.dump",
        "clern-20261301-000000.dump",  # month 13: not a time, so not one of ours
        "clern-20261101-000000.dump.bak",
        "my-clern-20261101-000000.dump",
        ".clern-20261101-000000.dump.partial",
    ]
    _put(paths, *ours, *others)
    (paths.backups / "clern-20261102-000000.dump").mkdir()  # a folder, not a dump

    made = await backup_if_due(FakeDumper(), paths, settings, now=NOW)

    assert made is not None
    assert _names(paths) == {
        "clern-20261203-101530.dump",
        "clern-20261204-101530.dump",
        made.name,
        "clern-20261102-000000.dump",
        *others,
    }
    assert latest_backup(paths) == made


async def test_a_failed_dump_leaves_nothing_behind_and_deletes_nothing(tmp_path: Path) -> None:
    paths, settings = _setup(tmp_path, keep=1)
    old = ["clern-20261101-000000.dump", "clern-20261102-000000.dump"]
    _put(paths, *old)

    dumper = FakeDumper(fail=True)
    with pytest.raises(RuntimeError, match="pg_dump failed"):
        await backup_if_due(dumper, paths, settings, now=NOW)

    assert len(dumper.targets) == 1  # it did start writing
    assert _names(paths) == set(old)
    assert latest_backup(paths) == paths.backups / old[-1]
