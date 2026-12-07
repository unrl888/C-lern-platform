"""The arithmetic of the statistics page, on plain rows: first tries and attempts until
solved, activity by study day, the current week, verdicts, lessons, topics (weakest
first), task types, the latest attempts and the tiles."""

import itertools
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from clern.services.stats import (
    ACTIVITY_DAYS,
    ActivityDay,
    AttemptRow,
    LessonRow,
    ScheduleRow,
    Solving,
    TaskRow,
    build_activity,
    build_lessons,
    build_recent,
    build_tiles,
    build_topics,
    build_types,
    build_verdicts,
    build_week,
    solving,
)

BERLIN = ZoneInfo("Europe/Berlin")
TODAY = date(2026, 12, 5)
NOON = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)  # 12:00 in Berlin
IDS = itertools.count(1)


def attempt(
    task_id: int, verdict: str, at: datetime = NOON, *, number: int = 1, kind: str = "submit"
) -> AttemptRow:
    return AttemptRow(
        id=next(IDS),
        task_id=task_id,
        task_title=f"Задача {task_id}",
        attempt=number,
        kind=kind,
        verdict=verdict,
        created_at=at,
    )


def task(
    task_id: int,
    lesson_id: int = 1,
    *,
    type: str = "program",
    concepts: tuple[str, ...] = (),
    solved_at: datetime | None = None,
    hints: int = 0,
    solution_viewed_at: datetime | None = None,
    felt: str | None = None,
) -> TaskRow:
    return TaskRow(
        id=task_id,
        lesson_id=lesson_id,
        type=type,
        concepts=concepts,
        solved_at=solved_at,
        hints=hints,
        solution_viewed_at=solution_viewed_at,
        felt=felt,
    )


def hours(n: float) -> datetime:
    return NOON + timedelta(hours=n)


# --------------------------------------------------------------------------------------
# First tries and attempts until solved
# --------------------------------------------------------------------------------------


def test_solving_skips_compile_errors() -> None:
    found = solving(
        [
            attempt(1, "CE"),
            attempt(1, "OK"),  # the first judged attempt: a first try
            attempt(2, "WA"),
            attempt(2, "CE"),
            attempt(2, "TL"),
            attempt(2, "OK"),
            attempt(2, "WA"),  # after solving: does not count
            attempt(3, "WA"),
            attempt(4, "CE"),
        ]
    )
    assert found == {
        1: Solving(first_try=True, attempts_to_solve=1),
        2: Solving(first_try=False, attempts_to_solve=3),
        3: Solving(first_try=False, attempts_to_solve=None),
    }


# --------------------------------------------------------------------------------------
# Activity
# --------------------------------------------------------------------------------------


def test_activity_covers_half_a_year_by_study_day() -> None:
    first = TODAY - timedelta(days=ACTIVITY_DAYS - 1)
    berlin = datetime(2026, 12, 5, 3, 30, tzinfo=BERLIN)  # still the 4th
    days = build_activity(
        [
            attempt(1, "OK"),
            attempt(1, "WA"),
            attempt(1, "CE"),  # not counted
            attempt(2, "RE", berlin),
            attempt(2, "OK", berlin + timedelta(minutes=30)),  # 04:00: the 5th
            attempt(
                3, "OK", datetime.combine(first, datetime.min.time(), BERLIN) + timedelta(hours=5)
            ),
            attempt(3, "OK", datetime.combine(first, datetime.min.time(), BERLIN)),  # too early
        ],
        TODAY,
        BERLIN,
    )
    assert len(days) == ACTIVITY_DAYS == 182
    assert (days[0].day, days[-1].day) == (first, TODAY)
    assert days[-1] == ActivityDay(day=TODAY, ok=2, not_ok=1)
    assert days[-2] == ActivityDay(day=TODAY - timedelta(days=1), ok=0, not_ok=1)
    assert days[0] == ActivityDay(day=first, ok=1, not_ok=0)
    assert sum(day.ok + day.not_ok for day in days) == 5


def test_no_activity_is_a_row_of_empty_days() -> None:
    days = build_activity([], TODAY, BERLIN)
    assert len(days) == ACTIVITY_DAYS
    assert all(day.ok == day.not_ok == 0 for day in days)


def test_the_week_runs_from_monday_by_study_day() -> None:
    monday = date(2026, 11, 30)  # TODAY is the Saturday of that week
    berlin = datetime(2026, 12, 5, 3, 30, tzinfo=BERLIN)  # still the 4th
    week = build_week(
        [
            (NOON, "OK"),
            (NOON, "WA"),
            (berlin, "RE"),
            (NOON - timedelta(days=2), "OK"),  # Thursday
            (NOON - timedelta(days=7), "OK"),  # the Saturday before: another week
        ],
        TODAY,
        BERLIN,
    )
    assert week.today == TODAY
    assert [day.day for day in week.days] == [monday + timedelta(days=n) for n in range(7)]
    assert [(day.ok, day.not_ok) for day in week.days] == [
        (0, 0),
        (0, 0),
        (0, 0),
        (1, 0),
        (0, 1),
        (1, 1),
        (0, 0),  # Sunday is still ahead
    ]
    assert week.streak == 3  # Thursday to Saturday; the week before is not next to them


def test_an_empty_week() -> None:
    week = build_week([], TODAY, BERLIN)
    assert len(week.days) == 7
    assert all(day.ok == day.not_ok == 0 for day in week.days)
    assert week.streak == 0


# --------------------------------------------------------------------------------------
# Verdicts
# --------------------------------------------------------------------------------------


def test_verdicts_most_frequent_first_compile_errors_included() -> None:
    found = build_verdicts(
        [attempt(1, v) for v in ("WA", "CE", "OK", "WA", "CE", "TL", "OK", "WA", "XX")]
    )
    assert [(v.verdict, v.count) for v in found] == [
        ("WA", 3),
        ("OK", 2),  # ties: in the order of `Verdict`
        ("CE", 2),
        ("TL", 1),
        ("XX", 1),  # unknown codes last
    ]
    assert build_verdicts([]) == []


# --------------------------------------------------------------------------------------
# Lessons
# --------------------------------------------------------------------------------------


def test_lessons() -> None:
    lessons = [LessonRow(10, "Ввод"), LessonRow(20, "Циклы"), LessonRow(30, "Пустой")]
    tasks = [
        task(1, 10, solved_at=hours(1), hints=2, felt="easy"),
        task(2, 10, solved_at=hours(2), solution_viewed_at=hours(1), felt="hard"),  # before
        task(3, 10, solved_at=hours(1), solution_viewed_at=hours(3), felt="hard"),  # after
        task(4, 10, solution_viewed_at=hours(1), hints=1),  # unsolved, solution seen
        task(5, 20),
    ]
    solved = solving(
        [
            attempt(1, "OK"),
            attempt(2, "WA"),
            attempt(2, "OK"),
            attempt(3, "WA"),
            attempt(3, "RE"),
            attempt(3, "OK"),
            attempt(4, "WA"),
        ]
    )
    first, second, empty = build_lessons(lessons, tasks, solved)
    assert first.model_dump() == {
        "id": 10,
        "number": 1,
        "title": "Ввод",
        "solved": 3,
        "total": 4,
        "closed": False,  # 3 of 4 is 75 %
        "first_try": 1,
        "attempts_to_solve": 2.0,  # (1 + 2 + 3) / 3
        "hints": 3,
        "solutions": 2,
        "felt_easy": 1,
        "felt_normal": 0,
        "felt_hard": 2,
    }
    assert (second.number, second.solved, second.total, second.closed) == (2, 0, 1, False)
    assert second.attempts_to_solve is None
    assert (empty.number, empty.total, empty.closed) == (3, 0, False)


def test_a_lesson_closes_at_eighty_percent() -> None:
    lessons = [LessonRow(10, "Ввод")]
    tasks = [task(i, 10, solved_at=hours(1)) for i in range(4)] + [task(9, 10)]
    [lesson] = build_lessons(lessons, tasks, {})
    assert (lesson.solved, lesson.total, lesson.closed) == (4, 5, True)
    # Solved without a judged attempt left (e.g. an archived version): no first try.
    assert (lesson.first_try, lesson.attempts_to_solve) == (0, None)


# --------------------------------------------------------------------------------------
# Topics and task types
# --------------------------------------------------------------------------------------


def test_topics_weakest_first() -> None:
    tasks = [
        task(1, concepts=("loops", "arrays"), solved_at=hours(1)),
        task(2, concepts=("loops",), solved_at=hours(1)),
        task(3, concepts=("arrays", "pointers"), solved_at=hours(1)),
        task(4, concepts=("pointers",)),
        task(5, concepts=("strings", "strings")),  # repeated: counted once
        task(6, concepts=("output",), solved_at=hours(1)),
    ]
    solved = solving(
        [
            attempt(1, "OK"),
            attempt(2, "WA"),
            attempt(2, "OK"),
            attempt(3, "OK"),
            attempt(6, "OK"),
        ]
    )
    schedule = [
        ScheduleRow("output", box=1, due_on=TODAY, lapses=2),
        ScheduleRow("loops", box=3, due_on=TODAY + timedelta(days=7), lapses=0),
    ]
    found = build_topics(tasks, solved, schedule)
    assert [(t.concept, t.solved, t.total, t.first_try, t.lapses) for t in found] == [
        ("output", 1, 1, 1, 2),  # lapses first
        ("loops", 2, 2, 1, 0),  # then the lower first-try share: 50 %
        ("arrays", 2, 2, 2, 0),  # 100 %, alphabetical among equals
        ("pointers", 1, 2, 1, 0),
        ("strings", 0, 1, 0, 0),  # nothing solved: last
    ]
    assert (found[1].box, found[1].due_on) == (3, TODAY + timedelta(days=7))
    assert (found[2].box, found[2].due_on) == (None, None)


def test_types_most_tasks_first() -> None:
    tasks = [
        task(1, type="short", solved_at=hours(1)),
        task(2, type="program", solved_at=hours(1)),
        task(3, type="program"),
        task(4, type="choice"),
    ]
    solved = solving([attempt(1, "OK"), attempt(2, "WA"), attempt(2, "OK")])
    found = build_types(tasks, solved)
    assert [(t.type, t.solved, t.total, t.first_try) for t in found] == [
        ("program", 1, 2, 0),
        ("choice", 0, 1, 0),
        ("short", 1, 1, 1),
    ]


# --------------------------------------------------------------------------------------
# Latest attempts and tiles
# --------------------------------------------------------------------------------------


def test_latest_judged_attempts_newest_first() -> None:
    rows = [attempt(1, "WA", hours(n), number=n + 1) for n in range(16)]
    rows.append(attempt(2, "CE", hours(30)))
    rows.append(attempt(3, "OK", hours(5)))  # same moment as one before: the later id first
    found = build_recent(rows)
    assert len(found) == 15
    assert [item.attempt for item in found[:2]] == [16, 15]
    assert all(item.verdict != "CE" for item in found)
    fifth = [item for item in found if item.created_at == hours(5)]
    assert [item.task_id for item in fifth] == [3, 1]


def test_tiles() -> None:
    lessons = build_lessons(
        [LessonRow(10, "А"), LessonRow(20, "Б"), LessonRow(30, "Пустой")],
        [task(1, 10, solved_at=hours(1)), task(2, 20, solved_at=hours(1)), task(3, 20)],
        {},
    )
    rows = [
        attempt(1, "OK", NOON),
        attempt(2, "WA", NOON - timedelta(days=1)),
        attempt(2, "OK", NOON - timedelta(days=1, hours=1)),
        attempt(3, "CE", NOON - timedelta(days=2)),  # not a study day
        attempt(3, "WA", NOON - timedelta(days=4)),
    ]
    tiles = build_tiles(
        lessons=lessons,
        tasks=[task(1, 10, solved_at=hours(1)), task(2, 20, solved_at=hours(1)), task(3, 20)],
        solved=solving(sorted(rows, key=lambda row: row.created_at)),
        attempts=rows,
        today=TODAY,
        zone=BERLIN,
        review_due=2,
    )
    assert tiles.model_dump() == {
        "solved": 2,
        "tasks": 3,
        "lessons_closed": 1,  # А: 1 of 1; Б: 1 of 2
        "lessons": 2,  # the empty lesson cannot be closed
        "first_try": 2,
        "study_days": 3,
        "streak": 2,
        "review_due": 2,
    }
