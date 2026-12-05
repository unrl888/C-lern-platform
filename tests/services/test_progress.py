"""When a lesson is closed: at least 80 % of its tasks solved, rounded up."""

import pytest

from clern.services.progress import (
    MASTERY_PERCENT,
    current_lesson,
    lesson_closed,
    tasks_to_close,
)


def test_the_threshold_is_80_percent() -> None:
    assert MASTERY_PERCENT == 80


@pytest.mark.parametrize(
    ("total", "needed"),
    [(0, 0), (1, 1), (2, 2), (3, 3), (4, 4), (5, 4), (10, 8), (12, 10), (13, 11), (15, 12)],
)
def test_tasks_to_close_rounds_up(total: int, needed: int) -> None:
    assert tasks_to_close(total) == needed
    # Never below 80 %, and one task fewer would be.
    assert needed * 100 >= total * MASTERY_PERCENT
    if needed:
        assert (needed - 1) * 100 < total * MASTERY_PERCENT


@pytest.mark.parametrize(
    ("solved", "total", "closed"),
    [
        (9, 12, False),  # 75 %
        (10, 12, True),  # 83 %
        (12, 12, True),
        (7, 10, False),
        (8, 10, True),  # exactly 80 %
        (3, 4, False),  # 75 %: a lesson of 4 needs all 4
        (4, 4, True),
        (0, 0, False),  # nothing to close
    ],
)
def test_lesson_closed_at_the_boundary(solved: int, total: int, closed: bool) -> None:
    assert lesson_closed(solved, total) is closed


def test_current_lesson_is_the_first_with_tasks_not_closed() -> None:
    assert current_lesson([(1, 4, 4), (2, 3, 4), (3, 0, 4)]) == 2
    # A lesson without tasks is skipped; a later open one after a closed one is current.
    assert current_lesson([(1, 0, 0), (2, 4, 4), (3, 1, 5)]) == 3
    # An earlier open lesson stays current even when later ones are closed.
    assert current_lesson([(1, 0, 4), (2, 4, 4)]) == 1
    assert current_lesson([(1, 4, 4), (2, 0, 0)]) is None
    assert current_lesson([]) is None
