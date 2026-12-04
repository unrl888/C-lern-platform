"""Checking answers to question tasks (`clern.judge.questions`): pure, no database."""

from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from clern.judge.checkers import CheckerSpec, CheckOutcome
from clern.judge.questions import (
    Answer,
    AnswerError,
    ChoiceAnswer,
    ChoiceFeedback,
    MatchAnswer,
    MatchFeedback,
    MultiAnswer,
    MultiFeedback,
    OptionExplanation,
    PredictAnswer,
    PredictFeedback,
    ShortAnswer,
    ShortFeedback,
    check_answer,
    display_output,
    match_right_items,
    predict_choices,
)
from clern.judge.result import PredictReference
from clern.judge.verdicts import Verdict
from clern.tasks import (
    ChoiceTask,
    MatchTask,
    MultiTask,
    PredictTask,
    ShortTask,
    load_course,
)

DEMO = Path(__file__).resolve().parents[2] / "examples" / "demo"
REAL_OUTPUT = b"3\n2\n-3\n"

ANSWERS: TypeAdapter[Answer] = TypeAdapter(Answer)


@pytest.fixture(scope="module")
def tasks() -> dict[str, object]:
    return {task.id: task for _, task in load_course(DEMO).tasks()}


@pytest.fixture
def choice(tasks: dict[str, object]) -> ChoiceTask:
    task = tasks["format-specifier"]
    assert isinstance(task, ChoiceTask)
    return task


@pytest.fixture
def multi(tasks: dict[str, object]) -> MultiTask:
    task = tasks["true-conditions"]
    assert isinstance(task, MultiTask)
    return task


@pytest.fixture
def match(tasks: dict[str, object]) -> MatchTask:
    task = tasks["function-terms"]
    assert isinstance(task, MatchTask)
    return task


@pytest.fixture
def short(tasks: dict[str, object]) -> ShortTask:
    task = tasks["recursive-sum"]
    assert isinstance(task, ShortTask)
    return task


@pytest.fixture
def predict(tasks: dict[str, object]) -> PredictTask:
    task = tasks["integer-division"]
    assert isinstance(task, PredictTask)
    assert task.multiple_choice
    return task


@pytest.fixture
def free_predict(predict: PredictTask) -> PredictTask:
    return predict.model_copy(update={"distractors": []})


REFERENCE = PredictReference(expected=REAL_OUTPUT)


# --------------------------------------------------------------------------------------
# choice
# --------------------------------------------------------------------------------------


class TestChoice:
    def test_correct_option(self, choice: ChoiceTask) -> None:
        result = check_answer(choice, ChoiceAnswer(option=0), None)
        assert result.verdict is Verdict.OK
        assert result.feedback == ChoiceFeedback(option=0, explain=choice.options[0].explain)

    def test_wrong_option_explains_itself(self, choice: ChoiceTask) -> None:
        result = check_answer(choice, ChoiceAnswer(option=1), None)
        assert result.verdict is Verdict.WA
        assert isinstance(result.feedback, ChoiceFeedback)
        assert result.feedback.explain == choice.options[1].explain
        # Nothing about the other options.
        dumped = result.model_dump_json()
        for index in (0, 2, 3):
            explain = choice.options[index].explain
            assert explain is not None
            assert explain not in dumped

    @pytest.mark.parametrize("option", [-1, 4, 100])
    def test_option_out_of_range(self, choice: ChoiceTask, option: int) -> None:
        with pytest.raises(AnswerError, match="out of range"):
            check_answer(choice, ChoiceAnswer(option=option), None)


# --------------------------------------------------------------------------------------
# multi
# --------------------------------------------------------------------------------------


class TestMulti:
    def test_exact_set(self, multi: MultiTask) -> None:
        result = check_answer(multi, MultiAnswer(options=[1, 0]), None)
        assert result.verdict is Verdict.OK
        assert result.feedback == MultiFeedback(wrong=[], missed=0, explain=[])

    def test_wrong_and_missed(self, multi: MultiTask) -> None:
        result = check_answer(multi, MultiAnswer(options=[0, 2]), None)
        assert result.verdict is Verdict.WA
        assert isinstance(result.feedback, MultiFeedback)
        assert result.feedback.wrong == [2]
        assert result.feedback.missed == 1
        explain = multi.options[2].explain
        assert explain is not None
        assert result.feedback.explain == [OptionExplanation(option=2, text=explain)]
        # Which correct option was missed is not said: option 1 is not mentioned.
        assert "1" not in {str(v) for v in result.feedback.wrong}

    def test_only_missed(self, multi: MultiTask) -> None:
        result = check_answer(multi, MultiAnswer(options=[1]), None)
        assert result.verdict is Verdict.WA
        assert result.feedback == MultiFeedback(wrong=[], missed=1, explain=[])

    def test_nothing_chosen_is_a_wrong_answer(self, multi: MultiTask) -> None:
        result = check_answer(multi, MultiAnswer(options=[]), None)
        assert result.verdict is Verdict.WA
        assert result.feedback == MultiFeedback(wrong=[], missed=2, explain=[])

    def test_unchosen_explanations_stay_hidden(self, multi: MultiTask) -> None:
        result = check_answer(multi, MultiAnswer(options=[0]), None)
        dumped = result.model_dump_json()
        for option in multi.options[2:]:
            assert option.explain is not None
            assert option.explain not in dumped

    @pytest.mark.parametrize(
        ("options", "message"),
        [([0, 0], "more than once"), ([4], "out of range"), ([-1], "out of range")],
    )
    def test_malformed(self, multi: MultiTask, options: list[int], message: str) -> None:
        with pytest.raises(AnswerError, match=message):
            check_answer(multi, MultiAnswer(options=options), None)


# --------------------------------------------------------------------------------------
# match
# --------------------------------------------------------------------------------------


class TestMatch:
    def ids(self, match: MatchTask) -> list[int]:
        items = match_right_items(match)
        return [items.index(pair.right) for pair in match.pairs]

    def test_right_items_are_sorted_by_text(self, match: MatchTask) -> None:
        items = match_right_items(match)
        assert items == sorted(items)
        assert set(items) == {p.right for p in match.pairs} | set(match.extra_right)

    def test_all_pairs_right(self, match: MatchTask) -> None:
        result = check_answer(match, MatchAnswer(right=list(self.ids(match))), None)
        assert result.verdict is Verdict.OK
        assert result.feedback == MatchFeedback(correct=[True] * 4)

    def test_some_pairs_wrong(self, match: MatchTask) -> None:
        ids: list[int | None] = list(self.ids(match))
        ids[0], ids[1] = ids[1], ids[0]
        extra = match_right_items(match).index(match.extra_right[0])
        ids[3] = extra
        result = check_answer(match, MatchAnswer(right=ids), None)
        assert result.verdict is Verdict.WA
        assert result.feedback == MatchFeedback(correct=[False, False, True, False])

    def test_unanswered_item_is_wrong(self, match: MatchTask) -> None:
        ids: list[int | None] = list(self.ids(match))
        ids[2] = None
        result = check_answer(match, MatchAnswer(right=ids), None)
        assert result.verdict is Verdict.WA
        assert result.feedback == MatchFeedback(correct=[True, True, False, True])

    @pytest.mark.parametrize(
        ("right", "message"),
        [([0, 1, 2], "expected 4"), ([0, 1, 2, 3, 4], "expected 4"), ([0, 1, 2, 5], "range")],
    )
    def test_malformed(self, match: MatchTask, right: list[int | None], message: str) -> None:
        with pytest.raises(AnswerError, match=message):
            check_answer(match, MatchAnswer(right=right), None)


# --------------------------------------------------------------------------------------
# short
# --------------------------------------------------------------------------------------


class TestShort:
    @pytest.mark.parametrize("text", ["10", "  10 ", "10\n"])
    def test_accepted(self, short: ShortTask, text: str) -> None:
        result = check_answer(short, ShortAnswer(text=text), None)
        assert result.verdict is Verdict.OK
        assert result.feedback == ShortFeedback()

    @pytest.mark.parametrize("text", ["", "1 0", "ten", "11"])
    def test_rejected(self, short: ShortTask, text: str) -> None:
        assert check_answer(short, ShortAnswer(text=text), None).verdict is Verdict.WA


# --------------------------------------------------------------------------------------
# predict
# --------------------------------------------------------------------------------------


class TestPredict:
    def test_choices_are_laid_out_alike_and_sorted(self, predict: PredictTask) -> None:
        choices = predict_choices(predict, REFERENCE)
        texts = [choice.text for choice in choices]
        assert texts == sorted(texts)
        assert "3\n2\n-3" in texts
        assert all(not text.endswith("\n") for text in texts)
        assert len(choices) == 1 + len(predict.distractors)

    def test_free_text_task_has_no_choices(self, free_predict: PredictTask) -> None:
        assert predict_choices(free_predict, REFERENCE) == []

    def test_right_choice(self, predict: PredictTask) -> None:
        choices = predict_choices(predict, REFERENCE)
        right = next(i for i, choice in enumerate(choices) if choice.output == REAL_OUTPUT)
        result = check_answer(predict, PredictAnswer(choice=right), REFERENCE)
        assert result.verdict is Verdict.OK
        assert isinstance(result.feedback, PredictFeedback)
        assert result.feedback.choice == right
        assert result.feedback.check.outcome is CheckOutcome.OK

    def test_wrong_choice_carries_the_check(self, predict: PredictTask) -> None:
        choices = predict_choices(predict, REFERENCE)
        wrong = next(i for i, choice in enumerate(choices) if choice.output != REAL_OUTPUT)
        result = check_answer(predict, PredictAnswer(choice=wrong), REFERENCE)
        assert result.verdict is Verdict.WA
        assert isinstance(result.feedback, PredictFeedback)
        assert result.feedback.check.mismatch is not None

    @pytest.mark.parametrize(
        ("output", "verdict"),
        [
            ("3\n2\n-3\n", Verdict.OK),
            ("3\n2\n-3", Verdict.OK),  # the lines checker ignores a missing final newline
            ("3\n2\n-4\n", Verdict.WA),
            ("3 2 -3", Verdict.PE),  # same tokens, other layout
        ],
    )
    def test_free_text(self, free_predict: PredictTask, output: str, verdict: Verdict) -> None:
        result = check_answer(free_predict, PredictAnswer(output=output), REFERENCE)
        assert result.verdict is verdict
        assert isinstance(result.feedback, PredictFeedback)
        assert result.feedback.check.verdict is verdict

    def test_exact_checker_is_used(self, free_predict: PredictTask) -> None:
        exact = free_predict.model_copy(update={"checker": CheckerSpec(type="exact")})
        # `lines` accepts a missing final newline; `exact` only finds the tokens equal.
        result = check_answer(exact, PredictAnswer(output="3\n2\n-3"), REFERENCE)
        assert result.verdict is Verdict.PE

    def test_free_text_for_a_choice_task(self, predict: PredictTask) -> None:
        with pytest.raises(AnswerError, match="choice"):
            check_answer(predict, PredictAnswer(output="3\n2\n-3\n"), REFERENCE)

    def test_choice_for_a_free_text_task(self, free_predict: PredictTask) -> None:
        with pytest.raises(AnswerError, match="free text"):
            check_answer(free_predict, PredictAnswer(choice=0), REFERENCE)

    def test_choice_out_of_range(self, predict: PredictTask) -> None:
        with pytest.raises(AnswerError, match="range"):
            check_answer(predict, PredictAnswer(choice=3), REFERENCE)

    def test_needs_the_reference(self, free_predict: PredictTask) -> None:
        with pytest.raises(ValueError, match="reference"):
            check_answer(free_predict, PredictAnswer(output="1"), None)

    def test_display_output(self) -> None:
        assert display_output("a  \r\nb\t\n\n\n") == "a\nb"
        assert display_output("") == ""


# --------------------------------------------------------------------------------------
# Shapes
# --------------------------------------------------------------------------------------


class TestShapes:
    def test_answer_of_another_type(self, choice: ChoiceTask, short: ShortTask) -> None:
        with pytest.raises(AnswerError, match="does not fit"):
            check_answer(choice, ShortAnswer(text="10"), None)
        with pytest.raises(AnswerError, match="does not fit"):
            check_answer(short, ChoiceAnswer(option=0), None)

    def test_union_dispatches_on_type(self) -> None:
        assert ANSWERS.validate_json('{"type": "choice", "option": 1}') == ChoiceAnswer(option=1)
        assert ANSWERS.validate_json('{"type": "match", "right": [0, null]}') == MatchAnswer(
            right=[0, None]
        )

    @pytest.mark.parametrize(
        "body",
        [
            '{"type": "choice"}',
            '{"type": "choice", "option": "first"}',
            '{"type": "choice", "option": 0, "extra": 1}',
            '{"type": "fill", "option": 0}',
            '{"type": "predict"}',
            '{"type": "predict", "output": "1", "choice": 0}',
            '{"option": 0}',
        ],
    )
    def test_malformed_json(self, body: str) -> None:
        with pytest.raises(ValidationError):
            ANSWERS.validate_json(body)
