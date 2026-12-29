"""add_review_log_attempt_id_duration_ms_and_backfill

Revision ID: 0e7da443e470
Revises: a6f012c57d8f
Create Date: 2026-12-29 15:27:09.748852
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0e7da443e470"
down_revision: str | Sequence[str] | None = "a6f012c57d8f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_REVIEW_LOG_SQL = sa.text(
    """
    WITH raw_extracted AS (
        SELECT
            a.id AS attempt_id,
            a.user_id,
            a.created_at AS reviewed_at,
            elem.ord::bigint AS ord,
            CASE
                WHEN jsonb_typeof(elem.item) = 'object'
                     AND jsonb_typeof(elem.item -> 'word_id') IN ('number', 'string')
                THEN elem.item ->> 'word_id'
            END AS raw_word_id,
            CASE
                WHEN jsonb_typeof(elem.item) = 'object'
                THEN COALESCE(
                    NULLIF(elem.item -> 'fsrs_rating', 'null'::jsonb),
                    elem.item -> 'rating'
                )
            END AS raw_rating
        FROM attempts a
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE
                WHEN jsonb_typeof(a.fsrs_ratings) = 'array' THEN a.fsrs_ratings
                ELSE '[]'::jsonb
            END
        ) WITH ORDINALITY AS elem(item, ord)
        WHERE a.user_answer IS NOT NULL
          AND a.fsrs_ratings IS NOT NULL
          AND a.created_at <= NOW()
          AND jsonb_typeof(a.fsrs_ratings) = 'array'

        UNION ALL

        SELECT
            a.id AS attempt_id,
            a.user_id,
            a.created_at AS reviewed_at,
            0::bigint AS ord,
            kv.key AS raw_word_id,
            CASE
                WHEN jsonb_typeof(kv.value) = 'number' THEN kv.value
                WHEN jsonb_typeof(kv.value) = 'object' THEN COALESCE(
                    NULLIF(kv.value -> 'fsrs_rating', 'null'::jsonb),
                    kv.value -> 'rating'
                )
            END AS raw_rating
        FROM attempts a
        CROSS JOIN LATERAL jsonb_each(
            CASE
                WHEN jsonb_typeof(a.fsrs_ratings) = 'object' THEN a.fsrs_ratings
                ELSE '{}'::jsonb
            END
        ) AS kv(key, value)
        WHERE a.user_answer IS NOT NULL
          AND a.fsrs_ratings IS NOT NULL
          AND a.created_at <= NOW()
          AND jsonb_typeof(a.fsrs_ratings) = 'object'

        UNION ALL

        SELECT
            a.id AS attempt_id,
            a.user_id,
            a.created_at AS reviewed_at,
            0::bigint AS ord,
            CASE
                WHEN jsonb_typeof(a.fsrs_ratings -> 'word_id') IN ('number', 'string')
                THEN a.fsrs_ratings ->> 'word_id'
            END AS raw_word_id,
            COALESCE(
                NULLIF(a.fsrs_ratings -> 'fsrs_rating', 'null'::jsonb),
                a.fsrs_ratings -> 'rating'
            ) AS raw_rating
        FROM attempts a
        WHERE a.user_answer IS NOT NULL
          AND a.fsrs_ratings IS NOT NULL
          AND a.created_at <= NOW()
          AND jsonb_typeof(a.fsrs_ratings) = 'object'
          AND a.fsrs_ratings ? 'word_id'
    ),
    parsed AS (
        SELECT
            attempt_id,
            user_id,
            reviewed_at,
            ord,
            CASE
                WHEN raw_word_id IS NOT NULL
                     AND raw_word_id ~ '^[0-9]+$'
                     AND length(ltrim(raw_word_id, '0')) BETWEEN 1 AND 10
                THEN
                    CASE
                        WHEN ltrim(raw_word_id, '0')::bigint <= 2147483647
                        THEN ltrim(raw_word_id, '0')::integer
                    END
            END AS word_id,
            CASE
                WHEN raw_rating IS NOT NULL
                     AND jsonb_typeof(raw_rating) = 'number'
                     AND (raw_rating #>> '{}') ~ '^[1-4]$'
                THEN (raw_rating #>> '{}')::integer
            END AS rating
        FROM raw_extracted
    ),
    deduped AS (
        SELECT DISTINCT ON (attempt_id, word_id)
            attempt_id,
            user_id,
            word_id,
            rating,
            reviewed_at
        FROM parsed
        WHERE word_id IS NOT NULL
          AND rating IS NOT NULL
        ORDER BY attempt_id, word_id, ord ASC
    )
    INSERT INTO review_log (
        user_id,
        word_id,
        attempt_id,
        duration_ms,
        rating,
        source,
        state_before,
        state_after,
        reviewed_at
    )
    SELECT
        d.user_id,
        d.word_id,
        d.attempt_id,
        NULL,
        d.rating,
        'session',
        0,
        1,
        d.reviewed_at
    FROM deduped d
    JOIN users u ON u.telegram_id = d.user_id
    JOIN words w ON w.id = d.word_id
    WHERE NOT EXISTS (
        SELECT 1
        FROM review_log rl
        WHERE (
            rl.attempt_id = d.attempt_id
            AND rl.word_id = d.word_id
        )
        OR (
            rl.user_id = d.user_id
            AND rl.word_id = d.word_id
            AND rl.source = 'session'
            AND rl.reviewed_at = d.reviewed_at
        )
    )
    """,
)


def upgrade() -> None:
    """Apply schema changes and backfill historical session ratings into review_log."""
    op.add_column("review_log", sa.Column("attempt_id", sa.Integer(), nullable=True))
    op.add_column("review_log", sa.Column("duration_ms", sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_review_log_attempt_id_attempts"),
        "review_log",
        "attempts",
        ["attempt_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        op.f("ck_review_log_duration_ms_range"),
        "review_log",
        "duration_ms IS NULL OR (duration_ms >= 0 AND duration_ms <= 3600000)",
    )
    op.create_index(
        "ix_review_log_attempt_id",
        "review_log",
        ["attempt_id"],
        unique=False,
    )
    op.execute(_BACKFILL_REVIEW_LOG_SQL)


def downgrade() -> None:
    """Revert schema changes while preserving existing review_log rows."""
    op.drop_index("ix_review_log_attempt_id", table_name="review_log")
    op.drop_constraint(
        op.f("fk_review_log_attempt_id_attempts"),
        "review_log",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("ck_review_log_duration_ms_range"),
        "review_log",
        type_="check",
    )
    op.drop_column("review_log", "duration_ms")
    op.drop_column("review_log", "attempt_id")
