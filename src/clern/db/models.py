"""ORM models. Every model module must be imported here or by `migrations/env.py`.

The platform has exactly one user, so nothing here is keyed by a user.

Content (courses, lessons, tasks) is imported from disk. A task's content is immutable per
`TaskVersion`: editing a task on disk creates a new version, and every submission keeps
pointing at the version it was made against.
"""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from clern.db.base import Base

SUBMISSION_KINDS = ("submit", "run", "answer")
"""`submit`: code judged against the task's tests (queued for the runner).
`run`: code run once on the user's own input, no verdict (queued for the runner).
`answer`: an answer to a question task, checked at once without the sandbox."""

SUBMISSION_STATUSES = ("queued", "running", "done", "error")
"""`error` means the platform failed to process it; a wrong solution is `done`."""

RATING_DIFFICULTIES = ("easy", "normal", "hard")
"""How hard a task felt to the user: легко, нормально, сложно."""
RATING_USEFULNESS = ("low", "normal", "high")
"""How useful a task felt to the user: мало пользы, нормально, полезно."""
RATING_COMMENT_LIMIT = 2000
"""Longest comment on a task, in characters."""

REVIEW_BOXES = 5
"""Leitner boxes of the review schedule are numbered 1 to this (`clern.services.leitner`)."""


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class Course(Base):
    __tablename__ = "courses"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    slug: Mapped[str] = mapped_column(Text, unique=True)
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    std: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Lesson(Base):
    __tablename__ = "lessons"
    __table_args__ = (UniqueConstraint("course_id", "slug"),)

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    course_id: Mapped[int] = mapped_column(ForeignKey("courses.id", ondelete="CASCADE"))
    slug: Mapped[str] = mapped_column(Text)
    position: Mapped[int]
    """Order within the course, from the directory's numeric prefix."""
    title: Mapped[str] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(Text)
    introduces: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    """`clern.tasks.course.Introduces` as JSON."""
    archived_at: Mapped[datetime | None]
    """Set when the lesson disappears from the content on disk; history is kept."""


class Task(Base):
    """The stable identity of a task. Its content lives in `TaskVersion`."""

    __tablename__ = "tasks"
    __table_args__ = (UniqueConstraint("lesson_id", "slug"),)

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    lesson_id: Mapped[int] = mapped_column(ForeignKey("lessons.id", ondelete="CASCADE"))
    slug: Mapped[str] = mapped_column(Text)
    position: Mapped[int]
    # The columns below are copied from the current version so that lists and statistics
    # do not have to open the JSON.
    type: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    difficulty: Mapped[int] = mapped_column(SmallInteger)
    concepts: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    current_version_id: Mapped[int | None] = mapped_column(
        ForeignKey("task_versions.id", use_alter=True, ondelete="SET NULL")
    )
    archived_at: Mapped[datetime | None]


class TaskVersion(Base):
    """Immutable content of a task as it was imported, plus what was computed from it."""

    __tablename__ = "task_versions"
    __table_args__ = (
        UniqueConstraint("task_id", "version"),
        UniqueConstraint("task_id", "content_hash"),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    version: Mapped[int]
    """1, 2, 3, ... per task."""
    content_hash: Mapped[str] = mapped_column(Text)
    """Hash of everything that defines the task; an unchanged task is not re-imported."""
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    """The task model (`clern.tasks.models.Task`) dumped as JSON: statement, files, tests,
    rules, hints, answers. Contains everything hidden from the user as well."""
    reference: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    """`ReferenceData` for code tasks, `PredictReference` for `predict`, NULL for the
    question types that need no sandbox (see `clern.judge.result`)."""
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Submission(Base):
    """One thing the user sent for a task, and what came of it. Also the runner's queue."""

    __tablename__ = "submissions"
    __table_args__ = (
        CheckConstraint(_in("kind", SUBMISSION_KINDS), name="kind"),
        CheckConstraint(_in("status", SUBMISSION_STATUSES), name="status"),
        Index(None, "task_id", "created_at"),
        Index("ix_submissions_queue", "created_at", postgresql_where=text("status = 'queued'")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    task_version_id: Mapped[int] = mapped_column(ForeignKey("task_versions.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    attempt: Mapped[int | None]
    """1, 2, 3, ... per task over `submit` and `answer`; NULL for `run`."""
    input: Mapped[dict[str, Any]] = mapped_column(JSONB)
    """What the user sent, as they sent it: the source text, the chosen order of
    `parsons` lines, an answer, the input of a `run`. (Until `fill` tasks moved to the
    editor, theirs was `fillings`, the text of each blank.)"""
    source: Mapped[str | None] = mapped_column(Text)
    """The complete C source that is judged or run (assembled for `parsons`)."""
    verdict: Mapped[str | None] = mapped_column(Text)
    """`clern.judge.verdicts.Verdict`; NULL until done, and always NULL for `run`."""
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    """`JudgeResult`, `CustomRunResult` or `AnswerResult` as JSON."""
    error: Mapped[str | None] = mapped_column(Text)
    """Why the platform failed, when status is `error`."""
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    # Copied out of `result` for statistics.
    failed_test: Mapped[int | None]
    cpu_time_ms: Mapped[float | None]
    max_rss_kb: Mapped[int | None]
    instructions: Mapped[int | None] = mapped_column(BigInteger)


class TaskState(Base):
    """Where the user stands on a task; kept up to date as events happen."""

    __tablename__ = "task_states"

    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    first_opened_at: Mapped[datetime | None]
    last_opened_at: Mapped[datetime | None]
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    """Number of `submit` and `answer` submissions so far."""
    solved_at: Mapped[datetime | None]
    solved_attempt: Mapped[int | None]
    """The attempt that first got `OK`."""
    hints_revealed: Mapped[int] = mapped_column(server_default=text("0"))
    """How many of the task's hints have been opened, in order."""
    solution_viewed_at: Mapped[datetime | None]
    """When the user first opened the reference solution, if ever."""
    best_submission_id: Mapped[int | None] = mapped_column(
        ForeignKey("submissions.id", ondelete="SET NULL")
    )
    """The `OK` submission with the fewest instructions (or, without counts, the first)."""


class TaskRating(Base):
    """How a task felt to the user, for the authors of the course: one row per task, the
    latest answer. Every change is also an event (`task_rated`), so the history is kept."""

    __tablename__ = "task_ratings"
    __table_args__ = (
        CheckConstraint(
            f"difficulty IS NULL OR {_in('difficulty', RATING_DIFFICULTIES)}", name="difficulty"
        ),
        CheckConstraint(
            f"usefulness IS NULL OR {_in('usefulness', RATING_USEFULNESS)}", name="usefulness"
        ),
        CheckConstraint(
            f"comment IS NULL OR char_length(comment) BETWEEN 1 AND {RATING_COMMENT_LIMIT}",
            name="comment_length",
        ),
        CheckConstraint(
            "difficulty IS NOT NULL OR usefulness IS NOT NULL OR comment IS NOT NULL",
            name="not_empty",
        ),
    )

    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    task_version_id: Mapped[int] = mapped_column(ForeignKey("task_versions.id", ondelete="CASCADE"))
    """The version that was current when the rating was last changed."""
    difficulty: Mapped[str | None] = mapped_column(Text)
    """One of `RATING_DIFFICULTIES`, or NULL when not answered."""
    usefulness: Mapped[str | None] = mapped_column(Text)
    """One of `RATING_USEFULNESS`, or NULL when not answered."""
    comment: Mapped[str | None] = mapped_column(Text)
    """The user's own words, trimmed; NULL when there are none."""
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ConceptReview(Base):
    """The review schedule of one concept label of a course (`tasks.concepts`): a Leitner
    box and the study day it is due on (`clern.services.leitner`). Created by the first
    evidence that the concept is learnt; every change is also an event
    (`concept_reviewed`)."""

    __tablename__ = "concept_reviews"
    __table_args__ = (
        CheckConstraint(f"box BETWEEN 1 AND {REVIEW_BOXES}", name="box"),
        CheckConstraint("successes >= 0 AND lapses >= 0", name="counters"),
        Index(None, "due_on"),
    )

    course_id: Mapped[int] = mapped_column(
        ForeignKey("courses.id", ondelete="CASCADE"), primary_key=True
    )
    concept: Mapped[str] = mapped_column(Text, primary_key=True)
    box: Mapped[int] = mapped_column(SmallInteger)
    due_on: Mapped[date]
    """The study day (`clern.services.days`) from which the concept is due for review."""
    successes: Mapped[int] = mapped_column(server_default=text("0"))
    """Successes after entering: reviews passed (promotions) and practice that postponed one."""
    lapses: Mapped[int] = mapped_column(server_default=text("0"))
    """Times the concept went one box down: a solved task failed or solved only with help."""
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    """When the concept entered the schedule."""
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Event(Base):
    """Append-only activity log: one row per user action (task opened, run, submission, ...)."""

    __tablename__ = "events"
    __table_args__ = (
        Index(None, "kind", "created_at"),
        Index(None, "task_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"))
    submission_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("submissions.id", ondelete="SET NULL")
    )
