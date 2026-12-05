"""What an import did: one `TaskResult` per task and the problems found."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from clern.tasks.errors import ContentProblem


class TaskOutcome(StrEnum):
    NEW = "new"
    """First version of a task that was not in the database."""
    UPDATED = "updated"
    """A new version of a task whose content changed."""
    REVERTED = "reverted"
    """The content equals an older version, which is current again."""
    UNCHANGED = "unchanged"
    REFRESHED = "refreshed"
    """`force`: unchanged, re-validated, reference data of the current version replaced."""
    ARCHIVED = "archived"
    """The task disappeared from disk (alone or with its lesson)."""
    VALID = "valid"
    """`check_only`: the task would be imported."""
    FAILED = "failed"
    """Not imported; see the problems. A previous version, if any, stays current."""


@dataclass(frozen=True)
class TaskProblem:
    """Why a task was not imported."""

    code: str
    """A `clern.judge.validation` problem code, or one of `CODE_*` in this module."""
    detail: str
    path: Path | None = None
    """The file or task directory the problem is about."""

    def __str__(self) -> str:
        where = f"{self.path}: " if self.path is not None else ""
        return f"{where}{self.code}: {self.detail}"


CODE_UNSTORABLE_TEXT = "unstorable_text"
"""A text field holds a character PostgreSQL cannot store (NUL, unpaired surrogate)."""
CODE_JUDGE_ERROR = "judge_error"
"""`Judge.validate` raised instead of returning a result."""
CODE_INVALID_REFERENCE = "invalid_reference"
"""`Judge.validate` reported no problem but returned unusable reference data."""
CODE_DATABASE_ERROR = "database_error"
"""Writing the task failed; its transaction was rolled back."""


@dataclass(frozen=True)
class TaskResult:
    lesson: str
    """Lesson id (slug)."""
    task: str
    """Task id (slug)."""
    type: str
    outcome: TaskOutcome
    version: int | None = None
    """The task's current version after the import. For `FAILED`, the version that stays
    current (None when the task was never imported). None in `check_only` mode."""
    path: Path | None = None
    """The task directory; None for archived tasks."""
    problems: tuple[TaskProblem, ...] = ()
    restored: bool = False
    """The task was archived and is back on disk."""
    content_hash: str | None = None

    @property
    def name(self) -> str:
        return f"{self.lesson}/{self.task}"


@dataclass(frozen=True)
class ImportReport:
    path: Path
    """The course directory."""
    check_only: bool
    force: bool
    course: str | None = None
    """Course id (slug); None when the course did not load."""
    content_problems: tuple[ContentProblem, ...] = ()
    """Set when the content does not load (or cannot be stored); nothing was written."""
    tasks: tuple[TaskResult, ...] = ()
    """Course order, then the archived tasks."""
    lessons_added: tuple[str, ...] = ()
    lessons_restored: tuple[str, ...] = ()
    lessons_archived: tuple[str, ...] = ()
    only: tuple[str, ...] = ()
    """`check_only` with a selection: the names of the lessons and tasks that were checked,
    as given; empty when the whole course was."""

    @property
    def loaded(self) -> bool:
        return not self.content_problems

    @property
    def failed(self) -> tuple[TaskResult, ...]:
        return tuple(task for task in self.tasks if task.outcome is TaskOutcome.FAILED)

    @property
    def ok(self) -> bool:
        return self.loaded and not self.failed

    def counts(self) -> dict[str, int]:
        """Number of tasks per outcome, in `TaskOutcome` order, zeros omitted."""
        return count_outcomes(self.tasks)


def count_outcomes(results: Iterable[TaskResult]) -> dict[str, int]:
    """Number of results per outcome, in `TaskOutcome` order, zeros omitted."""
    counter = Counter(result.outcome for result in results)
    return {outcome.value: counter[outcome] for outcome in TaskOutcome if counter[outcome]}
