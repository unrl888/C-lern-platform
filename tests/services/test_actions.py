"""User actions on the real schema: submit, run, answer, hints, solution, rating."""

from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern import services
from clern.db import models as db
from clern.judge.questions import (
    ChoiceAnswer,
    MatchAnswer,
    MultiAnswer,
    PredictAnswer,
    ShortAnswer,
    predict_choices,
)
from clern.judge.result import PredictReference
from clern.services import (
    CodeInput,
    Conflict,
    InputTooLarge,
    InvalidInput,
    NotFound,
    QueueFull,
    RatingInput,
    RunInput,
)
from clern.services.listen import driver_dsn
from clern.services.queue import QUEUED_CHANNEL
from clern.services.results import PublicAnswerResult
from clern.services.views import parsons_blocks
from clern.tasks import FillTask, ParsonsTask

from .support import (
    AVERAGE,
    COUNTDOWN,
    DIGIT_SUM,
    FORMAT,
    FUNCTION_TERMS,
    INTEGER_DIVISION,
    PREDICT_OUTPUT,
    RECURSIVE_SUM,
    SECONDS,
    SUM_TO_N,
    TRUE_CONDITIONS,
    Seeded,
    demo_tasks,
)

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

Factory = async_sessionmaker[AsyncSession]
TASKS = demo_tasks()
SOURCE = '#include <stdio.h>\nint main(void) { puts("hi"); return 0; }\n'


async def all_rows[M](factory: Factory, model: type[M]) -> list[M]:
    async with factory() as session:
        return list((await session.scalars(select(model).order_by(model.id))).all())  # type: ignore[attr-defined]


async def events(factory: Factory, kind: str | None = None) -> list[db.Event]:
    async with factory() as session:
        query = select(db.Event).where(db.Event.kind != "content_imported").order_by(db.Event.id)
        if kind is not None:
            query = query.where(db.Event.kind == kind)
        return list((await session.scalars(query)).all())


async def state_of(factory: Factory, task_id: int) -> db.TaskState | None:
    async with factory() as session:
        return await session.get(db.TaskState, task_id)


async def submit(factory: Factory, task_id: int, **code: Any) -> services.SubmissionView:
    async with factory() as session:
        return await services.submit(session, task_id, CodeInput(**code), queue_limit=100)


async def answer(factory: Factory, task_id: int, given: Any) -> services.SubmissionView:
    async with factory() as session:
        return await services.answer(session, task_id, given)


async def nothing_written(factory: Factory) -> None:
    assert await all_rows(factory, db.Submission) == []
    assert await events(factory) == []
    async with factory() as session:
        assert await session.scalar(select(func.sum(db.TaskState.attempts))) in (None, 0)


# --------------------------------------------------------------------------------------
# submit
# --------------------------------------------------------------------------------------


class TestSubmit:
    async def test_queues_a_program(self, session_factory: Factory, seeded: Seeded) -> None:
        view = await submit(session_factory, seeded[AVERAGE], source=SOURCE)

        assert (view.kind, view.status, view.attempt, view.version) == ("submit", "queued", 1, 1)
        assert view.input == {"source": SOURCE}
        assert view.source == SOURCE
        assert view.result is None
        assert view.verdict is None
        assert view.created_at is not None
        assert view.started_at is None

        (row,) = await all_rows(session_factory, db.Submission)
        assert (row.id, row.task_id, row.status) == (view.id, seeded[AVERAGE], "queued")
        state = await state_of(session_factory, seeded[AVERAGE])
        assert state is not None
        assert state.attempts == 1
        assert state.solved_at is None
        (event,) = await events(session_factory)
        assert event.kind == "submission_created"
        assert (event.task_id, event.submission_id) == (seeded[AVERAGE], view.id)
        assert event.payload == {
            "type": "program",
            "version": 1,
            "attempt": 1,
            "source_bytes": len(SOURCE),
        }

    async def test_attempts_count_up(self, session_factory: Factory, seeded: Seeded) -> None:
        attempts = [
            (await submit(session_factory, seeded[SUM_TO_N], source=SOURCE)).attempt
            for _ in range(3)
        ]
        other = await submit(session_factory, seeded[AVERAGE], source=SOURCE)
        assert attempts == [1, 2, 3]
        assert other.attempt == 1

    async def test_concurrent_submissions_get_distinct_attempts(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        views = await asyncio.gather(
            *(submit(session_factory, seeded[AVERAGE], source=SOURCE) for _ in range(5))
        )
        assert sorted(view.attempt or 0 for view in views) == [1, 2, 3, 4, 5]

    async def test_function_takes_source(self, session_factory: Factory, seeded: Seeded) -> None:
        view = await submit(session_factory, seeded[DIGIT_SUM], source="int digit_sum(int n);")
        assert view.source == "int digit_sum(int n);"

    async def test_fill_assembles_the_template(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        task = TASKS[SECONDS]
        assert isinstance(task, FillTask)
        fillings = ["/ 3600", "% 3600 / 60", "% 60"]
        view = await submit(session_factory, seeded[SECONDS], fillings=fillings)
        assert view.input == {"fillings": fillings}
        assert view.source == task.fill(fillings) == task.reference_source

    async def test_parsons_assembles_the_chosen_lines(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        task = TASKS[COUNTDOWN]
        assert isinstance(task, ParsonsTask)
        blocks = parsons_blocks(task)
        order = [
            next(i for i, block in enumerate(blocks) if block.line == line and not block.distractor)
            for line in task.blocks
        ]
        view = await submit(session_factory, seeded[COUNTDOWN], order=order)
        assert view.input == {"order": order}
        assert view.source == ParsonsTask.assemble(task.blocks)

    async def test_parsons_ids_come_from_the_view(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        async with session_factory() as session:
            view = await services.task_view(session, seeded[COUNTDOWN])
        assert view.parsons is not None
        chosen = view.parsons.blocks[:3]
        submitted = await submit(session_factory, seeded[COUNTDOWN], order=[b.id for b in chosen])
        assert submitted.source is not None
        assert [line.strip() for line in submitted.source.splitlines()] == [b.text for b in chosen]

    async def test_notifies_the_runner(
        self, session_factory: Factory, seeded: Seeded, app_database_url: str
    ) -> None:
        received: asyncio.Queue[str] = asyncio.Queue()
        connection = await asyncpg.connect(driver_dsn(app_database_url))
        try:
            await connection.add_listener(
                QUEUED_CHANNEL, lambda *args: received.put_nowait(args[3])
            )
            view = await submit(session_factory, seeded[AVERAGE], source=SOURCE)
            assert await asyncio.wait_for(received.get(), 5) == str(view.id)
        finally:
            await connection.close()

    @pytest.mark.parametrize(
        ("name", "code", "error", "code_name"),
        [
            (AVERAGE, {"fillings": ["x"]}, InvalidInput, "wrong_input_shape"),
            (AVERAGE, {"source": SOURCE, "order": [1]}, InvalidInput, "wrong_input_shape"),
            (AVERAGE, {}, InvalidInput, "wrong_input_shape"),
            (SECONDS, {"source": SOURCE}, InvalidInput, "wrong_input_shape"),
            (SECONDS, {"fillings": ["1", "2"]}, InvalidInput, "wrong_blank_count"),
            (SECONDS, {"fillings": ["1", "2", "3\x00"]}, InvalidInput, "nul_character"),
            (SECONDS, {"fillings": ["x" * 70_000, "", ""]}, InputTooLarge, "too_large"),
            (COUNTDOWN, {"order": []}, InvalidInput, "empty_order"),
            (COUNTDOWN, {"order": [1, 1]}, InvalidInput, "repeated_block"),
            (COUNTDOWN, {"order": [0, 99]}, InvalidInput, "unknown_block"),
            (COUNTDOWN, {"order": [-1]}, InvalidInput, "unknown_block"),
            (AVERAGE, {"source": "x" * (64 * 1024 + 1)}, InputTooLarge, "too_large"),
            (AVERAGE, {"source": "ж" * (32 * 1024 + 1)}, InputTooLarge, "too_large"),
            (AVERAGE, {"source": "int main\x00"}, InvalidInput, "nul_character"),
            (AVERAGE, {"source": "int \ud800 main"}, InvalidInput, "invalid_unicode"),
            (FORMAT, {"source": SOURCE}, InvalidInput, "not_a_code_task"),
            (INTEGER_DIVISION, {"source": SOURCE}, InvalidInput, "not_a_code_task"),
        ],
    )
    async def test_refusals_write_nothing(
        self,
        session_factory: Factory,
        seeded: Seeded,
        name: str,
        code: dict[str, Any],
        error: type[Exception],
        code_name: str,
    ) -> None:
        with pytest.raises(error) as caught:
            await submit(session_factory, seeded[name], **code)
        assert caught.value.code == code_name  # type: ignore[attr-defined]
        await nothing_written(session_factory)

    async def test_exactly_64_kb_is_accepted(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        view = await submit(session_factory, seeded[AVERAGE], source="x" * (64 * 1024))
        assert view.status == "queued"

    async def test_unknown_task(self, session_factory: Factory, seeded: Seeded) -> None:
        with pytest.raises(NotFound) as caught:
            await submit(session_factory, 999_999, source=SOURCE)
        assert caught.value.params == {"what": "task", "id": 999_999}

    async def test_task_without_a_version(self, session_factory: Factory, seeded: Seeded) -> None:
        async with session_factory() as session, session.begin():
            await session.execute(
                update(db.Task).where(db.Task.id == seeded[AVERAGE]).values(current_version_id=None)
            )
        with pytest.raises(Conflict) as caught:
            await submit(session_factory, seeded[AVERAGE], source=SOURCE)
        assert caught.value.code == "no_current_version"

    async def test_archived_task_is_read_only(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        await submit(session_factory, seeded[AVERAGE], source=SOURCE)
        async with session_factory() as session, session.begin():
            await session.execute(
                update(db.Task).where(db.Task.id == seeded[AVERAGE]).values(archived_at=func.now())
            )
        with pytest.raises(Conflict) as caught:
            await submit(session_factory, seeded[AVERAGE], source=SOURCE)
        assert caught.value.code == "task_archived"


# --------------------------------------------------------------------------------------
# The queue limit
# --------------------------------------------------------------------------------------


class TestQueueLimit:
    async def test_refuses_beyond_the_limit(self, session_factory: Factory, seeded: Seeded) -> None:
        async with session_factory() as session:
            await services.submit(session, seeded[AVERAGE], CodeInput(source=SOURCE), queue_limit=2)
        async with session_factory() as session:
            await services.run_custom(
                session, seeded[AVERAGE], RunInput(source=SOURCE), queue_limit=2
            )
        with pytest.raises(QueueFull) as caught:
            async with session_factory() as session:
                await services.submit(
                    session, seeded[AVERAGE], CodeInput(source=SOURCE), queue_limit=2
                )
        assert caught.value.params == {"limit": 2}
        with pytest.raises(QueueFull):
            async with session_factory() as session:
                await services.run_custom(
                    session, seeded[AVERAGE], RunInput(source=SOURCE), queue_limit=2
                )
        state = await state_of(session_factory, seeded[AVERAGE])
        assert state is not None
        assert state.attempts == 1

        # A finished submission frees its slot; running ones still count.
        async with session_factory() as session, session.begin():
            await session.execute(
                update(db.Submission).where(db.Submission.kind == "run").values(status="done")
            )
        async with session_factory() as session:
            await services.submit(session, seeded[AVERAGE], CodeInput(source=SOURCE), queue_limit=2)

    async def test_answers_do_not_count(self, session_factory: Factory, seeded: Seeded) -> None:
        async with session_factory() as session:
            await services.submit(session, seeded[AVERAGE], CodeInput(source=SOURCE), queue_limit=1)
        await answer(session_factory, seeded[FORMAT], ChoiceAnswer(option=0))

    async def test_concurrent_requests_respect_the_limit(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        async def one() -> bool:
            try:
                async with session_factory() as session:
                    await services.submit(
                        session, seeded[AVERAGE], CodeInput(source=SOURCE), queue_limit=3
                    )
            except QueueFull:
                return False
            return True

        accepted = await asyncio.gather(*(one() for _ in range(8)))
        assert sum(accepted) == 3


# --------------------------------------------------------------------------------------
# run_custom
# --------------------------------------------------------------------------------------


class TestRun:
    async def test_queues_a_run(self, session_factory: Factory, seeded: Seeded) -> None:
        async with session_factory() as session:
            view = await services.run_custom(
                session, seeded[SECONDS], RunInput(fillings=["/ 1", "% 2", "% 3"], stdin="42\n")
            )
        assert (view.kind, view.status, view.attempt, view.verdict) == ("run", "queued", None, None)
        assert view.input == {"fillings": ["/ 1", "% 2", "% 3"], "stdin": "42\n"}
        assert view.source is not None
        assert "total / 1;" in view.source
        assert await state_of(session_factory, seeded[SECONDS]) is None  # not an attempt
        (event,) = await events(session_factory)
        assert event.kind == "run_created"
        assert event.payload == {
            "type": "fill",
            "version": 1,
            "source_bytes": len(view.source.encode()),
            "stdin_bytes": 3,
        }

    @pytest.mark.parametrize(
        ("stdin", "error", "code"),
        [
            ("x" * (1024 * 1024 + 1), InputTooLarge, "too_large"),
            ("1\x002", InvalidInput, "nul_character"),
        ],
    )
    async def test_bad_input(
        self,
        session_factory: Factory,
        seeded: Seeded,
        stdin: str,
        error: type[Exception],
        code: str,
    ) -> None:
        with pytest.raises(error) as caught:
            async with session_factory() as session:
                await services.run_custom(
                    session, seeded[AVERAGE], RunInput(source=SOURCE, stdin=stdin)
                )
        assert caught.value.code == code  # type: ignore[attr-defined]
        await nothing_written(session_factory)

    async def test_one_megabyte_of_input_is_accepted(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        async with session_factory() as session:
            view = await services.run_custom(
                session, seeded[AVERAGE], RunInput(source=SOURCE, stdin="1" * 1024 * 1024)
            )
        assert view.status == "queued"

    async def test_questions_cannot_run(self, session_factory: Factory, seeded: Seeded) -> None:
        with pytest.raises(InvalidInput, match="not_a_code_task"):
            async with session_factory() as session:
                await services.run_custom(
                    session, seeded[INTEGER_DIVISION], RunInput(source=SOURCE)
                )


# --------------------------------------------------------------------------------------
# answer
# --------------------------------------------------------------------------------------


class TestAnswer:
    async def test_right_answer_solves(self, session_factory: Factory, seeded: Seeded) -> None:
        view = await answer(session_factory, seeded[FORMAT], ChoiceAnswer(option=0))

        assert (view.kind, view.status, view.verdict, view.attempt) == ("answer", "done", "OK", 1)
        assert view.input == {"type": "choice", "option": 0}
        assert isinstance(view.result, PublicAnswerResult)
        assert view.started_at is not None
        assert view.finished_at == view.started_at
        state = await state_of(session_factory, seeded[FORMAT])
        assert state is not None
        assert (state.attempts, state.solved_attempt, state.best_submission_id) == (1, 1, view.id)
        assert state.solved_at == view.finished_at
        (reviewed, event) = await events(session_factory)
        assert event.kind == "answer_submitted"
        assert event.submission_id == view.id
        assert event.payload == {
            "type": "choice",
            "version": 1,
            "attempt": 1,
            "verdict": "OK",
            "first_solve": True,
        }
        # The first solve puts the task's concept into the review schedule, in the same
        # transaction (`clern.services.state.apply_outcome` writes it first).
        assert reviewed.kind == "concept_reviewed"
        assert reviewed.submission_id == view.id
        assert reviewed.payload["action"] == "entered"

    async def test_first_solve_is_kept(self, session_factory: Factory, seeded: Seeded) -> None:
        wrong = await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="9"))
        right = await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="10"))
        again = await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text=" 10 "))
        assert [wrong.verdict, right.verdict, again.verdict] == ["WA", "OK", "OK"]
        state = await state_of(session_factory, seeded[RECURSIVE_SUM])
        assert state is not None
        assert state.attempts == 3
        assert state.solved_attempt == 2
        assert state.solved_at == right.finished_at
        assert state.best_submission_id == right.id  # no instruction counts: the first OK
        payloads = [event.payload for event in await events(session_factory, "answer_submitted")]
        assert [p["first_solve"] for p in payloads] == [False, True, False]

    async def test_multi_and_match(self, session_factory: Factory, seeded: Seeded) -> None:
        multi = await answer(session_factory, seeded[TRUE_CONDITIONS], MultiAnswer(options=[0, 3]))
        assert multi.verdict == "WA"
        assert multi.result is not None
        assert multi.result.feedback.model_dump() == {  # type: ignore[union-attr]
            "type": "multi",
            "wrong": [3],
            "missed": 1,
            "explain": [{"option": 3, "text": TASKS[TRUE_CONDITIONS].options[3].explain}],  # type: ignore[union-attr]
        }
        async with session_factory() as session:
            view = await services.task_view(session, seeded[FUNCTION_TERMS])
        assert view.match is not None
        by_text = {item.text: item.id for item in view.match.right}
        pairs = TASKS[FUNCTION_TERMS].pairs  # type: ignore[union-attr]
        right = await answer(
            session_factory,
            seeded[FUNCTION_TERMS],
            MatchAnswer(right=[by_text[pair.right] for pair in pairs]),
        )
        assert right.verdict == "OK"

    async def test_predict_by_choice(self, session_factory: Factory, seeded: Seeded) -> None:
        task = TASKS[INTEGER_DIVISION]
        choices = predict_choices(task, PredictReference(expected=PREDICT_OUTPUT))  # type: ignore[arg-type]
        right = next(i for i, choice in enumerate(choices) if choice.output == PREDICT_OUTPUT)
        wrong = (right + 1) % len(choices)
        first = await answer(session_factory, seeded[INTEGER_DIVISION], PredictAnswer(choice=wrong))
        second = await answer(
            session_factory, seeded[INTEGER_DIVISION], PredictAnswer(choice=right)
        )
        assert (first.verdict, second.verdict) == ("WA", "OK")

    @pytest.mark.parametrize(
        ("name", "given", "code"),
        [
            (FORMAT, ChoiceAnswer(option=9), "malformed_answer"),
            (FORMAT, ShortAnswer(text="%d"), "malformed_answer"),
            (TRUE_CONDITIONS, MultiAnswer(options=[1, 1]), "malformed_answer"),
            (FUNCTION_TERMS, MatchAnswer(right=[0]), "malformed_answer"),
            (INTEGER_DIVISION, PredictAnswer(output="3\n2\n-3\n"), "malformed_answer"),
            (RECURSIVE_SUM, ShortAnswer(text="1\x000"), "nul_character"),
            (AVERAGE, ShortAnswer(text="10"), "not_a_question"),
        ],
    )
    async def test_malformed_answers_write_nothing(
        self, session_factory: Factory, seeded: Seeded, name: str, given: Any, code: str
    ) -> None:
        with pytest.raises(InvalidInput) as caught:
            await answer(session_factory, seeded[name], given)
        assert caught.value.code == code
        await nothing_written(session_factory)


# --------------------------------------------------------------------------------------
# Hints and the solution
# --------------------------------------------------------------------------------------


class TestHints:
    async def test_revealed_in_order_then_idempotent(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        hints = TASKS[AVERAGE].hints
        seen = []
        for _ in range(4):
            async with session_factory() as session:
                seen.append(await services.reveal_hint(session, seeded[AVERAGE]))
        assert [view.revealed for view in seen] == [hints[:1], hints[:2], hints, hints]
        assert all(view.total == 2 for view in seen)
        revealed = await events(session_factory, "hint_revealed")
        assert [event.payload["hint"] for event in revealed] == [1, 2]
        assert revealed[0].payload == {
            "type": "program",
            "version": 1,
            "hint": 1,
            "total": 2,
            "solved": False,
        }
        async with session_factory() as session:
            view = await services.task_view(session, seeded[AVERAGE])
        assert view.hints == hints

    async def test_task_without_hints(self, session_factory: Factory, seeded: Seeded) -> None:
        async with session_factory() as session:
            view = await services.reveal_hint(session, seeded[FORMAT])
        assert (view.total, view.revealed) == (0, [])
        assert await events(session_factory) == []


class TestSolution:
    async def test_reference_solution(self, session_factory: Factory, seeded: Seeded) -> None:
        views = []
        for _ in range(2):
            async with session_factory() as session:
                views.append(await services.reveal_solution(session, seeded[SECONDS]))
        assert views[0].source == TASKS[SECONDS].reference_source  # type: ignore[union-attr]
        assert views[0].first_viewed_at == views[1].first_viewed_at
        state = await state_of(session_factory, seeded[SECONDS])
        assert state is not None
        assert state.solution_viewed_at == views[0].first_viewed_at
        viewed = await events(session_factory, "solution_viewed")
        assert [event.payload["first"] for event in viewed] == [True, False]

    async def test_questions_have_none(self, session_factory: Factory, seeded: Seeded) -> None:
        with pytest.raises(InvalidInput, match="no_solution"):
            async with session_factory() as session:
                await services.reveal_solution(session, seeded[FORMAT])


# --------------------------------------------------------------------------------------
# Rating
# --------------------------------------------------------------------------------------


async def rate(factory: Factory, task_id: int, **given: Any) -> services.RatingView:
    async with factory() as session:
        return await services.rate_task(session, task_id, RatingInput(**given))


async def ratings(factory: Factory) -> list[db.TaskRating]:
    async with factory() as session:
        return list((await session.scalars(select(db.TaskRating))).all())


async def new_version(factory: Factory, task_id: int) -> None:
    """Make a copy of the task's current version the current one, as a changed import would."""
    async with factory() as session, session.begin():
        task = await session.get(db.Task, task_id)
        assert task is not None
        assert task.current_version_id is not None
        current = await session.get(db.TaskVersion, task.current_version_id)
        assert current is not None
        row = db.TaskVersion(
            task_id=task_id,
            version=current.version + 1,
            content_hash=current.content_hash + "-next",
            spec=current.spec,
            reference=current.reference,
        )
        session.add(row)
        await session.flush()
        task.current_version_id = row.id


class TestRating:
    async def test_needs_an_attempt_or_a_look_at_the_solution(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        async with session_factory() as session:
            await services.open_task(session, seeded[RECURSIVE_SUM])  # opening is not enough
        for name in (RECURSIVE_SUM, SECONDS):
            with pytest.raises(Conflict, match="not_attempted"):
                await rate(session_factory, seeded[name], difficulty="hard")
        assert await ratings(session_factory) == []
        assert await events(session_factory, "task_rated") == []

        await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="1"))
        assert (await rate(session_factory, seeded[RECURSIVE_SUM], difficulty="hard")).difficulty
        async with session_factory() as session:
            await services.reveal_solution(session, seeded[SECONDS])
        view = await rate(session_factory, seeded[SECONDS], usefulness="low")
        assert (view.difficulty, view.usefulness) == (None, "low")
        (_, given_up) = await events(session_factory, "task_rated")
        assert given_up.payload["attempts"] == 0
        assert given_up.payload["solution_viewed"] is True

    async def test_rated_then_changed_then_saved_unchanged(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        task_id = seeded[RECURSIVE_SUM]
        await answer(session_factory, task_id, ShortAnswer(text="1"))
        first = await rate(session_factory, task_id, difficulty="hard")
        assert (first.task_id, first.version) == (task_id, 1)
        assert (first.difficulty, first.usefulness, first.comment) == ("hard", None, None)
        assert first.created_at == first.updated_at

        # A rating replaces the previous one as a whole; the comment is trimmed.
        changed = await rate(
            session_factory, task_id, usefulness="high", comment="  Мало примеров.\n "
        )
        assert (changed.difficulty, changed.usefulness) == (None, "high")
        assert changed.comment == "Мало примеров."
        assert changed.created_at == first.created_at
        assert changed.updated_at > first.updated_at

        # The same answers again write nothing, not even an event.
        again = await rate(session_factory, task_id, usefulness="high", comment="Мало примеров.")
        assert again == changed
        assert len(await ratings(session_factory)) == 1

        rated = await events(session_factory, "task_rated")
        common = {"type": "short", "version": 1, "solved": False, "attempts": 1}
        assert [event.payload for event in rated] == [
            {
                **common,
                "difficulty": "hard",
                "usefulness": None,
                "comment": None,
                "first": True,
                "solution_viewed": False,
            },
            {
                **common,
                "difficulty": None,
                "usefulness": "high",
                "comment": "Мало примеров.",
                "first": False,
                "solution_viewed": False,
            },
        ]
        assert {event.task_id for event in rated} == {task_id}

        async with session_factory() as session:
            view = await services.task_view(session, task_id)
        assert view.can_rate
        assert view.rating == changed

    async def test_a_solved_task(self, session_factory: Factory, seeded: Seeded) -> None:
        await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="1"))
        await answer(session_factory, seeded[RECURSIVE_SUM], ShortAnswer(text="10"))
        await rate(session_factory, seeded[RECURSIVE_SUM], difficulty="normal", usefulness="high")
        (event,) = await events(session_factory, "task_rated")
        assert (event.payload["solved"], event.payload["attempts"]) == (True, 2)

    async def test_refusals_write_nothing(self, session_factory: Factory, seeded: Seeded) -> None:
        task_id = seeded[RECURSIVE_SUM]
        await answer(session_factory, task_id, ShortAnswer(text="1"))
        with pytest.raises(InvalidInput, match="empty_rating"):
            await rate(session_factory, task_id)
        with pytest.raises(InvalidInput, match="empty_rating"):
            await rate(session_factory, task_id, comment=" \n\t ")
        with pytest.raises(InputTooLarge) as too_large:
            await rate(session_factory, task_id, comment="я" * 2001)
        assert too_large.value.params == {"what": "comment", "size": 2001, "limit": 2000}
        with pytest.raises(InvalidInput, match="nul_character"):
            await rate(session_factory, task_id, difficulty="easy", comment="a\x00b")
        with pytest.raises(InvalidInput, match="invalid_unicode"):
            await rate(session_factory, task_id, comment="\ud800")
        with pytest.raises(NotFound):
            await rate(session_factory, 999_999, difficulty="easy")
        for wrong in ({"difficulty": "very"}, {"usefulness": "hard"}, {"stars": 5}):
            with pytest.raises(ValidationError):
                RatingInput(**wrong)
        assert await ratings(session_factory) == []
        assert await events(session_factory, "task_rated") == []

        # The limit counts characters: 2000 letters of two bytes each fit.
        view = await rate(session_factory, task_id, comment=" " + "я" * 2000 + " ")
        assert view.comment == "я" * 2000

    async def test_keeps_the_version_it_was_given_for(
        self, session_factory: Factory, seeded: Seeded
    ) -> None:
        task_id = seeded[RECURSIVE_SUM]
        await answer(session_factory, task_id, ShortAnswer(text="1"))
        await rate(session_factory, task_id, difficulty="easy")
        await new_version(session_factory, task_id)
        async with session_factory() as session:
            view = await services.task_view(session, task_id)
        assert (view.version, view.rating and view.rating.version) == (2, 1)
        # Saving the same answers does not move the rating to the new version...
        assert (await rate(session_factory, task_id, difficulty="easy")).version == 1
        # ...changing them does.
        assert (await rate(session_factory, task_id, difficulty="hard")).version == 2
        async with session_factory() as session:
            stored = await session.scalar(
                select(db.TaskVersion.version).join(
                    db.TaskRating, db.TaskRating.task_version_id == db.TaskVersion.id
                )
            )
        assert stored == 2
