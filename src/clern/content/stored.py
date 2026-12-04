"""Reading imported content back: a `TaskVersion` row as the task model and its reference.

Strict on purpose: a row that no longer loads (the models changed in an incompatible way,
or the row was edited by hand) is an error that names the task, never a silent skip.
"""

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from clern.db import models as db
from clern.judge.result import PredictReference, ReferenceData
from clern.tasks.course import Course
from clern.tasks.models import CodeTaskBase, PredictTask, Task

_TASK: TypeAdapter[Task] = TypeAdapter(Task)

ERRORS_SHOWN = 5
"""Validation errors quoted in a `StoredTaskError`."""


class StoredTaskError(Exception):
    """A stored task version does not load back into the models."""

    def __init__(self, row: db.TaskVersion, message: str) -> None:
        spec = row.spec if isinstance(row.spec, dict) else {}
        slug = spec.get("id")
        self.task_id: int = row.task_id
        self.version: int = row.version
        self.slug: str | None = slug if isinstance(slug, str) else None
        name = f"task {self.slug!r} (id {self.task_id})" if self.slug else f"task {self.task_id}"
        super().__init__(f"{name}, version {self.version}: {message}")


@dataclass(frozen=True)
class StoredTask:
    task: Task
    """The task model; `source_dir` is None."""
    reference: ReferenceData | PredictReference | None
    """`ReferenceData` for code tasks, `PredictReference` for `predict`, None otherwise."""


def load_task_version(row: db.TaskVersion) -> StoredTask:
    """The task and reference data stored in `row`; raise `StoredTaskError` if they do not
    validate or do not fit together."""
    try:
        task = _TASK.validate_json(_json(row.spec))
    except ValidationError as error:
        raise StoredTaskError(row, "stored spec does not validate: " + _summary(error)) from error

    reference: ReferenceData | PredictReference | None = None
    if isinstance(task, CodeTaskBase):
        reference = _reference(row, ReferenceData, task.type)
        if len(reference.expected) != len(task.tests):
            raise StoredTaskError(
                row,
                f"stored reference has {len(reference.expected)} expected outputs"
                f" for {len(task.tests)} tests",
            )
    elif isinstance(task, PredictTask):
        reference = _reference(row, PredictReference, task.type)
    elif row.reference is not None:
        raise StoredTaskError(row, f"a {task.type!r} task has no reference data, but one is stored")
    return StoredTask(task, reference)


def course_for_judging(row: db.Course) -> Course:
    """The course model the judge needs for tasks of this course.

    It has no lessons, `limits` or `checker`: the course defaults are already folded into
    every stored task, and judging a submission only needs `std`.
    """
    try:
        return Course.model_validate(
            {"id": row.slug, "title": row.title, "description": row.description, "std": row.std}
        )
    except ValidationError as error:
        raise ValueError(f"course {row.slug!r} does not validate: {_summary(error)}") from error


def _reference[R: BaseModel](row: db.TaskVersion, model: type[R], task_type: str) -> R:
    if row.reference is None:
        raise StoredTaskError(row, f"a {task_type!r} task needs reference data, none is stored")
    try:
        return model.model_validate_json(_json(row.reference))
    except ValidationError as error:
        raise StoredTaskError(
            row, "stored reference does not validate: " + _summary(error)
        ) from error


def _json(value: Any) -> str:
    # Validated as JSON, not as Python objects: bytes are base64 strings in the JSON.
    return json.dumps(value)


def _summary(error: ValidationError) -> str:
    errors = error.errors(include_url=False)
    parts = [
        f"{'.'.join(str(part) for part in details['loc']) or '(root)'}: {details['msg']}"
        for details in errors[:ERRORS_SHOWN]
    ]
    if len(errors) > ERRORS_SHOWN:
        parts.append(f"and {len(errors) - ERRORS_SHOWN} more")
    return "; ".join(parts)
