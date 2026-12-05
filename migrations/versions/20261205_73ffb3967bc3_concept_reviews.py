"""concept reviews

The review schedule starts empty: earlier attempts are not replayed into it.

Revision ID: 73ffb3967bc3
Revises: 373c3aa1d024
Create Date: 2026-12-05 15:42:22.029804+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "73ffb3967bc3"
down_revision: str | Sequence[str] | None = "373c3aa1d024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "concept_reviews",
        sa.Column("course_id", sa.Integer(), nullable=False),
        sa.Column("concept", sa.Text(), nullable=False),
        sa.Column("box", sa.SmallInteger(), nullable=False),
        sa.Column("due_on", sa.Date(), nullable=False),
        sa.Column("successes", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("lapses", sa.Integer(), server_default=sa.text("0"), nullable=False),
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
        sa.CheckConstraint("box BETWEEN 1 AND 5", name=op.f("ck_concept_reviews_box")),
        sa.CheckConstraint(
            "successes >= 0 AND lapses >= 0", name=op.f("ck_concept_reviews_counters")
        ),
        sa.ForeignKeyConstraint(
            ["course_id"],
            ["courses.id"],
            name=op.f("fk_concept_reviews_course_id_courses"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("course_id", "concept", name=op.f("pk_concept_reviews")),
    )
    op.create_index(op.f("ix_concept_reviews_due_on"), "concept_reviews", ["due_on"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_concept_reviews_due_on"), table_name="concept_reviews")
    op.drop_table("concept_reviews")
