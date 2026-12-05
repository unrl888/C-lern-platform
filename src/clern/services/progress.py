"""Mastery learning: when a lesson counts as closed.

A lesson is closed once at least `MASTERY_PERCENT` of its tasks are solved. "At least" is
taken literally, so the number of tasks needed is rounded up: 10 of 12 (9 would be 75 %),
8 of 10, 4 of 5, every task of a lesson with 4 or fewer. Only the tasks listed in the
lesson count; archived ones do not. A lesson without tasks is never closed, and is never
the current one either: there is nothing to do in it. Nothing is locked: the user may open
any task of any lesson.
"""

from collections.abc import Sequence
from typing import Final

MASTERY_PERCENT: Final = 80


def tasks_to_close(total: int) -> int:
    """How many of `total` tasks must be solved to close the lesson (rounded up)."""
    return (total * MASTERY_PERCENT + 99) // 100


def lesson_closed(solved: int, total: int) -> bool:
    return total > 0 and solved >= tasks_to_close(total)


def current_lesson(lessons: Sequence[tuple[int, int, int]]) -> int | None:
    """The id of the first lesson that has tasks and is not closed, among `(id, solved,
    total)` in course order; None when there is none."""
    for lesson_id, solved, total in lessons:
        if total > 0 and not lesson_closed(solved, total):
            return lesson_id
    return None
