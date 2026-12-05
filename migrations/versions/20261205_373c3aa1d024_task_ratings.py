"""task ratings

Revision ID: 373c3aa1d024
Revises: 5e826a0ffd05
Create Date: 2026-12-05 02:27:39.355753+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "373c3aa1d024"
down_revision: str | Sequence[str] | None = "5e826a0ffd05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "task_ratings",
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("task_version_id", sa.Integer(), nullable=False),
        sa.Column("difficulty", sa.Text(), nullable=True),
        sa.Column("usefulness", sa.Text(), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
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
        sa.CheckConstraint(
            "difficulty IS NULL OR difficulty IN ('easy', 'normal', 'hard')",
            name=op.f("ck_task_ratings_difficulty"),
        ),
        sa.CheckConstraint(
            "usefulness IS NULL OR usefulness IN ('low', 'normal', 'high')",
            name=op.f("ck_task_ratings_usefulness"),
        ),
        sa.CheckConstraint(
            "comment IS NULL OR char_length(comment) BETWEEN 1 AND 2000",
            name=op.f("ck_task_ratings_comment_length"),
        ),
        sa.CheckConstraint(
            "difficulty IS NOT NULL OR usefulness IS NOT NULL OR comment IS NOT NULL",
            name=op.f("ck_task_ratings_not_empty"),
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_task_ratings_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_version_id"],
            ["task_versions.id"],
            name=op.f("fk_task_ratings_task_version_id_task_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("task_id", name=op.f("pk_task_ratings")),
    )


def downgrade() -> None:
    op.drop_table("task_ratings")
