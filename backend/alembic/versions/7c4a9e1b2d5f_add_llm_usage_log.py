"""add_llm_usage_log

Revision ID: 7c4a9e1b2d5f
Revises: 0e7da443e470
Create Date: 2026-12-31 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7c4a9e1b2d5f"
down_revision: str | Sequence[str] | None = "0e7da443e470"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes."""
    op.create_table(
        "llm_usage_log",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("call_type", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("prompt_cache_hit_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "parse_succeeded",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "call_type IN ("
            "'exercise_generate', "
            "'exercise_generate_batch', "
            "'answer_evaluate', "
            "'vocab_enrich', "
            "'other'"
            ")",
            name=op.f("ck_llm_usage_log_call_type_valid"),
        ),
        sa.CheckConstraint(
            "prompt_tokens IS NULL OR prompt_tokens >= 0",
            name=op.f("ck_llm_usage_log_prompt_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "prompt_cache_hit_tokens IS NULL OR prompt_cache_hit_tokens >= 0",
            name=op.f("ck_llm_usage_log_prompt_cache_hit_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "completion_tokens IS NULL OR completion_tokens >= 0",
            name=op.f("ck_llm_usage_log_completion_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "total_tokens IS NULL OR total_tokens >= 0",
            name=op.f("ck_llm_usage_log_total_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name=op.f("ck_llm_usage_log_duration_ms_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.telegram_id"],
            name=op.f("fk_llm_usage_log_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_llm_usage_log")),
    )
    op.create_index(
        "ix_llm_usage_log_user_id_created_at_desc",
        "llm_usage_log",
        ["user_id", sa.literal_column("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_llm_usage_log_call_type_created_at_desc",
        "llm_usage_log",
        ["call_type", sa.literal_column("created_at DESC")],
        unique=False,
    )


def downgrade() -> None:
    """Revert schema changes."""
    op.drop_index("ix_llm_usage_log_call_type_created_at_desc", table_name="llm_usage_log")
    op.drop_index("ix_llm_usage_log_user_id_created_at_desc", table_name="llm_usage_log")
    op.drop_table("llm_usage_log")
