"""Geometry of the statistics charts, drawn by the templates as inline SVG.

Only geometry lives here (positions and sizes in viewBox units); colours come from classes
in `static/css/app.css`, so a chart follows the light and dark themes, and the page needs
neither inline styles nor scripts. The SVG stretches to the width of its box
(`preserveAspectRatio="none"`), which is why text is never drawn inside it: labels are
HTML around the chart.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final

from clern.services.review import DueDay
from clern.services.stats import ActivityDay, VerdictCount
from clern.web.ui import present, wording

SLOT: Final = 10
"""Width of one day in the activity chart, in viewBox units."""
BAR: Final = 6
"""Width of a day's column; the rest of the slot is air."""
HEIGHT: Final = 100
"""Height of the activity chart's plot, in viewBox units."""
GAP: Final = 1.5
"""Between the two parts of a column: the surface shows through."""
WEEK: Final = 7


@dataclass(frozen=True)
class Column:
    day: date
    x: float
    ok_y: float
    ok_height: float
    other_y: float
    other_height: float
    ok: int
    other: int
    title: str
    """What the column says, for its tooltip."""


@dataclass(frozen=True)
class ActivityChart:
    width: int
    height: int
    top: int
    """The value at the top of the plot: a round number at or above the busiest day."""
    columns: list[Column]
    weeks: list[str]
    """A label for each week of the chart: the day it starts on."""
    total: int
    active_days: int


def level(value: int, bounds: Sequence[int]) -> int:
    """Which shade a cell gets: 0 for nothing, then one more for each of `bounds` (the
    smallest value of shades 2, 3, ...) that `value` reaches."""
    if value <= 0:
        return 0
    return 1 + sum(value >= bound for bound in bounds)


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def nice_top(value: int) -> int:
    """The smallest of 1, 2, 4, 5, 10, 20, 40, 50, 100, ... at or above `value`."""
    scale = 1
    while True:
        for step in (1, 2, 4, 5):
            if step * scale >= value:
                return step * scale
        scale *= 10


def _title(day: ActivityDay, today: date) -> str:
    label = present.day(day.day, today)
    if not day.ok and not day.not_ok:
        return f"{label}: попыток нет"
    return f"{label}: верно — {day.ok}, с ошибкой — {day.not_ok}"


def activity_chart(days: Sequence[ActivityDay], today: date) -> ActivityChart:
    """Columns per study day: `OK` attempts at the bottom, the others on top of them."""
    top = nice_top(max((day.ok + day.not_ok for day in days), default=0) or 1)
    unit = HEIGHT / top
    columns = []
    for index, day in enumerate(days):
        ok_height = day.ok * unit
        other_height = day.not_ok * unit
        gap = GAP if day.ok and day.not_ok else 0.0
        columns.append(
            Column(
                day=day.day,
                x=index * SLOT + (SLOT - BAR) / 2,
                ok_y=HEIGHT - ok_height,
                ok_height=ok_height,
                other_y=HEIGHT - ok_height - other_height,
                other_height=max(other_height - gap, 0.0),
                ok=day.ok,
                other=day.not_ok,
                title=_title(day, today),
            )
        )
    weeks = [present.short_day(day.day) for day in days[::WEEK]]
    return ActivityChart(
        width=len(days) * SLOT,
        height=HEIGHT,
        top=top,
        columns=columns,
        weeks=weeks,
        total=sum(day.ok + day.not_ok for day in days),
        active_days=sum(bool(day.ok or day.not_ok) for day in days),
    )


@dataclass(frozen=True)
class Bar:
    verdict: str
    count: int
    total: int
    length: float
    """0-100: the bar's length, the most frequent verdict being 100."""


def verdict_bars(verdicts: Sequence[VerdictCount]) -> list[Bar]:
    most = max((item.count for item in verdicts), default=0)
    total = sum(item.count for item in verdicts)
    return [
        Bar(
            verdict=item.verdict,
            count=item.count,
            total=total,
            length=round(item.count * 100 / most, 2) if most else 0.0,
        )
        for item in verdicts
    ]


# --------------------------------------------------------------------------------------
# The review calendar
# --------------------------------------------------------------------------------------

CALENDAR_WEEKS: Final = 4
"""The review calendar shows this many weeks, the current one first."""
TOPIC_SHADES: Final = (2, 3, 5)
"""Topics due on a day: 1, 2, 3-4, 5 and more."""


@dataclass(frozen=True)
class CalendarDay:
    day: date
    topics: int
    """Concepts due on the day; today's count takes the overdue ones in."""
    level: int
    """0-4: the cell's shade."""
    past: bool
    today: bool
    title: str


def review_calendar(today: date, due: int, upcoming: Sequence[DueDay]) -> list[CalendarDay]:
    """The weeks ahead, Monday first, as cells: how many topics come back on each day.
    Days of the current week before `today` are there to keep the weekdays in columns."""
    later = {item.day: item.topics for item in upcoming}
    first = monday(today)
    cells = []
    for offset in range(CALENDAR_WEEKS * WEEK):
        day = first + timedelta(days=offset)
        topics = due if day == today else later.get(day, 0)
        label = present.day(day, today)
        if day < today:
            topics, title = 0, label
        elif topics:
            title = f"{label}: {wording.topics(topics)}"
        else:
            title = f"{label}: повторять нечего"
        cells.append(
            CalendarDay(
                day=day,
                topics=topics,
                level=level(topics, TOPIC_SHADES),
                past=day < today,
                today=day == today,
                title=f"Сегодня, {title}" if day == today else title,
            )
        )
    return cells
