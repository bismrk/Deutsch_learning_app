"""add_attempt_evaluation_payload

Revision ID: a6f012c57d8f
Revises: f4d54306e7ec
Create Date: 2026-12-29 00:17:48.497460
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a6f012c57d8f"
down_revision: str | Sequence[str] | None = "f4d54306e7ec"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes."""
    op.add_column(
        "attempts",
        sa.Column(
            "evaluation_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Revert schema changes."""
    op.drop_column("attempts", "evaluation_payload")
