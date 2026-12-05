"""Loading a course from disk, reporting every problem at once.

Layout (lessons and tasks are ordered by their numeric directory prefix)::

    <course-dir>/
      course.yaml
      (sources/: the author's private material, not read)
      lessons/
        01-<lesson-id>/
          lesson.yaml
          (notes.md: the author's private notes, not read)
          tasks/
            01-<task-id>/
              task.yaml
              statement.md
              (type-specific files, tests/, wrong/)

`load_course` raises one `ContentError` with every problem found; each problem names
the offending file and, for YAML, the key and line.
"""

import difflib
import os
import re
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Union, cast, get_args, get_origin

from pydantic import BaseModel, ValidationError
from pydantic_core import ErrorDetails

from clern.judge.gating import Allowed
from clern.judge.rules import is_valid_rule_item
from clern.tasks.course import Course, Introduces, Lesson
from clern.tasks.errors import ContentError, ContentProblem
from clern.tasks.fields import CONCEPT_RE
from clern.tasks.models import (
    FILE_FIELDS,
    INPUT_LIMIT,
    SOURCE_LIMIT,
    STDIN_FILE_RE,
    TASK_MODELS,
    WRONG_NAME_RE,
    CodeTaskBase,
    FunctionTask,
    PredictTask,
    Task,
    TaskBase,
)
from clern.tasks.yamlfile import find_line, parse_yaml

COURSE_FILE = "course.yaml"
LESSON_FILE = "lesson.yaml"
TASK_FILE = "task.yaml"
STATEMENT_FILE = "statement.md"
LESSONS_DIR = "lessons"
TASKS_DIR = "tasks"
TESTS_DIR = "tests"
WRONG_DIR = "wrong"
SOURCES_DIR = "sources"
"""The author's private material in a course directory (lecture subtitles); never read."""
NOTES_FILE = "notes.md"
"""The author's private notes in a lesson directory; never read."""

YAML_LIMIT = INPUT_LIMIT
"""YAML files may carry inline test input, so they get the input limit."""

DIR_NAME_RE = re.compile(r"([0-9]+)-([a-z0-9]+(?:[-_][a-z0-9]+)*)")

_LOADED_FIELDS = frozenset({"source_dir", "input"})
_ALL_TASK_KEYS = frozenset(
    name for model in TASK_MODELS.values() for name in model.model_fields
) - (FILE_FIELDS | _LOADED_FIELDS)

Location = tuple[str | int, ...]


def load_course(path: str | os.PathLike[str]) -> Course:
    """Load and validate the course in directory `path`; raise `ContentError` on problems."""
    loader = _Loader()
    course = loader.course(Path(path))
    if loader.problems or course is None:
        raise ContentError(loader.problems)
    return course


@dataclass(frozen=True)
class _Context:
    """What the lessons up to the current one introduced; None when an earlier
    lesson.yaml is broken and it cannot be known."""

    concepts: frozenset[str] | None = frozenset()
    allowed: Allowed | None = field(default_factory=Allowed)

    def extend(self, introduces: Introduces | None) -> "_Context":
        if introduces is None or self.concepts is None or self.allowed is None:
            return _Context(None, None)
        return _Context(
            self.concepts | frozenset(introduces.concepts), self.allowed | introduces.allowed()
        )


@dataclass
class _Yaml:
    path: Path
    data: dict[str, Any]
    root: Any


class _Loader:
    def __init__(self) -> None:
        self.problems: list[ContentProblem] = []

    def report(
        self, path: Path, message: str, key: str | None = None, line: int | None = None
    ) -> None:
        self.problems.append(ContentProblem(path, message, key or None, line))

    def report_at(self, document: _Yaml, location: Location, message: str) -> None:
        """Report a problem at a key path inside a YAML document."""
        self.report(
            document.path,
            message,
            _format_location(location),
            find_line(document.root, location),
        )

    # ----------------------------------------------------------------------------------
    # Course, lessons, tasks
    # ----------------------------------------------------------------------------------

    def course(self, root: Path) -> Course | None:
        if not root.is_dir():
            self.report(root, "course directory does not exist")
            return None
        entries = _without_private(self.entries(root), SOURCES_DIR, Path.is_dir)
        self.unexpected(entries, {COURSE_FILE, LESSONS_DIR}, "a course directory")

        course: Course | None = None
        document = self.yaml_file(root / COURSE_FILE, entries)
        if document is not None:
            self.drop_reserved(document, {"lessons", "source_dir"})
            document.data.setdefault("id", root.name)
            document.data["source_dir"] = root
            course = self.validate(Course, document)

        lessons: list[Lesson] = []
        lessons_dir = root / LESSONS_DIR
        if self.require_dir(lessons_dir, entries):
            context = _Context()
            ids: dict[str, Path] = {}
            dirs = self.ordered_dirs(lessons_dir, "lesson")
            if not dirs:
                self.report(lessons_dir, "the course has no lessons")
            for lesson_dir, default_id in dirs:
                lesson, context = self.lesson(lesson_dir, default_id, context, course)
                if lesson is None:
                    continue
                if lesson.id in ids:
                    self.report_duplicate(lesson_dir / LESSON_FILE, "lesson", lesson.id, ids)
                ids.setdefault(lesson.id, lesson_dir)
                lessons.append(lesson)

        if course is None:
            return None
        return course.model_copy(update={"lessons": lessons})

    def lesson(
        self, lesson_dir: Path, default_id: str, context: _Context, course: Course | None
    ) -> tuple[Lesson | None, _Context]:
        entries = _without_private(self.entries(lesson_dir), NOTES_FILE, Path.is_file)
        self.unexpected(entries, {LESSON_FILE, TASKS_DIR}, "a lesson directory")

        lesson: Lesson | None = None
        introduces: Introduces | None = None
        document = self.yaml_file(lesson_dir / LESSON_FILE, entries)
        if document is not None:
            self.drop_reserved(document, {"tasks", "source_dir"})
            document.data.setdefault("id", default_id)
            document.data["source_dir"] = lesson_dir
            lesson = self.validate(Lesson, document)
            if lesson is not None:
                introduces = lesson.introduces
            else:
                introduces = self.quietly(Introduces, document.data.get("introduces", {}))
        context = context.extend(introduces)

        tasks: list[Task] = []
        tasks_dir = lesson_dir / TASKS_DIR
        if self.require_dir(tasks_dir, entries):
            ids: dict[str, Path] = {}
            dirs = self.ordered_dirs(tasks_dir, "task")
            if not dirs and not self.entries(tasks_dir):
                self.report(tasks_dir, "the lesson has no tasks")
            for task_dir, task_id in dirs:
                task = self.task(task_dir, task_id, context, course)
                if task is None:
                    continue
                if task.id in ids:
                    self.report_duplicate(task_dir / TASK_FILE, "task", task.id, ids)
                ids.setdefault(task.id, task_dir)
                tasks.append(task)

        if lesson is None:
            return None, context
        return lesson.model_copy(update={"tasks": tasks}), context

    def task(
        self, task_dir: Path, default_id: str, context: _Context, course: Course | None
    ) -> Task | None:
        entries = self.entries(task_dir)
        document = self.yaml_file(task_dir / TASK_FILE, entries)
        if document is None:
            return None
        data = document.data
        model = self.task_model(document)
        if model is None:
            return None
        self.drop_reserved(document, FILE_FIELDS | {"source_dir"})
        data.setdefault("id", default_id)
        data["source_dir"] = task_dir

        files: dict[Location, Path] = {}
        missing: set[str] = set()
        allowed_names = {TASK_FILE, STATEMENT_FILE}
        self.file_field(data, "statement", task_dir / STATEMENT_FILE, True, files, missing)
        for spec in model.FILES:
            allowed_names.add(spec.filename)
            self.file_field(
                data, spec.field, task_dir / spec.filename, spec.required, files, missing
            )

        is_code = issubclass(model, CodeTaskBase)
        if is_code:
            allowed_names |= {TESTS_DIR, WRONG_DIR}
            self.test_inputs(document, task_dir, entries.get(TESTS_DIR))
            self.wrong_solutions(data, entries.get(WRONG_DIR), files)
        if course is not None and (is_code or model is PredictTask):
            self.course_defaults(data, course, with_limits=is_code)

        expected = ", ".join(
            sorted(name + "/" if name in (TESTS_DIR, WRONG_DIR) else name for name in allowed_names)
        )
        for name, path in entries.items():
            if name not in allowed_names:
                kind = "directory" if path.is_dir() else "file"
                self.report(
                    path,
                    f"unexpected {kind}; a {data['type']!r} task directory may contain: {expected}",
                )

        task = self.validate(model, document, files, missing)
        self.check_context(document, model, context)
        # Every model in TASK_MODELS is a member of the Task union.
        return cast("Task | None", task)

    def task_model(self, document: _Yaml) -> type[TaskBase] | None:
        raw = document.data.get("type")
        model = TASK_MODELS.get(raw) if isinstance(raw, str) else None
        if model is None:
            message = (
                "missing required key"
                if "type" not in document.data
                else f"unknown task type {raw!r}; expected one of: " + ", ".join(TASK_MODELS)
            )
            self.report_at(document, ("type",), message)
        return model

    # ----------------------------------------------------------------------------------
    # Files
    # ----------------------------------------------------------------------------------

    def entries(self, directory: Path) -> dict[str, Path]:
        """Visible directory entries by name; hidden ones (`.DS_Store`) are ignored."""
        try:
            children = sorted(directory.iterdir())
        except OSError as error:
            self.report(directory, f"cannot list directory: {error.strerror}")
            return {}
        return {child.name: child for child in children if not child.name.startswith(".")}

    def unexpected(self, entries: Mapping[str, Path], allowed: set[str], where: str) -> None:
        for name, path in entries.items():
            if name not in allowed:
                kind = "directory" if path.is_dir() else "file"
                self.report(
                    path,
                    f"unexpected {kind}; {where} may contain only: {', '.join(sorted(allowed))}",
                )

    def require_dir(self, path: Path, entries: Mapping[str, Path]) -> bool:
        if path.name not in entries:
            self.report(path, "missing directory")
            return False
        if not path.is_dir():
            self.report(path, "expected a directory")
            return False
        return True

    def ordered_dirs(self, parent: Path, what: str) -> list[tuple[Path, str]]:
        """Child directories ordered by numeric prefix, with their default ids."""
        found: list[tuple[int, str, Path, str]] = []
        numbers: dict[int, str] = {}
        for name, path in self.entries(parent).items():
            if not path.is_dir():
                self.report(
                    path, f"unexpected file; {parent.name}/ may contain only {what} directories"
                )
                continue
            match = DIR_NAME_RE.fullmatch(name)
            if match is None:
                self.report(
                    path,
                    f"{what} directory name must look like '01-some-id': a number, '-', then"
                    " lowercase letters and digits joined by '-' or '_'",
                )
                continue
            number = int(match[1])
            if number in numbers:
                self.report(path, f"order number {match[1]} is also used by {numbers[number]}/")
            numbers.setdefault(number, name)
            found.append((number, name, path, match[2]))
        found.sort()
        return [(path, default_id) for _, _, path, default_id in found]

    def read_bytes(self, path: Path, limit: int) -> bytes | None:
        try:
            size = path.stat().st_size
            if size > limit:
                self.report(path, f"file is too large: {size} bytes, the limit is {limit}")
                return None
            return path.read_bytes()
        except OSError as error:
            self.report(path, f"cannot read file: {error.strerror}")
            return None

    def read_text(self, path: Path, limit: int) -> str | None:
        data = self.read_bytes(path, limit)
        if data is None:
            return None
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as error:
            self.report(path, f"file is not valid UTF-8 (byte {error.start})")
            return None
        return text.removeprefix("﻿").replace("\r\n", "\n")

    def yaml_file(self, path: Path, entries: Mapping[str, Path]) -> _Yaml | None:
        if path.name not in entries:
            self.report(path, "missing file")
            return None
        if not path.is_file():
            self.report(path, "expected a file")
            return None
        text = self.read_text(path, YAML_LIMIT)
        if text is None:
            return None
        document, issues = parse_yaml(text)
        for issue in issues:
            self.report(path, issue.message, line=issue.line)
        if document is None:
            return None
        if not isinstance(document.data, dict):
            found = "an empty file" if document.data is None else type(document.data).__name__
            self.report(path, f"expected a mapping of keys at the top level, found {found}")
            return None
        return _Yaml(path, document.data, document.root)

    def file_field(
        self,
        data: dict[str, Any],
        field: str,
        path: Path,
        required: bool,
        files: dict[Location, Path],
        missing: set[str],
    ) -> None:
        files[(field,)] = path
        if not path.exists():
            if required:
                self.report(path, "missing file")
                missing.add(field)
            return
        if not path.is_file():
            self.report(path, "expected a file")
            missing.add(field)
            return
        text = self.read_text(path, SOURCE_LIMIT)
        if text is None:
            missing.add(field)
            return
        data[field] = text

    def test_inputs(self, document: _Yaml, task_dir: Path, tests_dir: Path | None) -> None:
        referenced: set[str] = set()
        tests = document.data.get("tests")
        for index, test in enumerate(tests if isinstance(tests, list) else []):
            if not isinstance(test, dict):
                continue
            if "input" in test:
                self.report_at(
                    document, ("tests", index, "input"), "unknown key; use stdin or stdin_file"
                )
                del test["input"]
            stdin_file = test.get("stdin_file")
            if not isinstance(stdin_file, str) or not (
                match := STDIN_FILE_RE.fullmatch(stdin_file)
            ):
                continue  # missing, or a malformed path the model reports
            referenced.add(match[1])
            path = task_dir / stdin_file
            if not path.is_file():
                self.report_at(
                    document,
                    ("tests", index, "stdin_file"),
                    f"file {stdin_file!r} does not exist",
                )
                continue
            content = self.read_bytes(path, INPUT_LIMIT)
            if content is not None:
                test["input"] = content

        if tests_dir is None:
            return
        if not tests_dir.is_dir():
            self.report(tests_dir, "expected a directory of test inputs")
            return
        for name, path in self.entries(tests_dir).items():
            if name not in referenced:
                self.report(path, "unexpected file: no test refers to it with stdin_file")

    def wrong_solutions(
        self, data: dict[str, Any], wrong_dir: Path | None, files: dict[Location, Path]
    ) -> None:
        if wrong_dir is None:
            return
        if not wrong_dir.is_dir():
            self.report(wrong_dir, "expected a directory of wrong solutions (*.c)")
            return
        sources: dict[str, str] = {}
        for name, path in self.entries(wrong_dir).items():
            if not path.is_file() or not WRONG_NAME_RE.fullmatch(name):
                self.report(path, "unexpected entry: wrong/ may contain only .c files")
                continue
            files[("wrong", name)] = path
            text = self.read_text(path, SOURCE_LIMIT)
            if text is not None:
                sources[name] = text
        data["wrong"] = sources

    # ----------------------------------------------------------------------------------
    # Validation
    # ----------------------------------------------------------------------------------

    def drop_reserved(self, document: _Yaml, reserved: set[str] | frozenset[str]) -> None:
        for key in sorted(reserved & document.data.keys()):
            hint = " (its content comes from a file)" if key in FILE_FIELDS else ""
            self.report_at(document, (key,), f"unknown key{hint}")
            del document.data[key]

    def course_defaults(self, data: dict[str, Any], course: Course, *, with_limits: bool) -> None:
        if "checker" not in data and course.checker is not None:
            data["checker"] = course.checker
        if with_limits and course.limits is not None:
            defaults = course.limits.model_dump(exclude_unset=True)
            if "limits" not in data:
                data["limits"] = defaults
            elif isinstance(data["limits"], dict):
                data["limits"] = {**defaults, **data["limits"]}

    def validate[M: BaseModel](
        self,
        model: type[M],
        document: _Yaml,
        files: Mapping[Location, Path] | None = None,
        missing: set[str] | None = None,
    ) -> M | None:
        try:
            return model.model_validate(document.data)
        except ValidationError as error:
            for details in error.errors(include_url=False):
                self.report_validation(model, document, details, files or {}, missing or set())
            return None

    def report_validation(
        self,
        model: type[BaseModel],
        document: _Yaml,
        details: ErrorDetails,
        files: Mapping[Location, Path],
        missing: set[str],
    ) -> None:
        location: Location = tuple(details["loc"])
        if details["type"] == "missing" and len(location) == 1 and location[0] in missing:
            return  # already reported as a missing or unreadable file
        message = _message(model, document.data, details, location)
        for length in range(len(location), 0, -1):
            path = files.get(location[:length])
            if path is not None:
                self.report(path, message, _format_location(location[length:]))
                return
        self.report(
            document.path,
            message,
            _format_location(location),
            find_line(document.root, location),
        )

    @staticmethod
    def quietly[M: BaseModel](model: type[M], data: Any) -> M | None:
        try:
            return model.model_validate(data)
        except ValidationError:
            return None

    def report_duplicate(self, path: Path, what: str, item_id: str, ids: dict[str, Path]) -> None:
        self.report(
            path, f"duplicate {what} id {item_id!r}, also used by {ids[item_id].name}/", "id"
        )

    def check_context(self, document: _Yaml, model: type[TaskBase], context: _Context) -> None:
        """Concepts and required rule items must be introduced by now."""
        data = document.data
        if context.concepts is not None:
            concepts = data.get("concepts")
            for index, concept in enumerate(concepts if isinstance(concepts, list) else []):
                if not isinstance(concept, str) or concept in context.concepts:
                    continue
                if concept != concept.lower() or not CONCEPT_RE.fullmatch(concept):
                    continue  # malformed; the model reports it
                message = f"concept {concept!r} is not introduced by this lesson or an earlier one"
                close = difflib.get_close_matches(concept, sorted(context.concepts), n=3)
                if close:
                    message += "; did you mean " + " or ".join(map(repr, close)) + "?"
                self.report_at(document, ("concepts", index), message)
        if context.allowed is None or not issubclass(model, CodeTaskBase):
            return
        rules = data.get("rules")
        require = rules.get("require") if isinstance(rules, dict) else None
        for index, item in enumerate(require if isinstance(require, list) else []):
            if (
                isinstance(item, str)
                and is_valid_rule_item(item)
                and not context.allowed.allows_requirement(item)
            ):
                self.report_at(
                    document,
                    ("rules", "require", index),
                    f"requires {item!r}, which is not introduced by this lesson or an earlier one",
                )
        if model is FunctionTask and "user_function" not in context.allowed.items:
            self.report_at(
                document,
                ("type",),
                "a function task needs 'user_function' introduced by this lesson or an earlier one",
            )


def _without_private(
    entries: Mapping[str, Path], name: str, is_kind: Callable[[Path], bool]
) -> dict[str, Path]:
    """`entries` without the author's private entry `name`, when it is of the right kind."""
    path = entries.get(name)
    if path is None or not is_kind(path):
        return dict(entries)
    return {key: value for key, value in entries.items() if key != name}


# --------------------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------------------


def _format_location(location: Sequence[str | int]) -> str:
    text = ""
    for part in location:
        if isinstance(part, int):
            text += f"[{part}]"
        elif part != "[key]":
            text += f".{part}" if text else part
    return text


def _message(
    model: type[BaseModel], data: Mapping[str, Any], details: ErrorDetails, location: Location
) -> str:
    kind = details["type"]
    if kind == "missing":
        return "missing required key"
    if kind == "extra_forbidden" and location:
        key = str(location[-1])
        known = _fields_at(model, location[:-1])
        close = difflib.get_close_matches(key, known, n=2, cutoff=0.6) if known else []
        if close:
            return "unknown key; did you mean " + " or ".join(map(repr, close)) + "?"
        if len(location) == 1 and key in _ALL_TASK_KEYS and issubclass(model, TaskBase):
            return f"unknown key: it is not used by {data.get('type')!r} tasks"
        return "unknown key"
    message = details["msg"]
    for prefix in ("Value error, ", "Assertion failed, "):
        message = message.removeprefix(prefix)
    return message


def _unwrap(annotation: Any) -> Any:
    while True:
        origin = get_origin(annotation)
        if origin is Annotated:
            annotation = get_args(annotation)[0]
        elif origin is Union or origin is types.UnionType:
            options = [arg for arg in get_args(annotation) if arg is not type(None)]
            if len(options) != 1:
                return annotation
            annotation = options[0]
        else:
            return annotation


def _fields_at(model: type[BaseModel], location: Location) -> list[str]:
    """Field names of the model reached by following `location` from `model`."""
    current: Any = model
    for part in location:
        current = _unwrap(current)
        if isinstance(part, int):
            if get_origin(current) is not list:
                return []
            current = get_args(current)[0]
        elif isinstance(current, type) and issubclass(current, BaseModel):
            field = current.model_fields.get(part)
            if field is None:
                return []
            current = field.annotation
        elif get_origin(current) is dict:
            current = get_args(current)[1]
        else:
            return []
    current = _unwrap(current)
    if isinstance(current, type) and issubclass(current, BaseModel):
        return [name for name in current.model_fields if name not in FILE_FIELDS | _LOADED_FIELDS]
    return []
