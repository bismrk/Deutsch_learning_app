"""add_review_log

Revision ID: c26b8393eab5
Revises: bf158ddbcfa5
Create Date: 2026-12-27 12:52:47.191719
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c26b8393eab5"
down_revision: str | Sequence[str] | None = "bf158ddbcfa5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes."""
    op.create_table(
        "review_log",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("word_id", sa.Integer(), nullable=False),
        sa.Column("rating", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("state_before", sa.Integer(), nullable=False),
        sa.Column("state_after", sa.Integer(), nullable=False),
        sa.Column(
            "reviewed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('cards', 'session')",
            name=op.f("ck_review_log_source_valid"),
        ),
        sa.CheckConstraint(
            "rating >= 1 AND rating <= 4",
            name=op.f("ck_review_log_rating_range"),
        ),
        sa.CheckConstraint(
            "state_after >= 0 AND state_after <= 3",
            name=op.f("ck_review_log_state_after_range"),
        ),
        sa.CheckConstraint(
            "state_before >= 0 AND state_before <= 3",
            name=op.f("ck_review_log_state_before_range"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.telegram_id"],
            name=op.f("fk_review_log_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["word_id"],
            ["words.id"],
            name=op.f("fk_review_log_word_id_words"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_review_log")),
    )
    op.create_index(
        "ix_review_log_user_id_reviewed_at_desc",
        "review_log",
        ["user_id", sa.literal_column("reviewed_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_review_log_user_id_word_id_reviewed_at",
        "review_log",
        ["user_id", "word_id", "reviewed_at"],
        unique=False,
    )


def downgrade() -> None:
    """Revert schema changes."""
    op.drop_index("ix_review_log_user_id_word_id_reviewed_at", table_name="review_log")
    op.drop_index("ix_review_log_user_id_reviewed_at_desc", table_name="review_log")
    op.drop_table("review_log")
