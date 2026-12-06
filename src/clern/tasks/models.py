"""Task models: one task directory, loaded.

Fields marked *(file)* are read from the task directory by the loader and must not be
written in `task.yaml`; every other field comes from `task.yaml`.

Code tasks (`program`, `function`, `fix`, `fill`, `parsons`) share one interface
(`CodeTaskBase`) so later stages never special-case the type:

- `reference_source`: the reference text of the user's part (always `solution.c`);
- `job_files(source)`: the files of a sandbox job for a given user source;
- `build_sources`: the translation units to compile;
- `analysis_file`: the file whose `SourceFacts` are checked against rules and gating;
- `starter`: what the editor shows first;
- `effective_rules()`: the task's rules plus implicit ones.

`predict` is not a code task but its program is built and run the same way, so it has
`reference_source`, `job_files`, `build_sources` and `analysis_file` too.
"""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, ClassVar, Literal, NamedTuple, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from clern.judge.checkers import CheckerSpec
from clern.judge.rules import Rules
from clern.tasks.fields import Block, CIdentifier, ConceptTag, Line, Slug, Str

SOLUTION_FILE = "solution.c"
"""Name of the user's part in every sandbox job."""
HARNESS_FILE = "harness.c"

SOURCE_LIMIT = 64 * 1024
"""Largest C source or Markdown file, in bytes."""
INPUT_LIMIT = 1024 * 1024
"""Largest test input, in bytes."""

STDIN_FILE_RE = re.compile(r"tests/([A-Za-z0-9][A-Za-z0-9_.-]*)")
WRONG_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.c")
BLANK_RE = re.compile(r"\{\{([0-9]+)\}\}")
BLANK_MARK = "/* ваш код */"
"""What the learner sees in place of a blank of a `fill` template: a C comment, so the
program in the editor still reads as C."""
_INCLUDE_SOLUTION_RE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*"solution\.c"', re.MULTILINE)
_MAIN_DEFINITION_RE = re.compile(r"\bint\s+main\s*\(")
_WHITESPACE_RE = re.compile(r"\s+")


class _Model(BaseModel):
    # Test inputs are raw bytes: base64 in JSON so that any input survives a round trip.
    model_config = ConfigDict(extra="forbid", ser_json_bytes="base64", val_json_bytes="base64")


class TaskFile(NamedTuple):
    """A type-specific file of a task directory, loaded into the field `field`."""

    field: str
    filename: str
    required: bool


def _source(value: str) -> str:
    if not value.strip():
        raise ValueError("file is empty")
    return value


SourceText = Annotated[Str, AfterValidator(_source)]
"""Contents of a C source file."""


def _wrong_name(value: str) -> str:
    if not WRONG_NAME_RE.fullmatch(value):
        raise ValueError(f"{value!r} is not a valid file name ending in .c")
    return value


WrongName = Annotated[Str, AfterValidator(_wrong_name)]


def _unique(values: Sequence[str], what: str) -> None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise ValueError(f"duplicate {what}: {value!r}")
        seen.add(value)


# --------------------------------------------------------------------------------------
# Common parts
# --------------------------------------------------------------------------------------


class TaskLimits(_Model):
    """Per-test limits for the measured build; the judge scales them for sanitizer builds."""

    cpu_time_ms: int = Field(default=1000, ge=1, le=10_000)
    memory_mb: int = Field(default=64, ge=1, le=256)


class TaskTest(_Model):
    """One test: input and arguments. The expected output is computed from the reference."""

    name: Line | None = None
    stdin: Str | None = None
    """Inline input."""
    stdin_file: Str | None = None
    """Input file inside the task directory, written as `tests/<name>`."""
    args: list[Str] = Field(default_factory=list)
    """Command-line arguments (argv[1:])."""
    visible: bool = False
    """Shown to the user with its expected output."""
    input: bytes = b""
    """*(loaded)* The bytes fed to stdin: `stdin` encoded as UTF-8 or the file's contents."""

    @field_validator("stdin_file")
    @classmethod
    def _stdin_file_path(cls, value: str | None) -> str | None:
        if value is not None and not STDIN_FILE_RE.fullmatch(value):
            raise ValueError(f"{value!r} must be a file directly in tests/, like 'tests/big.in'")
        return value

    @field_validator("args")
    @classmethod
    def _no_nul(cls, value: list[str]) -> list[str]:
        if any("\0" in arg for arg in value):
            raise ValueError("arguments must not contain NUL characters")
        return value

    @model_validator(mode="after")
    def _resolve_input(self) -> Self:
        if self.stdin is not None and self.stdin_file is not None:
            raise ValueError("give either stdin or stdin_file, not both")
        if self.stdin is not None:
            data = self.stdin.encode()
            if len(data) > INPUT_LIMIT:
                raise ValueError(f"stdin is larger than {INPUT_LIMIT} bytes; use stdin_file")
            self.input = data
        return self


class TaskBase(_Model):
    """Fields common to every task type."""

    FILES: ClassVar[tuple[TaskFile, ...]] = ()
    """Type-specific files besides `task.yaml` and `statement.md`."""

    id: Slug
    """Defaults to the directory name without its numeric prefix."""
    title: Line
    difficulty: int = Field(ge=1, le=5)
    concepts: list[ConceptTag] = Field(min_length=1)
    """Must be introduced by the task's lesson or an earlier one."""
    hints: list[Block] = Field(default_factory=list)
    """Revealed one at a time, in order."""
    explanation: Block | None = None
    """Markdown shown after the task is solved."""
    statement: Block
    """*(file)* `statement.md`."""
    source_dir: Path | None = None
    """*(loaded)* The task directory."""

    @field_validator("concepts", "hints")
    @classmethod
    def _no_duplicates(cls, value: list[str], info: ValidationInfo) -> list[str]:
        _unique(value, info.field_name or "entry")
        return value


# --------------------------------------------------------------------------------------
# Code tasks
# --------------------------------------------------------------------------------------


class CodeTaskBase(TaskBase):
    """A task the user solves by writing (or assembling) C code checked by tests."""

    tests: list[TaskTest] = Field(min_length=1)
    limits: TaskLimits = Field(default_factory=TaskLimits)
    """Missing fields are taken from the course's `limits`, then from the defaults."""
    checker: CheckerSpec = Field(default_factory=CheckerSpec)
    """Defaults to the course's `checker`, then to `lines`."""
    rules: Rules = Field(default_factory=Rules)
    wrong: dict[WrongName, SourceText] = Field(default_factory=dict)
    """*(file)* `wrong/*.c`: complete user parts that must fail the tests (name -> source)."""

    @field_validator("tests")
    @classmethod
    def _unique_test_names(cls, value: list[TaskTest]) -> list[TaskTest]:
        _unique([test.name for test in value if test.name is not None], "test name")
        return value

    @property
    def reference_source(self) -> str:
        """The reference text of the user's part, compiled as `solution.c`."""
        raise NotImplementedError

    @property
    def starter(self) -> str:
        """Initial editor contents; empty when the user starts from scratch."""
        return ""

    @property
    def build_sources(self) -> list[str]:
        return [SOLUTION_FILE]

    @property
    def analysis_file(self) -> str:
        return SOLUTION_FILE

    def job_files(self, source: str) -> dict[str, str]:
        """Files of a sandbox job in which `source` is the user's part."""
        return {SOLUTION_FILE: source}

    def reference_files(self) -> dict[str, str]:
        return self.job_files(self.reference_source)

    def effective_rules(self) -> Rules:
        return self.rules


class ProgramTask(CodeTaskBase):
    """The user writes a whole program, stdin -> stdout."""

    FILES: ClassVar[tuple[TaskFile, ...]] = (
        TaskFile("solution", "solution.c", required=True),
        TaskFile("template", "template.c", required=False),
    )

    type: Literal["program"] = "program"
    solution: SourceText
    """*(file)* `solution.c`: the reference program."""
    template: SourceText | None = None
    """*(file)* `template.c`: optional starter code."""

    @property
    def reference_source(self) -> str:
        return self.solution

    @property
    def starter(self) -> str:
        return self.template or ""


def _calls_or_declares(source: str, name: str) -> bool:
    return re.search(rf"\b{re.escape(name)}\s*\(", source) is not None


class FunctionTask(CodeTaskBase):
    """The user writes one or more functions; `main` lives in the hidden `harness.c`.

    `harness.c` declares the expected prototype, then pulls the user's code in with
    `#include "solution.c"`. `solution.c` is analysed on its own, so it must include
    the headers it uses itself.
    """

    FILES: ClassVar[tuple[TaskFile, ...]] = (
        TaskFile("solution", "solution.c", required=True),
        TaskFile("harness", "harness.c", required=True),
        TaskFile("template", "template.c", required=False),
    )

    type: Literal["function"] = "function"
    function: CIdentifier
    """The function the user must define."""
    solution: SourceText
    """*(file)* `solution.c`: the reference definition(s), without `main`."""
    harness: SourceText
    """*(file)* `harness.c`: `main` and the tests' driver."""
    template: SourceText | None = None
    """*(file)* `template.c`: optional starter code."""

    @field_validator("function")
    @classmethod
    def _not_main(cls, value: str) -> str:
        if value == "main":
            raise ValueError("the user's function cannot be main; use a program task")
        return value

    @field_validator("solution", "template")
    @classmethod
    def _defines_function(cls, value: str | None, info: ValidationInfo) -> str | None:
        name = info.data.get("function")
        if value is None or name is None:
            return value
        if not _calls_or_declares(value, name):
            raise ValueError(f"does not define the function {name!r}")
        if _MAIN_DEFINITION_RE.search(value):
            raise ValueError("must not define main; main belongs in harness.c")
        return value

    @field_validator("harness")
    @classmethod
    def _harness_shape(cls, value: str, info: ValidationInfo) -> str:
        includes = list(_INCLUDE_SOLUTION_RE.finditer(value))
        if len(includes) != 1:
            raise ValueError('must contain #include "solution.c" exactly once')
        name = info.data.get("function")
        if name is not None:
            prototype = re.search(rf"\b{re.escape(name)}\s*\(", value)
            if prototype is None or prototype.start() > includes[0].start():
                raise ValueError(f'must declare {name}() before #include "solution.c"')
        if not _MAIN_DEFINITION_RE.search(value):
            raise ValueError("must define int main(...)")
        return value

    @property
    def reference_source(self) -> str:
        return self.solution

    @property
    def starter(self) -> str:
        return self.template or ""

    @property
    def build_sources(self) -> list[str]:
        return [HARNESS_FILE]

    def job_files(self, source: str) -> dict[str, str]:
        return {SOLUTION_FILE: source, HARNESS_FILE: self.harness}

    def effective_rules(self) -> Rules:
        """The task's rules plus `require: function:<name>`."""
        required = f"function:{self.function}"
        if required in self.rules.require:
            return self.rules
        return Rules(
            forbid=self.rules.forbid,
            require=[*self.rules.require, required],
            max_count=self.rules.max_count,
        )


class FixTask(CodeTaskBase):
    """The user repairs a broken program."""

    FILES: ClassVar[tuple[TaskFile, ...]] = (
        TaskFile("solution", "solution.c", required=True),
        TaskFile("template", "template.c", required=True),
    )

    type: Literal["fix"] = "fix"
    solution: SourceText
    """*(file)* `solution.c`: the repaired program."""
    template: SourceText
    """*(file)* `template.c`: the broken program the user starts from."""

    @field_validator("template")
    @classmethod
    def _differs(cls, value: str, info: ValidationInfo) -> str:
        solution = info.data.get("solution")
        if solution is not None and _WHITESPACE_RE.sub(" ", value).strip() == (
            _WHITESPACE_RE.sub(" ", solution).strip()
        ):
            raise ValueError(
                "is the same as solution.c (up to whitespace); it must contain the bug"
            )
        return value

    @property
    def reference_source(self) -> str:
        return self.solution

    @property
    def starter(self) -> str:
        return self.template


def blank_problems(template: str, count: int) -> list[str]:
    """What is wrong with the blanks `{{1}}`..`{{count}}` of a fill template."""
    numbers = [match[1] for match in BLANK_RE.finditer(template)]
    if not numbers:
        return ["contains no blanks; mark them {{1}}, {{2}}, ..."]
    problems: list[str] = []
    seen: set[int] = set()
    for text in numbers:
        number = int(text)
        if text != str(number) or number < 1:
            problems.append(f"blank {{{{{text}}}}} must be numbered from 1 without leading zeros")
        elif number > count:
            problems.append(f"blank {{{{{number}}}}} has no filling: blanks has {count} entries")
        elif number in seen:
            problems.append(f"blank {{{{{number}}}}} is used more than once")
        seen.add(number)
    problems.extend(
        f"blank {{{{{number}}}}} is missing, but blanks has {count} entries"
        for number in range(1, count + 1)
        if number not in seen
    )
    return problems


class FillTask(CodeTaskBase):
    """The user completes an almost whole program: the author marks what is left out as
    the blanks `{{1}}`, `{{2}}`, ..., and the learner gets the program in the editor with
    `BLANK_MARK` in place of each and sends the whole of it back.

    The reference source is the template with `blanks` substituted. A template cannot
    contain `{{N}}` literally; write a nested initializer as `{ {1} }`.
    """

    FILES: ClassVar[tuple[TaskFile, ...]] = (TaskFile("template", "template.c", required=True),)

    type: Literal["fill"] = "fill"
    blanks: list[Line] = Field(min_length=1)
    """Reference fillings: `blanks[0]` fills `{{1}}`, and so on."""
    template: SourceText
    """*(file)* `template.c` with the blanks."""

    @field_validator("template")
    @classmethod
    def _blanks_match(cls, value: str, info: ValidationInfo) -> str:
        blanks = info.data.get("blanks")
        if blanks is not None and (problems := blank_problems(value, len(blanks))):
            raise ValueError("; ".join(problems))
        return value

    def fill(self, fillings: Sequence[str]) -> str:
        """The template with `fillings[i]` substituted for `{{i + 1}}`."""
        if len(fillings) != len(self.blanks):
            raise ValueError(f"expected {len(self.blanks)} fillings, got {len(fillings)}")
        return BLANK_RE.sub(lambda match: fillings[int(match[1]) - 1], self.template)

    @property
    def reference_source(self) -> str:
        return self.fill(self.blanks)

    @property
    def starter(self) -> str:
        return BLANK_RE.sub(BLANK_MARK, self.template)


class ParsonsTask(CodeTaskBase):
    """The user arranges shuffled lines into a program; checked by tests like a program.

    The blocks are the non-empty lines of `solution.c`, in their correct order.
    """

    FILES: ClassVar[tuple[TaskFile, ...]] = (TaskFile("solution", "solution.c", required=True),)

    type: Literal["parsons"] = "parsons"
    solution: SourceText
    """*(file)* `solution.c`: the correct program."""
    distractors: list[Line] = Field(default_factory=list)
    """Extra wrong lines mixed into the blocks."""

    @field_validator("solution")
    @classmethod
    def _enough_blocks(cls, value: str) -> str:
        if sum(1 for line in value.splitlines() if line.strip()) < 2:
            raise ValueError("needs at least two non-empty lines to arrange")
        return value

    @field_validator("distractors")
    @classmethod
    def _distinct_distractors(cls, value: list[str], info: ValidationInfo) -> list[str]:
        _unique([line.strip() for line in value], "distractor")
        solution = info.data.get("solution")
        if solution is not None:
            blocks = {line.strip() for line in solution.splitlines()}
            for line in value:
                if line.strip() in blocks:
                    raise ValueError(f"distractor {line!r} is also a line of solution.c")
        return value

    @property
    def blocks(self) -> list[str]:
        """The correct lines in order (trailing whitespace removed, indentation kept)."""
        return [line.rstrip() for line in self.solution.splitlines() if line.strip()]

    @staticmethod
    def assemble(lines: Sequence[str]) -> str:
        """The source for the lines the user arranged."""
        return "".join(f"{line}\n" for line in lines)

    @property
    def reference_source(self) -> str:
        return self.solution


# --------------------------------------------------------------------------------------
# Questions
# --------------------------------------------------------------------------------------


class PredictTask(TaskBase):
    """The user predicts what a program prints. The answer is computed by running `code.c`."""

    FILES: ClassVar[tuple[TaskFile, ...]] = (TaskFile("code", "code.c", required=True),)

    type: Literal["predict"] = "predict"
    code: SourceText
    """*(file)* `code.c`: a complete program shown to the user."""
    stdin: Str | None = None
    distractors: list[Block] = Field(default_factory=list)
    """Wrong outputs; when present the question is multiple-choice."""
    checker: CheckerSpec = Field(default_factory=CheckerSpec)
    """Compares the user's answer with the real output. Defaults to the course's, then `lines`."""

    @field_validator("stdin")
    @classmethod
    def _stdin_size(cls, value: str | None) -> str | None:
        if value is not None and len(value.encode()) > INPUT_LIMIT:
            raise ValueError(f"stdin is larger than {INPUT_LIMIT} bytes")
        return value

    @field_validator("distractors")
    @classmethod
    def _distinct(cls, value: list[str]) -> list[str]:
        _unique([text.strip() for text in value], "distractor")
        return value

    @property
    def multiple_choice(self) -> bool:
        return bool(self.distractors)

    @property
    def input(self) -> bytes:
        return (self.stdin or "").encode()

    @property
    def reference_source(self) -> str:
        return self.code

    @property
    def build_sources(self) -> list[str]:
        return [SOLUTION_FILE]

    @property
    def analysis_file(self) -> str:
        return SOLUTION_FILE

    def job_files(self, source: str) -> dict[str, str]:
        return {SOLUTION_FILE: source}

    def reference_files(self) -> dict[str, str]:
        return self.job_files(self.code)


class ChoiceOption(_Model):
    text: Block
    correct: bool = False
    explain: Block | None = None
    """Shown after answering, e.g. why this option is wrong."""


def _check_options(options: list[ChoiceOption], *, exactly_one: bool) -> None:
    _unique([option.text.strip() for option in options], "option")
    correct = sum(option.correct for option in options)
    if exactly_one and correct != 1:
        raise ValueError(f"exactly one option must be correct, found {correct}")
    if not exactly_one and correct < 1:
        raise ValueError("at least one option must be correct")


class ChoiceTask(TaskBase):
    """Single choice: exactly one option is correct."""

    type: Literal["choice"] = "choice"
    options: list[ChoiceOption] = Field(min_length=2)

    @field_validator("options")
    @classmethod
    def _one_correct(cls, value: list[ChoiceOption]) -> list[ChoiceOption]:
        _check_options(value, exactly_one=True)
        return value


class MultiTask(TaskBase):
    """Multiple choice: every correct option must be chosen, and no other."""

    type: Literal["multi"] = "multi"
    options: list[ChoiceOption] = Field(min_length=2)

    @field_validator("options")
    @classmethod
    def _some_correct(cls, value: list[ChoiceOption]) -> list[ChoiceOption]:
        _check_options(value, exactly_one=False)
        return value


class MatchPair(_Model):
    left: Block
    right: Block


class MatchTask(TaskBase):
    """Match every left item with its right item."""

    type: Literal["match"] = "match"
    pairs: list[MatchPair] = Field(min_length=2)
    extra_right: list[Block] = Field(default_factory=list)
    """Right items that match nothing."""

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        _unique([pair.left.strip() for pair in self.pairs], "left item")
        _unique(
            [pair.right.strip() for pair in self.pairs] + [r.strip() for r in self.extra_right],
            "right item",
        )
        return self


def normalize_answer(text: str, *, case_sensitive: bool) -> str:
    """Trim, collapse inner whitespace and (unless case-sensitive) fold case."""
    collapsed = " ".join(text.split())
    return collapsed if case_sensitive else collapsed.casefold()


class ShortTask(TaskBase):
    """A short free-text answer compared after trimming and collapsing whitespace."""

    type: Literal["short"] = "short"
    accept: list[Line] = Field(min_length=1)
    """Every accepted answer."""
    case_sensitive: bool = False

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        _unique(
            [normalize_answer(text, case_sensitive=self.case_sensitive) for text in self.accept],
            "accepted answer",
        )
        return self

    def is_correct(self, answer: str) -> bool:
        given = normalize_answer(answer, case_sensitive=self.case_sensitive)
        return any(
            given == normalize_answer(text, case_sensitive=self.case_sensitive)
            for text in self.accept
        )


# --------------------------------------------------------------------------------------
# Unions
# --------------------------------------------------------------------------------------

CodeTask = ProgramTask | FunctionTask | FixTask | FillTask | ParsonsTask
QuestionTask = PredictTask | ChoiceTask | MultiTask | MatchTask | ShortTask

Task = Annotated[CodeTask | QuestionTask, Field(discriminator="type")]
"""Any task, discriminated by `type`."""

TASK_MODELS: Mapping[str, type[TaskBase]] = MappingProxyType(
    {
        "program": ProgramTask,
        "function": FunctionTask,
        "fix": FixTask,
        "fill": FillTask,
        "parsons": ParsonsTask,
        "predict": PredictTask,
        "choice": ChoiceTask,
        "multi": MultiTask,
        "match": MatchTask,
        "short": ShortTask,
    }
)
"""Task type -> model."""

FILE_FIELDS: frozenset[str] = frozenset(
    {"statement", "wrong"} | {spec.field for model in TASK_MODELS.values() for spec in model.FILES}
)
"""Fields filled from files; writing them in task.yaml is an error."""
