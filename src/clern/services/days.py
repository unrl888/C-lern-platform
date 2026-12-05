"""Study days: the calendar the review schedule and the statistics count in.

A study day is a calendar date in the learner's time zone (`CLERN_TIMEZONE`, else the
system's local zone), shifted so that it begins at `DAY_STARTS_AT`: work after midnight
still belongs to the evening before it. A zone of None stands for the system's local zone
throughout, read at each conversion, so a change to or from daylight saving time is
followed even in a long-running process.
"""

from collections.abc import Iterable
from datetime import date, datetime, timedelta, tzinfo
from typing import Final

type Zone = tzinfo | None
"""A time zone; None for the system's local zone."""

DAY_STARTS_AT: Final = timedelta(hours=4)
"""A study day runs from 04:00 to 04:00 local time."""


def study_day(moment: datetime, zone: Zone) -> date:
    """The study day `moment` (an aware datetime) falls on."""
    local = moment.astimezone(zone)
    # Wall-clock arithmetic: 03:59 belongs to the day before, 04:00 to its own date.
    return (local.replace(tzinfo=None) - DAY_STARTS_AT).date()


def streak(days: Iterable[date], today: date) -> int:
    """Consecutive study days with activity, counted back from `today`. A day without
    activity breaks the streak only once it is over: with nothing yet today, the streak
    runs up to yesterday."""
    active = set(days)
    day = today if today in active else today - timedelta(days=1)
    count = 0
    while day in active:
        count += 1
        day -= timedelta(days=1)
    return count
