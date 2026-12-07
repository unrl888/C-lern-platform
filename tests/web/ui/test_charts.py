"""What the charts are made of: the shades of the heatmap, the cells of the current week,
the columns of the weekly chart, the verdict bars, the review calendar."""

from datetime import date, timedelta

import pytest

from clern.services.review import DueDay
from clern.services.stats import ActivityDay, StudyWeek, VerdictCount
from clern.web.ui.charts import (
    BAR,
    CALENDAR_WEEKS,
    CHART_WEEKS,
    GAP,
    HEATMAP_WEEKS,
    HEIGHT,
    SLOT,
    heatmap,
    level,
    nice_top,
    review_calendar,
    verdict_bars,
    week_strip,
    weekly_chart,
)

TODAY = date(2026, 12, 5)  # a Saturday
NBSP = "\N{NO-BREAK SPACE}"


def days(*counts: tuple[int, int]) -> list[ActivityDay]:
    """Days ending today, one per `(ok, not_ok)`."""
    first = TODAY - timedelta(days=len(counts) - 1)
    return [
        ActivityDay(day=first + timedelta(days=index), ok=ok, not_ok=other)
        for index, (ok, other) in enumerate(counts)
    ]


@pytest.mark.parametrize(
    ("value", "shade"),
    [(-1, 0), (0, 0), (1, 1), (2, 1), (3, 2), (4, 2), (5, 3), (6, 3), (7, 4), (40, 4)],
)
def test_level(value: int, shade: int) -> None:
    assert level(value, (3, 5, 7)) == shade


@pytest.mark.parametrize(
    ("value", "top"),
    [(0, 2), (1, 2), (2, 2), (3, 4), (5, 10), (10, 10), (11, 20), (21, 40), (45, 100), (101, 200)],
)
def test_nice_top(value: int, top: int) -> None:
    assert nice_top(value) == top
    assert top % 2 == 0


# --------------------------------------------------------------------------------------
# The heatmap
# --------------------------------------------------------------------------------------


def test_heatmap_weeks_start_on_monday_and_stop_today() -> None:
    found = heatmap(days(*[(0, 0)] * 182), TODAY)
    assert len(found.weeks) == HEATMAP_WEEKS == 26
    first = date(2026, 6, 8)  # the Monday 25 weeks before this week's
    assert found.weeks[0].days[0].day == first
    assert all(len(week.days) == 7 for week in found.weeks[:-1])
    assert all(week.days[0].day.weekday() == 0 for week in found.weeks)
    # The current week has no cell for tomorrow.
    assert [item.day for item in found.weeks[-1].days][-1] == TODAY
    assert len(found.weeks[-1].days) == 6
    assert (found.total, found.active_days) == (0, 0)
    assert [item.day for item in found.recent] == [
        TODAY - timedelta(days=offset) for offset in range(6, -1, -1)
    ]


def test_heatmap_months_are_named_where_they_begin() -> None:
    found = heatmap(days(*[(0, 0)] * 182), TODAY)
    named = {week.days[0].day: week.month for week in found.weeks if week.month}
    assert named == {
        date(2026, 6, 8): "июн",  # the first column
        date(2026, 6, 29): "июл",  # the week of 1 July
        date(2026, 7, 27): "авг",
        date(2026, 8, 31): "сен",
        date(2026, 9, 28): "окт",
        date(2026, 10, 26): "ноя",
        date(2026, 11, 30): "дек",
    }
    # A month that begins in the second column takes the first column's label away.
    start = date(2026, 5, 25)
    history = [
        ActivityDay(day=start + timedelta(days=index), ok=0, not_ok=0) for index in range(181)
    ]
    early = heatmap(history, date(2026, 11, 21))
    assert early.weeks[0].days[0].day == start
    assert [week.month for week in early.weeks[:2]] == ["", "июн"]


def test_heatmap_cells() -> None:
    found = heatmap(days((7, 2), (0, 0), (1, 2), (1, 0)), TODAY)
    busy, empty, mixed, single = found.weeks[-1].days[-4:]
    assert (busy.attempts, busy.level) == (9, 4)
    assert busy.title == f"2{NBSP}декабря: верно — 7, с ошибкой — 2"
    assert (empty.attempts, empty.level) == (0, 0)
    assert empty.title == f"3{NBSP}декабря: попыток нет"
    assert (mixed.attempts, mixed.level) == (3, 2)
    assert (single.attempts, single.level) == (1, 1)
    assert (found.total, found.active_days) == (13, 3)


def test_heatmap_leaves_out_days_before_its_first_monday() -> None:
    history = days(*[(1, 0)] * 182)
    found = heatmap(history, TODAY)
    shown = [item.day for week in found.weeks for item in week.days]
    assert shown[0] == date(2026, 6, 8)
    assert history[0].day == date(2026, 6, 7)  # a Sunday: not shown, not counted
    assert found.total == found.active_days == 181


# --------------------------------------------------------------------------------------
# The current week
# --------------------------------------------------------------------------------------


def test_week_strip() -> None:
    monday = date(2026, 11, 30)
    counts = [(1, 0), (0, 0), (2, 1), (0, 0), (0, 3), (7, 2), (0, 0)]
    week = StudyWeek(
        today=TODAY,
        days=[
            ActivityDay(day=monday + timedelta(days=index), ok=ok, not_ok=other)
            for index, (ok, other) in enumerate(counts)
        ],
        streak=2,
    )
    strip = week_strip(week)
    assert [day.attempts for day in strip.days] == [1, 0, 3, 0, 3, 9, 0]
    assert [day.level for day in strip.days] == [1, 0, 2, 0, 2, 4, 0]
    assert [day.today for day in strip.days] == [False] * 5 + [True, False]
    assert (strip.streak, strip.attempts, strip.today) == (2, 16, 9)
    assert strip.days[5].title == f"5{NBSP}декабря: верно — 7, с ошибкой — 2"
    assert strip.days[1].title == f"1{NBSP}декабря: попыток нет"
    assert strip.days[6].title == f"6{NBSP}декабря"  # still ahead: nothing to say of it


# --------------------------------------------------------------------------------------
# The weekly chart
# --------------------------------------------------------------------------------------


def test_weekly_columns() -> None:
    # This week: Monday to Saturday. Last week: one busy Sunday.
    chart = weekly_chart(days((3, 5), (1, 0), (0, 0), (0, 0), (0, 0), (0, 2), (2, 1)), TODAY)
    assert (chart.width, chart.height, chart.top) == (CHART_WEEKS * SLOT, HEIGHT, 10)
    assert len(chart.columns) == CHART_WEEKS == 12
    assert (chart.ok, chart.other) == (6, 8)
    *_, last, this = chart.columns
    assert (last.start, last.ok, last.other) == (date(2026, 11, 23), 3, 5)
    assert (this.start, this.ok, this.other) == (date(2026, 11, 30), 3, 3)
    # OK at the bottom, the rest on top, a gap of surface between them.
    assert this.x == 11 * SLOT + (SLOT - BAR) / 2
    assert (this.ok_y, this.ok_height) == (HEIGHT - 30, 30)
    assert this.other_y == HEIGHT - 60
    assert this.other_height == 30 - GAP
    assert last.title == f"23{NBSP}ноября – 29{NBSP}ноября: верно — 3, с ошибкой — 5"
    # The current week ends today.
    assert this.title == f"30{NBSP}ноября – 5{NBSP}декабря: верно — 3, с ошибкой — 3"
    empty = chart.columns[0]
    assert (empty.ok_height, empty.other_height) == (0, 0)
    assert empty.title.endswith(": попыток нет")


def test_weekly_parts_alone_need_no_gap() -> None:
    chart = weekly_chart(days((0, 4), (0, 0), (0, 0), (0, 0), (0, 0), (0, 0), (2, 0)), TODAY)
    *_, last, this = chart.columns
    assert chart.top == 4
    assert (last.other_y, last.other_height) == (0, 100)
    assert (this.ok_y, this.ok_height) == (50, 50)


def test_weekly_labels_and_empty_chart() -> None:
    chart = weekly_chart(days(*[(0, 0)] * 182), TODAY)
    assert chart.top == 2
    assert (chart.ok, chart.other) == (0, 0)
    assert chart.columns[0].start == date(2026, 9, 14)
    # Every other week is labelled, the current one among them.
    labels = [column.label for column in chart.columns]
    assert labels == ["", "21.09", "", "5.10", "", "19.10", "", "2.11", "", "16.11", "", "30.11"]


# --------------------------------------------------------------------------------------
# Verdicts
# --------------------------------------------------------------------------------------


def test_verdict_bars() -> None:
    bars = verdict_bars([VerdictCount(verdict="WA", count=6), VerdictCount(verdict="OK", count=3)])
    assert [(bar.verdict, bar.count, bar.total, bar.length) for bar in bars] == [
        ("WA", 6, 9, 100.0),
        ("OK", 3, 9, 50.0),
    ]
    assert verdict_bars([]) == []


# --------------------------------------------------------------------------------------
# The review calendar
# --------------------------------------------------------------------------------------


def test_review_calendar() -> None:
    upcoming = [
        DueDay(day=TODAY + timedelta(days=1), topics=2),
        DueDay(day=TODAY + timedelta(days=4), topics=5),
        DueDay(day=TODAY + timedelta(days=60), topics=1),  # beyond the calendar
    ]
    cells = review_calendar(TODAY, 3, upcoming)
    assert len(cells) == CALENDAR_WEEKS * 7 == 28
    assert (cells[0].day, cells[-1].day) == (date(2026, 11, 30), date(2026, 12, 27))
    # Monday to Friday of this week are behind.
    assert [cell.past for cell in cells[:6]] == [True] * 5 + [False]
    assert all((cell.topics, cell.level) == (0, 0) for cell in cells[:5])
    assert cells[0].title == f"30{NBSP}ноября"
    now, tomorrow = cells[5], cells[6]
    assert (now.today, now.topics, now.level) == (True, 3, 3)
    assert now.title == f"Сегодня, 5{NBSP}декабря: 3{NBSP}темы"
    assert (tomorrow.today, tomorrow.topics, tomorrow.level) == (False, 2, 2)
    assert tomorrow.title == f"6{NBSP}декабря: 2{NBSP}темы"
    assert (cells[9].topics, cells[9].level) == (5, 4)
    assert cells[7].title == f"7{NBSP}декабря: повторять нечего"
    assert sum(cell.topics for cell in cells) == 10
    assert [cell.today for cell in cells].count(True) == 1


def test_review_calendar_with_nothing_scheduled() -> None:
    cells = review_calendar(TODAY, 0, [])
    assert all(cell.topics == 0 and cell.level == 0 for cell in cells)
    assert cells[5].title == f"Сегодня, 5{NBSP}декабря: повторять нечего"
