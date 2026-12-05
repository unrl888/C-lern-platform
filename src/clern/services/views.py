"""What the user may see of a task: `TaskView`, built from a stored task version and its state.

This is a security boundary inside the application. A view never contains anything that
gives an answer away: no reference solution, no `wrong/` files, no harness, no hidden test
(neither input nor expected output), no `correct` flag, no option explanation, no accepted
answer, no fillings of blanks, no `predict` output as such, no hint that has not been
revealed and no explanation before the task is solved. Views are built field by field from
an allow-list, never by dumping a task model and deleting the secrets.

Items the user picks or arranges carry ids that the client sends back:

- `choice`, `multi`: options shuffled; the id is the index in the authored list.
- `match`: left items in the authored order, id = index; right items (partners and
  `extra_right`) shuffled, id = index in the list sorted by text
  (`clern.judge.questions.match_right_items`).
- `parsons`: the lines of the solution and the distractors, shuffled, without indentation
  (a distractor has none, so indentation would single it out); id = index in the list
  sorted by the shown text (`parsons_blocks`).
- `predict` with distractors: the real output and the distractors, shuffled, each laid out
  the same way (`clern.judge.questions.display_output`); id = index in the list sorted
  by text (`clern.judge.questions.predict_choices`).

Ids do not change when the order on screen does. Those made from a sorted list depend
only on texts the user sees, so they reveal nothing. The id of an option says where the
author put it, which tells nothing as long as authors do not always put the right one
first; what the user sees is the shuffled order.

The order is shuffled with a seed made of the task version and
the number of attempts so far: stable across page reloads, different after an attempt. A
shuffle that would show the solution order is redone.

The user's own rating of the task (`RatingView`) is built the same way, field by field
from its row: what the user said, and the number of the task version they said it about.
"""

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from clern.content.stored import StoredTask
from clern.db import models as db
from clern.judge.checkers import CheckerSpec
from clern.judge.questions import match_right_items, predict_choices
from clern.judge.result import PredictReference, ReferenceData
from clern.judge.rules import Rules
from clern.services.state import TaskStatus, can_rate, task_status
from clern.tasks.models import (
    ChoiceTask,
    CodeTaskBase,
    FillTask,
    FunctionTask,
    MatchTask,
    MultiTask,
    ParsonsTask,
    PredictTask,
    TaskLimits,
)

SHUFFLE_TRIES = 20
"""Reshuffles allowed when a shuffle would show the solution order."""
TEXT_LIMIT = 64 * 1024
"""Visible test inputs and outputs are cut to this many characters."""

type FeltDifficulty = Literal["easy", "normal", "hard"]
"""How hard a task felt: легко, нормально, сложно (`clern.db.models.RATING_DIFFICULTIES`)."""
type FeltUsefulness = Literal["low", "normal", "high"]
"""How useful a task felt: мало пользы, нормально, полезно
(`clern.db.models.RATING_USEFULNESS`)."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------------------
# View models
# --------------------------------------------------------------------------------------


class Item(_Model):
    id: int
    text: str


class VisibleTest(_Model):
    index: int
    """Position in the task's tests, as in submission results."""
    name: str | None
    input: str
    input_truncated: bool
    args: list[str]
    expected: str
    """The expected output, computed from the reference solution."""
    expected_truncated: bool


class CodeSection(_Model):
    """Every code task (`program`, `function`, `fix`, `fill`, `parsons`)."""

    starter: str
    """Initial editor contents."""
    function: str | None
    """The function to write, for `function` tasks."""
    tests: list[VisibleTest]
    hidden_tests: int
    rules: Rules
    """The restrictions in force, implicit ones included."""
    limits: TaskLimits
    checker: CheckerSpec


class FillSection(_Model):
    template: str
    """The program with blanks written `{{1}}`, `{{2}}`, ..."""
    blanks: list[int]
    """The blank numbers, in order; a submission sends one filling per blank."""


class ParsonsSection(_Model):
    blocks: list[Item]
    """Lines to arrange, shuffled; some may be distractors. A submission sends the ids of
    the chosen lines in order, each at most once."""


class PredictSection(_Model):
    code: str
    stdin: str | None
    checker: CheckerSpec
    choices: list[Item] | None
    """Shuffled candidate outputs when the question is multiple-choice, else None."""


class MatchSection(_Model):
    left: list[Item]
    right: list[Item]
    """Shuffled; more than `left` when some match nothing."""


class Progress(_Model):
    status: TaskStatus
    attempts: int
    first_opened_at: datetime | None
    last_opened_at: datetime | None
    solved_at: datetime | None
    solved_attempt: int | None
    solution_viewed_at: datetime | None
    best_submission_id: int | None


class RatingView(_Model):
    """How the task felt to the user, as they last said it. Either answer may be missing."""

    task_id: int
    difficulty: FeltDifficulty | None
    usefulness: FeltUsefulness | None
    comment: str | None
    version: int
    """The number of the task version that was current when the rating last changed."""
    created_at: datetime
    updated_at: datetime


class TaskView(_Model):
    id: int
    slug: str
    course_id: int
    lesson_id: int
    version: int
    """The task version shown; submissions are judged against it."""
    archived: bool
    type: str
    title: str
    difficulty: int
    concepts: list[str]
    statement: str
    hints_total: int
    hints: list[str]
    """The hints revealed so far, in order."""
    explanation: str | None
    """Only once the task is solved."""
    solution_available: bool
    """Whether `reveal_solution` can show a reference solution (code tasks)."""
    progress: Progress
    can_rate: bool = False
    """Whether `rate_task` takes a rating: after an attempt or a look at the solution."""
    rating: RatingView | None = None
    """The user's rating of the task, if they gave one."""
    code: CodeSection | None = None
    fill: FillSection | None = None
    parsons: ParsonsSection | None = None
    predict: PredictSection | None = None
    options: list[Item] | None = None
    """`choice` and `multi`."""
    match: MatchSection | None = None


# --------------------------------------------------------------------------------------
# Items and shuffling
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ParsonsBlock:
    line: str
    """The line as it goes into the assembled program (indentation kept)."""
    text: str
    """The line as shown."""
    distractor: bool


def parsons_blocks(task: ParsonsTask) -> list[ParsonsBlock]:
    """The lines of a `parsons` task; the id of a line is its index here."""
    blocks = [ParsonsBlock(line, line.strip(), False) for line in task.blocks]
    blocks += [ParsonsBlock(line, line.strip(), True) for line in task.distractors]
    return sorted(blocks, key=lambda block: (block.text, block.line))


def shuffle_seed(version_id: int, attempts: int, purpose: str) -> str:
    return f"clern:{version_id}:{attempts}:{purpose}"


def stable_shuffle[T](
    items: Sequence[T], seed: str, reveals: Callable[[list[T]], bool] | None = None
) -> list[T]:
    """`items` shuffled deterministically by `seed`; reshuffled while `reveals` says the
    order gives the answer away (up to `SHUFFLE_TRIES` times)."""
    result = list(items)
    for round_number in range(SHUFFLE_TRIES):
        result = list(items)
        # A str seed is hashed with SHA-512: the same on every run and platform.
        random.Random(f"{seed}:{round_number}").shuffle(result)
        if reveals is None or not reveals(result):
            break
    return result


def _cut(data: bytes) -> tuple[str, bool]:
    text = data.decode("utf-8", errors="replace")
    if len(text) > TEXT_LIMIT:
        return text[:TEXT_LIMIT], True
    return text, False


# --------------------------------------------------------------------------------------
# Building a view
# --------------------------------------------------------------------------------------


def build_task_view(
    task_row: db.Task,
    lesson: db.Lesson,
    version: db.TaskVersion,
    stored: StoredTask,
    state: db.TaskState | None,
    rating: RatingView | None = None,
) -> TaskView:
    """The public view of `version` (the task's content) for the user in `state`, with the
    user's `rating` of the task."""
    task = stored.task
    attempts = state.attempts if state is not None else 0
    revealed = min(state.hints_revealed if state is not None else 0, len(task.hints))
    solved = state is not None and state.solved_at is not None

    def seed(purpose: str) -> str:
        return shuffle_seed(version.id, attempts, purpose)

    code: CodeSection | None = None
    fill: FillSection | None = None
    parsons: ParsonsSection | None = None
    predict: PredictSection | None = None
    options: list[Item] | None = None
    match: MatchSection | None = None
    if isinstance(task, CodeTaskBase):
        if not isinstance(stored.reference, ReferenceData):
            raise TypeError(f"code task {task.id!r} has no reference data")
        code = _code_section(task, stored.reference)
        if isinstance(task, FillTask):
            fill = FillSection(template=task.template, blanks=list(range(1, len(task.blanks) + 1)))
        elif isinstance(task, ParsonsTask):
            parsons = _parsons_section(task, seed("parsons"))
    elif isinstance(task, PredictTask):
        if not isinstance(stored.reference, PredictReference):
            raise TypeError(f"predict task {task.id!r} has no reference output")
        predict = _predict_section(task, stored.reference, seed("predict"))
    elif isinstance(task, ChoiceTask | MultiTask):
        options = _options(task, seed("options"))
    elif isinstance(task, MatchTask):
        match = _match_section(task, seed("match"))

    return TaskView(
        id=task_row.id,
        slug=task_row.slug,
        course_id=lesson.course_id,
        lesson_id=lesson.id,
        version=version.version,
        archived=task_row.archived_at is not None or lesson.archived_at is not None,
        type=task.type,
        title=task.title,
        difficulty=task.difficulty,
        concepts=list(task.concepts),
        statement=task.statement,
        hints_total=len(task.hints),
        hints=list(task.hints[:revealed]),
        explanation=task.explanation if solved else None,
        solution_available=isinstance(task, CodeTaskBase),
        progress=Progress(
            status=task_status(state),
            attempts=attempts,
            first_opened_at=state.first_opened_at if state else None,
            last_opened_at=state.last_opened_at if state else None,
            solved_at=state.solved_at if state else None,
            solved_attempt=state.solved_attempt if state else None,
            solution_viewed_at=state.solution_viewed_at if state else None,
            best_submission_id=state.best_submission_id if state else None,
        ),
        can_rate=can_rate(state),
        rating=rating,
        code=code,
        fill=fill,
        parsons=parsons,
        predict=predict,
        options=options,
        match=match,
    )


def build_rating_view(row: db.TaskRating, version: int) -> RatingView:
    """The view of a stored rating; `version` is the number of its `task_version_id`."""
    return RatingView(
        task_id=row.task_id,
        difficulty=_felt_difficulty(row.difficulty),
        usefulness=_felt_usefulness(row.usefulness),
        comment=row.comment,
        version=version,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _felt_difficulty(value: str | None) -> FeltDifficulty | None:
    match value:
        case "easy" | "normal" | "hard":
            return value
        case _:
            return None


def _felt_usefulness(value: str | None) -> FeltUsefulness | None:
    match value:
        case "low" | "normal" | "high":
            return value
        case _:
            return None


def _code_section(task: CodeTaskBase, reference: ReferenceData) -> CodeSection:
    tests: list[VisibleTest] = []
    for index, test in enumerate(task.tests):
        if not test.visible:
            continue
        input_text, input_truncated = _cut(test.input)
        expected, expected_truncated = _cut(reference.expected[index])
        tests.append(
            VisibleTest(
                index=index,
                name=test.name,
                input=input_text,
                input_truncated=input_truncated,
                args=list(test.args),
                expected=expected,
                expected_truncated=expected_truncated,
            )
        )
    return CodeSection(
        starter=task.starter,
        function=task.function if isinstance(task, FunctionTask) else None,
        tests=tests,
        hidden_tests=len(task.tests) - len(tests),
        rules=task.effective_rules(),
        limits=task.limits,
        checker=task.checker,
    )


def _parsons_section(task: ParsonsTask, seed: str) -> ParsonsSection:
    blocks = parsons_blocks(task)
    solution = task.blocks

    def reveals(order: list[int]) -> bool:
        # The real lines in their correct order, whatever sits between them.
        return [blocks[i].line for i in order if not blocks[i].distractor] == solution

    order = stable_shuffle(range(len(blocks)), seed, reveals)
    return ParsonsSection(blocks=[Item(id=index, text=blocks[index].text) for index in order])


def _predict_section(task: PredictTask, reference: PredictReference, seed: str) -> PredictSection:
    choices: list[Item] | None = None
    if task.multiple_choice:
        canonical = predict_choices(task, reference)
        order = stable_shuffle(range(len(canonical)), seed)
        choices = [Item(id=index, text=canonical[index].text) for index in order]
    return PredictSection(code=task.code, stdin=task.stdin, checker=task.checker, choices=choices)


def _options(task: ChoiceTask | MultiTask, seed: str) -> list[Item]:
    # The author's order is not shown: the right option tends to be written first.
    order = stable_shuffle(range(len(task.options)), seed)
    return [Item(id=index, text=task.options[index].text) for index in order]


def _match_section(task: MatchTask, seed: str) -> MatchSection:
    right = match_right_items(task)
    partners = [pair.right for pair in task.pairs]

    def reveals(order: list[int]) -> bool:
        # Every left item facing its own partner.
        return [right[index] for index in order[: len(partners)]] == partners

    order = stable_shuffle(range(len(right)), seed, reveals)
    return MatchSection(
        left=[Item(id=index, text=pair.left) for index, pair in enumerate(task.pairs)],
        right=[Item(id=index, text=right[index]) for index in order],
    )
