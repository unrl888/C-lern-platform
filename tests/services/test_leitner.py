"""The Leitner schedule over concepts: every transition, every row of the evidence table,
the note under a result, and the rules of today's queue."""

from datetime import UTC, date, datetime, timedelta

import pytest

from clern.services.leitner import (
    INTERVALS,
    LAST_BOX,
    NEVER,
    RECENT,
    Action,
    Candidate,
    Change,
    DueConcept,
    Evidence,
    Note,
    Planned,
    Schedule,
    enter,
    evidence,
    lapse,
    note,
    plan_queue,
    postpone,
    promote,
    transition,
)

TODAY = date(2026, 12, 5)
NOW = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)


def days(n: int) -> date:
    return TODAY + timedelta(days=n)


# --------------------------------------------------------------------------------------
# Transitions
# --------------------------------------------------------------------------------------


def test_intervals_by_box() -> None:
    assert dict(INTERVALS) == {1: 1, 2: 3, 3: 7, 4: 16, 5: 35}
    assert LAST_BOX == 5


def test_enter_puts_a_concept_in_box_one_due_tomorrow() -> None:
    assert enter(TODAY) == Schedule(1, days(1))


@pytest.mark.parametrize(
    ("box", "after"),
    [(1, Schedule(2, days(3))), (2, Schedule(3, days(7))), (3, Schedule(4, days(16))),
     (4, Schedule(5, days(35))), (5, Schedule(5, days(35)))],
)  # fmt: skip
def test_promote_moves_one_box_up_and_waits_its_interval(box: int, after: Schedule) -> None:
    # The old due day does not matter: the gap is counted from today.
    assert promote(Schedule(box, days(-10)), TODAY) == after
    assert promote(Schedule(box, TODAY), TODAY) == after


def test_postpone_keeps_the_box_and_never_brings_a_review_closer() -> None:
    # Due in 2 days, box 3 (7 days): pushed to a week from today.
    assert postpone(Schedule(3, days(2)), TODAY) == Schedule(3, days(7))
    # Due in 20 days, box 3: practice does not bring it closer.
    assert postpone(Schedule(3, days(20)), TODAY) == Schedule(3, days(20))
    # Exactly at the interval: unchanged.
    assert postpone(Schedule(2, days(3)), TODAY) == Schedule(2, days(3))


@pytest.mark.parametrize(("box", "after"), [(1, 1), (2, 1), (3, 2), (4, 3), (5, 4)])
def test_lapse_moves_one_box_down_and_comes_back_tomorrow(box: int, after: int) -> None:
    assert lapse(Schedule(box, days(30)), TODAY) == Schedule(after, days(1))
    assert lapse(Schedule(box, days(-3)), TODAY) == Schedule(after, days(1))


# --------------------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fresh", "ok", "helped", "solved_before", "first_solve", "expected"),
    [
        # fresh, OK, not helped: success whatever came before
        (True, True, False, False, True, Evidence.SUCCESS),
        (True, True, False, True, False, Evidence.SUCCESS),
        # fresh, OK, helped, not solved before: the concepts are entered, no more
        (True, True, True, False, True, Evidence.ENTER),
        # fresh, OK, helped, solved before: a lapse
        (True, True, True, True, False, Evidence.LAPSE),
        # fresh, not OK, not solved before: failing a new task is learning
        (True, False, False, False, False, Evidence.NONE),
        (True, False, True, False, False, Evidence.NONE),
        # fresh, not OK, solved before: a lapse, helped or not
        (True, False, False, True, False, Evidence.LAPSE),
        (True, False, True, True, False, Evidence.LAPSE),
        # not fresh: only a first solve says something (enter)
        (False, True, False, False, True, Evidence.ENTER),
        (False, True, True, False, True, Evidence.ENTER),
        (False, True, False, True, False, Evidence.NONE),
        (False, True, True, True, False, Evidence.NONE),
        (False, False, False, False, False, Evidence.NONE),
        (False, False, False, True, False, Evidence.NONE),
        (False, False, True, True, False, Evidence.NONE),
    ],
)
def test_evidence_table(
    fresh: bool, ok: bool, helped: bool, solved_before: bool, first_solve: bool, expected: Evidence
) -> None:
    found = evidence(
        fresh=fresh, ok=ok, helped=helped, solved_before=solved_before, first_solve=first_solve
    )
    assert found == expected


DUE = Schedule(2, TODAY)
OVERDUE = Schedule(2, days(-4))
NOT_DUE = Schedule(2, days(1))


@pytest.mark.parametrize(
    ("current", "given", "expected"),
    [
        (None, Evidence.SUCCESS, Change(Action.ENTERED, None, Schedule(1, days(1)))),
        (DUE, Evidence.SUCCESS, Change(Action.PROMOTED, DUE, Schedule(3, days(7)))),
        (OVERDUE, Evidence.SUCCESS, Change(Action.PROMOTED, OVERDUE, Schedule(3, days(7)))),
        (NOT_DUE, Evidence.SUCCESS, Change(Action.POSTPONED, NOT_DUE, Schedule(2, days(3)))),
        (None, Evidence.ENTER, Change(Action.ENTERED, None, Schedule(1, days(1)))),
        (DUE, Evidence.ENTER, None),
        (NOT_DUE, Evidence.ENTER, None),
        (None, Evidence.LAPSE, None),
        (DUE, Evidence.LAPSE, Change(Action.LAPSED, DUE, Schedule(1, days(1)))),
        (NOT_DUE, Evidence.LAPSE, Change(Action.LAPSED, NOT_DUE, Schedule(1, days(1)))),
        (None, Evidence.NONE, None),
        (DUE, Evidence.NONE, None),
    ],
)
def test_transition(current: Schedule | None, given: Evidence, expected: Change | None) -> None:
    assert transition(current, given, TODAY) == expected


# --------------------------------------------------------------------------------------
# The note under a result
# --------------------------------------------------------------------------------------


def test_note() -> None:
    assert note([]) is None
    assert note([(Action.ENTERED, 1), (Action.POSTPONED, 3)]) is None
    assert note([(Action.PROMOTED, 7), (Action.ENTERED, 1), (Action.PROMOTED, 3)]) == Note(
        Action.PROMOTED, 3
    )
    assert note([(Action.LAPSED, 1), (Action.LAPSED, 1)]) == Note(Action.LAPSED, 1)


# --------------------------------------------------------------------------------------
# The queue
# --------------------------------------------------------------------------------------


def due(concept: str, due_on: int = 0, box: int = 1, course: int = 1) -> DueConcept:
    return DueConcept(course, concept, box, days(due_on))


def task(task_id: int, *concepts: str, hours_ago: float | None = 48, course: int = 1) -> Candidate:
    last = None if hours_ago is None else NOW - timedelta(hours=hours_ago)
    return Candidate(task_id, course, frozenset(concepts), last)


def test_most_overdue_first() -> None:
    plan = plan_queue(
        [due("a", 0), due("b", -5), due("c", -1, box=3), due("d", -1, box=2)],
        [task(1, "a"), task(2, "b"), task(3, "c"), task(4, "d")],
        NOW,
    )
    assert [item.task_id for item in plan.items] == [2, 4, 3, 1]


def test_the_candidate_attempted_longest_ago_is_chosen() -> None:
    plan = plan_queue(
        [due("loops")],
        [task(1, "loops", hours_ago=24), task(2, "loops", hours_ago=240), task(3, "x")],
        NOW,
    )
    assert plan.items == [Planned(2, ("loops",))]
    # Never attempted (no judged attempt left, e.g. only compile errors) beats any.
    plan = plan_queue([due("loops")], [task(1, "loops"), task(2, "loops", hours_ago=None)], NOW)
    assert plan.items == [Planned(2, ("loops",))]
    # Equal ages: the lower id, so the order is stable.
    plan = plan_queue([due("loops")], [task(5, "loops"), task(4, "loops")], NOW)
    assert plan.items == [Planned(4, ("loops",))]


def test_a_task_attempted_in_the_last_hours_is_not_a_candidate() -> None:
    just = RECENT.total_seconds() / 3600 - 0.01
    plan = plan_queue(
        [due("loops")],
        [task(1, "loops", hours_ago=just), task(2, "loops", hours_ago=6.01)],
        NOW,
    )
    assert plan.items == [Planned(2, ("loops",))]
    assert plan.waiting == []


def test_one_task_covers_every_due_concept_it_carries() -> None:
    plan = plan_queue(
        [due("loops", -3), due("arrays", -2), due("input", -1), due("output", 0)],
        [
            task(1, "loops", "arrays", "output", hours_ago=100),
            task(2, "arrays", hours_ago=500),  # older, but its concept is already covered
            task(3, "input", "output"),
        ],
        NOW,
    )
    assert plan.items == [Planned(1, ("loops", "arrays", "output")), Planned(3, ("input",))]


def test_a_due_concept_without_a_candidate_is_not_offered() -> None:
    plan = plan_queue([due("pointers", -2), due("loops")], [task(1, "loops")], NOW)
    assert plan.items == [Planned(1, ("loops",))]
    assert plan.waiting == []
    assert plan.available_at is None


def test_recently_attempted_concepts_wait() -> None:
    plan = plan_queue(
        [due("loops", -1), due("arrays")],
        [task(1, "loops", "arrays", hours_ago=1), task(2, "loops", hours_ago=2)],
        NOW,
    )
    assert plan.items == []
    assert [item.concept for item in plan.waiting] == ["loops", "arrays"]
    # The first to be offered again: loops, once task 2 (attempted 2 hours ago) is out of
    # the window.
    assert plan.available_at == NOW - timedelta(hours=2) + RECENT


def test_courses_are_kept_apart() -> None:
    plan = plan_queue(
        [due("loops", course=1), due("loops", -1, course=2)],
        [task(1, "loops", course=1), task(2, "loops", course=2)],
        NOW,
    )
    assert plan.items == [Planned(2, ("loops",)), Planned(1, ("loops",))]


def test_never_is_older_than_any_attempt() -> None:
    assert datetime(1, 1, 2, tzinfo=UTC) > NEVER
