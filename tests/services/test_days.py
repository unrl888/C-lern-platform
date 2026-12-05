"""Study days begin at 04:00 local time; streaks count consecutive study days."""

import os
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from clern.config import Settings
from clern.services.days import DAY_STARTS_AT, streak, study_day

BERLIN = ZoneInfo("Europe/Berlin")


def at(text: str, zone: ZoneInfo | timezone = BERLIN) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=zone)


def test_the_day_starts_at_four() -> None:
    assert timedelta(hours=4) == DAY_STARTS_AT


@pytest.mark.parametrize(
    ("local", "day"),
    [
        ("2026-12-05 23:59", "2026-12-05"),
        ("2026-12-06 00:00", "2026-12-05"),  # after midnight: still the evening before
        ("2026-12-06 03:59:59", "2026-12-05"),
        ("2026-12-06 04:00", "2026-12-06"),
        ("2026-12-06 12:00", "2026-12-06"),
        ("2027-01-01 02:00", "2026-12-31"),  # across a year
    ],
)
def test_study_day_around_midnight_and_four(local: str, day: str) -> None:
    assert study_day(at(local), BERLIN) == date.fromisoformat(day)


def test_the_zone_decides_the_day() -> None:
    moment = datetime(2026, 12, 6, 2, 30, tzinfo=UTC)  # 03:30 in Berlin, 11:30 in Tokyo
    assert study_day(moment, BERLIN) == date(2026, 12, 5)
    assert study_day(moment, ZoneInfo("Asia/Tokyo")) == date(2026, 12, 6)
    assert study_day(moment, UTC) == date(2026, 12, 5)


def test_daylight_saving_follows_the_wall_clock() -> None:
    # The night Berlin moves its clocks back (03:00 summer time becomes 02:00 winter time).
    before = datetime(2026, 10, 25, 1, 59, tzinfo=UTC)  # 02:59 CET, just after the change
    assert study_day(before, BERLIN) == date(2026, 10, 24)
    four = datetime(2026, 10, 25, 3, 0, tzinfo=UTC)  # 04:00 CET
    assert study_day(four, BERLIN) == date(2026, 10, 25)
    # Spring: 02:00 jumps to 03:00; 04:00 CEST is 02:00 UTC.
    assert study_day(datetime(2026, 3, 29, 1, 59, tzinfo=UTC), BERLIN) == date(2026, 3, 28)
    assert study_day(datetime(2026, 3, 29, 2, 0, tzinfo=UTC), BERLIN) == date(2026, 3, 29)


@pytest.fixture
def system_zone() -> Iterator[None]:
    """The process's local zone set to Asia/Tokyo for the test (UTC+9, no DST)."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is not available")
    saved = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Tokyo"
    time.tzset()
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


@pytest.mark.usefixtures("system_zone")
def test_no_zone_means_the_system_zone() -> None:
    assert study_day(datetime(2026, 12, 5, 18, 59, tzinfo=UTC), None) == date(2026, 12, 5)
    assert study_day(datetime(2026, 12, 5, 19, 0, tzinfo=UTC), None) == date(2026, 12, 6)


def test_the_setting() -> None:
    assert Settings(_env_file=None).zone is None
    assert Settings(_env_file=None, timezone="").zone is None
    configured = Settings(_env_file=None, timezone=" Europe/Berlin ")
    assert configured.timezone == "Europe/Berlin"
    assert configured.zone == BERLIN
    for wrong in ("Mars/Olympus", "../etc/passwd", "Europe/"):
        with pytest.raises(ValueError, match="time zone"):
            Settings(_env_file=None, timezone=wrong)


@pytest.mark.parametrize(
    ("active", "expected"),
    [
        ([], 0),
        (["12-05"], 1),  # today
        (["12-04"], 1),  # yesterday: today is not over yet
        (["12-03"], 0),  # a whole day missed
        (["12-03", "12-04", "12-05"], 3),
        (["12-02", "12-03", "12-04"], 3),
        (["12-01", "12-02", "12-04", "12-05"], 2),  # broken on the 3rd
        (["12-05", "12-05", "12-04"], 2),  # repeats count once
        (["12-06", "12-05"], 1),  # a day after today does not count
    ],
)
def test_streak(active: list[str], expected: int) -> None:
    days = [date.fromisoformat(f"2026-{day}") for day in active]
    assert streak(days, date(2026, 12, 5)) == expected
