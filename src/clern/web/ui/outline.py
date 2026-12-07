"""A course outline as the pages show it: where each lesson stands, what to open next in
it, how far the course has got."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from clern.services import CourseOutline, LessonOutline, TaskSummary

type LessonState = Literal["closed", "current", "started", "fresh", "empty"]


@dataclass(frozen=True)
class LessonCard:
    lesson: LessonOutline
    number: int
    """1-based, among the course's lessons in order."""
    state: LessonState
    """`current` is the lesson to go on with; `started` has attempts but is neither it nor
    closed; `fresh` is untouched; `empty` has no tasks."""
    attempted: int
    """Tasks with attempts that are not solved yet."""
    next: TaskSummary | None
    """The first task not solved yet; the first task once every one is solved."""
    next_number: int
    """Its 1-based position in the lesson; 0 without a task."""

    @property
    def left(self) -> int:
        """Tasks not solved yet."""
        return len(self.lesson.tasks) - self.lesson.solved


@dataclass(frozen=True)
class Progress:
    solved: int
    attempted: int
    """Tasks with attempts that are not solved yet."""
    total: int
    lessons: int
    """Lessons with tasks: a lesson without tasks can never be closed."""
    closed: int


def _state(course: CourseOutline, lesson: LessonOutline) -> LessonState:
    if not lesson.tasks:
        return "empty"
    if lesson.closed:
        return "closed"
    if lesson.id == course.current_lesson_id:
        return "current"
    if all(task.status == "untouched" for task in lesson.tasks):
        return "fresh"
    return "started"


def lesson_cards(course: CourseOutline) -> list[LessonCard]:
    cards = []
    for number, lesson in enumerate(course.lessons, 1):
        unsolved = [task for task in lesson.tasks if task.status != "solved"]
        following = next(iter(unsolved or lesson.tasks), None)
        cards.append(
            LessonCard(
                lesson=lesson,
                number=number,
                state=_state(course, lesson),
                attempted=sum(task.status == "attempted" for task in lesson.tasks),
                next=following,
                next_number=lesson.tasks.index(following) + 1 if following is not None else 0,
            )
        )
    return cards


def current_card(cards: Sequence[LessonCard]) -> LessonCard | None:
    """The lesson to go on with; None when every lesson is closed."""
    return next((card for card in cards if card.state == "current"), None)


def chosen_card(cards: Sequence[LessonCard], lesson_id: int | None) -> LessonCard | None:
    """The lesson a page opens: the one asked for, else the current one, else the first."""
    asked = next((card for card in cards if card.lesson.id == lesson_id), None)
    return asked or current_card(cards) or (cards[0] if cards else None)


def progress(course: CourseOutline) -> Progress:
    tasks = [task for lesson in course.lessons for task in lesson.tasks]
    with_tasks = [lesson for lesson in course.lessons if lesson.tasks]
    return Progress(
        solved=sum(task.status == "solved" for task in tasks),
        attempted=sum(task.status == "attempted" for task in tasks),
        total=len(tasks),
        lessons=len(with_tasks),
        closed=sum(lesson.closed for lesson in with_tasks),
    )
