"""User actions: submitting code, running it on one's own input, answering a question,
revealing a hint, revealing the solution, rating a task.

Each function is one transaction on a session that is not in one already, and writes the
matching event in it. Input is validated before anything is written; a refusal raises a
`clern.services.errors.ServiceError` and writes nothing.

Nothing here runs code: `submit` and `run_custom` only queue a submission for the runner.
"""

from datetime import datetime
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from clern.db import models as db
from clern.judge.questions import Answer, AnswerError, check_answer
from clern.judge.result import PredictReference
from clern.services.catalog import LoadedTask, load_task, read_rating
from clern.services.days import Zone
from clern.services.errors import Conflict, InputTooLarge, InvalidInput, QueueFull
from clern.services.events import EventKind, record
from clern.services.queue import QUEUED_CHANNEL, busy_count, lock_queue_limit, notify
from clern.services.results import SubmissionView, build_submission_view
from clern.services.review import review_note
from clern.services.state import apply_outcome, can_rate, database_now, lock_state
from clern.services.storage import storable_json
from clern.services.views import (
    FeltDifficulty,
    FeltUsefulness,
    RatingView,
    build_rating_view,
    parsons_blocks,
)
from clern.tasks.models import (
    INPUT_LIMIT,
    SOURCE_LIMIT,
    ChoiceTask,
    CodeTask,
    CodeTaskBase,
    FillTask,
    FixTask,
    FunctionTask,
    MatchTask,
    MultiTask,
    ParsonsTask,
    PredictTask,
    ProgramTask,
    ShortTask,
)

DEFAULT_QUEUE_LIMIT: Final = 5


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CodeInput(_Model):
    """Code for a code task; exactly the field its type takes:

    - `program`, `function`, `fix`: `source`, the user's C source;
    - `fill`: `fillings`, one per blank, in blank order;
    - `parsons`: `order`, ids of the view's blocks in the chosen order, each at most once.
    """

    source: str | None = None
    fillings: list[str] | None = None
    order: list[int] | None = Field(default=None, max_length=10_000)


class RunInput(CodeInput):
    """Code as for `CodeInput`, plus the input to run it on."""

    stdin: str = ""


class HintsView(_Model):
    total: int
    revealed: list[str]
    """Revealed hints in order."""


class SolutionView(_Model):
    task_id: int
    type: str
    source: str
    """The reference solution: the complete user part (`fill`: the filled template)."""
    first_viewed_at: datetime


class RatingInput(_Model):
    """How a task felt. Any of the three may be left out, but not all of them; a rating
    replaces the previous one as a whole. The comment is trimmed, at most
    `clern.db.models.RATING_COMMENT_LIMIT` characters; an empty one counts as none."""

    difficulty: FeltDifficulty | None = None
    usefulness: FeltUsefulness | None = None
    comment: str | None = None


# --------------------------------------------------------------------------------------
# Input checks
# --------------------------------------------------------------------------------------


def _check_text(what: str, text: str, limit: int) -> None:
    """Refuse text that is too large or that the database cannot store."""
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise InvalidInput("invalid_unicode", field=what) from None
    if size > limit:
        raise InputTooLarge(what, size, limit)
    if "\x00" in text:
        raise InvalidInput("nul_character", field=what)


def _comment(text: str | None) -> str | None:
    """A rating's comment as stored: trimmed, None when empty. Limited in characters."""
    if text is None:
        return None
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidInput("invalid_unicode", field="comment") from None
    if "\x00" in text:
        raise InvalidInput("nul_character", field="comment")
    text = text.strip()
    if len(text) > db.RATING_COMMENT_LIMIT:
        raise InputTooLarge("comment", len(text), db.RATING_COMMENT_LIMIT)
    return text or None


def _expected_field(task: CodeTask) -> str:
    if isinstance(task, FillTask):
        return "fillings"
    if isinstance(task, ParsonsTask):
        return "order"
    return "source"


def assemble(task: CodeTask, code: CodeInput) -> tuple[str, dict[str, Any]]:
    """The complete source for `code`, and the input as stored. Raises `InvalidInput` or
    `InputTooLarge` when `code` does not fit `task`."""
    expected = _expected_field(task)
    given = {name for name in ("source", "fillings", "order") if getattr(code, name) is not None}
    if given != {expected}:
        raise InvalidInput("wrong_input_shape", type=task.type, expected=expected)

    if isinstance(task, ProgramTask | FunctionTask | FixTask):
        assert code.source is not None
        _check_text("source", code.source, SOURCE_LIMIT)
        return code.source, {"source": code.source}

    if isinstance(task, FillTask):
        assert code.fillings is not None
        if len(code.fillings) != len(task.blanks):
            raise InvalidInput(
                "wrong_blank_count", expected=len(task.blanks), given=len(code.fillings)
            )
        for filling in code.fillings:
            _check_text("fillings", filling, SOURCE_LIMIT)
        source = task.fill(code.fillings)
        _check_text("source", source, SOURCE_LIMIT)
        return source, {"fillings": list(code.fillings)}

    assert isinstance(task, ParsonsTask)
    assert code.order is not None
    blocks = parsons_blocks(task)
    if not code.order:
        raise InvalidInput("empty_order")
    if len(set(code.order)) != len(code.order):
        raise InvalidInput("repeated_block")
    unknown = [block for block in code.order if not 0 <= block < len(blocks)]
    if unknown:
        raise InvalidInput("unknown_block", ids=unknown[:10])
    source = ParsonsTask.assemble([blocks[block].line for block in code.order])
    _check_text("source", source, SOURCE_LIMIT)
    return source, {"order": list(code.order)}


def _code_task(loaded: LoadedTask) -> CodeTask:
    task = loaded.stored.task
    if not isinstance(task, CodeTaskBase):
        raise InvalidInput("not_a_code_task", type=task.type)
    return task


def _open_for_work(loaded: LoadedTask) -> None:
    if loaded.archived:
        raise Conflict("task_archived", task_id=loaded.row.id)


async def _check_queue(session: AsyncSession, limit: int) -> None:
    await lock_queue_limit(session)
    if await busy_count(session) >= limit:
        raise QueueFull(limit)


async def _view(session: AsyncSession, loaded: LoadedTask, row: db.Submission) -> SubmissionView:
    await session.flush()
    await session.refresh(row)
    note = await review_note(session, row.id) if row.status == "done" else None
    return build_submission_view(row, loaded.version.version, loaded.stored, note)


# --------------------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------------------


async def submit(
    session: AsyncSession, task_id: int, code: CodeInput, *, queue_limit: int = DEFAULT_QUEUE_LIMIT
) -> SubmissionView:
    """Queue `code` for judging against the task's current version, as the next attempt."""
    async with session.begin():
        loaded = await load_task(session, task_id)
        task = _code_task(loaded)
        _open_for_work(loaded)
        source, stored_input = assemble(task, code)
        await _check_queue(session, queue_limit)
        state = await lock_state(session, task_id)
        state.attempts += 1
        row = db.Submission(
            task_id=task_id,
            task_version_id=loaded.version.id,
            kind="submit",
            status="queued",
            attempt=state.attempts,
            input=stored_input,
            source=source,
        )
        session.add(row)
        await session.flush()
        record(
            session,
            EventKind.SUBMISSION_CREATED,
            {
                "type": task.type,
                "version": loaded.version.version,
                "attempt": row.attempt,
                "source_bytes": len(source.encode()),
            },
            task_id=task_id,
            submission_id=row.id,
        )
        await notify(session, QUEUED_CHANNEL, row.id)
        return await _view(session, loaded, row)


async def run_custom(
    session: AsyncSession, task_id: int, code: RunInput, *, queue_limit: int = DEFAULT_QUEUE_LIMIT
) -> SubmissionView:
    """Queue `code` to be built and run once on the user's own `stdin`. Not an attempt."""
    async with session.begin():
        loaded = await load_task(session, task_id)
        task = _code_task(loaded)
        _open_for_work(loaded)
        source, stored_input = assemble(task, code)
        _check_text("stdin", code.stdin, INPUT_LIMIT)
        await _check_queue(session, queue_limit)
        row = db.Submission(
            task_id=task_id,
            task_version_id=loaded.version.id,
            kind="run",
            status="queued",
            attempt=None,
            input={**stored_input, "stdin": code.stdin},
            source=source,
        )
        session.add(row)
        await session.flush()
        record(
            session,
            EventKind.RUN_CREATED,
            {
                "type": task.type,
                "version": loaded.version.version,
                "source_bytes": len(source.encode()),
                "stdin_bytes": len(code.stdin.encode()),
            },
            task_id=task_id,
            submission_id=row.id,
        )
        await notify(session, QUEUED_CHANNEL, row.id)
        return await _view(session, loaded, row)


async def answer(
    session: AsyncSession, task_id: int, given: Answer, *, zone: Zone = None
) -> SubmissionView:
    """Check an answer to a question task at once and store it as the next attempt. `zone`
    is the learner's time zone for the review schedule (None: the system's local zone)."""
    async with session.begin():
        loaded = await load_task(session, task_id)
        task = loaded.stored.task
        if not isinstance(task, PredictTask | ChoiceTask | MultiTask | MatchTask | ShortTask):
            raise InvalidInput("not_a_question", type=task.type)
        _open_for_work(loaded)
        for name in ("text", "output"):
            value = getattr(given, name, None)
            if isinstance(value, str):
                _check_text(name, value, SOURCE_LIMIT)
        reference = loaded.stored.reference
        try:
            result = check_answer(
                task, given, reference if isinstance(reference, PredictReference) else None
            )
        except AnswerError as error:
            raise InvalidInput("malformed_answer", type=task.type, detail=str(error)) from None

        now = await database_now(session)
        state = await lock_state(session, task_id)
        state.attempts += 1
        row = db.Submission(
            task_id=task_id,
            task_version_id=loaded.version.id,
            kind="answer",
            status="done",
            attempt=state.attempts,
            input=given.model_dump(mode="json"),
            source=None,
            verdict=result.verdict.value,
            result=storable_json(result.model_dump(mode="json")),
            started_at=now,
            finished_at=now,
        )
        session.add(row)
        await session.flush()
        change = await apply_outcome(session, state, row, now, zone=zone)
        record(
            session,
            EventKind.ANSWER_SUBMITTED,
            {
                "type": task.type,
                "version": loaded.version.version,
                "attempt": row.attempt,
                "verdict": result.verdict.value,
                "first_solve": change.first_solve,
            },
            task_id=task_id,
            submission_id=row.id,
        )
        return await _view(session, loaded, row)


async def reveal_hint(session: AsyncSession, task_id: int) -> HintsView:
    """Reveal the next hint, in order. With every hint revealed, nothing changes."""
    async with session.begin():
        loaded = await load_task(session, task_id)
        hints = loaded.stored.task.hints
        state = await lock_state(session, task_id)
        revealed = min(state.hints_revealed, len(hints))
        if revealed < len(hints):
            revealed += 1
            state.hints_revealed = revealed
            record(
                session,
                EventKind.HINT_REVEALED,
                {
                    "type": loaded.stored.task.type,
                    "version": loaded.version.version,
                    "hint": revealed,
                    "total": len(hints),
                    "solved": state.solved_at is not None,
                },
                task_id=task_id,
            )
        return HintsView(total=len(hints), revealed=list(hints[:revealed]))


async def reveal_solution(session: AsyncSession, task_id: int) -> SolutionView:
    """The reference solution of a code task; the first view is remembered."""
    async with session.begin():
        loaded = await load_task(session, task_id)
        task = loaded.stored.task
        if not isinstance(task, CodeTaskBase):
            raise InvalidInput("no_solution", type=task.type)
        now = await database_now(session)
        state = await lock_state(session, task_id)
        first = state.solution_viewed_at is None
        if first:
            state.solution_viewed_at = now
        record(
            session,
            EventKind.SOLUTION_VIEWED,
            {
                "type": task.type,
                "version": loaded.version.version,
                "first": first,
                "solved": state.solved_at is not None,
                "attempts": state.attempts,
            },
            task_id=task_id,
        )
        return SolutionView(
            task_id=task_id,
            type=task.type,
            source=task.reference_source,
            first_viewed_at=state.solution_viewed_at,
        )


async def rate_task(session: AsyncSession, task_id: int, given: RatingInput) -> RatingView:
    """Rate a task, or change its rating, against the task's current version.

    Only a task the user has worked on can be rated (`clern.services.state.can_rate`),
    else `Conflict("not_attempted")`; a rating with nothing in it is `empty_rating`. A
    save that changes nothing writes nothing, not even an event, and keeps the version
    the rating was given for.
    """
    comment = _comment(given.comment)
    if given.difficulty is None and given.usefulness is None and comment is None:
        raise InvalidInput("empty_rating")
    async with session.begin():
        loaded = await load_task(session, task_id)
        # The state's lock orders every change of the task, the rating's included.
        state = await lock_state(session, task_id)
        if not can_rate(state):
            raise Conflict("not_attempted", task_id=task_id)
        row = await session.get(db.TaskRating, task_id, populate_existing=True)
        answers = (given.difficulty, given.usefulness, comment)
        if row is not None and (row.difficulty, row.usefulness, row.comment) == answers:
            current = await read_rating(session, task_id)
            assert current is not None
            return current
        now = await database_now(session)
        first = row is None
        if row is None:
            row = db.TaskRating(task_id=task_id, created_at=now)
            session.add(row)
        row.task_version_id = loaded.version.id
        row.difficulty, row.usefulness, row.comment = answers
        row.updated_at = now
        record(
            session,
            EventKind.TASK_RATED,
            {
                "type": loaded.stored.task.type,
                "version": loaded.version.version,
                "difficulty": given.difficulty,
                "usefulness": given.usefulness,
                "comment": comment,
                "first": first,
                "solved": state.solved_at is not None,
                "attempts": state.attempts,
                "solution_viewed": state.solution_viewed_at is not None,
            },
            task_id=task_id,
        )
        await session.flush()
        return build_rating_view(row, loaded.version.version)
