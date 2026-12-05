"""The JSON API under `/api`: a thin layer over `clern.services`.

Status codes: 404 unknown id, 409 queue full, task not open for work or not yet worked on
(a rating), 413 body or input too large, 422 malformed input. Errors are
`{"detail": {"code": ..., ...}}`.
"""

from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import TypeAdapter

from clern import services
from clern.config import Settings
from clern.db.session import SessionDep
from clern.judge.questions import Answer
from clern.services import (
    CodeInput,
    CompletionWatcher,
    CourseOutline,
    CourseSummary,
    HintsView,
    RatingInput,
    RatingView,
    ReviewQueue,
    RunInput,
    SolutionView,
    SubmissionSummary,
    SubmissionView,
    TaskView,
)
from clern.web.api.body import json_body
from clern.web.api.errors import ServiceRoute

INT4_MAX: Final = 2**31 - 1
INT8_MAX: Final = 2**63 - 1

router = APIRouter(prefix="/api", tags=["api"], route_class=ServiceRoute)

CourseId = Annotated[int, Path(ge=1, le=INT4_MAX)]
TaskId = Annotated[int, Path(ge=1, le=INT4_MAX)]
SubmissionId = Annotated[int, Path(ge=1, le=INT8_MAX)]

CodeBody = Annotated[CodeInput, Depends(json_body(TypeAdapter(CodeInput)))]
RunBody = Annotated[RunInput, Depends(json_body(TypeAdapter(RunInput)))]
RatingBody = Annotated[RatingInput, Depends(json_body(TypeAdapter(RatingInput)))]
_ANSWER: TypeAdapter[Answer] = TypeAdapter(Answer)
AnswerBody = Annotated[Answer, Depends(json_body(_ANSWER))]


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _watcher(request: Request) -> CompletionWatcher:
    watcher: CompletionWatcher = request.app.state.watcher
    return watcher


SettingsDep = Annotated[Settings, Depends(_settings)]
WatcherDep = Annotated[CompletionWatcher, Depends(_watcher)]


@router.get("/courses")
async def list_courses(session: SessionDep) -> list[CourseSummary]:
    return await services.list_courses(session)


@router.get("/courses/{course_id}")
async def course_outline(session: SessionDep, course_id: CourseId) -> CourseOutline:
    return await services.course_outline(session, course_id)


@router.get("/tasks/{task_id}")
async def open_task(session: SessionDep, task_id: TaskId) -> TaskView:
    """The task as the user may see it; records that it was opened."""
    return await services.open_task(session, task_id)


@router.get("/tasks/{task_id}/submissions")
async def task_history(
    session: SessionDep,
    task_id: TaskId,
    kind: Literal["submit", "run", "answer"] | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[int | None, Query(ge=1, le=INT8_MAX)] = None,
) -> list[SubmissionSummary]:
    """Newest first; pass the last id as `before` for the next page."""
    return await services.task_history(session, task_id, kind=kind, limit=limit, before=before)


@router.post("/tasks/{task_id}/submissions", status_code=202)
async def submit(
    session: SessionDep, settings: SettingsDep, task_id: TaskId, body: CodeBody
) -> SubmissionView:
    """Queue code for judging. The body has the one field the task type takes:
    `source`, `fillings` or `order`."""
    return await services.submit(session, task_id, body, queue_limit=settings.queue_limit)


@router.post("/tasks/{task_id}/runs", status_code=202)
async def run_custom(
    session: SessionDep, settings: SettingsDep, task_id: TaskId, body: RunBody
) -> SubmissionView:
    """Queue code to run once on `stdin`, without a verdict."""
    return await services.run_custom(session, task_id, body, queue_limit=settings.queue_limit)


@router.post("/tasks/{task_id}/answers", status_code=201)
async def answer(
    session: SessionDep, settings: SettingsDep, task_id: TaskId, body: AnswerBody
) -> SubmissionView:
    """Answer a question task; checked at once."""
    return await services.answer(session, task_id, body, zone=settings.zone)


@router.post("/tasks/{task_id}/hints")
async def reveal_hint(session: SessionDep, task_id: TaskId) -> HintsView:
    """Reveal the next hint; with none left, return the same."""
    return await services.reveal_hint(session, task_id)


@router.post("/tasks/{task_id}/solution")
async def reveal_solution(session: SessionDep, task_id: TaskId) -> SolutionView:
    """The reference solution of a code task."""
    return await services.reveal_solution(session, task_id)


@router.put("/tasks/{task_id}/rating")
async def rate_task(session: SessionDep, task_id: TaskId, body: RatingBody) -> RatingView:
    """Rate a task the user has worked on (an attempt or a look at the solution), or change
    the rating: `difficulty` (`easy`, `normal`, `hard`), `usefulness` (`low`, `normal`,
    `high`), `comment`. Any of them may be left out, not all; the body replaces the rating
    as a whole. The current rating is also part of the task view."""
    return await services.rate_task(session, task_id, body)


@router.get("/review")
async def review_queue(session: SessionDep, settings: SettingsDep) -> ReviewQueue:
    """Today's review queue: solved tasks to re-solve, the most overdue topic first, and
    what falls due in the days ahead. Study days start at 04:00 in `CLERN_TIMEZONE`."""
    return await services.review_queue(session, zone=settings.zone)


@router.get("/submissions/{submission_id}")
async def get_submission(
    session: SessionDep,
    settings: SettingsDep,
    watcher: WatcherDep,
    submission_id: SubmissionId,
    wait: Annotated[float, Query(ge=0, le=300)] = 0,
) -> SubmissionView:
    """A submission. With `wait` (seconds, capped by `api_max_wait_s`), the response comes
    as soon as it is finished, or after `wait` with its current state."""
    timeout = min(wait, settings.api_max_wait_s)
    if timeout <= 0:
        return await services.get_submission(session, submission_id)
    return await services.wait_for_submission(session, watcher, submission_id, timeout)
