"""Geometry of the statistics charts."""

from datetime import date, timedelta

import pytest

from clern.services.review import DueDay
from clern.services.stats import ActivityDay, VerdictCount
from clern.web.ui.charts import (
    BAR,
    CALENDAR_WEEKS,
    GAP,
    HEIGHT,
    SLOT,
    activity_chart,
    level,
    nice_top,
    review_calendar,
    verdict_bars,
)

TODAY = date(2026, 12, 5)  # a Saturday
NBSP = "\N{NO-BREAK SPACE}"


@pytest.mark.parametrize(
    ("value", "shade"),
    [(-1, 0), (0, 0), (1, 1), (2, 1), (3, 2), (4, 2), (5, 3), (6, 3), (7, 4), (40, 4)],
)
def test_level(value: int, shade: int) -> None:
    assert level(value, (3, 5, 7)) == shade


@pytest.mark.parametrize(
    ("value", "top"),
    [(0, 1), (1, 1), (2, 2), (3, 4), (4, 4), (5, 5), (6, 10), (11, 20), (21, 40), (45, 50)],
)
def test_nice_top(value: int, top: int) -> None:
    assert nice_top(value) == top


def days(*counts: tuple[int, int]) -> list[ActivityDay]:
    first = TODAY - timedelta(days=len(counts) - 1)
    return [
        ActivityDay(day=first + timedelta(days=index), ok=ok, not_ok=other)
        for index, (ok, other) in enumerate(counts)
    ]


def test_activity_columns() -> None:
    chart = activity_chart(days((0, 0), (3, 1), (0, 2), (1, 0)), TODAY)
    assert (chart.width, chart.height, chart.top) == (4 * SLOT, HEIGHT, 4)
    assert (chart.total, chart.active_days) == (7, 3)
    empty, both, other, ok = chart.columns
    assert empty.ok_height == empty.other_height == 0
    assert empty.title == "2\N{NO-BREAK SPACE}декабря: попыток нет"
    # OK at the bottom, the rest on top, a gap of surface between them.
    assert both.x == SLOT + (SLOT - BAR) / 2
    assert (both.ok_y, both.ok_height) == (HEIGHT - 75, 75)
    assert both.other_y == HEIGHT - 100
    assert both.other_height == 25 - GAP
    assert both.title == "3\N{NO-BREAK SPACE}декабря: верно — 3, с ошибкой — 1"
    # Alone, a part needs no gap.
    assert (other.other_y, other.other_height) == (HEIGHT - 50, 50)
    assert (ok.ok_y, ok.ok_height) == (HEIGHT - 25, 25)


def test_activity_weeks_and_empty_chart() -> None:
    chart = activity_chart(days(*[(0, 0)] * 84), TODAY)
    assert chart.top == 1
    assert len(chart.weeks) == 12
    assert chart.weeks[0] == "13.09"  # 84 days, today included
    assert chart.weeks[-1] == "29.11"
    assert chart.total == chart.active_days == 0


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
