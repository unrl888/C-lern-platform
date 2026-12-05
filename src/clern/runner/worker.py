"""The runner's loop: claim the oldest queued submission, judge it, store the outcome, repeat.

- One job at a time. The database is touched only in short transactions before and after
  judging (`clern.runner.jobs`); nothing is held open while the judge works.
- Woken at once by `NOTIFY` on `clern.services.queue.QUEUED_CHANNEL`, received on a
  dedicated connection that also carries the ownership locks; the queue is re-checked every
  `poll_interval_s` anyway, so a lost notification only delays.
- A judge that raises, hangs past `job_timeout_s`, or a task version that does not load
  fails that submission (status `error`) and the loop goes on.
- `stop()` (SIGTERM/SIGINT in `python -m clern.runner`) lets the job in hand finish.
- A lost database connection is retried with back-off; at every (re)connection the runner
  first recovers submissions left `running` by a dead runner.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from clern.content.stored import StoredTaskError, course_for_judging, load_task_version
from clern.judge.result import Judge, ReferenceData
from clern.log import get_logger
from clern.runner.jobs import (
    Claimed,
    Outcome,
    Recovery,
    claim_next,
    failure,
    finish,
    judged,
    ran,
    recover,
)
from clern.services.days import Zone
from clern.services.listen import Listener
from clern.services.queue import QUEUED_CHANNEL, RUNNING_LOCK_NAMESPACE, running_lock_key
from clern.tasks.models import CodeTaskBase

STORE_RETRY_DELAYS_S: Final = (1.0, 2.0, 5.0, 10.0)
"""Waits between attempts to store an outcome while the database is unavailable."""
RECONNECT_MAX_DELAY_S: Final = 30.0

log = get_logger(__name__)


class Worker:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        judge: Judge,
        database_url: str,
        *,
        poll_interval_s: float = 30.0,
        job_timeout_s: float = 900.0,
        zone: Zone = None,
    ) -> None:
        self.session_factory = session_factory
        self.judge = judge
        self.poll_interval_s = poll_interval_s
        self.job_timeout_s = job_timeout_s
        self.zone = zone
        """The learner's time zone for the review schedule; None: the system's local zone."""
        self._listener = Listener(
            database_url, [QUEUED_CHANNEL], self._on_queued, application_name="clern-runner"
        )
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._owned: set[int] = set()
        """Submissions this worker has claimed and not finished."""

    # -- control ----------------------------------------------------------------------

    def stop(self) -> None:
        """Finish the job in hand (if any), then make `run` return."""
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def _on_queued(self, _channel: str, _payload: str) -> None:
        self._wake.set()

    # -- the dedicated connection -----------------------------------------------------

    @contextlib.asynccontextmanager
    async def connected(self) -> AsyncIterator[None]:
        """Open the listening connection (which also carries the ownership locks)."""
        await self._listener.connect()
        try:
            yield
        finally:
            await self._listener.close()

    # Session-level advisory locks are re-entrant: the connection that holds one acquires
    # it again. So the worker remembers what it owns, and recovery never probes those.

    async def _try_lock(self, submission_id: int) -> bool:
        acquired = await self._listener.connection.fetchval(
            "SELECT pg_try_advisory_lock($1, $2)",
            RUNNING_LOCK_NAMESPACE,
            running_lock_key(submission_id),
        )
        return bool(acquired)

    async def _unlock(self, submission_id: int) -> None:
        if not self._listener.connected:
            return  # the lock went with the connection
        try:
            await self._listener.connection.fetchval(
                "SELECT pg_advisory_unlock($1, $2)",
                RUNNING_LOCK_NAMESPACE,
                running_lock_key(submission_id),
            )
        except Exception as error:
            log.warning(
                "could not release a submission lock", submission_id=submission_id, error=str(error)
            )

    async def _claim_lock(self, submission_id: int) -> bool:
        if submission_id in self._owned or not await self._try_lock(submission_id):
            return False
        self._owned.add(submission_id)
        return True

    async def _claim_unlock(self, submission_id: int) -> None:
        self._owned.discard(submission_id)
        await self._unlock(submission_id)

    async def _probe_lock(self, submission_id: int) -> bool:
        """For recovery: True if no live runner, this one included, owns the submission."""
        if submission_id in self._owned:
            return False
        return await self._try_lock(submission_id)

    # -- one job ----------------------------------------------------------------------

    async def recover(self) -> Recovery:
        """Requeue or fail submissions left `running` by a dead runner (see `jobs`)."""
        return await recover(self.session_factory, self._probe_lock, self._unlock)

    async def process_next(self) -> int | None:
        """Claim, judge and store the oldest queued submission; its id, or None if the
        queue is empty. Needs `connected()`."""
        claimed = await claim_next(self.session_factory, self._claim_lock, self._claim_unlock)
        if claimed is None:
            return None
        log.info("judging", submission_id=claimed.id, kind=claimed.kind, task_id=claimed.task_id)
        try:
            outcome = await self._execute(claimed)
            await self._store(claimed, outcome)
        finally:
            await self._claim_unlock(claimed.id)
        log.info(
            "finished",
            submission_id=claimed.id,
            status=outcome.status,
            verdict=outcome.verdict,
            error=outcome.error_code,
        )
        return claimed.id

    async def _execute(self, claimed: Claimed) -> Outcome:
        try:
            stored = load_task_version(claimed.version)
            course = course_for_judging(claimed.course)
        except (StoredTaskError, ValueError) as error:
            log.error("cannot load the task version", submission_id=claimed.id, error=str(error))
            return failure("invalid_task", str(error))
        task = stored.task
        if not isinstance(task, CodeTaskBase):
            return failure("not_a_code_task", f"a {task.type!r} task is not judged by the runner")
        try:
            async with asyncio.timeout(self.job_timeout_s):
                if claimed.kind == "submit":
                    if not isinstance(stored.reference, ReferenceData):
                        return failure("invalid_task", "the task version has no reference data")
                    result = await self.judge.judge(course, task, claimed.source, stored.reference)
                    return judged(result)
                run = await self.judge.run_custom(course, task, claimed.source, claimed.stdin)
                return ran(run)
        except TimeoutError:
            log.error("the judge timed out", submission_id=claimed.id, timeout_s=self.job_timeout_s)
            return failure("timeout", f"the judge did not finish within {self.job_timeout_s:g} s")
        except Exception as error:
            log.exception("the judge failed", submission_id=claimed.id)
            return failure("judge_error", f"{type(error).__name__}: {error}")

    async def _store(self, claimed: Claimed, outcome: Outcome) -> None:
        """Store the outcome, retrying while the database is unavailable; if it cannot be
        stored at all, store a bare failure instead."""
        for delay in (0.0, *STORE_RETRY_DELAYS_S):
            if delay:
                await asyncio.sleep(delay)
            try:
                if not await finish(self.session_factory, claimed, outcome, zone=self.zone):
                    log.warning(
                        "submission was taken over; outcome dropped", submission_id=claimed.id
                    )
                return
            except Exception as error:
                log.warning(
                    "cannot store the outcome",
                    submission_id=claimed.id,
                    error_type=type(error).__name__,
                    error=str(error),
                )
        try:
            await finish(
                self.session_factory,
                claimed,
                failure("store_failed", "the outcome could not be stored"),
                zone=self.zone,
            )
        except Exception:
            log.exception(
                "cannot store the outcome; it is recovered at the next start",
                submission_id=claimed.id,
            )

    # -- the loop ---------------------------------------------------------------------

    async def run(self) -> None:
        """Process submissions until `stop()`."""
        delay = 1.0
        while not self.stopping:
            try:
                async with self.connected():
                    delay = 1.0
                    recovery = await self.recover()
                    if recovery.skipped:
                        log.info("submissions running elsewhere", submission_ids=recovery.skipped)
                    await self._loop()
            except Exception as error:
                if self.stopping:
                    break
                log.warning(
                    "database unavailable; retrying",
                    error_type=type(error).__name__,
                    error=str(error),
                    retry_in_s=delay,
                )
                await self._sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_DELAY_S)
        log.info("runner stopped")

    async def _loop(self) -> None:
        idle = False
        while not self.stopping:
            if not self._listener.connected:
                raise ConnectionError("lost the listening connection")
            self._wake.clear()
            if await self.process_next() is not None:
                idle = False
                continue
            if not idle:
                log.info("waiting for submissions")
                idle = True
            await self._sleep(self.poll_interval_s, wake=True)

    async def _sleep(self, seconds: float, *, wake: bool = False) -> None:
        """Sleep, cut short by `stop()` and, with `wake`, by a notification."""
        waiters = [asyncio.ensure_future(self._stop.wait())]
        if wake:
            waiters.append(asyncio.ensure_future(self._wake.wait()))
        try:
            await asyncio.wait(waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
