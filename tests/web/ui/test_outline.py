"""A course outline as the pages show it: the state of each lesson, the task to open next,
the lesson a page opens, the progress of the course."""

from datetime import UTC, datetime

from clern.services import CourseOutline, LessonOutline, TaskSummary
from clern.web.ui.outline import (
    Progress,
    chosen_card,
    current_card,
    lesson_cards,
    progress,
)

SOLVED_AT = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)


def lesson(lesson_id: int, statuses: str, *, closed: bool = False) -> LessonOutline:
    """A lesson with a task per letter: `s` solved, `a` attempted, `u` untouched."""
    names = {"s": "solved", "a": "attempted", "u": "untouched"}
    tasks = [
        TaskSummary(
            id=lesson_id * 10 + index,
            slug=f"task-{index}",
            position=index,
            title=f"Задача {index}",
            type="program",
            difficulty=1,
            concepts=[],
            status=names[letter],
            attempts=0 if letter == "u" else 1,
            solved_at=SOLVED_AT if letter == "s" else None,
            first_try=letter == "s",
        )
        for index, letter in enumerate(statuses, 1)
    ]
    return LessonOutline(
        id=lesson_id,
        slug=f"lesson-{lesson_id}",
        position=lesson_id,
        title=f"Урок {lesson_id}",
        summary=None,
        source_url=None,
        tasks=tasks,
        solved=statuses.count("s"),
        required=len(tasks),
        remaining=0 if closed else statuses.count("a") + statuses.count("u"),
        closed=closed,
    )


def course(*lessons: LessonOutline, current: int | None) -> CourseOutline:
    return CourseOutline(
        id=1,
        slug="demo",
        title="Курс",
        description=None,
        std="c99",
        lessons=list(lessons),
        current_lesson_id=current,
    )


COURSE = course(
    lesson(7, "ss", closed=True),
    lesson(8, "sau"),
    lesson(9, "uau"),
    lesson(10, "uu"),
    lesson(11, ""),
    current=8,
)


def test_lesson_cards() -> None:
    closed, current, started, fresh, empty = lesson_cards(COURSE)
    assert [card.number for card in lesson_cards(COURSE)] == [1, 2, 3, 4, 5]
    assert [card.state for card in lesson_cards(COURSE)] == [
        "closed",
        "current",
        "started",
        "fresh",
        "empty",
    ]
    # Every task solved: the way in is the first task. Otherwise the first one not solved.
    assert closed.next is not None
    assert (closed.next.id, closed.next_number, closed.left, closed.attempted) == (71, 1, 0, 0)
    assert current.next is not None
    assert (current.next.id, current.next_number, current.left, current.attempted) == (82, 2, 2, 1)
    assert started.next is not None
    assert (started.next.id, started.next_number, started.attempted) == (91, 1, 1)
    assert (fresh.left, fresh.attempted) == (2, 0)
    assert (empty.next, empty.next_number, empty.left) == (None, 0, 0)


def test_the_lesson_a_page_opens() -> None:
    cards = lesson_cards(COURSE)
    current = current_card(cards)
    assert current is not None
    assert current.lesson.id == 8
    # The one asked for; anything else is the current one.
    for asked, opened in ((10, 10), (7, 7), (8, 8), (999, 8), (None, 8)):
        chosen = chosen_card(cards, asked)
        assert chosen is not None
        assert chosen.lesson.id == opened, asked

    # Every lesson closed: none to go on with, the first one opens.
    done = lesson_cards(
        course(lesson(1, "s", closed=True), lesson(2, "s", closed=True), current=None)
    )
    assert current_card(done) is None
    first = chosen_card(done, None)
    assert first is not None
    assert first.lesson.id == 1
    assert chosen_card([], None) is None


def test_progress() -> None:
    assert progress(COURSE) == Progress(solved=3, attempted=2, total=10, lessons=4, closed=1)
    assert progress(course(current=None)) == Progress(
        solved=0, attempted=0, total=0, lessons=0, closed=0
    )
