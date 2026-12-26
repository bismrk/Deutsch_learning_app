"""add_word_grammar_note

Revision ID: 3fbfcf256b15
Revises: adb2da60a944
Create Date: 2026-12-26 11:11:48.161132
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3fbfcf256b15"
down_revision: str | Sequence[str] | None = "adb2da60a944"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes."""
    op.add_column("words", sa.Column("grammar_note", sa.String(length=200), nullable=True))


def downgrade() -> None:
    """Revert schema changes."""
    op.drop_column("words", "grammar_note")
