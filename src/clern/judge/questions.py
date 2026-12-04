"""Answers to question tasks and how they are checked: pure functions, no database, no sandbox.

Question types and their answers:

- `choice`: one option, by its index in the task's `options`;
- `multi`: a set of options, by index;
- `match`: for each left item (by index in `pairs`), the id of the chosen right item;
- `short`: text, compared with `ShortTask.is_correct`;
- `predict`: text compared with `PredictReference.expected` by the task's checker, or, when
  the task has distractors, the id of a choice.

Ids of right items (`match`) and of choices (`predict`) are positions in a canonical list
sorted by the items' visible text (`match_right_items`, `predict_choices`). They depend
only on what the user sees anyway, so neither the ids nor the (separately shuffled) order
on screen says which item is the answer, and they stay valid however a view shuffles them.

An answer that does not fit the task (another task type, an index out of range, the wrong
number of items) raises `AnswerError`: that is the caller's mistake, not a wrong answer.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from clern.judge.checkers import CheckResult, check_output
from clern.judge.result import PredictReference
from clern.judge.verdicts import Verdict
from clern.tasks.models import (
    ChoiceTask,
    MatchTask,
    MultiTask,
    PredictTask,
    QuestionTask,
    ShortTask,
)

ANSWER_TEXT_LIMIT = 64 * 1024
"""Longest text answer (`short`, `predict`), in characters."""
ANSWER_ITEMS_LIMIT = 1000
"""Most items in a list answer (`multi`, `match`)."""


class AnswerError(ValueError):
    """The answer does not fit the task: wrong type, an id out of range, a wrong count."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------------------
# Answers
# --------------------------------------------------------------------------------------


class ChoiceAnswer(_Model):
    type: Literal["choice"] = "choice"
    option: int
    """Index in the task's `options`."""


class MultiAnswer(_Model):
    type: Literal["multi"] = "multi"
    options: list[int] = Field(max_length=ANSWER_ITEMS_LIMIT)
    """Indexes in the task's `options`, each at most once; empty is a (wrong) answer."""


class MatchAnswer(_Model):
    type: Literal["match"] = "match"
    right: list[int | None] = Field(max_length=ANSWER_ITEMS_LIMIT)
    """`right[i]`: the id of the right item chosen for left item `i`, None for none.
    One entry per left item."""


class ShortAnswer(_Model):
    type: Literal["short"] = "short"
    text: str = Field(max_length=ANSWER_TEXT_LIMIT)


class PredictAnswer(_Model):
    type: Literal["predict"] = "predict"
    output: str | None = Field(default=None, max_length=ANSWER_TEXT_LIMIT)
    """The predicted output, for a task without distractors."""
    choice: int | None = None
    """The id of the chosen output, for a task with distractors."""

    @model_validator(mode="after")
    def _one_of(self) -> Self:
        if (self.output is None) == (self.choice is None):
            raise ValueError("give either output or choice")
        return self


Answer = Annotated[
    ChoiceAnswer | MultiAnswer | MatchAnswer | ShortAnswer | PredictAnswer,
    Field(discriminator="type"),
]
"""Any answer, discriminated by `type` (the task type it answers)."""


# --------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------


class OptionExplanation(_Model):
    option: int
    text: str


class ChoiceFeedback(_Model):
    type: Literal["choice"] = "choice"
    option: int
    """The chosen option."""
    explain: str | None = None
    """The chosen option's explanation, if it has one."""


class MultiFeedback(_Model):
    type: Literal["multi"] = "multi"
    wrong: list[int]
    """Chosen options that are not correct, ascending."""
    missed: int
    """How many correct options were not chosen (not which)."""
    explain: list[OptionExplanation]
    """Explanations of the chosen options that have one, ascending."""


class MatchFeedback(_Model):
    type: Literal["match"] = "match"
    correct: list[bool]
    """Per left item: whether its chosen right item is its partner."""


class ShortFeedback(_Model):
    type: Literal["short"] = "short"


class PredictFeedback(_Model):
    type: Literal["predict"] = "predict"
    choice: int | None = None
    """The chosen choice id, for a task with distractors."""
    check: CheckResult
    """The checker's comparison of the answer with the real output."""


Feedback = Annotated[
    ChoiceFeedback | MultiFeedback | MatchFeedback | ShortFeedback | PredictFeedback,
    Field(discriminator="type"),
]


class AnswerResult(_Model):
    """The outcome of one answer. Stored as `Submission.result` for `kind="answer"`."""

    verdict: Verdict
    """`OK` or `WA`; `PE` when a `predict` checker says only the layout differs."""
    feedback: Feedback


# --------------------------------------------------------------------------------------
# Canonical items
# --------------------------------------------------------------------------------------


def display_output(text: str) -> str:
    """Program output as shown among `predict` choices: line endings unified, trailing
    whitespace and trailing blank lines removed. Applied to every choice alike, so a
    difference in layout cannot tell the real output from a distractor."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def match_right_items(task: MatchTask) -> list[str]:
    """The right items of a `match` task; the id of an item is its index here."""
    items = [pair.right for pair in task.pairs] + list(task.extra_right)
    return sorted(items)


@dataclass(frozen=True)
class PredictChoice:
    text: str
    """As shown (`display_output`)."""
    output: bytes
    """What is checked when this choice is picked."""


def predict_choices(task: PredictTask, reference: PredictReference) -> list[PredictChoice]:
    """The choices of a `predict` task with distractors (empty without); the id of a
    choice is its index here."""
    if not task.multiple_choice:
        return []
    real = reference.expected
    choices = [PredictChoice(display_output(real.decode("utf-8", errors="replace")), real)]
    choices.extend(PredictChoice(display_output(text), text.encode()) for text in task.distractors)
    # Ties (only possible in broken content) are broken by the raw bytes, never by origin.
    return sorted(choices, key=lambda choice: (choice.text, choice.output))


# --------------------------------------------------------------------------------------
# Checking
# --------------------------------------------------------------------------------------


def check_answer(
    task: QuestionTask, answer: Answer, reference: PredictReference | None
) -> AnswerResult:
    """Check `answer` to `task`. `reference` is required for `predict` and ignored otherwise.

    Raises `AnswerError` when the answer does not fit the task.
    """
    if answer.type != task.type:
        raise AnswerError(f"a {answer.type!r} answer does not fit a {task.type!r} task")
    match task, answer:
        case ChoiceTask(), ChoiceAnswer():
            return _check_choice(task, answer)
        case MultiTask(), MultiAnswer():
            return _check_multi(task, answer)
        case MatchTask(), MatchAnswer():
            return _check_match(task, answer)
        case ShortTask(), ShortAnswer():
            verdict = Verdict.OK if task.is_correct(answer.text) else Verdict.WA
            return AnswerResult(verdict=verdict, feedback=ShortFeedback())
        case PredictTask(), PredictAnswer():
            if reference is None:
                raise ValueError(f"predict task {task.id!r} needs its reference output")
            return _check_predict(task, answer, reference)
    raise AnswerError(f"a {answer.type!r} answer does not fit a {task.type!r} task")


def _index(value: int, count: int, what: str) -> int:
    if not 0 <= value < count:
        raise AnswerError(f"{what} {value} is out of range 0..{count - 1}")
    return value


def _verdict(ok: bool) -> Verdict:
    return Verdict.OK if ok else Verdict.WA


def _check_choice(task: ChoiceTask, answer: ChoiceAnswer) -> AnswerResult:
    option = task.options[_index(answer.option, len(task.options), "option")]
    return AnswerResult(
        verdict=_verdict(option.correct),
        feedback=ChoiceFeedback(option=answer.option, explain=option.explain),
    )


def _check_multi(task: MultiTask, answer: MultiAnswer) -> AnswerResult:
    chosen = [_index(value, len(task.options), "option") for value in answer.options]
    if len(set(chosen)) != len(chosen):
        raise AnswerError("an option is chosen more than once")
    picked = set(chosen)
    correct = {index for index, option in enumerate(task.options) if option.correct}
    wrong = sorted(picked - correct)
    missed = len(correct - picked)
    explain = [
        OptionExplanation(option=index, text=explanation)
        for index in sorted(picked)
        if (explanation := task.options[index].explain) is not None
    ]
    return AnswerResult(
        verdict=_verdict(not wrong and not missed),
        feedback=MultiFeedback(wrong=wrong, missed=missed, explain=explain),
    )


def _check_match(task: MatchTask, answer: MatchAnswer) -> AnswerResult:
    if len(answer.right) != len(task.pairs):
        raise AnswerError(f"expected {len(task.pairs)} choices, one per left item")
    items = match_right_items(task)
    correct: list[bool] = []
    for pair, chosen in zip(task.pairs, answer.right, strict=True):
        if chosen is None:
            correct.append(False)
            continue
        correct.append(items[_index(chosen, len(items), "right item")] == pair.right)
    return AnswerResult(verdict=_verdict(all(correct)), feedback=MatchFeedback(correct=correct))


def _check_predict(
    task: PredictTask, answer: PredictAnswer, reference: PredictReference
) -> AnswerResult:
    if task.multiple_choice:
        if answer.choice is None:
            raise AnswerError("this predict task is answered with a choice, not free text")
        choices: Sequence[PredictChoice] = predict_choices(task, reference)
        output = choices[_index(answer.choice, len(choices), "choice")].output
    else:
        if answer.output is None:
            raise AnswerError("this predict task is answered with free text, not a choice")
        output = answer.output.encode()
    check = check_output(task.checker, reference.expected, output)
    return AnswerResult(
        verdict=check.verdict, feedback=PredictFeedback(choice=answer.choice, check=check)
    )
