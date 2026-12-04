"""What a wrong answer tells the user: never the answer itself.

The full `AnswerResult` is stored; the user sees `PublicAnswerResult`, whose `predict`
feedback has no expected fragment. The other feedback types only describe the options the
user picked or say which pairs are right, which every wrong answer to the demo course's
questions is checked against here.
"""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern import services
from clern.db import models as db
from clern.judge.checkers import CheckOutcome, CheckResult, Mismatch, MismatchUnit
from clern.judge.questions import (
    AnswerResult,
    ChoiceAnswer,
    MatchAnswer,
    MultiAnswer,
    PredictAnswer,
    PredictFeedback,
    ShortAnswer,
    display_output,
    match_right_items,
    predict_choices,
)
from clern.judge.result import PredictReference
from clern.judge.verdicts import Verdict
from clern.services.results import (
    PublicAnswerResult,
    PublicPredictFeedback,
    build_submission_view,
    public_answer_result,
)
from clern.tasks import ChoiceTask, MatchTask, MultiTask, PredictTask, ShortTask

from .support import (
    FORMAT,
    FUNCTION_TERMS,
    INTEGER_DIVISION,
    PREDICT_OUTPUT,
    RECURSIVE_SUM,
    TRUE_CONDITIONS,
    Seeded,
    demo_tasks,
)

Factory = async_sessionmaker[AsyncSession]
TASKS = demo_tasks()


def predict_result(verdict: Verdict, mismatch: Mismatch | None) -> AnswerResult:
    outcome = {
        Verdict.OK: CheckOutcome.OK,
        Verdict.WA: CheckOutcome.WRONG_ANSWER,
        Verdict.PE: CheckOutcome.PRESENTATION_ERROR,
    }[verdict]
    return AnswerResult(
        verdict=verdict,
        feedback=PredictFeedback(check=CheckResult(outcome=outcome, mismatch=mismatch)),
    )


def answer_row(result: AnswerResult) -> db.Submission:
    now = datetime.now(UTC)
    return db.Submission(
        id=1,
        task_id=1,
        task_version_id=1,
        kind="answer",
        status="done",
        attempt=1,
        input={"type": "predict", "output": "whatever", "choice": None},
        source=None,
        verdict=result.verdict.value,
        result=result.model_dump(mode="json"),
        error=None,
        failed_test=None,
        cpu_time_ms=None,
        max_rss_kb=None,
        instructions=None,
        created_at=now,
        started_at=now,
        finished_at=now,
    )


# --------------------------------------------------------------------------------------
# predict, without the database
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("verdict", [Verdict.WA, Verdict.PE])
def test_predict_feedback_keeps_where_but_not_what(verdict: Verdict) -> None:
    mismatch = Mismatch(
        unit=MismatchUnit.LINE,
        index=2,
        expected="<the real line>",
        actual="<my line>",
        expected_truncated=True,
    )
    view = build_submission_view(answer_row(predict_result(verdict, mismatch)), 1, None)

    assert isinstance(view.result, PublicAnswerResult)
    dumped = view.model_dump(mode="json")
    assert dumped["result"] == {
        "verdict": verdict.value,
        "feedback": {
            "type": "predict",
            "choice": None,
            "check": {
                "outcome": mismatch_outcome(verdict),
                "mismatch": {
                    "unit": "line",
                    "index": 2,
                    "actual": "<my line>",
                    "actual_truncated": False,
                },
            },
        },
    }
    assert "<the real line>" not in json.dumps(dumped)


def mismatch_outcome(verdict: Verdict) -> str:
    outcome = (
        CheckOutcome.WRONG_ANSWER if verdict == Verdict.WA else CheckOutcome.PRESENTATION_ERROR
    )
    return outcome.value


def test_predict_answer_longer_than_the_output() -> None:
    # The real output ended first: the user sees their extra fragment, nothing more.
    mismatch = Mismatch(unit=MismatchUnit.LINE, index=4, expected=None, actual="extra")
    public = public_answer_result(predict_result(Verdict.WA, mismatch))
    assert isinstance(public.feedback, PublicPredictFeedback)
    assert public.feedback.check.mismatch is not None
    assert public.feedback.check.mismatch.model_dump() == {
        "unit": MismatchUnit.LINE,
        "index": 4,
        "actual": "extra",
        "actual_truncated": False,
    }


def test_predict_answer_shorter_than_the_output() -> None:
    mismatch = Mismatch(unit=MismatchUnit.LINE, index=3, expected="<real>", actual=None)
    public = public_answer_result(predict_result(Verdict.WA, mismatch))
    assert isinstance(public.feedback, PublicPredictFeedback)
    assert public.feedback.check.mismatch is not None
    assert public.feedback.check.mismatch.actual is None
    assert "<real>" not in public.model_dump_json()


def test_right_predict_answer() -> None:
    public = public_answer_result(predict_result(Verdict.OK, None))
    assert public.model_dump(mode="json") == {
        "verdict": "OK",
        "feedback": {
            "type": "predict",
            "choice": None,
            "check": {"outcome": "ok", "mismatch": None},
        },
    }


# --------------------------------------------------------------------------------------
# Every wrong answer to the demo course's questions, on the database
# --------------------------------------------------------------------------------------


async def give(factory: Factory, task_id: int, given: Any) -> services.SubmissionView:
    async with factory() as session:
        return await services.answer(session, task_id, given)


async def stored_result(factory: Factory, submission_id: int) -> AnswerResult:
    async with factory() as session:
        data = await session.scalar(
            select(db.Submission.result).where(db.Submission.id == submission_id)
        )
    return AnswerResult.model_validate_json(json.dumps(data))


def feedback_of(view: services.SubmissionView) -> dict[str, Any]:
    assert view.verdict != "OK"
    assert isinstance(view.result, PublicAnswerResult)
    feedback: dict[str, Any] = view.result.feedback.model_dump(mode="json")
    return feedback


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_wrong_predict_choices_hide_the_real_output(
    session_factory: Factory, seeded: Seeded
) -> None:
    task = TASKS[INTEGER_DIVISION]
    assert isinstance(task, PredictTask)
    choices = predict_choices(task, PredictReference(expected=PREDICT_OUTPUT))
    real = display_output(PREDICT_OUTPUT.decode())
    wrong = [index for index, choice in enumerate(choices) if choice.output != PREDICT_OUTPUT]
    assert len(wrong) == 2

    for choice in wrong:
        view = await give(session_factory, seeded[INTEGER_DIVISION], PredictAnswer(choice=choice))
        feedback = feedback_of(view)
        assert feedback["choice"] == choice
        mismatch = feedback["check"]["mismatch"]
        assert set(mismatch) == {"unit", "index", "actual", "actual_truncated"}

        # The full result is still stored, expected fragment included ...
        stored = await stored_result(session_factory, view.id)
        assert isinstance(stored.feedback, PredictFeedback)
        assert stored.feedback.check.mismatch is not None
        secret = stored.feedback.check.mismatch.expected
        assert secret is not None
        # ... but neither it nor the real output reaches the user.
        public = view.model_dump_json()
        assert json.dumps(secret) not in public
        assert json.dumps(real) not in public
        assert mismatch["index"] == stored.feedback.check.mismatch.index
        assert mismatch["actual"] == stored.feedback.check.mismatch.actual

    # Read back later, it is the same public result.
    async with session_factory() as session:
        again = await services.get_submission(session, view.id)
    assert again.result == view.result


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_wrong_choices_explain_only_the_chosen_option(
    session_factory: Factory, seeded: Seeded
) -> None:
    task = TASKS[FORMAT]
    assert isinstance(task, ChoiceTask)
    correct = [index for index, option in enumerate(task.options) if option.correct]
    for option in range(len(task.options)):
        if option in correct:
            continue
        view = await give(session_factory, seeded[FORMAT], ChoiceAnswer(option=option))
        assert feedback_of(view) == {
            "type": "choice",
            "option": option,
            "explain": task.options[option].explain,
        }
        for index in correct:
            explain = task.options[index].explain
            assert explain is None or explain not in view.model_dump_json()


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_wrong_multi_answers_name_only_chosen_options(
    session_factory: Factory, seeded: Seeded
) -> None:
    task = TASKS[TRUE_CONDITIONS]
    assert isinstance(task, MultiTask)
    count = len(task.options)
    correct = {index for index, option in enumerate(task.options) if option.correct}
    answers = [
        set(chosen)
        for size in range(1, count + 1)
        for chosen in itertools.combinations(range(count), size)
        if set(chosen) != correct
    ]
    assert len(answers) == 2**count - 2
    for chosen in answers:
        view = await give(
            session_factory, seeded[TRUE_CONDITIONS], MultiAnswer(options=sorted(chosen))
        )
        feedback = feedback_of(view)
        assert set(feedback) == {"type", "wrong", "missed", "explain"}
        # Indices appear only for options the user picked.
        assert set(feedback["wrong"]) == chosen - correct
        assert {item["option"] for item in feedback["explain"]} <= chosen
        assert feedback["missed"] == len(correct - chosen)
        for index in correct - chosen:
            explain = task.options[index].explain
            assert explain is None or explain not in view.model_dump_json()


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_wrong_match_answers_only_say_which_pairs_are_right(
    session_factory: Factory, seeded: Seeded
) -> None:
    task = TASKS[FUNCTION_TERMS]
    assert isinstance(task, MatchTask)
    items = match_right_items(task)
    partners = [items.index(pair.right) for pair in task.pairs]
    count = len(partners)
    extra = next(index for index in range(len(items)) if index not in partners)
    rotated: list[list[int | None]] = [
        [partners[(i + shift) % count] for i in range(count)] for shift in (1, 2)
    ]
    answers: list[list[int | None]] = [
        *rotated,
        [None] * count,
        [extra, *partners[1:]],
        [partners[0]] * count,
    ]
    texts = [pair.right for pair in task.pairs] + list(task.extra_right)
    for right in answers:
        view = await give(session_factory, seeded[FUNCTION_TERMS], MatchAnswer(right=right))
        feedback = feedback_of(view)
        assert feedback == {
            "type": "match",
            "correct": [chosen == partner for chosen, partner in zip(right, partners, strict=True)],
        }
        public = view.model_dump_json()
        assert not [text for text in texts if json.dumps(text, ensure_ascii=False)[1:-1] in public]


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
async def test_wrong_short_answers_say_nothing(session_factory: Factory, seeded: Seeded) -> None:
    task = TASKS[RECURSIVE_SUM]
    assert isinstance(task, ShortTask)
    for text in ("9", "", "ten", "1 0"):
        view = await give(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text=text))
        assert feedback_of(view) == {"type": "short"}
        assert view.result is not None
        result = view.result.model_dump_json()
        assert not [accepted for accepted in task.accept if accepted in result]
