"""add_session_generating_status_and_partial_unique_index

Revision ID: f4d54306e7ec
Revises: c26b8393eab5
Create Date: 2026-12-28 23:42:57.491390
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f4d54306e7ec"
down_revision: str | Sequence[str] | None = "c26b8393eab5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes."""
    op.drop_constraint(op.f("ck_sessions_status_valid"), "sessions", type_="check")
    op.create_check_constraint(
        op.f("ck_sessions_status_valid"),
        "sessions",
        "status IN ('generating', 'active', 'completed', 'abandoned')",
    )
    op.create_index(
        "uq_sessions_one_active_or_generating_per_user",
        "sessions",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('active', 'generating')"),
    )


def downgrade() -> None:
    """Revert schema changes."""
    op.drop_index(
        "uq_sessions_one_active_or_generating_per_user",
        table_name="sessions",
        postgresql_where=sa.text("status IN ('active', 'generating')"),
    )
    op.execute(sa.text("DELETE FROM sessions WHERE status = 'generating'"))
    op.drop_constraint(op.f("ck_sessions_status_valid"), "sessions", type_="check")
    op.create_check_constraint(
        op.f("ck_sessions_status_valid"),
        "sessions",
        "status IN ('active', 'completed', 'abandoned')",
    )
