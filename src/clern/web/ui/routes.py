"""The HTML interface: pages, and the fragments htmx swaps into them.

Every route calls `clern.services` directly with the request's session, like the JSON API,
and builds its page from the services' views only. Form posts work without JavaScript
(the answer is a redirect to the new submission's page); with htmx (`HX-Request: true`)
the same post returns the fragment to swap in.

Refusals from the services and from the form reader become a message: a fragment for htmx
(swapped in like a success, see `HTMX_CONFIG`), a page otherwise, with the status code the
JSON API would use.
"""

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from clern import services
from clern.config import Settings
from clern.db.session import SessionDep
from clern.judge.questions import (
    Answer,
    ChoiceAnswer,
    MatchAnswer,
    MultiAnswer,
    PredictAnswer,
    ShortAnswer,
)
from clern.services import (
    CodeInput,
    CompletionWatcher,
    CourseOutline,
    InvalidInput,
    LessonOutline,
    NotFound,
    RatingInput,
    ReviewQueue,
    RunInput,
    ServiceError,
    SubmissionSummary,
    SubmissionView,
    TaskSummary,
    TaskView,
    leitner,
)
from clern.services.errors import Conflict, InputTooLarge, QueueFull
from clern.web.ui import backdrops, charts, outline, picture, wording
from clern.web.ui.forms import Form, FormError, read_form, read_upload
from clern.web.ui.present import size
from clern.web.ui.render import is_htmx, render

INT4_MAX: Final = 2**31 - 1
INT8_MAX: Final = 2**63 - 1
RECENT_ATTEMPTS: Final = 5
HISTORY_PAGE: Final = 30
POLL_WAIT_S: Final = 25
"""How long one request of the result fragment waits for a submission to finish."""
IMMUTABLE: Final = "private, max-age=31536000, immutable"
"""`Cache-Control` of an image under an address with its version."""
ATTEMPTS_EVENT: Final = "clern-attempts-changed"
"""Sent in `HX-Trigger` when the task's list of attempts changed."""
SOLVED_EVENT: Final = "clern-task-solved"
"""Sent in `HX-Trigger` with a finished attempt that solved the task (verdict `OK`)."""
SOLUTION_EVENT: Final = "clern-solution-viewed"
"""Sent in `HX-Trigger` when the reference solution was shown."""
FROM_REVIEW: Final = "review"
"""`?from=review` on a task page: it was opened from the review queue."""
TASK_TABS: Final = frozenset({"hints", "attempts"})
"""`?tab=` on a task page: the tab of the task's card that starts open, instead of the
statement. Without JavaScript a revealed hint comes back to its tab this way."""
CODE_FORMS: Final = frozenset({"program", "function", "fix", "fill"})
QUESTION_TYPES: Final = frozenset({"predict", "choice", "multi", "match", "short"})

STATUS: Final[dict[type[ServiceError], int]] = {
    NotFound: 404,
    QueueFull: 409,
    Conflict: 409,
    InputTooLarge: 413,
    InvalidInput: 422,
}
TITLES: Final = {
    400: "Не получилось",
    404: "Не найдено",
    409: "Сейчас нельзя",
    413: "Слишком большой запрос",
    415: "Не получилось",
    422: "Не получилось",
}


def message_response(request: Request, status: int, message: str) -> Response:
    if is_htmx(request):
        return render(request, "_message.html", {"message": message}, status_code=status)
    title = TITLES.get(status, "Не получилось")
    return render(
        request,
        "error.html",
        {"status": status, "title": title, "message": message},
        status_code=status,
    )


def service_error_response(request: Request, error: ServiceError) -> Response:
    status = next((code for kind, code in STATUS.items() if isinstance(error, kind)), 400)
    return message_response(request, status, wording.refusal(error))


def form_error_response(request: Request, error: FormError) -> Response:
    text = wording.FORM_ERRORS.get(error.code, wording.FORM_ERRORS["malformed"])
    limit = error.params.get("limit")
    if isinstance(limit, int):
        text = text.format(limit=size(limit))
    return message_response(request, error.status, text)


class PageRoute(APIRoute):
    """A route that answers refusals with a message instead of a 500."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            try:
                return await handler(request)
            except ServiceError as error:
                return service_error_response(request, error)
            except FormError as error:
                return form_error_response(request, error)

        return route


async def http_error_page(request: Request, exc: Exception) -> Response:
    """Unknown paths and wrong methods: an HTML page, except under `/api`, which keeps
    FastAPI's JSON answer."""
    assert isinstance(exc, StarletteHTTPException)
    path = request.url.path
    if path == "/api" or path.startswith("/api/") or exc.status_code not in wording.HTTP_ERRORS:
        return await http_exception_handler(request, exc)
    words = wording.HTTP_ERRORS[exc.status_code]
    response = render(
        request,
        "error.html",
        {"status": exc.status_code, "title": words.title, "message": words.explanation},
        status_code=exc.status_code,
    )
    if exc.headers:
        response.headers.update(exc.headers)
    return response


router = APIRouter(route_class=PageRoute, include_in_schema=False)


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _watcher(request: Request) -> CompletionWatcher:
    watcher: CompletionWatcher = request.app.state.watcher
    return watcher


SettingsDep = Annotated[Settings, Depends(_settings)]
WatcherDep = Annotated[CompletionWatcher, Depends(_watcher)]


def _check_id(value: int, what: str, limit: int = INT4_MAX) -> int:
    """Ids out of the column's range cannot exist: not found, as for any unknown id."""
    if not 1 <= value <= limit:
        raise NotFound(what, value)
    return value


def _int_param(value: str | None, limit: int) -> int | None:
    if value is None or not value.isdigit():
        return None
    number = int(value)
    return number if 1 <= number <= limit else None


async def page(
    request: Request,
    session: AsyncSession,
    template: str,
    context: dict[str, Any],
    *,
    queue: ReviewQueue | None = None,
) -> Response:
    """A full page: `context` plus what the menu shows, the number of tasks due for review
    today (`review_due`) and the current week with the streak (`week`). Error pages go
    without them."""
    zone = _settings(request).zone
    if queue is None:
        queue = await services.review_queue(session, zone=zone)
    week = charts.week_strip(await services.study_week(session, zone=zone))
    return render(request, template, {**context, "review_due": len(queue.items), "week": week})


def attempt_kind(task_type: str) -> str:
    return "answer" if task_type in QUESTION_TYPES else "submit"


# --------------------------------------------------------------------------------------
# Where a task sits in its course
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Place:
    course: CourseOutline
    lesson: LessonOutline | None
    lesson_number: int | None
    position: int | None
    """1-based position of the task in its lesson; None for an archived task."""
    previous: TaskSummary | None
    next: TaskSummary | None


def locate(course: CourseOutline, lesson_id: int, task_id: int) -> Place:
    flat = [
        (number, lesson, task)
        for number, lesson in enumerate(course.lessons, 1)
        for task in lesson.tasks
    ]
    for index, (number, lesson, task) in enumerate(flat):
        if task.id == task_id:
            return Place(
                course=course,
                lesson=lesson,
                lesson_number=number,
                position=lesson.tasks.index(task) + 1,
                previous=flat[index - 1][2] if index > 0 else None,
                next=flat[index + 1][2] if index + 1 < len(flat) else None,
            )
    for number, lesson in enumerate(course.lessons, 1):
        if lesson.id == lesson_id:
            return Place(course, lesson, number, None, None, None)
    return Place(course, None, None, None, None, None)


async def _place(session: AsyncSession, task: TaskView) -> Place:
    outline = await services.course_outline(session, task.course_id)
    return locate(outline, task.lesson_id, task.id)


# --------------------------------------------------------------------------------------
# From forms to service inputs
# --------------------------------------------------------------------------------------


def code_input(task: TaskView, form: Form, *, run: bool = False) -> CodeInput:
    fields: dict[str, Any] = {}
    if run:
        fields["stdin"] = form.get("stdin") or ""
    if task.parsons is not None:
        try:
            fields["order"] = [int(value) for value in form.getlist("order")]
        except ValueError:
            raise FormError("malformed", 400) from None
    else:
        # An empty editor sends an empty field. A form with no such field is not an empty
        # program but another page's form (one opened before an update): it is refused.
        fields["source"] = form.get("source")
    try:
        return RunInput(**fields) if run else CodeInput(**fields)
    except ValidationError:
        raise FormError("malformed", 422) from None


def rating_input(form: Form) -> RatingInput:
    """An empty field is an answer left out; a value the form does not offer is a damaged
    form."""
    try:
        return RatingInput.model_validate(
            {
                "difficulty": form.get("difficulty") or None,
                "usefulness": form.get("usefulness") or None,
                "comment": form.get("comment") or None,
            }
        )
    except ValidationError:
        raise FormError("malformed", 400) from None


def _number(value: str | None, missing: str) -> int:
    if value is None or value == "":
        raise FormError(missing, 422)
    if not value.isdigit():
        raise FormError("malformed", 400)
    return int(value)


def answer_input(task: TaskView, form: Form) -> Answer:
    try:
        match task.type:
            case "choice":
                return ChoiceAnswer(option=_number(form.get("option"), "choose_option"))
            case "multi":
                options = [_number(value, "choose_some") for value in form.getlist("option")]
                if not options:
                    raise FormError("choose_some", 422)
                return MultiAnswer(options=options)
            case "match":
                left = task.match.left if task.match is not None else []
                return MatchAnswer(
                    right=[_number(form.get(f"right-{item.id}"), "match_all") for item in left]
                )
            case "short":
                text = form.get("text") or ""
                if not text.strip():
                    raise FormError("empty_answer", 422)
                return ShortAnswer(text=text)
            case "predict":
                if task.predict is not None and task.predict.choices is not None:
                    return PredictAnswer(choice=_number(form.get("choice"), "choose_option"))
                return PredictAnswer(output=form.get("output") or "")
    except ValidationError:
        raise FormError("answer_too_long", 422) from None
    raise InvalidInput("not_a_question", type=task.type)


# --------------------------------------------------------------------------------------
# Shared contexts
# --------------------------------------------------------------------------------------


async def result_context(session: AsyncSession, submission: SubmissionView) -> dict[str, Any]:
    """What the result fragment needs besides the submission: the task as it is now (no
    event recorded), for option texts and, once solved, the explanation."""
    task: TaskView | None
    try:
        task = await services.task_view(session, submission.task_id)
    except ServiceError:
        task = None
    return {
        "sub": submission,
        "task": task,
        "same_version": task is not None and task.version == submission.version,
        "wait": POLL_WAIT_S,
    }


def attempt_events(submission: SubmissionView, *, queued: bool = False) -> dict[str, str]:
    """`HX-Trigger` for a result fragment: the list of attempts changed once an attempt is
    queued (`queued`) or finished, and a finished `OK` solved the task. A run is not an
    attempt."""
    if submission.kind == "run" or not (queued or submission.finished):
        return {}
    events = [ATTEMPTS_EVENT]
    if submission.finished and submission.verdict == "OK":
        events.append(SOLVED_EVENT)
    return {"HX-Trigger": ", ".join(events)}


async def _submitted(
    request: Request, session: AsyncSession, submission: SubmissionView, status: int
) -> Response:
    if not is_htmx(request):
        return RedirectResponse(f"/submissions/{submission.id}", status_code=303)
    headers = attempt_events(submission, queued=True)
    context = await result_context(session, submission)
    return render(request, "_result.html", context, status_code=status, headers=headers)


# --------------------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------------------


TOPICS_SHOWN: Final = 4
"""Topics due today listed on the first page; the rest are counted."""


@router.get("/")
async def today_page(request: Request, session: SessionDep, settings: SettingsDep) -> Response:
    """The day's plan: the lesson to go on with, today's review, the week so far. It is
    about one course: the course of the latest attempt, else the first one."""
    stats = await services.course_stats(session, zone=settings.zone)
    queue = await services.review_queue(session, zone=settings.zone)
    cards: list[outline.LessonCard] = []
    if stats.course is not None:
        cards = outline.lesson_cards(await services.course_outline(session, stats.course.id))
    due = [
        topic
        for topic in stats.topics
        if topic.box is not None and topic.due_on is not None and topic.due_on <= stats.today
    ]
    context = {
        "stats": stats,
        "queue": queue,
        "lesson": outline.current_card(cards),
        "due_topics": sorted(due, key=lambda topic: (-(topic.box or 0), topic.concept)),
        "topics_shown": TOPICS_SHOWN,
        "boxes": len(leitner.INTERVALS),
        "coming": wording.coming_days(
            queue.today, [(item.day, item.topics) for item in queue.upcoming]
        ),
        "learner": settings.learner_name,
    }
    return await page(request, session, "today.html", context, queue=queue)


@router.get("/courses")
async def courses_page(request: Request, session: SessionDep) -> Response:
    """The courses to choose from; the only course at once."""
    courses = await services.list_courses(session)
    if len(courses) == 1:
        return RedirectResponse(f"/courses/{courses[0].id}", 303)
    return await page(request, session, "courses.html", {"courses": courses})


@router.get("/courses/{course_id:int}")
async def course_page(
    request: Request, session: SessionDep, course_id: int, lesson: str | None = None
) -> Response:
    """A course as tiles, one per lesson, and the lesson that is open beside them:
    `?lesson=<id>`, else the current lesson."""
    course = await services.course_outline(session, _check_id(course_id, "course"))
    cards = outline.lesson_cards(course)
    context = {
        "course": course,
        "cards": cards,
        "chosen": outline.chosen_card(cards, _int_param(lesson, INT4_MAX)),
        "progress": outline.progress(course),
    }
    return await page(request, session, "course.html", context)


@router.get("/tasks/{task_id:int}")
async def task_page(
    request: Request, session: SessionDep, settings: SettingsDep, task_id: int
) -> Response:
    """A task. On review (`services.task_review`) it says so, and nothing on the page
    gives the answer away: the answer area starts empty (drafts of the review are kept
    apart from the old ones, per study day), the explanation and the old attempts are
    not shown. Hints and the solution stay behind their buttons, which are recorded."""
    task = await services.open_task(session, _check_id(task_id, "task"))
    place = await _place(session, task)
    attempts = await services.task_history(
        session, task.id, kind=attempt_kind(task.type), limit=RECENT_ATTEMPTS
    )
    review = await services.task_review(session, task.id, zone=settings.zone)
    from_review = request.query_params.get("from") == FROM_REVIEW
    tab = request.query_params.get("tab")
    return await page(
        request,
        session,
        "task.html",
        {
            "task": task,
            "place": place,
            "attempts": attempts,
            "editor": task.type in CODE_FORMS,
            "split": task.code is not None,
            "review": review,
            "from_review": from_review,
            "tab": tab if tab in TASK_TABS else "statement",
            "menu": "review" if review.on_review or from_review else "lessons",
            "draft_suffix": f":review-{review.today.isoformat()}" if review.on_review else "",
        },
    )


@router.get("/tasks/{task_id:int}/history")
async def history_page(
    request: Request,
    session: SessionDep,
    task_id: int,
    kind: str | None = None,
    before: str | None = None,
) -> Response:
    task = await services.task_view(session, _check_id(task_id, "task"))
    chosen = kind if kind in wording.SUBMISSION_KINDS else None
    items: list[SubmissionSummary] = await services.task_history(
        session, task.id, kind=chosen, limit=HISTORY_PAGE + 1, before=_int_param(before, INT8_MAX)
    )
    return await page(
        request,
        session,
        "history.html",
        {
            "task": task,
            "place": await _place(session, task),
            "items": items[:HISTORY_PAGE],
            "more": len(items) > HISTORY_PAGE,
            "kind": chosen,
            "kinds": ["answer"] if task.code is None else ["submit", "run"],
        },
    )


@router.get("/tasks/{task_id:int}/solution")
async def solution_page(request: Request, session: SessionDep, task_id: int) -> Response:
    task = await services.task_view(session, _check_id(task_id, "task"))
    solution = None
    if task.progress.solution_viewed_at is not None:
        solution = await services.reveal_solution(session, task.id)
    elif not task.solution_available:
        raise InvalidInput("no_solution", type=task.type)
    return await page(
        request,
        session,
        "solution.html",
        {"task": task, "place": await _place(session, task), "solution": solution},
    )


@router.get("/submissions/{submission_id:int}")
async def submission_page(request: Request, session: SessionDep, submission_id: int) -> Response:
    submission = await services.get_submission(
        session, _check_id(submission_id, "submission", INT8_MAX)
    )
    context = await result_context(session, submission)
    task: TaskView | None = context["task"]
    context["place"] = await _place(session, task) if task is not None else None
    return await page(request, session, "submission.html", context)


@router.get("/review")
async def review_page(request: Request, session: SessionDep, settings: SettingsDep) -> Response:
    queue = await services.review_queue(session, zone=settings.zone)
    context = {
        "queue": queue,
        "calendar": charts.review_calendar(queue.today, queue.due, queue.upcoming),
        "ladder": sorted(leitner.INTERVALS.items()),
    }
    return await page(request, session, "review.html", context, queue=queue)


@router.get("/review/next")
async def next_review(
    request: Request, session: SessionDep, settings: SettingsDep, after: str | None = None
) -> Response:
    """The first task of today's review queue other than `after` (a task id), or the
    review page when there is none."""
    skipped = _int_param(after, INT4_MAX)
    queue = await services.review_queue(session, zone=settings.zone)
    for item in queue.items:
        if item.task_id != skipped:
            return RedirectResponse(f"/tasks/{item.task_id}?from={FROM_REVIEW}", 303)
    return RedirectResponse("/review", 303)


@router.get("/stats")
async def stats_page(
    request: Request, session: SessionDep, settings: SettingsDep, course: str | None = None
) -> Response:
    """Statistics of one course: `?course=<id>`, else the course of the latest attempt.
    A `course` that is not a number is ignored; an unknown one is 404."""
    chosen = _int_param(course, INT4_MAX)
    stats = await services.course_stats(session, chosen, zone=settings.zone)
    context = {
        "stats": stats,
        "heatmap": charts.heatmap(stats.activity, stats.today),
        "weekly": charts.weekly_chart(stats.activity, stats.today),
        "verdict_bars": charts.verdict_bars(stats.verdicts),
        "learner": settings.learner_name,
    }
    return await page(request, session, "stats.html", context)


@router.get(picture.URL)
async def picture_file(settings: SettingsDep) -> Response:
    """The learner's picture (`CLERN_PICTURE`). Pages ask for it under an address with
    its version, so it is cached for good; without a picture, 404."""
    return _own_picture(picture.find_picture(settings.picture))


def _own_picture(found: picture.Picture | None) -> Response:
    if found is None:
        raise StarletteHTTPException(404)
    return _image(found.path, found.media_type)


def _image(path: Path, media_type: str, *, settled: bool = True) -> Response:
    """An image under an address with its version: cached for good. One asked for under
    another version than its own (a page older than a change) is not kept."""
    cache = IMMUTABLE if settled else "no-cache"
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": cache})


@router.get(backdrops.URL)
async def backdrop_file(request: Request, settings: SettingsDep) -> Response:
    """What stands behind the pages: the chosen photo blurred as chosen (the copy is made
    now if it is missing), or the photo itself at level 0. With the valley, 404."""
    found = backdrops.current(settings.backdrops_dir)
    if found is None:
        raise StarletteHTTPException(404)
    path, kind = await run_in_threadpool(backdrops.shown, settings.backdrops_dir, found)
    return _image(path, kind, settled=request.query_params.get("v") == found.version)


@router.get(backdrops.PHOTOS_URL + "/{name}")
async def backdrop_photo(request: Request, settings: SettingsDep, name: str) -> Response:
    """A photo of the folder, sharp (the profile's cover); only a name the folder lists."""
    found = backdrops.find_photo(settings.backdrops_dir, name)
    if found is None:
        raise StarletteHTTPException(404)
    version = request.query_params.get("v")
    return _image(found.path, found.picture.media_type, settled=version == found.picture.version)


@router.get(backdrops.PHOTOS_URL + "/{name}/thumb")
async def backdrop_thumbnail(request: Request, settings: SettingsDep, name: str) -> Response:
    """The thumbnail of a photo of the folder, for the gallery on the settings page."""
    found = backdrops.find_photo(settings.backdrops_dir, name)
    if found is None:
        raise StarletteHTTPException(404)
    path, kind = await run_in_threadpool(backdrops.thumbnail, settings.backdrops_dir, found)
    return _image(path, kind, settled=request.query_params.get("v") == found.picture.version)


# --------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------


SETTINGS_URL: Final = "/settings"
PHOTO_FIELD: Final = "photo"


async def settings_response(
    request: Request,
    session: AsyncSession,
    settings: Settings,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    folder = settings.backdrops_dir
    context = {
        "photos": backdrops.list_photos(folder),
        "behind": backdrops.current(folder),
        "folder": folder,
        "max_level": backdrops.MAX_LEVEL,
        "max_bytes": picture.MAX_BYTES,
        "error": error,
    }
    response = await page(request, session, "settings.html", context)
    response.status_code = status_code
    return response


@router.get(SETTINGS_URL)
async def settings_page(request: Request, session: SessionDep, settings: SettingsDep) -> Response:
    """Settings: what stands behind the pages, the valley or a photo of one's own, and
    how blurred the photo is."""
    return await settings_response(request, session, settings)


async def _backdrop_refusal(
    request: Request, session: AsyncSession, settings: Settings, code: str, status: int
) -> Response:
    """The settings page again, saying why the change was not made."""
    text = wording.BACKDROP_ERRORS.get(code, wording.BACKDROP_ERRORS["malformed"])
    text = text.format(limit=size(picture.MAX_BYTES), max_level=backdrops.MAX_LEVEL)
    return await settings_response(request, session, settings, error=text, status_code=status)


async def _change_backdrop(
    request: Request,
    session: AsyncSession,
    settings: Settings,
    change: Callable[[], backdrops.Change | None],
) -> Response:
    """Make a change of the backdrop (in a worker thread: it touches the disk, Pillow
    makes the new copy) and record it; then back to the settings page, behind which the
    new backdrop stands at once. A change that changes nothing is not recorded."""
    try:
        done = await run_in_threadpool(change)
    except backdrops.Refusal as refusal:
        return await _backdrop_refusal(request, session, settings, refusal.code, refusal.status)
    if done is not None:
        await services.backdrop_changed(session, done.action, done.photo, done.blur)
    return RedirectResponse(SETTINGS_URL, status_code=303)


@router.post("/settings/backdrop/choose")
async def choose_backdrop(request: Request, session: SessionDep, settings: SettingsDep) -> Response:
    """Put a photo of the folder behind the pages (`photo`: its name), or the valley
    (`photo` empty)."""
    name = (await read_form(request)).get(PHOTO_FIELD)
    if name is None:
        raise FormError("malformed", 400)
    folder = settings.backdrops_dir
    return await _change_backdrop(
        request, session, settings, lambda: backdrops.choose(folder, name or None)
    )


@router.post("/settings/backdrop/blur")
async def blur_backdrop(request: Request, session: SessionDep, settings: SettingsDep) -> Response:
    """Blur the photo behind the pages (`blur`: a level from 0 to `backdrops.MAX_LEVEL`)."""
    value = (await read_form(request)).get("blur") or ""
    if not (value.isascii() and value.isdigit() and len(value) <= 3):
        raise FormError("malformed", 400)
    level = int(value)
    folder = settings.backdrops_dir
    return await _change_backdrop(request, session, settings, lambda: backdrops.blur(folder, level))


@router.post("/settings/backdrop/delete")
async def delete_backdrop(request: Request, session: SessionDep, settings: SettingsDep) -> Response:
    """Move a photo of the folder into its `.deleted/`; behind the pages, the valley
    takes its place."""
    name = (await read_form(request)).get(PHOTO_FIELD)
    if not name:
        raise FormError("malformed", 400)
    folder = settings.backdrops_dir
    return await _change_backdrop(
        request, session, settings, lambda: backdrops.delete(folder, name)
    )


@router.post("/settings/backdrop/upload")
async def upload_backdrop(request: Request, session: SessionDep, settings: SettingsDep) -> Response:
    """Add a photo to the folder (`multipart/form-data`, the file in `photo`, at most
    `picture.MAX_BYTES`) and put it behind the pages."""
    try:
        upload = await read_upload(request, PHOTO_FIELD, picture.MAX_BYTES)
    except FormError as error:
        code = "too_large" if error.code == "too_large" else "malformed"
        return await _backdrop_refusal(request, session, settings, code, error.status)
    folder = settings.backdrops_dir
    return await _change_backdrop(
        request, session, settings, lambda: backdrops.add(folder, upload.filename, upload.data)
    )


# --------------------------------------------------------------------------------------
# Fragments
# --------------------------------------------------------------------------------------


@router.get("/submissions/{submission_id:int}/result")
async def submission_result(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    watcher: WatcherDep,
    submission_id: int,
    wait: str | None = None,
) -> Response:
    """The result fragment. With `wait` (seconds, capped by `api_max_wait_s`) it comes as
    soon as the submission is finished, or after `wait` still pending: htmx then asks
    again (a long poll)."""
    _check_id(submission_id, "submission", INT8_MAX)
    timeout = min(float(_int_param(wait, 300) or 0), settings.api_max_wait_s)
    if timeout > 0:
        submission = await services.wait_for_submission(session, watcher, submission_id, timeout)
    else:
        submission = await services.get_submission(session, submission_id)
    context = await result_context(session, submission)
    return render(request, "_result.html", context, headers=attempt_events(submission))


@router.get("/tasks/{task_id:int}/attempts")
async def attempts_fragment(
    request: Request, session: SessionDep, settings: SettingsDep, task_id: int
) -> Response:
    """The list of attempts, asked for again after every result: once a review attempt
    is judged the task is no longer on review, and the list comes back. The counter in
    the list's tab comes along (`oob`)."""
    task = await services.task_view(session, _check_id(task_id, "task"))
    attempts = await services.task_history(
        session, task.id, kind=attempt_kind(task.type), limit=RECENT_ATTEMPTS
    )
    review = await services.task_review(session, task.id, zone=settings.zone)
    context = {"task": task, "attempts": attempts, "review": review, "oob": True}
    return render(request, "_attempts.html", context)


@router.get("/tasks/{task_id:int}/rating")
async def rating_fragment(request: Request, session: SessionDep, task_id: int) -> Response:
    """The rating panel, fetched again when the task becomes ratable or gets solved."""
    task = await services.task_view(session, _check_id(task_id, "task"))
    return render(request, "_rating.html", {"task": task})


# --------------------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------------------


@router.post("/tasks/{task_id:int}/submit")
async def submit(
    request: Request, session: SessionDep, settings: SettingsDep, task_id: int
) -> Response:
    _check_id(task_id, "task")
    form = await read_form(request)
    task = await services.task_view(session, task_id)
    submission = await services.submit(
        session, task_id, code_input(task, form), queue_limit=settings.queue_limit
    )
    return await _submitted(request, session, submission, 202)


@router.post("/tasks/{task_id:int}/run")
async def run(
    request: Request, session: SessionDep, settings: SettingsDep, task_id: int
) -> Response:
    _check_id(task_id, "task")
    form = await read_form(request)
    task = await services.task_view(session, task_id)
    code = code_input(task, form, run=True)
    assert isinstance(code, RunInput)
    submission = await services.run_custom(session, task_id, code, queue_limit=settings.queue_limit)
    return await _submitted(request, session, submission, 202)


@router.post("/tasks/{task_id:int}/answer")
async def answer(
    request: Request, session: SessionDep, settings: SettingsDep, task_id: int
) -> Response:
    _check_id(task_id, "task")
    form = await read_form(request)
    task = await services.task_view(session, task_id)
    submission = await services.answer(
        session, task_id, answer_input(task, form), zone=settings.zone
    )
    return await _submitted(request, session, submission, 200)


@router.post("/tasks/{task_id:int}/hints")
async def reveal_hint(request: Request, session: SessionDep, task_id: int) -> Response:
    # The form has no fields: the body is never read.
    hints = await services.reveal_hint(session, _check_id(task_id, "task"))
    if not is_htmx(request):
        return RedirectResponse(f"/tasks/{task_id}?tab=hints#hints", status_code=303)
    return render(
        request,
        "_hints.html",
        {
            "task_id": task_id,
            "hints": hints.revealed,
            "hints_total": hints.total,
            "fresh": True,
            "oob": True,
        },
    )


@router.post("/tasks/{task_id:int}/solution")
async def reveal_solution(request: Request, session: SessionDep, task_id: int) -> Response:
    # The form has no fields: the body is never read.
    solution = await services.reveal_solution(session, _check_id(task_id, "task"))
    if not is_htmx(request):
        return RedirectResponse(f"/tasks/{task_id}/solution", status_code=303)
    return render(
        request,
        "_solution.html",
        {"task_id": task_id, "solution": solution, "viewed_at": solution.first_viewed_at},
        headers={"HX-Trigger": SOLUTION_EVENT},
    )


@router.post("/tasks/{task_id:int}/rating")
async def rate_task(request: Request, session: SessionDep, task_id: int) -> Response:
    _check_id(task_id, "task")
    form = await read_form(request)
    rating = await services.rate_task(session, task_id, rating_input(form))
    if not is_htmx(request):
        return RedirectResponse(f"/tasks/{task_id}#rating", status_code=303)
    # Only the status line is swapped: the form keeps what is being chosen or typed.
    return render(request, "_rating_saved.html", {"rating": rating})
