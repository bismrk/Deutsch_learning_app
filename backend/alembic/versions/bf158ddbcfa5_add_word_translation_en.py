"""add_word_translation_en

Revision ID: bf158ddbcfa5
Revises: 3fbfcf256b15
Create Date: 2026-12-26 11:56:57.924840
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "bf158ddbcfa5"
down_revision: str | Sequence[str] | None = "3fbfcf256b15"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes."""
    op.add_column("words", sa.Column("translation_en", sa.String(length=255), nullable=True))


def downgrade() -> None:
    """Revert schema changes."""
    op.drop_column("words", "translation_en")
