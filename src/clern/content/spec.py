"""How a task is stored: its spec, its content hash, and text the database cannot hold.

The spec is the task model dumped as JSON without `source_dir` (a path on the importing
machine). Bytes (test inputs read from files) are base64, as everywhere in the platform,
so the spec loads back into the same model with `clern.content.stored.load_task_version`.

The content hash covers everything that decides how a task is checked:

- the spec, which already contains the course defaults the loader folded into the task
  (`limits`, `checker`) and the contents of every file of the task directory;
- for sandbox-backed tasks (code tasks and `predict`), the course's `std`, because it
  changes how the reference and every submission are compiled.

Deliberately not covered: the lesson's position and the `introduces` of the lessons. They
only decide whether the task is admissible (concept gating at validation time), not what
is stored or how a submission is judged; `--force` re-validates unchanged tasks after
such a change. The compiler and the sandbox image are not covered either; `--force` is
the way to refresh the reference data after they change.
"""

import hashlib
import json
from collections.abc import Iterator
from typing import Any, Final

from clern.tasks.course import Course
from clern.tasks.models import CodeTask, CodeTaskBase, PredictTask, Task

HASH_FORMAT: Final = 1
"""Version of the hashed payload. Bump it only on purpose: every task then gets a new
version on its next import."""

type Location = tuple[str | int, ...]


def sandbox_task(task: Task) -> CodeTask | PredictTask | None:
    """`task` when the judge must validate it in the sandbox, else None (pure questions)."""
    if isinstance(task, CodeTaskBase | PredictTask):
        return task
    return None


def task_spec(task: Task) -> dict[str, Any]:
    """The task as stored in `TaskVersion.spec`."""
    return task.model_dump(mode="json", exclude={"source_dir"})


def canonical_json(value: Any) -> bytes:
    """Deterministic JSON: sorted keys, no whitespace, ASCII only (so any `str`, even an
    unpaired surrogate, encodes)."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def content_hash(course: Course, task: Task) -> str:
    """SHA-256 (hex) of everything that defines `task` within `course` (see the module)."""
    payload: dict[str, Any] = {"format": HASH_FORMAT, "task": task_spec(task)}
    if sandbox_task(task) is not None:
        payload["std"] = course.std
    return hashlib.sha256(canonical_json(payload)).hexdigest()


# --------------------------------------------------------------------------------------
# Text PostgreSQL cannot store
# --------------------------------------------------------------------------------------


def unstorable_reason(text: str) -> str | None:
    """Why PostgreSQL cannot store `text` in a text or JSONB column, or None if it can.

    NUL is rejected by both column types; an unpaired surrogate is not valid Unicode and
    cannot be encoded as UTF-8. Such text is rejected rather than cleaned up: removing a
    character from a test input or a source would silently change what is judged.
    """
    if "\x00" in text:
        return "contains a NUL character, which the database cannot store"
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return "contains an unpaired surrogate, which is not valid Unicode"
    return None


def unstorable_strings(value: Any, location: Location = ()) -> Iterator[tuple[Location, str]]:
    """Every string in a JSON-like value that PostgreSQL cannot store: (where, why)."""
    if isinstance(value, str):
        if (reason := unstorable_reason(value)) is not None:
            yield location, reason
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and (reason := unstorable_reason(key)) is not None:
                yield (*location, key), f"key {reason}"
            yield from unstorable_strings(item, (*location, key))
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            yield from unstorable_strings(item, (*location, index))


def format_location(location: Location) -> str:
    """`("tests", 0, "stdin")` -> `tests[0].stdin`."""
    text = ""
    for part in location:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else part
    return text
