"""What the statistics and review pages draw: the activity heatmap, the columns of the
weekly chart, the verdict bars, the review calendar.

Only numbers live here (levels of shade, positions and sizes in viewBox units); colours
come from classes in `static/css/app.css`, so a chart follows the light and dark themes,
and the page needs neither inline styles nor scripts. An SVG stretches to the width of its
box (`preserveAspectRatio="none"`), which is why text is never drawn inside one: labels
are HTML around the chart.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final

from clern.services.review import DueDay
from clern.services.stats import ActivityDay, StudyWeek, VerdictCount
from clern.web.ui import present, wording

WEEK: Final = 7


def level(value: int, bounds: Sequence[int]) -> int:
    """Which shade a cell gets: 0 for nothing, then one more for each of `bounds` (the
    smallest value of shades 2, 3, ...) that `value` reaches."""
    if value <= 0:
        return 0
    return 1 + sum(value >= bound for bound in bounds)


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _title(label: str, ok: int, other: int) -> str:
    if not ok and not other:
        return f"{label}: попыток нет"
    return f"{label}: верно — {ok}, с ошибкой — {other}"


# --------------------------------------------------------------------------------------
# Activity: a cell per day
# --------------------------------------------------------------------------------------

HEATMAP_WEEKS: Final = 26
"""The heatmap shows this many weeks, the current one last."""
ATTEMPT_SHADES: Final = (3, 5, 7)
"""Attempts on a day: 1-2, 3-4, 5-6, 7 and more."""
RECENT_DAYS: Final = 7


@dataclass(frozen=True)
class HeatDay:
    day: date
    attempts: int
    level: int
    """0-4: the cell's shade."""
    title: str
    """What the cell says, for its tooltip."""


@dataclass(frozen=True)
class HeatWeek:
    month: str
    """The short name of the month that begins in this week (of the first week's month for
    the first one), else empty."""
    days: list[HeatDay]
    """Monday first; the current week stops at today."""


@dataclass(frozen=True)
class Heatmap:
    weeks: list[HeatWeek]
    recent: list[HeatDay]
    """The last `RECENT_DAYS` days, today last."""
    total: int
    active_days: int


def _heat_day(day: ActivityDay, today: date) -> HeatDay:
    attempts = day.ok + day.not_ok
    return HeatDay(
        day=day.day,
        attempts=attempts,
        level=level(attempts, ATTEMPT_SHADES),
        title=_title(present.day(day.day, today), day.ok, day.not_ok),
    )


def heatmap(days: Sequence[ActivityDay], today: date) -> Heatmap:
    """The last `HEATMAP_WEEKS` weeks of `days` as columns of cells, Monday on top. Days
    before the first of those Mondays are left out; the totals count what is shown."""
    first = monday(today) - timedelta(weeks=HEATMAP_WEEKS - 1)
    shown = [_heat_day(day, today) for day in days if first <= day.day <= today]
    by_week: dict[date, list[HeatDay]] = {}
    for item in shown:
        by_week.setdefault(monday(item.day), []).append(item)
    weeks: list[HeatWeek] = []
    for chunk in by_week.values():
        starts = [item.day for item in chunk if item.day.day == 1]
        named = starts[0] if starts else chunk[0].day if not weeks else None
        weeks.append(
            HeatWeek(month=present.MONTHS_SHORT[named.month - 1] if named else "", days=chunk)
        )
    # A month that begins in the second week would print over the first week's label.
    if len(weeks) > 1 and weeks[1].month:
        weeks[0] = HeatWeek(month="", days=weeks[0].days)
    return Heatmap(
        weeks=weeks,
        recent=shown[-RECENT_DAYS:],
        total=sum(item.attempts for item in shown),
        active_days=sum(bool(item.attempts) for item in shown),
    )


# --------------------------------------------------------------------------------------
# Activity: the current week
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WeekDay:
    attempts: int
    level: int
    """0-4: the cell's shade."""
    today: bool
    title: str


@dataclass(frozen=True)
class WeekStrip:
    """The current week as seven cells, Monday first, with the streak beside them."""

    days: list[WeekDay]
    streak: int
    attempts: int
    """Judged attempts of the week."""
    today: int
    """Judged attempts of today."""


def week_strip(week: StudyWeek) -> WeekStrip:
    days = []
    for item in week.days:
        attempts = item.ok + item.not_ok
        label = present.day(item.day, week.today)
        days.append(
            WeekDay(
                attempts=attempts,
                level=level(attempts, ATTEMPT_SHADES),
                today=item.day == week.today,
                title=label if item.day > week.today else _title(label, item.ok, item.not_ok),
            )
        )
    return WeekStrip(
        days=days,
        streak=week.streak,
        attempts=sum(day.attempts for day in days),
        today=sum(day.attempts for day in days if day.today),
    )


# --------------------------------------------------------------------------------------
# Activity: a column per week
# --------------------------------------------------------------------------------------

CHART_WEEKS: Final = 12
"""The weekly chart shows this many weeks, the current one last."""
SLOT: Final = 10
"""Width of one week in the chart, in viewBox units."""
BAR: Final = 4
"""Width of a week's column; the rest of the slot is air."""
HEIGHT: Final = 100
"""Height of the chart's plot, in viewBox units."""
GAP: Final = 1.5
"""Between the two parts of a column: the surface shows through."""


@dataclass(frozen=True)
class Column:
    start: date
    """The week's Monday."""
    x: float
    ok_y: float
    ok_height: float
    other_y: float
    other_height: float
    ok: int
    other: int
    title: str
    """What the column says, for its tooltip."""
    label: str
    """The week's first day, under every other column; else empty."""


@dataclass(frozen=True)
class WeeklyChart:
    width: int
    height: int
    top: int
    """The value at the top of the plot: a round even number at or above the busiest week."""
    columns: list[Column]
    ok: int
    other: int


def nice_top(value: int) -> int:
    """The smallest of 2, 4, 10, 20, 40, 100, ... at or above `value`: half of it, the
    line across the middle of the plot, is a whole number."""
    scale = 1
    while True:
        for step in (2, 4, 10):
            if step * scale >= value:
                return step * scale
        scale *= 10


def weekly_chart(days: Sequence[ActivityDay], today: date) -> WeeklyChart:
    """Columns per week for the last `CHART_WEEKS` weeks: `OK` attempts at the bottom, the
    others on top of them."""
    first = monday(today) - timedelta(weeks=CHART_WEEKS - 1)
    ok = [0] * CHART_WEEKS
    other = [0] * CHART_WEEKS
    for day in days:
        if first <= day.day <= today:
            index = (day.day - first).days // WEEK
            ok[index] += day.ok
            other[index] += day.not_ok
    top = nice_top(max(a + b for a, b in zip(ok, other, strict=True)))
    unit = HEIGHT / top
    columns = []
    for index in range(CHART_WEEKS):
        start = first + timedelta(weeks=index)
        end = min(start + timedelta(days=WEEK - 1), today)
        ok_height = ok[index] * unit
        other_height = other[index] * unit
        gap = GAP if ok[index] and other[index] else 0.0
        columns.append(
            Column(
                start=start,
                x=index * SLOT + (SLOT - BAR) / 2,
                ok_y=HEIGHT - ok_height,
                ok_height=ok_height,
                other_y=HEIGHT - ok_height - other_height,
                other_height=max(other_height - gap, 0.0),
                ok=ok[index],
                other=other[index],
                title=_title(
                    f"{present.day(start, today)} – {present.day(end, today)}",
                    ok[index],
                    other[index],
                ),
                label=present.short_day(start) if (CHART_WEEKS - 1 - index) % 2 == 0 else "",
            )
        )
    return WeeklyChart(
        width=CHART_WEEKS * SLOT,
        height=HEIGHT,
        top=top,
        columns=columns,
        ok=sum(ok),
        other=sum(other),
    )


# --------------------------------------------------------------------------------------
# Verdicts
# --------------------------------------------------------------------------------------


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
