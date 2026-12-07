"""The activity log: event kinds and how an event is written.

Every user action writes exactly one event in the same transaction as the action itself.
`payload` holds what statistics need without joining (task type, version, attempt,
verdict, measurements); `task_id` and `submission_id` link the event to its rows.
"""

from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from clern.db import models as db
from clern.services.storage import storable_json


class EventKind(StrEnum):
    TASK_OPENED = "task_opened"
    """The task page was opened. `{type, version, first}`."""
    SUBMISSION_CREATED = "submission_created"
    """Code was queued for judging. `{type, version, attempt, source_bytes}`."""
    SUBMISSION_JUDGED = "submission_judged"
    """The runner finished a `submit`. `{type, version, attempt, status, verdict,
    failed_test, phase, compile_ok, violations, sanitizer, cpu_time_ms, max_rss_kb,
    instructions, duration_ms, queue_ms, first_solve, best, error}`."""
    RUN_CREATED = "run_created"
    """Code was queued to run on the user's input. `{type, version, source_bytes,
    stdin_bytes}`."""
    RUN_FINISHED = "run_finished"
    """The runner finished a `run`. `{type, version, status, compile_ok, run_status,
    exit_code, signal, sanitizer, cpu_time_ms, max_rss_kb, queue_ms, error}`."""
    ANSWER_SUBMITTED = "answer_submitted"
    """A question was answered and checked. `{type, version, attempt, verdict,
    first_solve}`."""
    HINT_REVEALED = "hint_revealed"
    """The next hint was opened. `{type, version, hint, total, solved}`; `hint` is 1-based."""
    SOLUTION_VIEWED = "solution_viewed"
    """The reference solution was shown. `{type, version, first, solved, attempts}`."""
    TASK_RATED = "task_rated"
    """The user rated the task or changed the rating. `{type, version, difficulty,
    usefulness, comment, first, solved, attempts, solution_viewed}`: the rating as it is
    now (absent answers are null); `first` for the first rating of the task; the rest is
    where the user stood. A save that changes nothing writes no event."""
    CONCEPT_REVIEWED = "concept_reviewed"
    """A finished attempt changed the review schedule of one concept of its task, in the
    same transaction as its outcome (`clern.services.review`). `{course_id, concept,
    action, box_before, box_after, due_on, study_day}`: `action` is `entered`, `promoted`,
    `postponed` or `lapsed`; `box_before` is null for `entered`; `due_on` is the new due
    day and `study_day` the day the attempt finished on, both ISO dates."""
    SUBMISSION_REQUEUED = "submission_requeued"
    """The runner found a submission left `running` by a crashed runner and queued it
    again. `{kind, reason}`."""
    BACKDROP_CHANGED = "backdrop_changed"
    """The learner changed what stands behind the pages, on the settings page. `{action,
    photo, blur}`: `action` is `uploaded` (a new photo, put behind the pages), `chosen`,
    `blurred` or `deleted`; `photo` is the name of the photo acted on in the folder of
    photos, null when the valley was chosen; `blur` is that photo's level of blur after
    the action, null for the valley and for a deleted photo. The change itself is made
    on disk (`clern.web.ui.backdrops`), just before the event is written; an action
    that changes nothing writes no event."""


def record(
    session: AsyncSession,
    kind: EventKind,
    payload: dict[str, Any],
    *,
    task_id: int | None = None,
    submission_id: int | None = None,
) -> db.Event:
    """Add an event to the session's transaction."""
    event = db.Event(
        kind=kind.value,
        payload=storable_json(payload),
        task_id=task_id,
        submission_id=submission_id,
    )
    session.add(event)
    return event
