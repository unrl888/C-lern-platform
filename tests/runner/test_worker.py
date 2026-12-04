"""The runner's worker on the real schema, with a scripted fake judge.

Every test that starts `Worker.run()` does it through `running()`, which always stops the
worker, releases the judge's gate and waits for (or cancels) the task, also on failure.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern import services
from clern.db import models as db
from clern.judge.checkers import CheckOutcome, CheckResult, Mismatch, MismatchUnit
from clern.judge.result import JudgeResult
from clern.judge.verdicts import Verdict
from clern.runner import Worker
from clern.runner.jobs import claim_next, failure, finish
from clern.services import CodeInput, RunInput
from clern.services.listen import driver_dsn
from clern.services.queue import FINISHED_CHANNEL
from clern.services.results import PublicJudgeResult, PublicRunResult

from ..services.support import (
    AVERAGE,
    BINARY,
    DIGIT_SUM,
    SUM_TO_N,
    ScriptedJudge,
    Seeded,
    judge_result,
    outcome,
    set_spec,
)

pytestmark = [pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

Factory = async_sessionmaker[AsyncSession]


def source(n: int) -> str:
    return f"int main(void) {{ return {n}; }}\n"


async def submit(factory: Factory, task_id: int, text: str) -> int:
    async with factory() as session:
        view = await services.submit(session, task_id, CodeInput(source=text), queue_limit=100)
    return view.id


async def row(factory: Factory, submission_id: int) -> db.Submission:
    async with factory() as session:
        found = await session.get(db.Submission, submission_id)
    assert found is not None
    return found


async def state_of(factory: Factory, task_id: int) -> db.TaskState | None:
    async with factory() as session:
        return await session.get(db.TaskState, task_id)


async def events(factory: Factory, kind: str) -> list[db.Event]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(db.Event).where(db.Event.kind == kind).order_by(db.Event.id)
                )
            ).all()
        )


def make_worker(factory: Factory, judge: ScriptedJudge, url: str, **options: Any) -> Worker:
    return Worker(factory, judge, url, **options)


@contextlib.asynccontextmanager
async def running(worker: Worker, judge: ScriptedJudge) -> AsyncIterator[asyncio.Task[None]]:
    task = asyncio.create_task(worker.run())
    try:
        yield task
    finally:
        worker.stop()
        if judge.gate is not None:
            judge.gate.set()
        try:
            await asyncio.wait_for(asyncio.shield(task), 10)
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise


async def until(condition: Any, within_s: float = 5.0) -> None:
    """Wait until `await condition()` (a database read) is true."""
    async with asyncio.timeout(within_s):
        while not await condition():  # noqa: ASYNC110 - polls the database, no event to wait on
            await asyncio.sleep(0.02)


# --------------------------------------------------------------------------------------
# One job at a time
# --------------------------------------------------------------------------------------


async def test_claims_the_oldest_first(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    ids = [
        await submit(session_factory, seeded[BINARY], source(1)),
        await submit(session_factory, seeded[AVERAGE], source(2)),
        await submit(session_factory, seeded[BINARY], source(3)),
    ]
    judge = ScriptedJudge()
    worker = make_worker(session_factory, judge, app_database_url)
    async with worker.connected():
        processed = [await worker.process_next() for _ in range(4)]
    assert processed == [*ids, None]
    assert [call.source for call in judge.calls] == [source(1), source(2), source(3)]
    assert [call.task_id for call in judge.calls] == ["binary", "average", "binary"]


async def test_stores_the_outcome(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    submission_id = await submit(session_factory, seeded[AVERAGE], source(1))
    finished: asyncio.Queue[str] = asyncio.Queue()
    listener = await asyncpg.connect(driver_dsn(app_database_url))
    try:
        await listener.add_listener(FINISHED_CHANNEL, lambda *args: finished.put_nowait(args[3]))
        worker = make_worker(session_factory, ScriptedJudge(), app_database_url)
        async with worker.connected():
            await worker.process_next()
        assert await asyncio.wait_for(finished.get(), 5) == str(submission_id)
    finally:
        await listener.close()

    stored = await row(session_factory, submission_id)
    assert (stored.status, stored.verdict, stored.error) == ("done", "OK", None)
    assert stored.started_at is not None
    assert stored.finished_at is not None
    assert stored.created_at <= stored.started_at <= stored.finished_at
    assert (stored.cpu_time_ms, stored.max_rss_kb, stored.instructions) == (3.0, 2048, 1000)
    assert stored.failed_test is None
    assert JudgeResult.model_validate_json(_json(stored.result)) == judge_result()

    state = await state_of(session_factory, seeded[AVERAGE])
    assert state is not None
    assert (state.attempts, state.solved_attempt, state.best_submission_id) == (
        1,
        1,
        submission_id,
    )
    assert state.solved_at == stored.finished_at
    (event,) = await events(session_factory, "submission_judged")
    assert (event.task_id, event.submission_id) == (seeded[AVERAGE], submission_id)
    payload = dict(event.payload)
    assert payload.pop("queue_ms") >= 0
    assert payload == {
        "type": "program",
        "version": 1,
        "status": "done",
        "error": None,
        "attempt": 1,
        "verdict": "OK",
        "failed_test": None,
        "phase": None,
        "compile_ok": True,
        "violations": [],
        "sanitizer": None,
        "cpu_time_ms": 3.0,
        "max_rss_kb": 2048,
        "instructions": 1000,
        "duration_ms": 250.0,
        "first_solve": True,
        "best": True,
    }


def _json(value: Any) -> str:
    import json

    return json.dumps(value)


async def test_first_solve_then_worse_then_better(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    judge = ScriptedJudge(
        by_source={
            source(1): judge_result(Verdict.WA),
            source(2): judge_result(instructions=1000),
            source(3): judge_result(instructions=2000),
            source(4): judge_result(instructions=500),
            source(5): judge_result(instructions=None),
        }
    )
    worker = make_worker(session_factory, judge, app_database_url)
    ids = []
    best = []
    async with worker.connected():
        for n in range(1, 6):
            ids.append(await submit(session_factory, seeded[AVERAGE], source(n)))
            await worker.process_next()
            state = await state_of(session_factory, seeded[AVERAGE])
            assert state is not None
            best.append(state.best_submission_id)
    first_ok = await row(session_factory, ids[1])
    state = await state_of(session_factory, seeded[AVERAGE])
    assert state is not None
    assert state.attempts == 5
    assert state.solved_attempt == 2
    assert state.solved_at == first_ok.finished_at
    # Fewer instructions win; more, or no count at all, never replace the best.
    assert best == [None, ids[1], ids[1], ids[3], ids[3]]
    judged = await events(session_factory, "submission_judged")
    assert [e.payload["first_solve"] for e in judged] == [False, True, False, False, False]
    assert [e.payload["best"] for e in judged] == [False, True, False, True, False]


async def test_ok_without_counts_keeps_the_first(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    judge = ScriptedJudge(queue=[judge_result(instructions=None), judge_result(instructions=None)])
    worker = make_worker(session_factory, judge, app_database_url)
    first = await submit(session_factory, seeded[BINARY], source(1))
    await submit(session_factory, seeded[BINARY], source(2))
    async with worker.connected():
        await worker.process_next()
        await worker.process_next()
    state = await state_of(session_factory, seeded[BINARY])
    assert state is not None
    assert state.best_submission_id == first


async def test_a_run(session_factory: Factory, seeded: Seeded, app_database_url: str) -> None:
    async with session_factory() as session:
        view = await services.run_custom(
            session, seeded[DIGIT_SUM], RunInput(source="int digit_sum(int n);", stdin="123\n")
        )
    judge = ScriptedJudge()
    worker = make_worker(session_factory, judge, app_database_url)
    async with worker.connected():
        assert await worker.process_next() == view.id
    (call,) = judge.calls
    assert (call.method, call.task_id, call.stdin) == ("run_custom", "digit-sum", b"123\n")
    stored = await row(session_factory, view.id)
    assert (stored.status, stored.verdict, stored.attempt) == ("done", None, None)
    assert (stored.cpu_time_ms, stored.max_rss_kb) == (1.0, 1000)
    assert await state_of(session_factory, seeded[DIGIT_SUM]) is None
    (event,) = await events(session_factory, "run_finished")
    assert event.payload["status"] == "done"
    assert event.payload["run_status"] == "exited"
    async with session_factory() as session:
        public = await services.get_submission(session, view.id)
    assert isinstance(public.result, PublicRunResult)
    assert public.result.stdout == "123\n"


# --------------------------------------------------------------------------------------
# Failures
# --------------------------------------------------------------------------------------


async def test_judge_exception_fails_only_that_submission(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    judge = ScriptedJudge(by_source={source(1): RuntimeError("the sandbox exploded")})
    first = await submit(session_factory, seeded[AVERAGE], source(1))
    second = await submit(session_factory, seeded[AVERAGE], source(2))
    worker = make_worker(session_factory, judge, app_database_url)
    async with worker.connected():
        await worker.process_next()
        await worker.process_next()
    failed = await row(session_factory, first)
    assert (failed.status, failed.verdict, failed.result) == ("error", None, None)
    assert failed.error == "judge_error: RuntimeError: the sandbox exploded"
    assert (await row(session_factory, second)).verdict == "OK"
    state = await state_of(session_factory, seeded[AVERAGE])
    assert state is not None
    assert state.solved_attempt == 2
    first_event = (await events(session_factory, "submission_judged"))[0]
    assert first_event.payload["status"] == "error"
    assert first_event.payload["error"] == "judge_error"


async def test_internal_error_verdict_is_an_error_status(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    judge = ScriptedJudge(queue=[judge_result(Verdict.IE, error="sandbox_error: no image")])
    submission_id = await submit(session_factory, seeded[AVERAGE], source(1))
    async with (worker := make_worker(session_factory, judge, app_database_url)).connected():
        await worker.process_next()
    stored = await row(session_factory, submission_id)
    assert (stored.status, stored.verdict) == ("error", "IE")
    assert stored.error == "sandbox_error: no image"
    assert stored.result is not None


async def test_a_spec_that_does_not_validate(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    broken = await submit(session_factory, seeded[SUM_TO_N], source(1))
    fine = await submit(session_factory, seeded[AVERAGE], source(2))
    await set_spec(session_factory, seeded[SUM_TO_N], {"type": "program", "id": "sum-to-n"})
    judge = ScriptedJudge()
    async with (worker := make_worker(session_factory, judge, app_database_url)).connected():
        await worker.process_next()
        await worker.process_next()
    stored = await row(session_factory, broken)
    assert stored.status == "error"
    assert stored.error is not None
    assert stored.error.startswith("invalid_task: task 'sum-to-n'")
    assert "does not validate" in stored.error
    assert [call.source for call in judge.calls] == [source(2)]
    assert (await row(session_factory, fine)).status == "done"


async def test_job_timeout(session_factory: Factory, seeded: Seeded, app_database_url: str) -> None:
    judge = ScriptedJudge(gate=asyncio.Event())
    submission_id = await submit(session_factory, seeded[AVERAGE], source(1))
    worker = make_worker(session_factory, judge, app_database_url, job_timeout_s=0.3)
    try:
        async with worker.connected():
            await worker.process_next()
    finally:
        judge.gate.set()  # type: ignore[union-attr]
    stored = await row(session_factory, submission_id)
    assert stored.status == "error"
    assert stored.error == "timeout: the judge did not finish within 0.3 s"


async def test_nul_characters_in_results_are_stored(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    mismatch = CheckResult(
        outcome=CheckOutcome.WRONG_ANSWER,
        mismatch=Mismatch(unit=MismatchUnit.LINE, index=1, expected="a\x00b", actual="\x00"),
    )
    result = judge_result(
        Verdict.WA,
        tests=[outcome(0, Verdict.WA, stdout=b"a\x00b\n", check=mismatch)],
        compile_output="warning: \x00 in source\n",
    )
    judge = ScriptedJudge(by_source={source(1): result, source(2): RuntimeError("bad \x00 byte")})
    first = await submit(session_factory, seeded[AVERAGE], source(1))
    second = await submit(session_factory, seeded[AVERAGE], source(2))
    async with (worker := make_worker(session_factory, judge, app_database_url)).connected():
        await worker.process_next()
        await worker.process_next()

    stored = await row(session_factory, first)
    assert (stored.status, stored.verdict) == ("done", "WA")
    async with session_factory() as session:
        view = await services.get_submission(session, first)
    assert isinstance(view.result, PublicJudgeResult)
    assert view.result.debug is not None
    assert view.result.debug.compile.output == "warning: � in source\n"
    test = view.result.debug.tests[0]
    assert test.stdout == "a\x00b\n"  # bytes travel as base64: kept exactly
    assert test.check is not None
    assert test.check.mismatch is not None
    assert test.check.mismatch.expected == "a�b"
    errored = await row(session_factory, second)
    assert errored.status == "error"
    assert errored.error == "judge_error: RuntimeError: bad � byte"


async def test_an_outcome_is_dropped_when_the_claim_was_taken_over(
    session_factory: Factory, seeded: Seeded
) -> None:
    submission_id = await submit(session_factory, seeded[AVERAGE], source(1))
    locks: list[int] = []

    async def lock(sid: int) -> bool:
        locks.append(sid)
        return True

    async def unlock(sid: int) -> None:
        locks.remove(sid)

    claimed = await claim_next(session_factory, lock, unlock)
    assert claimed is not None
    assert claimed.id == submission_id
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Submission)
            .where(db.Submission.id == submission_id)
            .values(started_at=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, 1))
        )
    assert not await finish(session_factory, claimed, failure("x", "y"))
    assert (await row(session_factory, submission_id)).status == "running"


# --------------------------------------------------------------------------------------
# Several workers, crashes
# --------------------------------------------------------------------------------------


async def test_two_workers_never_take_the_same_submission(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    first = await submit(session_factory, seeded[AVERAGE], source(1))
    second = await submit(session_factory, seeded[AVERAGE], source(2))
    judge_a = ScriptedJudge(gate=asyncio.Event())
    judge_b = ScriptedJudge(gate=asyncio.Event())
    worker_a = make_worker(session_factory, judge_a, app_database_url)
    worker_b = make_worker(session_factory, judge_b, app_database_url)
    async with worker_a.connected(), worker_b.connected():
        job_a = asyncio.create_task(worker_a.process_next())
        try:
            await asyncio.wait_for(judge_a.started.wait(), 5)
            job_b = asyncio.create_task(worker_b.process_next())
            try:
                await asyncio.wait_for(judge_b.started.wait(), 5)
                # B recovers nothing: A's submission and its own are both alive (its
                # own lock is re-entrant, so this checks that B knows what it owns).
                recovery = await worker_b.recover()
                assert recovery.skipped == [first, second]
                assert recovery.requeued == []
                assert recovery.failed == []
            finally:
                judge_b.gate.set()  # type: ignore[union-attr]
                assert await job_b == second
        finally:
            judge_a.gate.set()  # type: ignore[union-attr]
            assert await job_a == first
    assert [c.source for c in judge_a.calls] == [source(1)]
    assert [c.source for c in judge_b.calls] == [source(2)]


async def test_many_workers_judge_each_submission_once(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    ids = [await submit(session_factory, seeded[BINARY], source(n)) for n in range(9)]
    judges = [ScriptedJudge() for _ in range(3)]
    workers = [make_worker(session_factory, judge, app_database_url) for judge in judges]

    async def drain(worker: Worker) -> list[int]:
        done = []
        async with worker.connected():
            while (submission_id := await worker.process_next()) is not None:
                done.append(submission_id)
        return done

    results = await asyncio.gather(*(drain(worker) for worker in workers))
    processed = [sid for done in results for sid in done]
    assert sorted(processed) == ids
    assert sorted(call.source for judge in judges for call in judge.calls) == sorted(
        source(n) for n in range(9)
    )


async def test_recovery_requeues_once_then_fails(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    submission_id = await submit(session_factory, seeded[AVERAGE], source(1))

    async def crash() -> None:
        """Leave the submission `running` as a dead runner would."""
        async with session_factory() as session, session.begin():
            await session.execute(
                update(db.Submission)
                .where(db.Submission.id == submission_id)
                .values(status="running", started_at=func.now())
            )

    worker = make_worker(session_factory, ScriptedJudge(), app_database_url)
    async with worker.connected():
        await crash()
        first = await worker.recover()
        assert (first.requeued, first.failed, first.skipped) == ([submission_id], [], [])
        stored = await row(session_factory, submission_id)
        assert (stored.status, stored.started_at) == ("queued", None)

        await crash()
        second = await worker.recover()
        assert (second.requeued, second.failed) == ([], [submission_id])
    stored = await row(session_factory, submission_id)
    assert stored.status == "error"
    assert stored.error is not None
    assert stored.error.startswith("interrupted:")
    requeued = await events(session_factory, "submission_requeued")
    assert [e.payload for e in requeued] == [
        {"kind": "submit", "type": "program", "reason": "runner_died"}
    ]
    (failed,) = await events(session_factory, "submission_judged")
    assert failed.payload["error"] == "interrupted"


async def test_run_recovers_at_start(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    submission_id = await submit(session_factory, seeded[AVERAGE], source(1))
    async with session_factory() as session, session.begin():
        await session.execute(
            update(db.Submission)
            .where(db.Submission.id == submission_id)
            .values(status="running", started_at=func.now())
        )
    judge = ScriptedJudge()
    worker = make_worker(session_factory, judge, app_database_url, poll_interval_s=60)
    async with running(worker, judge):
        await until(lambda: _status_is(session_factory, submission_id, "done"))
    assert [call.source for call in judge.calls] == [source(1)]


async def _status_is(factory: Factory, submission_id: int, status: str) -> bool:
    return (await row(factory, submission_id)).status == status


# --------------------------------------------------------------------------------------
# The loop: waking up, polling, stopping
# --------------------------------------------------------------------------------------


async def test_wakes_up_on_notification(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    judge = ScriptedJudge()
    worker = make_worker(session_factory, judge, app_database_url, poll_interval_s=60)
    async with running(worker, judge):
        await asyncio.sleep(0.3)  # idle, waiting
        submission_id = await submit(session_factory, seeded[AVERAGE], source(1))
        await until(lambda: _status_is(session_factory, submission_id, "done"), within_s=3)


async def test_polls_when_a_notification_is_lost(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    judge = ScriptedJudge()
    worker = make_worker(session_factory, judge, app_database_url, poll_interval_s=0.3)
    async with running(worker, judge):
        await asyncio.sleep(0.2)
        async with session_factory() as session, session.begin():
            task = await session.get_one(db.Task, seeded[AVERAGE])
            silent = db.Submission(
                task_id=task.id,
                task_version_id=task.current_version_id,
                kind="submit",
                status="queued",
                attempt=1,
                input={"source": source(1)},
                source=source(1),
            )
            session.add(silent)  # no NOTIFY
        await until(lambda: _status_is(session_factory, silent.id, "done"), within_s=3)


async def test_stops_after_the_job_in_hand(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    first = await submit(session_factory, seeded[AVERAGE], source(1))
    second = await submit(session_factory, seeded[AVERAGE], source(2))
    judge = ScriptedJudge(gate=asyncio.Event())
    worker = make_worker(session_factory, judge, app_database_url, poll_interval_s=60)
    async with running(worker, judge) as task:
        await asyncio.wait_for(judge.started.wait(), 5)
        worker.stop()
        await asyncio.sleep(0.3)
        assert not task.done()  # still judging the first
        judge.gate.set()  # type: ignore[union-attr]
        await asyncio.wait_for(asyncio.shield(task), 5)
    assert (await row(session_factory, first)).status == "done"
    assert (await row(session_factory, second)).status == "queued"
    assert len(judge.calls) == 1


async def test_stop_while_idle_is_immediate(
    session_factory: Factory, seeded: Seeded, app_database_url: str
) -> None:
    judge = ScriptedJudge()
    worker = make_worker(session_factory, judge, app_database_url, poll_interval_s=60)
    async with running(worker, judge) as task:
        await asyncio.sleep(0.2)
        worker.stop()
        await asyncio.wait_for(asyncio.shield(task), 2)


async def test_keeps_retrying_without_a_database(session_factory: Factory) -> None:
    judge = ScriptedJudge()
    worker = make_worker(
        session_factory, judge, "postgresql+asyncpg://clern:clern@127.0.0.1:1/none"
    )
    async with running(worker, judge) as task:
        await asyncio.sleep(0.5)
        assert not task.done()
        worker.stop()
        await asyncio.wait_for(asyncio.shield(task), 2)
