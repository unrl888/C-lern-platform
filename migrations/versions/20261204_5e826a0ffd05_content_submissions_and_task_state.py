"""content, submissions and task state

Revision ID: 5e826a0ffd05
Revises: 62d9f8e085aa
Create Date: 2026-12-04 21:44:45.084051+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "5e826a0ffd05"
down_revision: str | Sequence[str] | None = "62d9f8e085aa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "courses",
        sa.Column("id", sa.Integer(), sa.Identity(always=True), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("std", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_courses")),
        sa.UniqueConstraint("slug", name=op.f("uq_courses_slug")),
    )
    op.create_table(
        "lessons",
        sa.Column("id", sa.Integer(), sa.Identity(always=True), nullable=False),
        sa.Column("course_id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column(
            "introduces",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["course_id"],
            ["courses.id"],
            name=op.f("fk_lessons_course_id_courses"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lessons")),
        sa.UniqueConstraint("course_id", "slug", name=op.f("uq_lessons_course_id_slug")),
    )
    op.create_table(
        "tasks",
        sa.Column("id", sa.Integer(), sa.Identity(always=True), nullable=False),
        sa.Column("lesson_id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("difficulty", sa.SmallInteger(), nullable=False),
        sa.Column(
            "concepts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("current_version_id", sa.Integer(), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["lesson_id"],
            ["lessons.id"],
            name=op.f("fk_tasks_lesson_id_lessons"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tasks")),
        sa.UniqueConstraint("lesson_id", "slug", name=op.f("uq_tasks_lesson_id_slug")),
    )
    op.create_table(
        "task_versions",
        sa.Column("id", sa.Integer(), sa.Identity(always=True), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("spec", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reference", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_task_versions_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_versions")),
        sa.UniqueConstraint(
            "task_id", "content_hash", name=op.f("uq_task_versions_task_id_content_hash")
        ),
        sa.UniqueConstraint("task_id", "version", name=op.f("uq_task_versions_task_id_version")),
    )
    # tasks and task_versions reference each other; this half of the cycle is added once
    # both tables exist.
    op.create_foreign_key(
        op.f("fk_tasks_current_version_id_task_versions"),
        "tasks",
        "task_versions",
        ["current_version_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_table(
        "submissions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("task_version_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=True),
        sa.Column("input", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column("verdict", sa.Text(), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_test", sa.Integer(), nullable=True),
        sa.Column("cpu_time_ms", sa.Double(), nullable=True),
        sa.Column("max_rss_kb", sa.Integer(), nullable=True),
        sa.Column("instructions", sa.BigInteger(), nullable=True),
        sa.CheckConstraint("kind IN ('submit', 'run', 'answer')", name=op.f("ck_submissions_kind")),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'done', 'error')", name=op.f("ck_submissions_status")
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=op.f("fk_submissions_task_id_tasks"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["task_version_id"],
            ["task_versions.id"],
            name=op.f("fk_submissions_task_version_id_task_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_submissions")),
    )
    op.create_index(
        "ix_submissions_queue",
        "submissions",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        op.f("ix_submissions_task_id_created_at"),
        "submissions",
        ["task_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "task_states",
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("first_opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_opened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("solved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("solved_attempt", sa.Integer(), nullable=True),
        sa.Column("hints_revealed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("solution_viewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("best_submission_id", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(
            ["best_submission_id"],
            ["submissions.id"],
            name=op.f("fk_task_states_best_submission_id_submissions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=op.f("fk_task_states_task_id_tasks"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("task_id", name=op.f("pk_task_states")),
    )
    op.add_column("events", sa.Column("task_id", sa.Integer(), nullable=True))
    op.add_column("events", sa.Column("submission_id", sa.BigInteger(), nullable=True))
    op.create_index(
        op.f("ix_events_task_id_created_at"), "events", ["task_id", "created_at"], unique=False
    )
    op.create_foreign_key(
        op.f("fk_events_task_id_tasks"), "events", "tasks", ["task_id"], ["id"], ondelete="SET NULL"
    )
    op.create_foreign_key(
        op.f("fk_events_submission_id_submissions"),
        "events",
        "submissions",
        ["submission_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("fk_events_submission_id_submissions"), "events", type_="foreignkey")
    op.drop_constraint(op.f("fk_events_task_id_tasks"), "events", type_="foreignkey")
    op.drop_index(op.f("ix_events_task_id_created_at"), table_name="events")
    op.drop_column("events", "submission_id")
    op.drop_column("events", "task_id")
    op.drop_table("task_states")
    op.drop_index(op.f("ix_submissions_task_id_created_at"), table_name="submissions")
    op.drop_index(
        "ix_submissions_queue",
        table_name="submissions",
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.drop_table("submissions")
    op.drop_constraint(
        op.f("fk_tasks_current_version_id_task_versions"), "tasks", type_="foreignkey"
    )
    op.drop_table("task_versions")
    op.drop_table("tasks")
    op.drop_table("lessons")
    op.drop_table("courses")
