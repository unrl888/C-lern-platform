"""Errors raised while loading course content."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ContentProblem:
    """One problem in one file (or directory) of the content tree."""

    path: Path
    message: str
    key: str | None = None
    """Where inside a YAML file, e.g. `tests[0].stdin` or `rules.forbid[1]`."""
    line: int | None = None
    """1-based line in the YAML file, when known."""

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line is not None else str(self.path)
        if self.key:
            return f"{where}: {self.key}: {self.message}"
        return f"{where}: {self.message}"


class ContentError(Exception):
    """Every problem found in a content tree, reported at once."""

    def __init__(self, problems: Sequence[ContentProblem]) -> None:
        self.problems: tuple[ContentProblem, ...] = tuple(problems)
        count = len(self.problems)
        header = f"{count} problem{'s' if count != 1 else ''} in course content"
        super().__init__("\n".join([header, *(f"  {problem}" for problem in self.problems)]))
