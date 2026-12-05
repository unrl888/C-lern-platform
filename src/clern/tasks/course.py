"""Course and lesson models."""

from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from clern.judge.checkers import CheckerSpec
from clern.judge.gating import GATEABLE_KINDS, Allowed
from clern.judge.rules import ItemKind, RuleItem, parse_rule_item
from clern.tasks.fields import (
    Block,
    CIdentifier,
    ConceptTag,
    HeaderName,
    Line,
    Slug,
    TypeName,
    Url,
)
from clern.tasks.models import Task, TaskLimits


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _introducible(item: str) -> str:
    kind = parse_rule_item(item).kind
    if kind not in GATEABLE_KINDS:
        target = {ItemKind.INCLUDE: "headers", ItemKind.TYPE: "types"}.get(kind, "functions")
        raise ValueError(f"{item!r} does not belong in constructs; list it in introduces.{target}")
    return item


IntroducedItem = Annotated[RuleItem, AfterValidator(_introducible)]
"""A construct, a group, `recursion` or `user_function`."""


class Introduces(_Model):
    """What a lesson teaches. Tasks of this lesson and later ones may use it."""

    concepts: list[ConceptTag] = Field(default_factory=list)
    """Free-form tags; tasks list the concepts they practise."""
    constructs: list[IntroducedItem] = Field(default_factory=list)
    headers: list[HeaderName] = Field(default_factory=list)
    functions: list[CIdentifier] = Field(default_factory=list)
    """Library functions."""
    types: list[TypeName] = Field(default_factory=list)
    """Built-in types (`double`, `long_long`, `unsigned`) and typedefs of headers
    (`size_t`). `int` and `void` need no introduction."""

    @model_validator(mode="after")
    def _no_duplicates(self) -> Self:
        for name in ("concepts", "constructs", "headers", "functions", "types"):
            values: list[str] = getattr(self, name)
            duplicates = sorted({value for value in values if values.count(value) > 1})
            if duplicates:
                raise ValueError(f"{name} lists {', '.join(map(repr, duplicates))} twice")
        return self

    def allowed(self) -> Allowed:
        return Allowed.build(self.constructs, self.headers, self.functions, self.types)


class Lesson(_Model):
    id: Slug
    """Defaults to the directory name without its numeric prefix."""
    title: Line
    summary: Block | None = None
    source_url: Url | None = None
    introduces: Introduces = Field(default_factory=Introduces)
    tasks: list[Task] = Field(default_factory=list)
    """*(loaded)* From `tasks/`, ordered by directory name."""
    source_dir: Path | None = None
    """*(loaded)* The lesson directory."""


class Course(_Model):
    id: Slug
    """Defaults to the directory name."""
    title: Line
    description: Block | None = None
    std: Literal["c89", "c99", "c11", "c17"] = "c99"
    limits: TaskLimits | None = None
    """Defaults for the tasks' `limits`, field by field."""
    checker: CheckerSpec | None = None
    """Default checker of code and predict tasks."""
    lessons: list[Lesson] = Field(default_factory=list)
    """*(loaded)* From `lessons/`, ordered by directory name."""
    source_dir: Path | None = None
    """*(loaded)* The course directory."""

    @property
    def std_flag(self) -> str:
        return f"-std={self.std}"

    def lesson(self, lesson_id: str) -> Lesson:
        for lesson in self.lessons:
            if lesson.id == lesson_id:
                return lesson
        raise KeyError(lesson_id)

    def tasks(self) -> Iterator[tuple[Lesson, Task]]:
        """Every task with its lesson, in course order."""
        for lesson in self.lessons:
            for task in lesson.tasks:
                yield lesson, task

    def allowed_for(self, lesson_id: str) -> Allowed:
        """The union of `introduces` of this lesson and every earlier one."""
        allowed = Allowed()
        for lesson in self.lessons:
            allowed |= lesson.introduces.allowed()
            if lesson.id == lesson_id:
                return allowed
        raise KeyError(lesson_id)

    def concepts_for(self, lesson_id: str) -> frozenset[str]:
        """Concepts introduced by this lesson and every earlier one."""
        concepts: set[str] = set()
        for lesson in self.lessons:
            concepts.update(lesson.introduces.concepts)
            if lesson.id == lesson_id:
                return frozenset(concepts)
        raise KeyError(lesson_id)
