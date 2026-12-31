import configparser
import subprocess
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.db.base import create_async_db_engine

BACKEND_DIR = Path(__file__).resolve().parent.parent
EXPECTED_APP_TABLES = frozenset(
    {
        "users",
        "decks",
        "words",
        "user_word_fsrs",
        "review_log",
        "sessions",
        "attempts",
        "weekly_snapshots",
        "llm_usage_log",
    },
)
EXPECTED_CUSTOM_INDEXES = frozenset(
    {
        "ix_user_word_fsrs_user_id_due_at",
        "ix_review_log_user_id_reviewed_at_desc",
        "ix_review_log_user_id_word_id_reviewed_at",
        "ix_review_log_attempt_id",
        "ix_attempts_user_id_created_at_desc",
        "ix_llm_usage_log_user_id_created_at_desc",
        "ix_llm_usage_log_call_type_created_at_desc",
        "uq_words_deck_id_word_de_normalized",
        "uq_weekly_snapshots_user_id_week_start",
        "uq_sessions_one_active_or_generating_per_user",
    },
)


def test_alembic_ini_contains_no_hardcoded_database_url() -> None:
    parser = configparser.ConfigParser()
    parser.read(BACKEND_DIR / "alembic.ini", encoding="utf-8")

    sqlalchemy_url = parser.get("alembic", "sqlalchemy.url", fallback="").strip()
    assert sqlalchemy_url == ""


async def _fetch_public_tables_and_indexes(
    database_url: str,
) -> tuple[set[str], dict[str, tuple[str, str]]]:
    engine = create_async_db_engine(database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            tables_result = await conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"),
            )
            tables = {row.tablename for row in tables_result}

            indexes_result = await conn.execute(
                text(
                    """
                    SELECT tablename, indexname, indexdef
                    FROM pg_indexes
                    WHERE schemaname = 'public'
                    """,
                ),
            )
            indexes = {row.indexname: (row.tablename, row.indexdef) for row in indexes_result}
            return tables, indexes
    finally:
        await engine.dispose()


async def test_alembic_upgrade_downgrade_upgrade_cycle(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    try:
        # 1. Upgrade to head
        up_first = alembic_runner(test_database_url, "upgrade", "head")
        assert up_first.returncode == 0, f"STDERR:\n{up_first.stderr}\nSTDOUT:\n{up_first.stdout}"

        tables_after_up, indexes_after_up = await _fetch_public_tables_and_indexes(
            test_database_url,
        )
        assert EXPECTED_APP_TABLES.issubset(tables_after_up)
        assert EXPECTED_CUSTOM_INDEXES.issubset(indexes_after_up.keys())

        # 2. Downgrade to base — no application tables or indexes may remain
        down_res = alembic_runner(test_database_url, "downgrade", "base")
        assert down_res.returncode == 0, f"STDERR:\n{down_res.stderr}\nSTDOUT:\n{down_res.stdout}"

        tables_after_down, indexes_after_down = await _fetch_public_tables_and_indexes(
            test_database_url,
        )
        assert EXPECTED_APP_TABLES.isdisjoint(tables_after_down)
        remaining_app_indexes = {
            idx_name
            for idx_name, (tbl_name, _) in indexes_after_down.items()
            if tbl_name != "alembic_version"
        }
        assert remaining_app_indexes == set()

        # 3. Re-upgrade to head cleanly
        up_second = alembic_runner(test_database_url, "upgrade", "head")
        assert up_second.returncode == 0, (
            f"STDERR:\n{up_second.stderr}\nSTDOUT:\n{up_second.stdout}"
        )

        tables_after_reup, indexes_after_reup = await _fetch_public_tables_and_indexes(
            test_database_url,
        )
        assert EXPECTED_APP_TABLES.issubset(tables_after_reup)
        assert EXPECTED_CUSTOM_INDEXES.issubset(indexes_after_reup.keys())
    finally:
        # Always restore head so subsequent tests see the migrated schema
        alembic_runner(test_database_url, "upgrade", "head")


def test_alembic_accepts_plain_postgresql_url_scheme(
    migrated_test_db_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    plain_postgres_url = migrated_test_db_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    assert plain_postgres_url.startswith("postgresql://")

    result = alembic_runner(plain_postgres_url, "current")
    assert result.returncode == 0, f"STDERR:\n{result.stderr}\nSTDOUT:\n{result.stdout}"
    assert "(head)" in result.stdout


async def test_required_indexes_exist_in_pg_indexes(db_session: AsyncSession) -> None:
    result = await db_session.execute(
        text(
            """
            SELECT tablename, indexname, indexdef
            FROM pg_indexes
            WHERE schemaname = 'public'
            """,
        ),
    )
    indexes = {row.indexname: (row.tablename, row.indexdef) for row in result}

    # 1. user_word_fsrs(user_id, due_at)
    assert "ix_user_word_fsrs_user_id_due_at" in indexes
    fsrs_table, fsrs_def = indexes["ix_user_word_fsrs_user_id_due_at"]
    assert fsrs_table == "user_word_fsrs"
    assert "(user_id, due_at)" in fsrs_def

    # 2. attempts(user_id, created_at DESC)
    assert "ix_attempts_user_id_created_at_desc" in indexes
    attempts_table, attempts_def = indexes["ix_attempts_user_id_created_at_desc"]
    assert attempts_table == "attempts"
    assert "(user_id, created_at DESC)" in attempts_def

    # 3. Unique functional index on words(deck_id, lower(trim(word_de)))
    assert "uq_words_deck_id_word_de_normalized" in indexes
    words_table, words_def = indexes["uq_words_deck_id_word_de_normalized"]
    assert words_table == "words"
    assert words_def.startswith("CREATE UNIQUE INDEX ")
    words_def_lower = words_def.lower()
    assert "deck_id" in words_def_lower
    assert "lower(" in words_def_lower
    assert "trim(" in words_def_lower
    assert "word_de" in words_def_lower

    # 4. Unique index/constraint on weekly_snapshots(user_id, week_start)
    assert "uq_weekly_snapshots_user_id_week_start" in indexes
    snap_table, snap_def = indexes["uq_weekly_snapshots_user_id_week_start"]
    assert snap_table == "weekly_snapshots"
    assert snap_def.startswith("CREATE UNIQUE INDEX ")
    assert "(user_id, week_start)" in snap_def

    # 5. review_log(user_id, reviewed_at DESC)
    assert "ix_review_log_user_id_reviewed_at_desc" in indexes
    rl_desc_table, rl_desc_def = indexes["ix_review_log_user_id_reviewed_at_desc"]
    assert rl_desc_table == "review_log"
    assert "(user_id, reviewed_at DESC)" in rl_desc_def

    # 6. review_log(user_id, word_id, reviewed_at)
    assert "ix_review_log_user_id_word_id_reviewed_at" in indexes
    rl_word_table, rl_word_def = indexes["ix_review_log_user_id_word_id_reviewed_at"]
    assert rl_word_table == "review_log"
    assert "(user_id, word_id, reviewed_at)" in rl_word_def

    # 6b. review_log(attempt_id)
    assert "ix_review_log_attempt_id" in indexes
    rl_attempt_table, rl_attempt_def = indexes["ix_review_log_attempt_id"]
    assert rl_attempt_table == "review_log"
    assert "(attempt_id)" in rl_attempt_def

    # 7. Partial unique index on sessions(user_id) WHERE status IN ('active', 'generating')
    assert "uq_sessions_one_active_or_generating_per_user" in indexes
    sess_idx_table, sess_idx_def = indexes["uq_sessions_one_active_or_generating_per_user"]
    assert sess_idx_table == "sessions"
    assert sess_idx_def.startswith("CREATE UNIQUE INDEX ")
    assert "(user_id)" in sess_idx_def
    sess_idx_def_lower = sess_idx_def.lower()
    assert "where" in sess_idx_def_lower
    assert "active" in sess_idx_def_lower
    assert "generating" in sess_idx_def_lower

    # 8. llm_usage_log(user_id, created_at DESC)
    assert "ix_llm_usage_log_user_id_created_at_desc" in indexes
    usage_user_table, usage_user_def = indexes["ix_llm_usage_log_user_id_created_at_desc"]
    assert usage_user_table == "llm_usage_log"
    assert "(user_id, created_at DESC)" in usage_user_def

    # 9. llm_usage_log(call_type, created_at DESC)
    assert "ix_llm_usage_log_call_type_created_at_desc" in indexes
    usage_type_table, usage_type_def = indexes["ix_llm_usage_log_call_type_created_at_desc"]
    assert usage_type_table == "llm_usage_log"
    assert "(call_type, created_at DESC)" in usage_type_def


async def _fetch_words_columns(database_url: str) -> dict[str, tuple[str, str]]:
    engine = create_async_db_engine(database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(
                text(
                    """
                    SELECT column_name, data_type, is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'words'
                    """,
                ),
            )
            return {row.column_name: (row.data_type, row.is_nullable) for row in result}
    finally:
        await engine.dispose()


async def _fetch_words_check_constraints(database_url: str) -> set[str]:
    engine = create_async_db_engine(database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(
                text(
                    """
                    SELECT con.conname
                    FROM pg_constraint con
                    JOIN pg_class rel ON rel.oid = con.conrelid
                    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                    WHERE nsp.nspname = 'public'
                      AND rel.relname = 'words'
                      AND con.contype = 'c'
                    """,
                ),
            )
            return {row.conname for row in result}
    finally:
        await engine.dispose()


async def test_partizip_ii_migration_cycle_preserves_existing_words_and_passes_alembic_check(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    migration_user_id = 9_880_000_001
    engine = create_async_db_engine(test_database_url, poolclass=NullPool)
    try:
        # 1. Start at previous revision 0451ffe8fdd8 (before words.partizip_ii)
        down_prev = alembic_runner(test_database_url, "downgrade", "0451ffe8fdd8")
        assert down_prev.returncode == 0, (
            f"STDERR:\n{down_prev.stderr}\nSTDOUT:\n{down_prev.stdout}"
        )

        cols_before = await _fetch_words_columns(test_database_url)
        assert "partizip_ii" not in cols_before

        # Seed a real row in words prior to applying the migration
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
            await conn.execute(
                text("INSERT INTO users (telegram_id) VALUES (:uid)"),
                {"uid": migration_user_id},
            )
            deck_id = (
                await conn.execute(
                    text(
                        "INSERT INTO decks (owner_id, title, level) "
                        "VALUES (:uid, 'Migration Deck', 'A1') RETURNING id",
                    ),
                    {"uid": migration_user_id},
                )
            ).scalar_one()
            word_id = (
                await conn.execute(
                    text(
                        "INSERT INTO words (deck_id, word_de, translation_ua, part_of_speech) "
                        "VALUES (:deck_id, 'geben', 'давати', 'verb') RETURNING id",
                    ),
                    {"deck_id": deck_id},
                )
            ).scalar_one()

        # 2. Upgrade to 0dd3cc32cc1a -> words.partizip_ii added (TEXT NULL), existing row preserved
        up_partizip = alembic_runner(test_database_url, "upgrade", "0dd3cc32cc1a")
        assert up_partizip.returncode == 0, (
            f"STDERR:\n{up_partizip.stderr}\nSTDOUT:\n{up_partizip.stdout}"
        )

        cols_after_up = await _fetch_words_columns(test_database_url)
        assert cols_after_up["partizip_ii"] == ("text", "YES")

        async with engine.begin() as conn:
            row = (
                await conn.execute(
                    text("SELECT word_de, translation_ua, partizip_ii FROM words WHERE id = :wid"),
                    {"wid": word_id},
                )
            ).one()
            assert row.word_de == "geben"
            assert row.translation_ua == "давати"
            assert row.partizip_ii is None

            await conn.execute(
                text("UPDATE words SET partizip_ii = 'hat gegeben' WHERE id = :wid"),
                {"wid": word_id},
            )

        # 3. Downgrade -1 -> words.partizip_ii dropped, existing row preserved
        down_one = alembic_runner(test_database_url, "downgrade", "-1")
        assert down_one.returncode == 0, f"STDERR:\n{down_one.stderr}\nSTDOUT:\n{down_one.stdout}"

        cols_after_down = await _fetch_words_columns(test_database_url)
        assert "partizip_ii" not in cols_after_down

        async with engine.connect() as conn:
            preserved = (
                await conn.execute(
                    text("SELECT word_de, translation_ua FROM words WHERE id = :wid"),
                    {"wid": word_id},
                )
            ).one()
            assert preserved.word_de == "geben"
            assert preserved.translation_ua == "давати"

        # 4. Re-upgrade to head and run `alembic check`
        reup_head = alembic_runner(test_database_url, "upgrade", "head")
        assert reup_head.returncode == 0, (
            f"STDERR:\n{reup_head.stderr}\nSTDOUT:\n{reup_head.stdout}"
        )

        cols_after_reup = await _fetch_words_columns(test_database_url)
        assert cols_after_reup["partizip_ii"] == ("text", "YES")

        check_res = alembic_runner(test_database_url, "check")
        assert check_res.returncode == 0, (
            f"STDERR:\n{check_res.stderr}\nSTDOUT:\n{check_res.stdout}"
        )
    finally:
        alembic_runner(test_database_url, "upgrade", "head")
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
        await engine.dispose()


async def test_cefr_and_example_de_migration_cycle_preserves_existing_words_and_alembic_check(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    migration_user_id = 9_880_000_002
    engine = create_async_db_engine(test_database_url, poolclass=NullPool)
    try:
        # 1. Start at previous revision 0dd3cc32cc1a (before cefr_level & example_de)
        down_prev = alembic_runner(test_database_url, "downgrade", "0dd3cc32cc1a")
        assert down_prev.returncode == 0, (
            f"STDERR:\n{down_prev.stderr}\nSTDOUT:\n{down_prev.stdout}"
        )

        cols_before = await _fetch_words_columns(test_database_url)
        assert "cefr_level" not in cols_before
        assert "example_de" not in cols_before
        constraints_before = await _fetch_words_check_constraints(test_database_url)
        assert "ck_words_cefr_level_valid" not in constraints_before

        # Seed an existing word row on revision 0dd3cc32cc1a
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
            await conn.execute(
                text("INSERT INTO users (telegram_id) VALUES (:uid)"),
                {"uid": migration_user_id},
            )
            deck_id = (
                await conn.execute(
                    text(
                        "INSERT INTO decks (owner_id, title, level) "
                        "VALUES (:uid, 'CEFR Migration Deck', 'A2') RETURNING id",
                    ),
                    {"uid": migration_user_id},
                )
            ).scalar_one()
            word_id = (
                await conn.execute(
                    text(
                        "INSERT INTO words (deck_id, word_de, translation_ua, "
                        "part_of_speech, partizip_ii) "
                        "VALUES (:deck_id, 'beginnen', 'починати', 'verb', 'hat begonnen') "
                        "RETURNING id",
                    ),
                    {"deck_id": deck_id},
                )
            ).scalar_one()

        # 2. Upgrade to adb2da60a944 -> columns + CHECK constraint added, existing row preserved
        up_cefr = alembic_runner(test_database_url, "upgrade", "adb2da60a944")
        assert up_cefr.returncode == 0, f"STDERR:\n{up_cefr.stderr}\nSTDOUT:\n{up_cefr.stdout}"

        cols_after_up = await _fetch_words_columns(test_database_url)
        assert cols_after_up["cefr_level"] == ("character varying", "YES")
        assert cols_after_up["example_de"] == ("text", "YES")
        constraints_after_up = await _fetch_words_check_constraints(test_database_url)
        assert "ck_words_cefr_level_valid" in constraints_after_up

        async with engine.begin() as conn:
            col_len = (
                await conn.execute(
                    text(
                        """
                        SELECT character_maximum_length
                        FROM information_schema.columns
                        WHERE table_schema = 'public'
                          AND table_name = 'words'
                          AND column_name = 'cefr_level'
                        """,
                    ),
                )
            ).scalar_one()
            assert col_len == 8

            row = (
                await conn.execute(
                    text(
                        "SELECT word_de, translation_ua, part_of_speech, partizip_ii, "
                        "cefr_level, example_de FROM words WHERE id = :wid",
                    ),
                    {"wid": word_id},
                )
            ).one()
            assert row.word_de == "beginnen"
            assert row.translation_ua == "починати"
            assert row.part_of_speech == "verb"
            assert row.partizip_ii == "hat begonnen"
            assert row.cefr_level is None
            assert row.example_de is None

            await conn.execute(
                text(
                    "UPDATE words SET cefr_level = 'A1', "
                    "example_de = 'Der Kurs **beginnt** heute.' WHERE id = :wid",
                ),
                {"wid": word_id},
            )

        # 3. Downgrade -1 -> constraint and both columns dropped, existing row preserved intact
        down_one = alembic_runner(test_database_url, "downgrade", "-1")
        assert down_one.returncode == 0, f"STDERR:\n{down_one.stderr}\nSTDOUT:\n{down_one.stdout}"

        cols_after_down = await _fetch_words_columns(test_database_url)
        assert "cefr_level" not in cols_after_down
        assert "example_de" not in cols_after_down
        constraints_after_down = await _fetch_words_check_constraints(test_database_url)
        assert "ck_words_cefr_level_valid" not in constraints_after_down

        async with engine.connect() as conn:
            preserved = (
                await conn.execute(
                    text(
                        "SELECT word_de, translation_ua, part_of_speech, partizip_ii "
                        "FROM words WHERE id = :wid",
                    ),
                    {"wid": word_id},
                )
            ).one()
            assert preserved.word_de == "beginnen"
            assert preserved.translation_ua == "починати"
            assert preserved.part_of_speech == "verb"
            assert preserved.partizip_ii == "hat begonnen"

        # 4. Re-upgrade to head and verify `alembic check` passes cleanly
        reup_head = alembic_runner(test_database_url, "upgrade", "head")
        assert reup_head.returncode == 0, (
            f"STDERR:\n{reup_head.stderr}\nSTDOUT:\n{reup_head.stdout}"
        )

        cols_after_reup = await _fetch_words_columns(test_database_url)
        assert cols_after_reup["cefr_level"] == ("character varying", "YES")
        assert cols_after_reup["example_de"] == ("text", "YES")
        constraints_after_reup = await _fetch_words_check_constraints(test_database_url)
        assert "ck_words_cefr_level_valid" in constraints_after_reup

        check_res = alembic_runner(test_database_url, "check")
        assert check_res.returncode == 0, (
            f"STDERR:\n{check_res.stderr}\nSTDOUT:\n{check_res.stdout}"
        )
    finally:
        alembic_runner(test_database_url, "upgrade", "head")
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
        await engine.dispose()


async def test_grammar_note_migration_cycle_preserves_existing_words_and_alembic_check(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    migration_user_id = 9_880_000_003
    engine = create_async_db_engine(test_database_url, poolclass=NullPool)
    try:
        # 1. Start at previous revision adb2da60a944 (before words.grammar_note)
        down_prev = alembic_runner(test_database_url, "downgrade", "adb2da60a944")
        assert down_prev.returncode == 0, (
            f"STDERR:\n{down_prev.stderr}\nSTDOUT:\n{down_prev.stdout}"
        )

        cols_before = await _fetch_words_columns(test_database_url)
        assert "grammar_note" not in cols_before

        # Seed an existing word row on revision adb2da60a944
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
            await conn.execute(
                text("INSERT INTO users (telegram_id) VALUES (:uid)"),
                {"uid": migration_user_id},
            )
            deck_id = (
                await conn.execute(
                    text(
                        "INSERT INTO decks (owner_id, title, level) "
                        "VALUES (:uid, 'Grammar Note Migration Deck', 'A2') RETURNING id",
                    ),
                    {"uid": migration_user_id},
                )
            ).scalar_one()
            word_id = (
                await conn.execute(
                    text(
                        "INSERT INTO words (deck_id, word_de, translation_ua, "
                        "part_of_speech, partizip_ii, cefr_level, example_de) "
                        "VALUES (:deck_id, 'gratulieren', 'вітати', 'verb', 'hat gratuliert', "
                        "'A2', 'Ich **gratuliere** dir zum Geburtstag.') "
                        "RETURNING id",
                    ),
                    {"deck_id": deck_id},
                )
            ).scalar_one()

        # 2. Upgrade to 3fbfcf256b15 -> words.grammar_note VARCHAR(200) NULL added, row preserved
        up_grammar = alembic_runner(test_database_url, "upgrade", "3fbfcf256b15")
        assert up_grammar.returncode == 0, (
            f"STDERR:\n{up_grammar.stderr}\nSTDOUT:\n{up_grammar.stdout}"
        )

        cols_after_up = await _fetch_words_columns(test_database_url)
        assert cols_after_up["grammar_note"] == ("character varying", "YES")

        async with engine.begin() as conn:
            col_len = (
                await conn.execute(
                    text(
                        """
                        SELECT character_maximum_length
                        FROM information_schema.columns
                        WHERE table_schema = 'public'
                          AND table_name = 'words'
                          AND column_name = 'grammar_note'
                        """,
                    ),
                )
            ).scalar_one()
            assert col_len == 200

            row = (
                await conn.execute(
                    text(
                        "SELECT word_de, translation_ua, part_of_speech, partizip_ii, "
                        "cefr_level, example_de, grammar_note FROM words WHERE id = :wid",
                    ),
                    {"wid": word_id},
                )
            ).one()
            assert row.word_de == "gratulieren"
            assert row.translation_ua == "вітати"
            assert row.part_of_speech == "verb"
            assert row.partizip_ii == "hat gratuliert"
            assert row.cefr_level == "A2"
            assert row.example_de == "Ich **gratuliere** dir zum Geburtstag."
            assert row.grammar_note is None

            await conn.execute(
                text(
                    "UPDATE words SET grammar_note = 'Dativ (jdm. gratulieren zu + Dat.)' "
                    "WHERE id = :wid",
                ),
                {"wid": word_id},
            )

        # 3. Downgrade -1 -> words.grammar_note dropped, existing row preserved intact
        down_one = alembic_runner(test_database_url, "downgrade", "-1")
        assert down_one.returncode == 0, f"STDERR:\n{down_one.stderr}\nSTDOUT:\n{down_one.stdout}"

        cols_after_down = await _fetch_words_columns(test_database_url)
        assert "grammar_note" not in cols_after_down

        async with engine.connect() as conn:
            preserved = (
                await conn.execute(
                    text(
                        "SELECT word_de, translation_ua, part_of_speech, partizip_ii, "
                        "cefr_level, example_de FROM words WHERE id = :wid",
                    ),
                    {"wid": word_id},
                )
            ).one()
            assert preserved.word_de == "gratulieren"
            assert preserved.translation_ua == "вітати"
            assert preserved.part_of_speech == "verb"
            assert preserved.partizip_ii == "hat gratuliert"
            assert preserved.cefr_level == "A2"
            assert preserved.example_de == "Ich **gratuliere** dir zum Geburtstag."

        # 4. Re-upgrade to head and verify `alembic check` passes cleanly
        reup_head = alembic_runner(test_database_url, "upgrade", "head")
        assert reup_head.returncode == 0, (
            f"STDERR:\n{reup_head.stderr}\nSTDOUT:\n{reup_head.stdout}"
        )

        cols_after_reup = await _fetch_words_columns(test_database_url)
        assert cols_after_reup["grammar_note"] == ("character varying", "YES")

        check_res = alembic_runner(test_database_url, "check")
        assert check_res.returncode == 0, (
            f"STDERR:\n{check_res.stderr}\nSTDOUT:\n{check_res.stdout}"
        )
    finally:
        alembic_runner(test_database_url, "upgrade", "head")
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
        await engine.dispose()


async def test_translation_en_migration_cycle_preserves_existing_words_and_alembic_check(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    migration_user_id = 9_880_000_004
    engine = create_async_db_engine(test_database_url, poolclass=NullPool)
    try:
        # 1. Start at previous revision 3fbfcf256b15 (before words.translation_en)
        down_prev = alembic_runner(test_database_url, "downgrade", "3fbfcf256b15")
        assert down_prev.returncode == 0, (
            f"STDERR:\n{down_prev.stderr}\nSTDOUT:\n{down_prev.stdout}"
        )

        cols_before = await _fetch_words_columns(test_database_url)
        assert "translation_en" not in cols_before

        # Seed an existing word row on revision 3fbfcf256b15
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
            await conn.execute(
                text("INSERT INTO users (telegram_id) VALUES (:uid)"),
                {"uid": migration_user_id},
            )
            deck_id = (
                await conn.execute(
                    text(
                        "INSERT INTO decks (owner_id, title, level) "
                        "VALUES (:uid, 'Translation EN Migration Deck', 'A2') RETURNING id",
                    ),
                    {"uid": migration_user_id},
                )
            ).scalar_one()
            word_id = (
                await conn.execute(
                    text(
                        "INSERT INTO words (deck_id, word_de, translation_ua, "
                        "part_of_speech, partizip_ii, cefr_level, example_de, grammar_note) "
                        "VALUES (:deck_id, 'das Abitur', 'атестат про середню освіту', 'noun', "
                        "NULL, 'B1', 'Sie hat ihr **Abitur** bestanden.', NULL) "
                        "RETURNING id",
                    ),
                    {"deck_id": deck_id},
                )
            ).scalar_one()

        # 2. Upgrade to bf158ddbcfa5 -> words.translation_en VARCHAR(255) NULL added, row preserved
        up_translation_en = alembic_runner(test_database_url, "upgrade", "bf158ddbcfa5")
        assert up_translation_en.returncode == 0, (
            f"STDERR:\n{up_translation_en.stderr}\nSTDOUT:\n{up_translation_en.stdout}"
        )

        cols_after_up = await _fetch_words_columns(test_database_url)
        assert cols_after_up["translation_en"] == ("character varying", "YES")

        async with engine.begin() as conn:
            col_len = (
                await conn.execute(
                    text(
                        """
                        SELECT character_maximum_length
                        FROM information_schema.columns
                        WHERE table_schema = 'public'
                          AND table_name = 'words'
                          AND column_name = 'translation_en'
                        """,
                    ),
                )
            ).scalar_one()
            assert col_len == 255

            row = (
                await conn.execute(
                    text(
                        "SELECT word_de, translation_ua, translation_en, part_of_speech, "
                        "partizip_ii, cefr_level, example_de, grammar_note "
                        "FROM words WHERE id = :wid",
                    ),
                    {"wid": word_id},
                )
            ).one()
            assert row.word_de == "das Abitur"
            assert row.translation_ua == "атестат про середню освіту"
            assert row.translation_en is None
            assert row.part_of_speech == "noun"
            assert row.partizip_ii is None
            assert row.cefr_level == "B1"
            assert row.example_de == "Sie hat ihr **Abitur** bestanden."
            assert row.grammar_note is None

            await conn.execute(
                text(
                    "UPDATE words SET translation_en = 'High school / secondary diploma' "
                    "WHERE id = :wid",
                ),
                {"wid": word_id},
            )

        # 3. Downgrade -1 -> words.translation_en dropped, existing row preserved intact
        down_one = alembic_runner(test_database_url, "downgrade", "-1")
        assert down_one.returncode == 0, f"STDERR:\n{down_one.stderr}\nSTDOUT:\n{down_one.stdout}"

        cols_after_down = await _fetch_words_columns(test_database_url)
        assert "translation_en" not in cols_after_down

        async with engine.connect() as conn:
            preserved = (
                await conn.execute(
                    text(
                        "SELECT word_de, translation_ua, part_of_speech, partizip_ii, "
                        "cefr_level, example_de, grammar_note FROM words WHERE id = :wid",
                    ),
                    {"wid": word_id},
                )
            ).one()
            assert preserved.word_de == "das Abitur"
            assert preserved.translation_ua == "атестат про середню освіту"
            assert preserved.part_of_speech == "noun"
            assert preserved.partizip_ii is None
            assert preserved.cefr_level == "B1"
            assert preserved.example_de == "Sie hat ihr **Abitur** bestanden."
            assert preserved.grammar_note is None

        # 4. Re-upgrade to head and verify `alembic check` passes cleanly
        reup_head = alembic_runner(test_database_url, "upgrade", "head")
        assert reup_head.returncode == 0, (
            f"STDERR:\n{reup_head.stderr}\nSTDOUT:\n{reup_head.stdout}"
        )

        cols_after_reup = await _fetch_words_columns(test_database_url)
        assert cols_after_reup["translation_en"] == ("character varying", "YES")

        check_res = alembic_runner(test_database_url, "check")
        assert check_res.returncode == 0, (
            f"STDERR:\n{check_res.stderr}\nSTDOUT:\n{check_res.stdout}"
        )
    finally:
        alembic_runner(test_database_url, "upgrade", "head")
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
        await engine.dispose()


async def test_review_log_migration_cycle_preserves_existing_data_and_alembic_check(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    migration_user_id = 9_880_000_005
    engine = create_async_db_engine(test_database_url, poolclass=NullPool)
    try:
        # 1. Start at previous revision bf158ddbcfa5 (before review_log)
        down_prev = alembic_runner(test_database_url, "downgrade", "bf158ddbcfa5")
        assert down_prev.returncode == 0, (
            f"STDERR:\n{down_prev.stderr}\nSTDOUT:\n{down_prev.stdout}"
        )

        tables_before, indexes_before = await _fetch_public_tables_and_indexes(test_database_url)
        assert "review_log" not in tables_before
        assert "ix_review_log_user_id_reviewed_at_desc" not in indexes_before
        assert "ix_review_log_user_id_word_id_reviewed_at" not in indexes_before

        # Seed existing user, deck, and word prior to upgrading
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
            await conn.execute(
                text("INSERT INTO users (telegram_id) VALUES (:uid)"),
                {"uid": migration_user_id},
            )
            deck_id = (
                await conn.execute(
                    text(
                        "INSERT INTO decks (owner_id, title, level) "
                        "VALUES (:uid, 'ReviewLog Migration Deck', 'A2') RETURNING id",
                    ),
                    {"uid": migration_user_id},
                )
            ).scalar_one()
            word_id = (
                await conn.execute(
                    text(
                        "INSERT INTO words (deck_id, word_de, translation_ua) "
                        "VALUES (:deck_id, 'die Erfahrung', 'досвід') RETURNING id",
                    ),
                    {"deck_id": deck_id},
                )
            ).scalar_one()

        # 2. Upgrade to c26b8393eab5 -> review_log table, CHECKs, CASCADE FKs, and indexes exist
        up_review_log = alembic_runner(test_database_url, "upgrade", "c26b8393eab5")
        assert up_review_log.returncode == 0, (
            f"STDERR:\n{up_review_log.stderr}\nSTDOUT:\n{up_review_log.stdout}"
        )

        tables_after_up, indexes_after_up = await _fetch_public_tables_and_indexes(
            test_database_url,
        )
        assert "review_log" in tables_after_up
        assert "ix_review_log_user_id_reviewed_at_desc" in indexes_after_up
        assert "ix_review_log_user_id_word_id_reviewed_at" in indexes_after_up

        async with engine.begin() as conn:
            col_rows = (
                await conn.execute(
                    text(
                        """
                        SELECT column_name, data_type, is_nullable, character_maximum_length
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'review_log'
                        """,
                    ),
                )
            ).all()
            cols = {
                row.column_name: (
                    row.data_type,
                    row.is_nullable,
                    row.character_maximum_length,
                )
                for row in col_rows
            }
            assert cols == {
                "id": ("bigint", "NO", None),
                "user_id": ("bigint", "NO", None),
                "word_id": ("integer", "NO", None),
                "rating": ("integer", "NO", None),
                "source": ("character varying", "NO", 16),
                "state_before": ("integer", "NO", None),
                "state_after": ("integer", "NO", None),
                "reviewed_at": ("timestamp with time zone", "NO", None),
            }

            check_rows = (
                await conn.execute(
                    text(
                        """
                        SELECT con.conname
                        FROM pg_constraint con
                        JOIN pg_class rel ON rel.oid = con.conrelid
                        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                        WHERE nsp.nspname = 'public'
                          AND rel.relname = 'review_log'
                          AND con.contype = 'c'
                        """,
                    ),
                )
            ).all()
            assert {row.conname for row in check_rows} == {
                "ck_review_log_rating_range",
                "ck_review_log_source_valid",
                "ck_review_log_state_before_range",
                "ck_review_log_state_after_range",
            }

            fk_rows = (
                await conn.execute(
                    text(
                        """
                        SELECT con.conname, con.confdeltype::text AS confdeltype
                        FROM pg_constraint con
                        JOIN pg_class rel ON rel.oid = con.conrelid
                        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                        WHERE nsp.nspname = 'public'
                          AND rel.relname = 'review_log'
                          AND con.contype = 'f'
                        """,
                    ),
                )
            ).all()
            assert {row.conname: row.confdeltype for row in fk_rows} == {
                "fk_review_log_user_id_users": "c",
                "fk_review_log_word_id_words": "c",
            }

            log_id = (
                await conn.execute(
                    text(
                        "INSERT INTO review_log "
                        "(user_id, word_id, rating, source, state_before, state_after) "
                        "VALUES (:uid, :wid, 3, 'cards', 0, 1) RETURNING id",
                    ),
                    {"uid": migration_user_id, "wid": word_id},
                )
            ).scalar_one()
            assert log_id >= 1

        # 3. Downgrade -1 -> review_log and its indexes completely dropped; existing data intact
        down_one = alembic_runner(test_database_url, "downgrade", "-1")
        assert down_one.returncode == 0, f"STDERR:\n{down_one.stderr}\nSTDOUT:\n{down_one.stdout}"

        tables_after_down, indexes_after_down = await _fetch_public_tables_and_indexes(
            test_database_url,
        )
        assert "review_log" not in tables_after_down
        assert "ix_review_log_user_id_reviewed_at_desc" not in indexes_after_down
        assert "ix_review_log_user_id_word_id_reviewed_at" not in indexes_after_down

        async with engine.connect() as conn:
            preserved = (
                await conn.execute(
                    text("SELECT word_de, translation_ua FROM words WHERE id = :wid"),
                    {"wid": word_id},
                )
            ).one()
            assert preserved.word_de == "die Erfahrung"
            assert preserved.translation_ua == "досвід"

        # 4. Re-upgrade to head and verify `alembic check` returns exit code 0
        reup_head = alembic_runner(test_database_url, "upgrade", "head")
        assert reup_head.returncode == 0, (
            f"STDERR:\n{reup_head.stderr}\nSTDOUT:\n{reup_head.stdout}"
        )

        tables_after_reup, indexes_after_reup = await _fetch_public_tables_and_indexes(
            test_database_url,
        )
        assert "review_log" in tables_after_reup
        assert "ix_review_log_user_id_reviewed_at_desc" in indexes_after_reup
        assert "ix_review_log_user_id_word_id_reviewed_at" in indexes_after_reup

        check_res = alembic_runner(test_database_url, "check")
        assert check_res.returncode == 0, (
            f"STDERR:\n{check_res.stderr}\nSTDOUT:\n{check_res.stdout}"
        )
    finally:
        alembic_runner(test_database_url, "upgrade", "head")
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
        await engine.dispose()


async def test_session_generating_status_and_partial_unique_index_migration_cycle(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    user_active_id = 9_880_000_006
    user_generating_id = 9_880_000_007
    test_uids = (user_active_id, user_generating_id)
    engine = create_async_db_engine(test_database_url, poolclass=NullPool)
    try:
        # 1. Start at previous revision c26b8393eab5 (3-status CHECK, no partial unique index)
        down_prev = alembic_runner(test_database_url, "downgrade", "c26b8393eab5")
        assert down_prev.returncode == 0, (
            f"STDERR:\n{down_prev.stderr}\nSTDOUT:\n{down_prev.stdout}"
        )

        _, indexes_before = await _fetch_public_tables_and_indexes(test_database_url)
        assert "uq_sessions_one_active_or_generating_per_user" not in indexes_before

        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id IN (:u1, :u2)"),
                {"u1": user_active_id, "u2": user_generating_id},
            )
            await conn.execute(
                text("INSERT INTO users (telegram_id) VALUES (:u1), (:u2)"),
                {"u1": user_active_id, "u2": user_generating_id},
            )
            active_sid = (
                await conn.execute(
                    text(
                        "INSERT INTO sessions (user_id, mode, total_exercises, status) "
                        "VALUES (:uid, 'mix', 5, 'active') RETURNING id",
                    ),
                    {"uid": user_active_id},
                )
            ).scalar_one()
            completed_sid = (
                await conn.execute(
                    text(
                        "INSERT INTO sessions (user_id, mode, total_exercises, status) "
                        "VALUES (:uid, 'mix', 5, 'completed') RETURNING id",
                    ),
                    {"uid": user_active_id},
                )
            ).scalar_one()

        # 2. Upgrade to f4d54306e7ec -> 4-status CHECK + partial unique index created, rows intact
        up_rev = alembic_runner(test_database_url, "upgrade", "f4d54306e7ec")
        assert up_rev.returncode == 0, f"STDERR:\n{up_rev.stderr}\nSTDOUT:\n{up_rev.stdout}"

        _, indexes_after_up = await _fetch_public_tables_and_indexes(test_database_url)
        assert "uq_sessions_one_active_or_generating_per_user" in indexes_after_up

        async with engine.begin() as conn:
            preserved = (
                await conn.execute(
                    text("SELECT id, status FROM sessions WHERE id IN (:s1, :s2) ORDER BY id"),
                    {"s1": active_sid, "s2": completed_sid},
                )
            ).all()
            assert [(r.id, r.status) for r in preserved] == [
                (active_sid, "active"),
                (completed_sid, "completed"),
            ]

            # Insert a 'generating' session row to verify downgrade handles it safely
            gen_sid = (
                await conn.execute(
                    text(
                        "INSERT INTO sessions (user_id, mode, total_exercises, status) "
                        "VALUES (:uid, 'mix', 3, 'generating') RETURNING id",
                    ),
                    {"uid": user_generating_id},
                )
            ).scalar_one()
            assert gen_sid >= 1

        # 3. Downgrade -1 WITH a 'generating' row present -> succeeds cleanly, index dropped
        down_one = alembic_runner(test_database_url, "downgrade", "-1")
        assert down_one.returncode == 0, f"STDERR:\n{down_one.stderr}\nSTDOUT:\n{down_one.stdout}"

        _, indexes_after_down = await _fetch_public_tables_and_indexes(test_database_url)
        assert "uq_sessions_one_active_or_generating_per_user" not in indexes_after_down

        async with engine.connect() as conn:
            remaining_generating = (
                await conn.execute(
                    text("SELECT COUNT(*) FROM sessions WHERE status = 'generating'"),
                )
            ).scalar_one()
            assert remaining_generating == 0

            preserved_after_down = (
                await conn.execute(
                    text("SELECT id, status FROM sessions WHERE id IN (:s1, :s2) ORDER BY id"),
                    {"s1": active_sid, "s2": completed_sid},
                )
            ).all()
            assert [(r.id, r.status) for r in preserved_after_down] == [
                (active_sid, "active"),
                (completed_sid, "completed"),
            ]

            check_def = (
                await conn.execute(
                    text(
                        """
                        SELECT pg_get_constraintdef(con.oid)
                        FROM pg_constraint con
                        JOIN pg_class rel ON rel.oid = con.conrelid
                        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                        WHERE nsp.nspname = 'public'
                          AND rel.relname = 'sessions'
                          AND con.conname = 'ck_sessions_status_valid'
                        """,
                    ),
                )
            ).scalar_one()
            assert "generating" not in check_def

        # 4. Re-upgrade to head and verify `alembic check` exits with 0
        reup_head = alembic_runner(test_database_url, "upgrade", "head")
        assert reup_head.returncode == 0, (
            f"STDERR:\n{reup_head.stderr}\nSTDOUT:\n{reup_head.stdout}"
        )

        _, indexes_after_reup = await _fetch_public_tables_and_indexes(test_database_url)
        assert "uq_sessions_one_active_or_generating_per_user" in indexes_after_reup

        check_res = alembic_runner(test_database_url, "check")
        assert check_res.returncode == 0, (
            f"STDERR:\n{check_res.stderr}\nSTDOUT:\n{check_res.stdout}"
        )
    finally:
        alembic_runner(test_database_url, "upgrade", "head")
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id IN (:u1, :u2)"),
                {"u1": test_uids[0], "u2": test_uids[1]},
            )
        await engine.dispose()


async def _fetch_attempts_columns(database_url: str) -> dict[str, tuple[str, str]]:
    engine = create_async_db_engine(database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(
                text(
                    """
                    SELECT column_name, data_type, is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'attempts'
                    """,
                ),
            )
            return {row.column_name: (row.data_type, row.is_nullable) for row in result}
    finally:
        await engine.dispose()


async def test_attempt_evaluation_payload_migration_cycle_preserves_existing_attempts(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    migration_user_id = 9_880_000_008
    engine = create_async_db_engine(test_database_url, poolclass=NullPool)
    try:
        # 1. Start at previous revision f4d54306e7ec (before attempts.evaluation_payload)
        down_prev = alembic_runner(test_database_url, "downgrade", "f4d54306e7ec")
        assert down_prev.returncode == 0, (
            f"STDERR:\n{down_prev.stderr}\nSTDOUT:\n{down_prev.stdout}"
        )

        cols_before = await _fetch_attempts_columns(test_database_url)
        assert "evaluation_payload" not in cols_before

        # Seed existing user, session, and attempt row prior to upgrading
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
            await conn.execute(
                text("INSERT INTO users (telegram_id) VALUES (:uid)"),
                {"uid": migration_user_id},
            )
            session_id = (
                await conn.execute(
                    text(
                        "INSERT INTO sessions (user_id, mode, total_exercises, status) "
                        "VALUES (:uid, 'mix', 1, 'completed') RETURNING id",
                    ),
                    {"uid": migration_user_id},
                )
            ).scalar_one()
            attempt_id = (
                await conn.execute(
                    text(
                        "INSERT INTO attempts ("
                        "session_id, user_id, word_ids, exercise_type, level, grammar_topic, "
                        "question_payload, user_answer, used_hint, is_correct, grammar_score, "
                        "fsrs_ratings, youtube_topic"
                        ") VALUES ("
                        ":sid, :uid, '[10]'::jsonb, 'translation', 'A1', 'Präsens', "
                        "'{\"task_text\": \"Привіт\"}'::jsonb, 'Hallo.', false, true, 95, "
                        "'[{\"word_id\": 10, \"fsrs_rating\": 4}]'::jsonb, 'Präsens A1'"
                        ") RETURNING id",
                    ),
                    {"sid": session_id, "uid": migration_user_id},
                )
            ).scalar_one()

        # 2. Upgrade to a6f012c57d8f -> attempts.evaluation_payload JSONB NULL added, row preserved
        up_rev = alembic_runner(test_database_url, "upgrade", "a6f012c57d8f")
        assert up_rev.returncode == 0, f"STDERR:\n{up_rev.stderr}\nSTDOUT:\n{up_rev.stdout}"

        cols_after_up = await _fetch_attempts_columns(test_database_url)
        assert cols_after_up["evaluation_payload"] == ("jsonb", "YES")

        async with engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT user_answer, is_correct, grammar_score, evaluation_payload "
                        "FROM attempts WHERE id = :aid",
                    ),
                    {"aid": attempt_id},
                )
            ).one()
            assert row.user_answer == "Hallo."
            assert row.is_correct is True
            assert row.grammar_score == 95
            assert row.evaluation_payload is None

            await conn.execute(
                text(
                    "UPDATE attempts "
                    'SET evaluation_payload = \'{"is_correct": true, "grammar_score": 95}\'::jsonb '
                    "WHERE id = :aid",
                ),
                {"aid": attempt_id},
            )

        # 3. Downgrade -1 -> evaluation_payload dropped, existing attempt row preserved intact
        down_one = alembic_runner(test_database_url, "downgrade", "-1")
        assert down_one.returncode == 0, f"STDERR:\n{down_one.stderr}\nSTDOUT:\n{down_one.stdout}"

        cols_after_down = await _fetch_attempts_columns(test_database_url)
        assert "evaluation_payload" not in cols_after_down

        async with engine.connect() as conn:
            preserved = (
                await conn.execute(
                    text(
                        "SELECT user_answer, is_correct, grammar_score, youtube_topic "
                        "FROM attempts WHERE id = :aid",
                    ),
                    {"aid": attempt_id},
                )
            ).one()
            assert preserved.user_answer == "Hallo."
            assert preserved.is_correct is True
            assert preserved.grammar_score == 95
            assert preserved.youtube_topic == "Präsens A1"

        # 4. Re-upgrade to head and verify `alembic check` returns exit code 0
        reup_head = alembic_runner(test_database_url, "upgrade", "head")
        assert reup_head.returncode == 0, (
            f"STDERR:\n{reup_head.stderr}\nSTDOUT:\n{reup_head.stdout}"
        )

        cols_after_reup = await _fetch_attempts_columns(test_database_url)
        assert cols_after_reup["evaluation_payload"] == ("jsonb", "YES")

        check_res = alembic_runner(test_database_url, "check")
        assert check_res.returncode == 0, (
            f"STDERR:\n{check_res.stderr}\nSTDOUT:\n{check_res.stdout}"
        )
    finally:
        alembic_runner(test_database_url, "upgrade", "head")
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
        await engine.dispose()


async def _fetch_review_log_schema(
    database_url: str,
) -> tuple[dict[str, tuple[str, str]], set[str], dict[str, str]]:
    engine = create_async_db_engine(database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            col_rows = (
                await conn.execute(
                    text(
                        """
                        SELECT column_name, data_type, is_nullable
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'review_log'
                        """,
                    ),
                )
            ).all()
            cols = {row.column_name: (row.data_type, row.is_nullable) for row in col_rows}

            check_rows = (
                await conn.execute(
                    text(
                        """
                        SELECT con.conname
                        FROM pg_constraint con
                        JOIN pg_class rel ON rel.oid = con.conrelid
                        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                        WHERE nsp.nspname = 'public'
                          AND rel.relname = 'review_log'
                          AND con.contype = 'c'
                        """,
                    ),
                )
            ).all()
            checks = {row.conname for row in check_rows}

            fk_rows = (
                await conn.execute(
                    text(
                        """
                        SELECT con.conname, con.confdeltype::text AS confdeltype
                        FROM pg_constraint con
                        JOIN pg_class rel ON rel.oid = con.conrelid
                        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                        WHERE nsp.nspname = 'public'
                          AND rel.relname = 'review_log'
                          AND con.contype = 'f'
                        """,
                    ),
                )
            ).all()
            fks = {row.conname: row.confdeltype for row in fk_rows}
            return cols, checks, fks
    finally:
        await engine.dispose()


async def test_review_log_attempt_id_duration_ms_migration_and_backfill_cycle(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    user_a_id = 9_880_000_009
    user_b_id = 9_880_000_010
    engine = create_async_db_engine(test_database_url, poolclass=NullPool)
    try:
        # 1. Downgrade to parent revision a6f012c57d8f (before attempt_id & duration_ms)
        down_prev = alembic_runner(test_database_url, "downgrade", "a6f012c57d8f")
        assert down_prev.returncode == 0, (
            f"STDERR:\n{down_prev.stderr}\nSTDOUT:\n{down_prev.stdout}"
        )

        cols_before, checks_before, fks_before = await _fetch_review_log_schema(test_database_url)
        _, indexes_before = await _fetch_public_tables_and_indexes(test_database_url)
        assert "attempt_id" not in cols_before
        assert "duration_ms" not in cols_before
        assert "ck_review_log_duration_ms_range" not in checks_before
        assert "fk_review_log_attempt_id_attempts" not in fks_before
        assert "ix_review_log_attempt_id" not in indexes_before

        # 2. Seed rich historical data covering both JSONB formats, dedup, malformed rows,
        #    deleted words, unfinished/future attempts, post-c26b8393eab5 rows, and 2 users.
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id IN (:ua, :ub)"),
                {"ua": user_a_id, "ub": user_b_id},
            )
            await conn.execute(
                text("INSERT INTO users (telegram_id) VALUES (:ua), (:ub)"),
                {"ua": user_a_id, "ub": user_b_id},
            )
            deck_a_id = (
                await conn.execute(
                    text(
                        "INSERT INTO decks (owner_id, title, level) "
                        "VALUES (:uid, 'Backfill Deck A', 'B1') RETURNING id",
                    ),
                    {"uid": user_a_id},
                )
            ).scalar_one()
            deck_b_id = (
                await conn.execute(
                    text(
                        "INSERT INTO decks (owner_id, title, level) "
                        "VALUES (:uid, 'Backfill Deck B', 'A2') RETURNING id",
                    ),
                    {"uid": user_b_id},
                )
            ).scalar_one()

            word_ids_a: list[int] = []
            for idx in range(1, 7):
                wid = (
                    await conn.execute(
                        text(
                            "INSERT INTO words (deck_id, word_de, translation_ua) "
                            "VALUES (:did, :de, :ua) RETURNING id",
                        ),
                        {"did": deck_a_id, "de": f"das Wort{idx}", "ua": f"слово{idx}"},
                    )
                ).scalar_one()
                word_ids_a.append(wid)
            w1, w2, w3, w4, w5, w_deleted = word_ids_a

            w_b1 = (
                await conn.execute(
                    text(
                        "INSERT INTO words (deck_id, word_de, translation_ua) "
                        "VALUES (:did, 'die Reise', 'подорож') RETURNING id",
                    ),
                    {"did": deck_b_id},
                )
            ).scalar_one()

            # Delete w_deleted so backfill sees a dangling word_id reference in fsrs_ratings
            await conn.execute(text("DELETE FROM words WHERE id = :wid"), {"wid": w_deleted})

            sess_a_id = (
                await conn.execute(
                    text(
                        "INSERT INTO sessions (user_id, mode, total_exercises, status) "
                        "VALUES (:uid, 'mix', 5, 'completed') RETURNING id",
                    ),
                    {"uid": user_a_id},
                )
            ).scalar_one()
            sess_b_id = (
                await conn.execute(
                    text(
                        "INSERT INTO sessions (user_id, mode, total_exercises, status) "
                        "VALUES (:uid, 'mix', 1, 'completed') RETURNING id",
                    ),
                    {"uid": user_b_id},
                )
            ).scalar_one()

            # Attempt 1: array-of-objects with fsrs_rating, rating key, null fallback, duplicate
            # word_id in same attempt, deleted word_id, and malformed items.
            att_array_id = (
                await conn.execute(
                    text(
                        "INSERT INTO attempts ("
                        "session_id, user_id, word_ids, exercise_type, level, grammar_topic, "
                        "question_payload, user_answer, fsrs_ratings, created_at"
                        ") VALUES ("
                        ":sid, :uid, CAST(:wids AS jsonb), 'translation', 'B1', 'Präsens', "
                        "'{\"task_text\": \"t1\"}'::jsonb, 'Antwort 1', CAST(:ratings AS jsonb), "
                        "TIMESTAMPTZ '2026-04-01 10:00:00+00'"
                        ") RETURNING id",
                    ),
                    {
                        "sid": sess_a_id,
                        "uid": user_a_id,
                        "wids": f"[{w1}, {w2}, {w3}]",
                        "ratings": (
                            "["
                            f'{{"word_id": {w1}, "fsrs_rating": 3}},'
                            f'{{"word_id": {w1}, "fsrs_rating": 4}},'
                            f'{{"word_id": {w2}, "rating": 2}},'
                            f'{{"word_id": {w3}, "fsrs_rating": null, "rating": 4}},'
                            f'{{"word_id": {w_deleted}, "fsrs_rating": 3}},'
                            f'{{"word_id": {w4}, "fsrs_rating": true}},'
                            f'{{"word_id": {w4}, "fsrs_rating": false}},'
                            f'{{"word_id": {w4}, "fsrs_rating": 3.5}},'
                            f'{{"word_id": {w4}, "fsrs_rating": 2.0}},'
                            f'{{"word_id": {w4}, "fsrs_rating": "3"}},'
                            f'{{"word_id": {w4}, "fsrs_rating": 0}},'
                            f'{{"word_id": {w4}, "fsrs_rating": 5}},'
                            '{"word_id": "abc", "fsrs_rating": 3},'
                            '{"word_id": true, "fsrs_rating": 3},'
                            '{"word_id": 12.5, "fsrs_rating": 3},'
                            '{"word_id": 0, "fsrs_rating": 3},'
                            '{"word_id": 2147483648, "fsrs_rating": 3},'
                            '{"word_id": 99999999999999999999999, "fsrs_rating": 3},'
                            '123, "bad", null, true'
                            "]"
                        ),
                    },
                )
            ).scalar_one()

            # Attempt 2: legacy dict format (plain int + nested object with fsrs_rating/rating
            # + malformed keys/values + deleted word_id).
            att_dict_id = (
                await conn.execute(
                    text(
                        "INSERT INTO attempts ("
                        "session_id, user_id, word_ids, exercise_type, level, grammar_topic, "
                        "question_payload, user_answer, fsrs_ratings, created_at"
                        ") VALUES ("
                        ":sid, :uid, CAST(:wids AS jsonb), 'fill_blank', 'A2', 'Perfekt', "
                        "'{\"task_text\": \"t2\"}'::jsonb, 'Antwort 2', CAST(:ratings AS jsonb), "
                        "TIMESTAMPTZ '2026-04-02 10:00:00+00'"
                        ") RETURNING id",
                    ),
                    {
                        "sid": sess_a_id,
                        "uid": user_a_id,
                        "wids": f"[{w4}, {w5}]",
                        "ratings": (
                            "{"
                            f'"{w4}": 1,'
                            f'"{w5}": {{"fsrs_rating": 4}},'
                            f'"{w2}": {{"rating": 3}},'
                            f'"{w_deleted}": 3,'
                            '"abc": 3,'
                            '"0": 3,'
                            '"2147483648": 3,'
                            '"9999999999999999999999": 3,'
                            f'"{w1}": true,'
                            f'"{w3}": 3.5'
                            "}"
                        ),
                    },
                )
            ).scalar_one()

            # Attempt 3: malformed top-level JSONB payloads ([], {}, scalar int/str/bool/null)
            for idx, bad_json in enumerate(("[]", "{}", "42", '"oops"', "true", "null")):
                await conn.execute(
                    text(
                        "INSERT INTO attempts ("
                        "session_id, user_id, word_ids, exercise_type, level, grammar_topic, "
                        "question_payload, user_answer, fsrs_ratings, created_at"
                        ") VALUES ("
                        ":sid, :uid, '[]'::jsonb, 'translation', 'A1', 'Präsens', "
                        '\'{"task_text": "bad"}\'::jsonb, :ans, CAST(:ratings AS jsonb), '
                        "TIMESTAMPTZ '2026-04-03 10:00:00+00'"
                        ")",
                    ),
                    {
                        "sid": sess_a_id,
                        "uid": user_a_id,
                        "ans": f"Bad {idx}",
                        "ratings": bad_json,
                    },
                )

            # Attempt 4: unfinished (user_answer IS NULL) -> MUST be skipped
            await conn.execute(
                text(
                    "INSERT INTO attempts ("
                    "session_id, user_id, word_ids, exercise_type, level, grammar_topic, "
                    "question_payload, user_answer, fsrs_ratings, created_at"
                    ") VALUES ("
                    ":sid, :uid, CAST(:wids AS jsonb), 'translation', 'A1', 'Präsens', "
                    '\'{"task_text": "unfinished"}\'::jsonb, NULL, CAST(:ratings AS jsonb), '
                    "TIMESTAMPTZ '2026-04-04 10:00:00+00'"
                    ")",
                ),
                {
                    "sid": sess_a_id,
                    "uid": user_a_id,
                    "wids": f"[{w1}]",
                    "ratings": f'[{{"word_id": {w1}, "fsrs_rating": 3}}]',
                },
            )

            # Attempt 5: future created_at (> NOW()) -> MUST be skipped
            await conn.execute(
                text(
                    "INSERT INTO attempts ("
                    "session_id, user_id, word_ids, exercise_type, level, grammar_topic, "
                    "question_payload, user_answer, fsrs_ratings, created_at"
                    ") VALUES ("
                    ":sid, :uid, CAST(:wids AS jsonb), 'translation', 'A1', 'Präsens', "
                    "'{\"task_text\": \"future\"}'::jsonb, 'Future answer', "
                    "CAST(:ratings AS jsonb), "
                    "NOW() + INTERVAL '2 days'"
                    ")",
                ),
                {
                    "sid": sess_a_id,
                    "uid": user_a_id,
                    "wids": f"[{w1}]",
                    "ratings": f'[{{"word_id": {w1}, "fsrs_rating": 4}}]',
                },
            )

            # Attempt 6: already has a post-c26b8393eab5 session row in review_log for w1,
            # plus a 'cards' row at the same timestamp for w2 (w1 skipped, w2 still backfilled!).
            att_existing_id = (
                await conn.execute(
                    text(
                        "INSERT INTO attempts ("
                        "session_id, user_id, word_ids, exercise_type, level, grammar_topic, "
                        "question_payload, user_answer, fsrs_ratings, created_at"
                        ") VALUES ("
                        ":sid, :uid, CAST(:wids AS jsonb), 'translation', 'A2', 'Dativ', "
                        "'{\"task_text\": \"existing\"}'::jsonb, 'Existing', "
                        "CAST(:ratings AS jsonb), "
                        "TIMESTAMPTZ '2026-04-05 10:00:00+00'"
                        ") RETURNING id",
                    ),
                    {
                        "sid": sess_a_id,
                        "uid": user_a_id,
                        "wids": f"[{w1}, {w2}]",
                        "ratings": (
                            f'[{{"word_id": {w1}, "fsrs_rating": 3}}, '
                            f'{{"word_id": {w2}, "fsrs_rating": 4}}]'
                        ),
                    },
                )
            ).scalar_one()

            existing_session_log_id = (
                await conn.execute(
                    text(
                        "INSERT INTO review_log "
                        "(user_id, word_id, rating, source, state_before, state_after, "
                        "reviewed_at) VALUES "
                        "(:uid, :wid, 3, 'session', 1, 2, TIMESTAMPTZ '2026-04-05 10:00:00+00') "
                        "RETURNING id",
                    ),
                    {"uid": user_a_id, "wid": w1},
                )
            ).scalar_one()
            existing_cards_log_id = (
                await conn.execute(
                    text(
                        "INSERT INTO review_log "
                        "(user_id, word_id, rating, source, state_before, state_after, "
                        "reviewed_at) VALUES "
                        "(:uid, :wid, 2, 'cards', 0, 1, TIMESTAMPTZ '2026-04-05 10:00:00+00') "
                        "RETURNING id",
                    ),
                    {"uid": user_a_id, "wid": w2},
                )
            ).scalar_one()

            # User B historical attempt
            att_b_id = (
                await conn.execute(
                    text(
                        "INSERT INTO attempts ("
                        "session_id, user_id, word_ids, exercise_type, level, grammar_topic, "
                        "question_payload, user_answer, fsrs_ratings, created_at"
                        ") VALUES ("
                        ":sid, :uid, CAST(:wids AS jsonb), 'translation', 'A2', 'Perfekt', "
                        "'{\"task_text\": \"b1\"}'::jsonb, 'Reise', CAST(:ratings AS jsonb), "
                        "TIMESTAMPTZ '2026-04-06 10:00:00+00'"
                        ") RETURNING id",
                    ),
                    {
                        "sid": sess_b_id,
                        "uid": user_b_id,
                        "wids": f"[{w_b1}]",
                        "ratings": f'{{"{w_b1}": 3}}',
                    },
                )
            ).scalar_one()

        # 3. Upgrade to 0e7da443e470 -> schema objects + one-time idempotent backfill applied
        up_rev = alembic_runner(test_database_url, "upgrade", "0e7da443e470")
        assert up_rev.returncode == 0, f"STDERR:\n{up_rev.stderr}\nSTDOUT:\n{up_rev.stdout}"

        cols_after, checks_after, fks_after = await _fetch_review_log_schema(test_database_url)
        _, indexes_after = await _fetch_public_tables_and_indexes(test_database_url)
        assert cols_after["attempt_id"] == ("integer", "YES")
        assert cols_after["duration_ms"] == ("integer", "YES")
        assert "ck_review_log_duration_ms_range" in checks_after
        assert fks_after["fk_review_log_attempt_id_attempts"] == "n"
        assert "ix_review_log_attempt_id" in indexes_after

        async with engine.connect() as conn:
            rows_a = (
                await conn.execute(
                    text(
                        "SELECT id, user_id, word_id, attempt_id, duration_ms, rating, "
                        "source, state_before, state_after, reviewed_at "
                        "FROM review_log WHERE user_id = :uid "
                        "ORDER BY reviewed_at ASC, source ASC, word_id ASC",
                    ),
                    {"uid": user_a_id},
                )
            ).all()

            rows_b = (
                await conn.execute(
                    text(
                        "SELECT user_id, word_id, attempt_id, duration_ms, rating, "
                        "source, state_before, state_after "
                        "FROM review_log WHERE user_id = :uid",
                    ),
                    {"uid": user_b_id},
                )
            ).all()

        # User A expected rows:
        # - att_array: w1 (3, deduped), w2 (2), w3 (4)
        # - att_dict: w2 (3), w4 (1), w5 (4)
        # - att_existing: existing_cards_log (w2, cards), existing_session_log (w1, session,
        #   state 1->2, attempt_id NULL), backfilled w2 (4, session, attempt_id=att_existing_id)
        assert len(rows_a) == 9
        actual_a = [
            (
                r.word_id,
                r.attempt_id,
                r.duration_ms,
                r.rating,
                r.source,
                r.state_before,
                r.state_after,
            )
            for r in rows_a
        ]
        assert actual_a == [
            (w1, att_array_id, None, 3, "session", 0, 1),
            (w2, att_array_id, None, 2, "session", 0, 1),
            (w3, att_array_id, None, 4, "session", 0, 1),
            (w2, att_dict_id, None, 3, "session", 0, 1),
            (w4, att_dict_id, None, 1, "session", 0, 1),
            (w5, att_dict_id, None, 4, "session", 0, 1),
            (w2, None, None, 2, "cards", 0, 1),
            (w1, None, None, 3, "session", 1, 2),
            (w2, att_existing_id, None, 4, "session", 0, 1),
        ]
        # Verify pre-existing rows kept their exact IDs
        ids_by_pair = {(r.word_id, r.source, r.attempt_id): r.id for r in rows_a}
        assert ids_by_pair[(w1, "session", None)] == existing_session_log_id
        assert ids_by_pair[(w2, "cards", None)] == existing_cards_log_id

        # User B expected row
        assert len(rows_b) == 1
        assert (
            rows_b[0].user_id,
            rows_b[0].word_id,
            rows_b[0].attempt_id,
            rows_b[0].duration_ms,
            rows_b[0].rating,
            rows_b[0].source,
            rows_b[0].state_before,
            rows_b[0].state_after,
        ) == (user_b_id, w_b1, att_b_id, None, 3, "session", 0, 1)

        # 4. Downgrade -1 -> drops index, FK, CHECK, duration_ms, attempt_id; keeps rows intact
        down_one = alembic_runner(test_database_url, "downgrade", "-1")
        assert down_one.returncode == 0, f"STDERR:\n{down_one.stderr}\nSTDOUT:\n{down_one.stdout}"

        cols_down, checks_down, fks_down = await _fetch_review_log_schema(test_database_url)
        _, indexes_down = await _fetch_public_tables_and_indexes(test_database_url)
        assert "attempt_id" not in cols_down
        assert "duration_ms" not in cols_down
        assert "ck_review_log_duration_ms_range" not in checks_down
        assert "fk_review_log_attempt_id_attempts" not in fks_down
        assert "ix_review_log_attempt_id" not in indexes_down

        async with engine.connect() as conn:
            count_after_down = (
                await conn.execute(
                    text("SELECT COUNT(*) FROM review_log WHERE user_id IN (:ua, :ub)"),
                    {"ua": user_a_id, "ub": user_b_id},
                )
            ).scalar_one()
        assert count_after_down == 10

        # 5. Re-upgrade to head -> schema restored AND idempotent backfill inserts ZERO duplicates
        reup_head = alembic_runner(test_database_url, "upgrade", "head")
        assert reup_head.returncode == 0, (
            f"STDERR:\n{reup_head.stderr}\nSTDOUT:\n{reup_head.stdout}"
        )

        async with engine.connect() as conn:
            count_after_reup = (
                await conn.execute(
                    text("SELECT COUNT(*) FROM review_log WHERE user_id IN (:ua, :ub)"),
                    {"ua": user_a_id, "ub": user_b_id},
                )
            ).scalar_one()
        assert count_after_reup == 10

        # 6. `alembic check` passes with exit code 0
        check_res = alembic_runner(test_database_url, "check")
        assert check_res.returncode == 0, (
            f"STDERR:\n{check_res.stderr}\nSTDOUT:\n{check_res.stdout}"
        )
    finally:
        alembic_runner(test_database_url, "upgrade", "head")
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id IN (:ua, :ub)"),
                {"ua": user_a_id, "ub": user_b_id},
            )
        await engine.dispose()


async def _fetch_llm_usage_log_schema(
    database_url: str,
) -> tuple[dict[str, tuple[str, str]], set[str], dict[str, str]]:
    engine = create_async_db_engine(database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            cols_result = await conn.execute(
                text(
                    """
                    SELECT column_name, data_type, is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'llm_usage_log'
                    """,
                ),
            )
            cols = {row.column_name: (row.data_type, row.is_nullable) for row in cols_result}

            checks_result = await conn.execute(
                text(
                    """
                    SELECT con.conname
                    FROM pg_constraint con
                    JOIN pg_class rel ON rel.oid = con.conrelid
                    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                    WHERE nsp.nspname = 'public'
                      AND rel.relname = 'llm_usage_log'
                      AND con.contype = 'c'
                    """,
                ),
            )
            checks = {row.conname for row in checks_result}

            fks_result = await conn.execute(
                text(
                    """
                    SELECT con.conname, con.confdeltype::text AS confdeltype
                    FROM pg_constraint con
                    JOIN pg_class rel ON rel.oid = con.conrelid
                    JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
                    WHERE nsp.nspname = 'public'
                      AND rel.relname = 'llm_usage_log'
                      AND con.contype = 'f'
                    """,
                ),
            )
            fks = {row.conname: row.confdeltype for row in fks_result}
            return cols, checks, fks
    finally:
        await engine.dispose()


async def test_llm_usage_log_migration_cycle_preserves_existing_data_and_alembic_check(
    test_database_url: str,
    alembic_runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    migration_user_id = 9_880_000_099
    engine = create_async_db_engine(test_database_url, poolclass=NullPool)
    try:
        # 1. Downgrade to previous revision 0e7da443e470 (before llm_usage_log)
        down_prev = alembic_runner(test_database_url, "downgrade", "0e7da443e470")
        assert down_prev.returncode == 0, (
            f"STDERR:\n{down_prev.stderr}\nSTDOUT:\n{down_prev.stdout}"
        )

        tables_before, indexes_before = await _fetch_public_tables_and_indexes(test_database_url)
        assert "llm_usage_log" not in tables_before
        assert "ix_llm_usage_log_user_id_created_at_desc" not in indexes_before
        assert "ix_llm_usage_log_call_type_created_at_desc" not in indexes_before

        # Seed existing user + deck + word to prove preservation across upgrade/downgrade
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
            await conn.execute(
                text("INSERT INTO users (telegram_id) VALUES (:uid)"),
                {"uid": migration_user_id},
            )
            deck_id = (
                await conn.execute(
                    text(
                        "INSERT INTO decks (owner_id, title, level) "
                        "VALUES (:uid, 'Usage Migration Deck', 'A2') RETURNING id",
                    ),
                    {"uid": migration_user_id},
                )
            ).scalar_one()
            word_id = (
                await conn.execute(
                    text(
                        "INSERT INTO words (deck_id, word_de, translation_ua) "
                        "VALUES (:did, 'die Nutzung', 'використання') RETURNING id",
                    ),
                    {"did": deck_id},
                )
            ).scalar_one()

        # 2. Upgrade to head -> llm_usage_log, constraints, FK, and indexes created
        up_head = alembic_runner(test_database_url, "upgrade", "head")
        assert up_head.returncode == 0, f"STDERR:\n{up_head.stderr}\nSTDOUT:\n{up_head.stdout}"

        tables_up, indexes_up = await _fetch_public_tables_and_indexes(test_database_url)
        assert "llm_usage_log" in tables_up
        assert "ix_llm_usage_log_user_id_created_at_desc" in indexes_up
        assert "ix_llm_usage_log_call_type_created_at_desc" in indexes_up

        cols_up, checks_up, fks_up = await _fetch_llm_usage_log_schema(test_database_url)
        assert cols_up == {
            "id": ("bigint", "NO"),
            "user_id": ("bigint", "YES"),
            "call_type": ("character varying", "NO"),
            "model": ("character varying", "NO"),
            "prompt_tokens": ("integer", "YES"),
            "prompt_cache_hit_tokens": ("integer", "YES"),
            "completion_tokens": ("integer", "YES"),
            "total_tokens": ("integer", "YES"),
            "duration_ms": ("integer", "YES"),
            "parse_succeeded": ("boolean", "NO"),
            "created_at": ("timestamp with time zone", "NO"),
        }
        assert {
            "ck_llm_usage_log_call_type_valid",
            "ck_llm_usage_log_prompt_tokens_non_negative",
            "ck_llm_usage_log_prompt_cache_hit_tokens_non_negative",
            "ck_llm_usage_log_completion_tokens_non_negative",
            "ck_llm_usage_log_total_tokens_non_negative",
            "ck_llm_usage_log_duration_ms_non_negative",
        }.issubset(checks_up)
        assert fks_up["fk_llm_usage_log_user_id_users"] == "n"  # ON DELETE SET NULL

        # Insert a usage row and verify existing word data is intact
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO llm_usage_log "
                    "(user_id, call_type, model, prompt_tokens, prompt_cache_hit_tokens, "
                    "completion_tokens, total_tokens, duration_ms) "
                    "VALUES (:uid, 'exercise_generate', 'mock-model', 100, 64, 40, 140, 210)",
                ),
                {"uid": migration_user_id},
            )
            preserved_word = (
                await conn.execute(
                    text("SELECT word_de, translation_ua FROM words WHERE id = :wid"),
                    {"wid": word_id},
                )
            ).one()
            assert preserved_word.word_de == "die Nutzung"
            assert preserved_word.translation_ua == "використання"

        # 3. Downgrade -1 -> drops llm_usage_log and indexes, preserves existing user/word
        down_one = alembic_runner(test_database_url, "downgrade", "-1")
        assert down_one.returncode == 0, f"STDERR:\n{down_one.stderr}\nSTDOUT:\n{down_one.stdout}"

        tables_down, indexes_down = await _fetch_public_tables_and_indexes(test_database_url)
        assert "llm_usage_log" not in tables_down
        assert "ix_llm_usage_log_user_id_created_at_desc" not in indexes_down
        assert "ix_llm_usage_log_call_type_created_at_desc" not in indexes_down

        async with engine.connect() as conn:
            preserved_after_down = (
                await conn.execute(
                    text("SELECT word_de, translation_ua FROM words WHERE id = :wid"),
                    {"wid": word_id},
                )
            ).one()
            assert preserved_after_down.word_de == "die Nutzung"
            assert preserved_after_down.translation_ua == "використання"

        # 4. Re-upgrade to head and verify `alembic check` passes cleanly
        reup_head = alembic_runner(test_database_url, "upgrade", "head")
        assert reup_head.returncode == 0, (
            f"STDERR:\n{reup_head.stderr}\nSTDOUT:\n{reup_head.stdout}"
        )

        tables_reup, indexes_reup = await _fetch_public_tables_and_indexes(test_database_url)
        assert "llm_usage_log" in tables_reup
        assert "ix_llm_usage_log_user_id_created_at_desc" in indexes_reup
        assert "ix_llm_usage_log_call_type_created_at_desc" in indexes_reup

        check_res = alembic_runner(test_database_url, "check")
        assert check_res.returncode == 0, (
            f"STDERR:\n{check_res.stderr}\nSTDOUT:\n{check_res.stdout}"
        )
    finally:
        alembic_runner(test_database_url, "upgrade", "head")
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM llm_usage_log WHERE user_id = :uid"),
                {"uid": migration_user_id},
            )
            await conn.execute(
                text("DELETE FROM users WHERE telegram_id = :uid"),
                {"uid": migration_user_id},
            )
        await engine.dispose()
