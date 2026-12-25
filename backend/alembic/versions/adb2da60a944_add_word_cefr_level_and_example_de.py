"""add_word_cefr_level_and_example_de

Revision ID: adb2da60a944
Revises: 0dd3cc32cc1a
Create Date: 2026-12-26 00:23:56.763651
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "adb2da60a944"
down_revision: str | Sequence[str] | None = "0dd3cc32cc1a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply schema changes."""
    op.add_column("words", sa.Column("cefr_level", sa.String(length=8), nullable=True))
    op.add_column("words", sa.Column("example_de", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_words_cefr_level_valid"),
        "words",
        "cefr_level IS NULL OR cefr_level IN ('A1', 'A2', 'B1', 'B2', 'C1', 'C2')",
    )


def downgrade() -> None:
    """Revert schema changes."""
    op.drop_constraint(op.f("ck_words_cefr_level_valid"), "words", type_="check")
    op.drop_column("words", "example_de")
    op.drop_column("words", "cefr_level")
