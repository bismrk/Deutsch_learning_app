"""add_word_partizip_ii

Revision ID: 0dd3cc32cc1a
Revises: 0451ffe8fdd8
Create Date: 2026-12-25 22:55:02.557782
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0dd3cc32cc1a"
down_revision: str | Sequence[str] | None = "0451ffe8fdd8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes."""
    op.add_column("words", sa.Column("partizip_ii", sa.Text(), nullable=True))


def downgrade() -> None:
    """Revert schema changes."""
    op.drop_column("words", "partizip_ii")
