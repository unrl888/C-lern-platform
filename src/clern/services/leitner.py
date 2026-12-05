"""Spaced repetition: a Leitner system over concepts. Pure functions only; the database
side is `clern.services.review`.

C is cumulative: a concept used in every new lesson needs no review of its own, one left
unused for a while does. So the unit that is scheduled is a concept label of a course
(`tasks.concepts`), and a review is re-solving an already solved task that carries it.

Words used below:

- judged attempt: a finished `submit` or `answer` whose verdict is not `CE`. Runs, compile
  errors and platform errors (status `error`) are no evidence of anything;
- fresh attempt: a judged attempt on a task with no earlier judged attempt on it created in
  the `RECENT` hours before it: the first try of a sitting, not a retry;
- helped: a hint or the reference solution of the task was opened in the `RECENT` hours
  before the attempt was created;
- today: the study day (`clern.services.days`) the attempt finished on.

A concept is in one of the boxes 1 to 5 and due from a study day on. `evidence` says what
an attempt tells about the concepts of its task, `transition` what that does to each of
them; one task with several concepts is noisy evidence, so a lapse moves a concept one box
down, not back to the first.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Final

from clern.db.models import REVIEW_BOXES

FIRST_BOX: Final = 1
LAST_BOX: Final = REVIEW_BOXES
INTERVALS: Final[Mapping[int, int]] = {1: 1, 2: 3, 3: 7, 4: 16, 5: 35}
"""Days until the next review, by box."""
assert set(INTERVALS) == set(range(FIRST_BOX, LAST_BOX + 1))
RECENT: Final = timedelta(hours=6)
"""The window of a sitting: what freshness, help and the queue look back over."""
NEVER: Final = datetime.min.replace(tzinfo=UTC)
"""Stands for "never attempted": older than any attempt."""


class Action(StrEnum):
    """What happened to a concept's schedule."""

    ENTERED = "entered"
    """The concept joined the schedule: box 1, due tomorrow."""
    PROMOTED = "promoted"
    """A success while due: one box up, the next review after the new box's interval."""
    POSTPONED = "postponed"
    """A success while not due: same box, the review no earlier than the box's interval."""
    LAPSED = "lapsed"
    """A failure or a helped success on a solved task: one box down, due tomorrow."""


class Evidence(StrEnum):
    """What a finished attempt says about every concept of its task."""

    SUCCESS = "success"
    """Remembered: promote or postpone, or enter a concept not yet scheduled."""
    ENTER = "enter"
    """Learnt just now: enter a concept not yet scheduled, leave the others alone."""
    LAPSE = "lapse"
    """Forgotten: a scheduled concept goes one box down."""
    NONE = "none"


@dataclass(frozen=True)
class Schedule:
    box: int
    due_on: date


@dataclass(frozen=True)
class Change:
    action: Action
    before: Schedule | None
    """None when the concept was not scheduled yet."""
    after: Schedule


# --------------------------------------------------------------------------------------
# Transitions
# --------------------------------------------------------------------------------------


def interval(box: int) -> timedelta:
    return timedelta(days=INTERVALS[box])


def is_due(schedule: Schedule, today: date) -> bool:
    return schedule.due_on <= today


def enter(today: date) -> Schedule:
    return Schedule(FIRST_BOX, today + interval(FIRST_BOX))


def promote(schedule: Schedule, today: date) -> Schedule:
    box = min(schedule.box + 1, LAST_BOX)
    return Schedule(box, today + interval(box))


def postpone(schedule: Schedule, today: date) -> Schedule:
    """Practice postpones the review, but promotion needs the gap."""
    return Schedule(schedule.box, max(schedule.due_on, today + interval(schedule.box)))


def lapse(schedule: Schedule, today: date) -> Schedule:
    return Schedule(max(FIRST_BOX, schedule.box - 1), today + interval(FIRST_BOX))


def evidence(
    *, fresh: bool, ok: bool, helped: bool, solved_before: bool, first_solve: bool
) -> Evidence:
    """What a judged attempt says about the concepts of its task.

    `solved_before`: the task had been solved before the attempt was created;
    `first_solve`: this attempt solved it for the first time.

    | the attempt         | solved before | evidence                                  |
    |---------------------|---------------|-------------------------------------------|
    | fresh, OK, unhelped | any           | success                                   |
    | fresh, OK, helped   | no            | enter                                     |
    | fresh, OK, helped   | yes           | lapse                                     |
    | fresh, not OK       | no            | none: failing a new task is learning      |
    | fresh, not OK       | yes           | lapse                                     |
    | not fresh           | any           | enter if it solved the task first, else none |
    """
    if not fresh:
        return Evidence.ENTER if first_solve else Evidence.NONE
    if ok and not helped:
        return Evidence.SUCCESS
    if solved_before:
        return Evidence.LAPSE
    return Evidence.ENTER if ok else Evidence.NONE


def transition(current: Schedule | None, given: Evidence, today: date) -> Change | None:
    """The change `given` evidence makes to a concept scheduled as `current` (None: not
    scheduled), or None when it changes nothing."""
    match given:
        case Evidence.SUCCESS if current is None:
            return Change(Action.ENTERED, None, enter(today))
        case Evidence.SUCCESS if current is not None and is_due(current, today):
            return Change(Action.PROMOTED, current, promote(current, today))
        case Evidence.SUCCESS if current is not None:
            return Change(Action.POSTPONED, current, postpone(current, today))
        case Evidence.ENTER if current is None:
            return Change(Action.ENTERED, None, enter(today))
        case Evidence.LAPSE if current is not None:
            return Change(Action.LAPSED, current, lapse(current, today))
        case _:
            return None


def may_enter(given: Evidence) -> bool:
    """Whether `given` evidence can add a concept to the schedule."""
    return given in (Evidence.SUCCESS, Evidence.ENTER)


# --------------------------------------------------------------------------------------
# What the learner is told after an attempt
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Note:
    """One line under a result: a review counted (`promoted`, the next one in `days` at
    the earliest) or not (`lapsed`, back in `days`, that is tomorrow)."""

    outcome: Action
    days: int


def note(changes: Iterable[tuple[Action, int]]) -> Note | None:
    """The note for an attempt's changes, as `(action, days until due)`. Entering and
    postponing say nothing; an attempt either promotes or lapses, never both."""
    found = list(changes)
    for outcome in (Action.LAPSED, Action.PROMOTED):
        days = [days for action, days in found if action == outcome]
        if days:
            return Note(outcome, min(days))
    return None


# --------------------------------------------------------------------------------------
# The queue
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DueConcept:
    course_id: int
    concept: str
    box: int
    due_on: date


@dataclass(frozen=True)
class Candidate:
    """A listed, solved task, and when it was last attempted (judged attempts only)."""

    task_id: int
    course_id: int
    concepts: frozenset[str]
    last_attempt_at: datetime | None


@dataclass(frozen=True)
class Planned:
    task_id: int
    concepts: tuple[str, ...]
    """The due concepts the task covers, most overdue first."""


@dataclass(frozen=True)
class Plan:
    items: list[Planned] = field(default_factory=list)
    waiting: list[DueConcept] = field(default_factory=list)
    """Due concepts whose every candidate was attempted in the last `RECENT` hours."""
    available_at: datetime | None = None
    """When the first of `waiting` gets a candidate again."""


def overdue_first(due: Iterable[DueConcept]) -> list[DueConcept]:
    """Most overdue first; among equals the lower box (the less known), then by name."""
    return sorted(due, key=lambda item: (item.due_on, item.box, item.course_id, item.concept))


def plan_queue(due: Iterable[DueConcept], candidates: Iterable[Candidate], now: datetime) -> Plan:
    """Today's review tasks.

    For each due concept, most overdue first: among the solved tasks that carry it and have
    no judged attempt in the last `RECENT` hours (an attempt would not be fresh), the one
    attempted longest ago, so that tasks rotate. A chosen task covers every due concept it
    carries, and such a concept gets no task of its own. A due concept without a candidate
    is not offered now.
    """
    ordered = overdue_first(due)
    pool = list(candidates)
    cutoff = now - RECENT

    def last(candidate: Candidate) -> datetime:
        return candidate.last_attempt_at or NEVER

    items: list[Planned] = []
    waiting: list[DueConcept] = []
    available: list[datetime] = []
    covered: set[tuple[int, str]] = set()
    for item in ordered:
        if (item.course_id, item.concept) in covered:
            continue
        carriers = [c for c in pool if c.course_id == item.course_id and item.concept in c.concepts]
        eligible = [c for c in carriers if last(c) < cutoff]
        if not eligible:
            if carriers:
                waiting.append(item)
                available.append(min(last(c) for c in carriers) + RECENT)
            continue
        # Never attempted first, then the oldest attempt; the task id breaks ties.
        chosen = min(eligible, key=lambda c: (last(c), c.task_id))
        concepts = tuple(
            other.concept
            for other in ordered
            if other.course_id == chosen.course_id
            and other.concept in chosen.concepts
            and (other.course_id, other.concept) not in covered
        )
        covered.update((chosen.course_id, concept) for concept in concepts)
        items.append(Planned(chosen.task_id, concepts))
    return Plan(items, waiting, min(available) if available else None)
