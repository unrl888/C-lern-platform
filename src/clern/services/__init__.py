"""The application layer: user-level operations over the database.

Every operation takes an `AsyncSession` that is not in a transaction, runs in one
transaction of its own and returns structured data (pydantic models); wording is the UI's
job. Operations that the user performs write an event (`clern.services.events`).

Nothing here runs or compiles code and nothing here imports the sandbox: code is queued
and judged by the runner (`clern.runner`), a separate process.
"""

from clern.services.actions import (
    CodeInput,
    HintsView,
    RatingInput,
    RunInput,
    SolutionView,
    answer,
    rate_task,
    reveal_hint,
    reveal_solution,
    run_custom,
    submit,
)
from clern.services.appearance import BackdropAction, backdrop_changed
from clern.services.catalog import (
    CourseOutline,
    CourseSummary,
    LessonOutline,
    TaskSummary,
    course_outline,
    get_submission,
    list_courses,
    open_task,
    task_history,
    task_view,
    wait_for_submission,
)
from clern.services.errors import (
    Conflict,
    InputTooLarge,
    InvalidInput,
    NotFound,
    QueueFull,
    ServiceError,
)
from clern.services.events import EventKind
from clern.services.listen import CompletionWatcher
from clern.services.progress import MASTERY_PERCENT
from clern.services.results import ReviewNote, SubmissionSummary, SubmissionView
from clern.services.review import (
    DueDay,
    ReviewItem,
    ReviewQueue,
    TaskReview,
    review_queue,
    task_review,
)
from clern.services.stats import CourseStats, StudyWeek, course_stats, study_week
from clern.services.views import RatingView, TaskView

__all__ = [
    "MASTERY_PERCENT",
    "BackdropAction",
    "CodeInput",
    "CompletionWatcher",
    "Conflict",
    "CourseOutline",
    "CourseStats",
    "CourseSummary",
    "DueDay",
    "EventKind",
    "HintsView",
    "InputTooLarge",
    "InvalidInput",
    "LessonOutline",
    "NotFound",
    "QueueFull",
    "RatingInput",
    "RatingView",
    "ReviewItem",
    "ReviewNote",
    "ReviewQueue",
    "RunInput",
    "ServiceError",
    "SolutionView",
    "StudyWeek",
    "SubmissionSummary",
    "SubmissionView",
    "TaskReview",
    "TaskSummary",
    "TaskView",
    "answer",
    "backdrop_changed",
    "course_outline",
    "course_stats",
    "get_submission",
    "list_courses",
    "open_task",
    "rate_task",
    "reveal_hint",
    "reveal_solution",
    "review_queue",
    "run_custom",
    "study_week",
    "submit",
    "task_history",
    "task_review",
    "task_view",
    "wait_for_submission",
]
