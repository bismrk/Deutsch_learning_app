import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import LLMUsageLog as ExportedLLMUsageLog
from app.db import ReviewLog as ExportedReviewLog
from app.db import __all__ as DB_EXPORTS
from app.db.base import (
    NAMING_CONVENTION,
    Base,
    create_async_db_engine,
    create_session_factory,
    dispose_engine,
    get_db,
    get_engine,
    get_session_factory,
    normalize_async_database_url,
)
from app.db.models import (
    Attempt,
    Deck,
    LLMUsageLog,
    ReviewLog,
    TrainingSession,
    User,
    UserWordFSRS,
    WeeklySnapshot,
    Word,
)

BACKEND_DIR = Path(__file__).resolve().parent.parent

FIXED_UTC_1 = datetime(2026, 3, 1, 10, 0, 0, tzinfo=UTC)
FIXED_UTC_2 = datetime(2026, 3, 2, 18, 30, 0, tzinfo=UTC)
FIXED_WEEK_START = date(2026, 3, 2)
LARGE_TELEGRAM_ID_A = 5_123_456_789  # > 2^31 - 1 (64-bit BIGINT)
LARGE_TELEGRAM_ID_B = 6_987_654_321


# ---------------------------------------------------------------------------
# Offline unit tests (no PostgreSQL connection required)
# ---------------------------------------------------------------------------


def test_settings_test_database_url_defaults_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)

    default_settings = Settings(_env_file=None)
    assert default_settings.test_database_url is None

    monkeypatch.setenv(
        "TEST_DATABASE_URL",
        "postgresql+asyncpg://postgres:testpass@127.0.0.1:5432/deutsch_learning_test",
    )
    overridden = Settings(_env_file=None)
    assert (
        overridden.test_database_url
        == "postgresql+asyncpg://postgres:testpass@127.0.0.1:5432/deutsch_learning_test"
    )


@pytest.mark.parametrize(
    ("raw_url", "expected_url"),
    [
        (
            "postgresql://postgres:pass@127.0.0.1:5432/deutsch_learning",
            "postgresql+asyncpg://postgres:pass@127.0.0.1:5432/deutsch_learning",
        ),
        (
            "postgresql+asyncpg://postgres:pass@postgres:5432/deutsch_learning",
            "postgresql+asyncpg://postgres:pass@postgres:5432/deutsch_learning",
        ),
        (
            "  POSTGRESQL://user:p%40ss@localhost:5432/app?ssl=require  ",
            "postgresql+asyncpg://user:p%40ss@localhost:5432/app?ssl=require",
        ),
        (
            "postgresql://user:pass@[::1]:5432/deutsch_learning_test",
            "postgresql+asyncpg://user:pass@[::1]:5432/deutsch_learning_test",
        ),
    ],
)
def test_normalize_async_database_url_accepts_supported_schemes(
    raw_url: str,
    expected_url: str,
) -> None:
    assert normalize_async_database_url(raw_url) == expected_url


@pytest.mark.parametrize(
    "invalid_url",
    [
        None,
        "",
        "   ",
        "sqlite:///local.db",
        "sqlite+aiosqlite:///:memory:",
        "mysql://user:secret_pwd@localhost:3306/db",
        "postgresql+psycopg://user:secret_pwd@localhost:5432/db",
        "postgresql+psycopg2://user:secret_pwd@localhost:5432/db",
        "postgresql://",
        "postgresql://user:secret_pwd@localhost:notaport/db",
        "postgresql://user:secret_pwd@localhost:0/db",
        "postgresql://user:secret_pwd@localhost:70000/db",
        "postgresql://user:secret_pwd@localhost:5432/db with spaces",
    ],
)
def test_normalize_async_database_url_rejects_invalid_values_without_leaking_secrets(
    invalid_url: str | None,
) -> None:
    with pytest.raises(ValueError) as exc_info:
        normalize_async_database_url(invalid_url)

    assert "secret_pwd" not in str(exc_info.value)


def test_importing_db_modules_does_not_open_network_connection() -> None:
    script = (
        "import os, asyncpg\n"
        "os.environ.pop('DATABASE_URL', None)\n"
        "os.environ.pop('TEST_DATABASE_URL', None)\n"
        "async def _forbid(*args, **kwargs):\n"
        "    raise AssertionError('asyncpg.connect must not be called at import time')\n"
        "asyncpg.connect = _forbid\n"
        "import app.db\n"
        "import app.db.base\n"
        "import app.db.llm_usage\n"
        "import app.db.models\n"
        "assert len(app.db.Base.metadata.tables) == 9\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"STDERR:\n{result.stderr}\nSTDOUT:\n{result.stdout}"


def test_base_metadata_registers_all_nine_tables_and_naming_convention() -> None:
    assert "ReviewLog" in DB_EXPORTS
    assert ExportedReviewLog is ReviewLog
    assert "LLMUsageLog" in DB_EXPORTS
    assert ExportedLLMUsageLog is LLMUsageLog

    assert len(Base.metadata.tables) == 9
    assert set(Base.metadata.tables.keys()) == {
        "users",
        "decks",
        "words",
        "user_word_fsrs",
        "review_log",
        "sessions",
        "attempts",
        "weekly_snapshots",
        "llm_usage_log",
    }
    assert Base.metadata.naming_convention == NAMING_CONVENTION
    assert set(NAMING_CONVENTION.keys()) == {"ix", "uq", "ck", "fk", "pk"}

    # Verify JSONB columns and TIMESTAMPTZ columns at ORM metadata level
    attempts_table = Base.metadata.tables["attempts"]
    assert isinstance(attempts_table.c.word_ids.type, JSONB)
    assert isinstance(attempts_table.c.question_payload.type, JSONB)
    assert isinstance(attempts_table.c.fsrs_ratings.type, JSONB)
    assert isinstance(attempts_table.c.evaluation_payload.type, JSONB)
    assert attempts_table.c.evaluation_payload.nullable is True

    for table_name, col_name in (
        ("users", "created_at"),
        ("user_word_fsrs", "due_at"),
        ("user_word_fsrs", "last_review"),
        ("review_log", "reviewed_at"),
        ("sessions", "created_at"),
        ("attempts", "created_at"),
        ("llm_usage_log", "created_at"),
    ):
        col = Base.metadata.tables[table_name].c[col_name]
        assert getattr(col.type, "timezone", False) is True


async def test_engine_and_session_factory_configuration_without_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_settings.cache_clear()
    await dispose_engine()
    try:
        for url in (
            "postgresql://postgres:secret@127.0.0.1:5432/deutsch_learning",
            "postgresql+asyncpg://postgres:secret@127.0.0.1:5432/deutsch_learning",
        ):
            monkeypatch.setenv("DATABASE_URL", url)
            get_settings.cache_clear()

            engine = get_engine()
            assert engine.url.drivername == "postgresql+asyncpg"

            factory = get_session_factory()
            assert factory.kw["expire_on_commit"] is False
            await dispose_engine()

        standalone_engine = create_async_db_engine(
            "postgresql://postgres:secret@127.0.0.1:5432/deutsch_learning",
        )
        try:
            standalone_factory = create_session_factory(standalone_engine)
            assert standalone_factory.kw["expire_on_commit"] is False
        finally:
            await standalone_engine.dispose()
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_get_db_yields_session_and_rolls_back_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class FakeSession:
        async def __aenter__(self) -> "FakeSession":
            events.append("enter")
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            events.append("exit")

        async def rollback(self) -> None:
            events.append("rollback")

    monkeypatch.setattr("app.db.base.get_session_factory", lambda: FakeSession)

    # Normal flow
    gen = get_db()
    session = await anext(gen)
    assert isinstance(session, FakeSession)
    with pytest.raises(StopAsyncIteration):
        await anext(gen)
    assert events == ["enter", "exit"]

    # Error flow rolls back before closing
    events.clear()
    gen_err = get_db()
    await anext(gen_err)
    with pytest.raises(RuntimeError, match="boom"):
        await gen_err.athrow(RuntimeError("boom"))
    assert events == ["enter", "rollback", "exit"]


# ---------------------------------------------------------------------------
# PostgreSQL integration tests (isolated TEST_DATABASE_URL + rollback)
# ---------------------------------------------------------------------------


async def test_postgres_column_types_match_specification(db_session: AsyncSession) -> None:
    result = await db_session.execute(
        text(
            """
            SELECT table_name, column_name, data_type, is_nullable
            FROM information_schema.columns
            WHERE table_schema = 'public'
            """,
        ),
    )
    columns = {
        (row.table_name, row.column_name): (row.data_type, row.is_nullable) for row in result
    }

    # All 7 timestamp columns must be TIMESTAMPTZ
    for table_name, col_name in (
        ("users", "created_at"),
        ("user_word_fsrs", "due_at"),
        ("user_word_fsrs", "last_review"),
        ("review_log", "reviewed_at"),
        ("sessions", "created_at"),
        ("attempts", "created_at"),
        ("llm_usage_log", "created_at"),
    ):
        assert columns[(table_name, col_name)][0] == "timestamp with time zone"

    # 64-bit BIGINT for Telegram user IDs, their FKs, review_log.id, and llm_usage_log.id/user_id
    for table_name, col_name in (
        ("users", "telegram_id"),
        ("decks", "owner_id"),
        ("user_word_fsrs", "user_id"),
        ("review_log", "id"),
        ("review_log", "user_id"),
        ("sessions", "user_id"),
        ("attempts", "user_id"),
        ("weekly_snapshots", "user_id"),
        ("llm_usage_log", "id"),
        ("llm_usage_log", "user_id"),
    ):
        assert columns[(table_name, col_name)][0] == "bigint"

    # llm_usage_log column types and nullability
    assert columns[("llm_usage_log", "id")] == ("bigint", "NO")
    assert columns[("llm_usage_log", "user_id")] == ("bigint", "YES")
    assert columns[("llm_usage_log", "call_type")] == ("character varying", "NO")
    assert columns[("llm_usage_log", "model")] == ("character varying", "NO")
    assert columns[("llm_usage_log", "prompt_tokens")] == ("integer", "YES")
    assert columns[("llm_usage_log", "prompt_cache_hit_tokens")] == ("integer", "YES")
    assert columns[("llm_usage_log", "completion_tokens")] == ("integer", "YES")
    assert columns[("llm_usage_log", "total_tokens")] == ("integer", "YES")
    assert columns[("llm_usage_log", "duration_ms")] == ("integer", "YES")
    assert columns[("llm_usage_log", "parse_succeeded")] == ("boolean", "NO")
    assert columns[("llm_usage_log", "created_at")] == ("timestamp with time zone", "NO")

    # review_log non-nullable and nullable column types
    assert columns[("review_log", "word_id")] == ("integer", "NO")
    assert columns[("review_log", "attempt_id")] == ("integer", "YES")
    assert columns[("review_log", "duration_ms")] == ("integer", "YES")
    assert columns[("review_log", "rating")] == ("integer", "NO")
    assert columns[("review_log", "source")] == ("character varying", "NO")
    assert columns[("review_log", "state_before")] == ("integer", "NO")
    assert columns[("review_log", "state_after")] == ("integer", "NO")
    assert columns[("review_log", "reviewed_at")] == ("timestamp with time zone", "NO")

    # JSONB fields on attempts
    for col_name in ("word_ids", "question_payload", "fsrs_ratings", "evaluation_payload"):
        assert columns[("attempts", col_name)][0] == "jsonb"

    # DATE fields
    assert columns[("users", "llm_calls_reset_date")] == ("date", "YES")
    assert columns[("weekly_snapshots", "week_start")] == ("date", "NO")

    # Required nullable fields
    assert columns[("decks", "owner_id")][1] == "YES"
    assert columns[("words", "translation_en")] == ("character varying", "YES")
    assert columns[("words", "part_of_speech")][1] == "YES"
    assert columns[("words", "partizip_ii")] == ("text", "YES")
    assert columns[("words", "cefr_level")] == ("character varying", "YES")
    assert columns[("words", "example_de")] == ("text", "YES")
    assert columns[("words", "grammar_note")] == ("character varying", "YES")
    assert columns[("user_word_fsrs", "last_review")][1] == "YES"
    assert columns[("sessions", "target_topic")][1] == "YES"
    for col_name in (
        "user_answer",
        "is_correct",
        "grammar_score",
        "fsrs_ratings",
        "evaluation_payload",
        "youtube_topic",
    ):
        assert columns[("attempts", col_name)][1] == "YES"

    # Phase 2 pgvector column must NOT exist in MVP schema
    assert ("words", "embedding") not in columns


async def test_get_db_executes_select_1_against_postgres(
    migrated_test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated_test_db_url)
    get_settings.cache_clear()
    await dispose_engine()
    try:
        async for session in get_db():
            value = await session.scalar(text("SELECT 1"))
            assert value == 1
    finally:
        await dispose_engine()
        get_settings.cache_clear()


async def test_users_crud_defaults_and_64bit_telegram_id(db_session: AsyncSession) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.commit()

    # expire_on_commit=False allows reading attributes immediately after commit without IO
    assert user.telegram_id == LARGE_TELEGRAM_ID_A
    assert user.level == "A1"

    fetched = await db_session.get(User, LARGE_TELEGRAM_ID_A)
    assert fetched is not None
    assert fetched.telegram_id == LARGE_TELEGRAM_ID_A
    assert fetched.level == "A1"
    assert fetched.exercises_per_set == 5
    assert fetched.theme == "system"
    assert fetched.sheets_url is None
    assert fetched.reminder_hour == 19
    assert fetched.timezone == "Europe/Kyiv"
    assert fetched.daily_llm_calls == 0
    assert fetched.llm_calls_reset_date is None
    assert fetched.created_at is not None
    assert fetched.created_at.tzinfo is not None

    # Update
    fetched.level = "B1"
    fetched.exercises_per_set = 10
    fetched.theme = "dark"
    fetched.sheets_url = "https://docs.google.com/spreadsheets/d/example/edit"
    fetched.reminder_hour = 21
    fetched.timezone = "Europe/Berlin"
    fetched.daily_llm_calls = 7
    fetched.llm_calls_reset_date = date(2026, 3, 1)
    await db_session.commit()

    refreshed = await db_session.get(User, LARGE_TELEGRAM_ID_A)
    assert refreshed is not None
    assert refreshed.level == "B1"
    assert refreshed.exercises_per_set == 10
    assert refreshed.theme == "dark"
    assert refreshed.reminder_hour == 21
    assert refreshed.daily_llm_calls == 7
    assert refreshed.llm_calls_reset_date == date(2026, 3, 1)

    # Delete
    await db_session.delete(refreshed)
    await db_session.commit()
    assert await db_session.get(User, LARGE_TELEGRAM_ID_A) is None


async def test_decks_crud_personal_and_shared_null_owner(db_session: AsyncSession) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    personal_deck = Deck(owner_id=user.telegram_id, title="Мій словник", level="mixed")
    shared_deck = Deck(owner_id=None, title="Goethe A1 Starter", level="A1")
    db_session.add_all([personal_deck, shared_deck])
    await db_session.commit()

    fetched_personal = await db_session.get(Deck, personal_deck.id)
    fetched_shared = await db_session.get(Deck, shared_deck.id)
    assert fetched_personal is not None
    assert fetched_personal.owner_id == LARGE_TELEGRAM_ID_A
    assert fetched_shared is not None
    assert fetched_shared.owner_id is None
    assert fetched_shared.level == "A1"

    fetched_shared.title = "Goethe A2 Core"
    fetched_shared.level = "A2"
    await db_session.commit()

    updated_shared = await db_session.get(Deck, shared_deck.id)
    assert updated_shared is not None
    assert updated_shared.title == "Goethe A2 Core"
    assert updated_shared.level == "A2"

    await db_session.delete(updated_shared)
    await db_session.commit()
    assert await db_session.get(Deck, shared_deck.id) is None


async def test_words_crud_and_all_valid_sources(db_session: AsyncSession) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    deck = Deck(owner_id=user.telegram_id, title="Основна колода", level="B1")
    db_session.add(deck)
    await db_session.flush()

    words = [
        Word(
            deck_id=deck.id,
            word_de="der Zug",
            translation_ua="потяг",
            part_of_speech="noun",
            source="text",
        ),
        Word(
            deck_id=deck.id,
            word_de="die Verspätung",
            translation_ua="затримка",
            part_of_speech=None,
            source="file",
        ),
        Word(
            deck_id=deck.id,
            word_de="das Treffen",
            translation_ua="зустріч",
            source="sheets",
        ),
        Word(
            deck_id=deck.id,
            word_de="obwohl",
            translation_ua="хоча",
            part_of_speech="conjunction",
            source="system",
        ),
    ]
    db_session.add_all(words)
    await db_session.commit()

    fetched = await db_session.get(Word, words[1].id)
    assert fetched is not None
    assert fetched.part_of_speech is None
    assert fetched.source == "file"

    fetched.part_of_speech = "noun"
    fetched.translation_ua = "запізнення"
    await db_session.commit()

    updated = await db_session.get(Word, words[1].id)
    assert updated is not None
    assert updated.part_of_speech == "noun"
    assert updated.translation_ua == "запізнення"

    await db_session.delete(updated)
    await db_session.commit()
    assert await db_session.get(Word, words[1].id) is None


async def test_user_word_fsrs_crud_and_cascade_delete_on_word(
    db_session: AsyncSession,
) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    deck = Deck(owner_id=user.telegram_id, title="FSRS Deck", level="A2")
    db_session.add(deck)
    await db_session.flush()

    word_orm = Word(deck_id=deck.id, word_de="der Tisch", translation_ua="стіл", source="text")
    word_sql = Word(deck_id=deck.id, word_de="der Stuhl", translation_ua="стілець", source="text")
    db_session.add_all([word_orm, word_sql])
    await db_session.flush()

    card_orm = UserWordFSRS(
        user_id=user.telegram_id,
        word_id=word_orm.id,
        due_at=FIXED_UTC_1,
    )
    card_sql = UserWordFSRS(
        user_id=user.telegram_id,
        word_id=word_sql.id,
        due_at=FIXED_UTC_1,
    )
    db_session.add_all([card_orm, card_sql])
    await db_session.commit()

    fetched = await db_session.get(UserWordFSRS, (user.telegram_id, word_orm.id))
    assert fetched is not None
    assert fetched.state == 0
    assert fetched.stability == 0.0
    assert fetched.difficulty == 0.0
    assert fetched.reps == 0
    assert fetched.lapses == 0
    assert fetched.last_review is None
    assert fetched.due_at == FIXED_UTC_1
    assert fetched.due_at.tzinfo is not None

    # Update card after review
    fetched.state = 2
    fetched.stability = 14.5
    fetched.difficulty = 5.2
    fetched.reps = 3
    fetched.lapses = 1
    fetched.last_review = FIXED_UTC_1
    fetched.due_at = FIXED_UTC_2
    await db_session.commit()

    updated = await db_session.get(UserWordFSRS, (user.telegram_id, word_orm.id))
    assert updated is not None
    assert updated.state == 2
    assert updated.stability == pytest.approx(14.5)
    assert updated.last_review == FIXED_UTC_1
    assert updated.due_at == FIXED_UTC_2

    word_orm_id = word_orm.id
    word_sql_id = word_sql.id

    # 1) ORM delete of word must cascade delete UserWordFSRS
    await db_session.delete(word_orm)
    await db_session.commit()
    db_session.expire_all()
    assert await db_session.get(UserWordFSRS, (LARGE_TELEGRAM_ID_A, word_orm_id)) is None

    # 2) Direct SQL DELETE on words must also trigger PostgreSQL ON DELETE CASCADE
    await db_session.execute(delete(Word).where(Word.id == word_sql_id))
    await db_session.commit()
    db_session.expire_all()
    assert await db_session.get(UserWordFSRS, (LARGE_TELEGRAM_ID_A, word_sql_id)) is None


async def test_sessions_and_attempts_crud_unfinished_and_evaluated_jsonb(
    db_session: AsyncSession,
) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A, level="B1")
    db_session.add(user)
    await db_session.flush()

    training_session = TrainingSession(
        user_id=user.telegram_id,
        mode="topic",
        target_topic="Nebensätze mit weil",
        total_exercises=5,
        status="active",
        created_at=FIXED_UTC_1,
    )
    db_session.add(training_session)
    await db_session.flush()

    question_payload = {
        "instruction_ua": "Переклади речення німецькою:",
        "task_text": "Я запізнився на зустріч, тому що потяг мав затримку.",
        "hint_ua": "Пам'ятай про порядок слів після weil.",
        "reference_answer": "Ich habe mich zum Treffen verspätet, weil der Zug Verspätung hatte.",
    }
    unfinished_attempt = Attempt(
        session_id=training_session.id,
        user_id=user.telegram_id,
        word_ids=[14, 29],
        exercise_type="translation",
        level="B1",
        grammar_topic="Nebensätze mit weil",
        question_payload=question_payload,
        created_at=FIXED_UTC_1,
    )
    db_session.add(unfinished_attempt)
    await db_session.commit()

    fetched_session = await db_session.get(TrainingSession, training_session.id)
    assert fetched_session is not None
    assert fetched_session.mode == "topic"
    assert fetched_session.status == "active"
    assert fetched_session.created_at == FIXED_UTC_1

    fetched_attempt = await db_session.get(Attempt, unfinished_attempt.id)
    assert fetched_attempt is not None
    assert fetched_attempt.word_ids == [14, 29]
    assert fetched_attempt.question_payload == question_payload
    assert fetched_attempt.used_hint is False
    assert fetched_attempt.user_answer is None
    assert fetched_attempt.is_correct is None
    assert fetched_attempt.grammar_score is None
    assert fetched_attempt.fsrs_ratings is None
    assert fetched_attempt.evaluation_payload is None
    assert fetched_attempt.youtube_topic is None
    assert fetched_attempt.created_at == FIXED_UTC_1

    # Complete evaluation update
    ratings_payload = [
        {"word_id": 14, "fsrs_rating": 2},
        {"word_id": 29, "fsrs_rating": 2},
    ]
    evaluation_payload = {
        "is_correct": True,
        "grammar_score": 92,
        "corrected_answer": "Ich kam zu spät, weil der Zug Verspätung hatte.",
        "word_ratings": [
            {
                "word_id": 14,
                "word_de": "der Zug",
                "fsrs_rating": 2,
                "note_ua": "Використано правильно.",
            },
            {
                "word_id": 29,
                "word_de": "die Verspätung",
                "fsrs_rating": 2,
                "note_ua": "Використано правильно.",
            },
        ],
        "errors": [],
        "youtube_topic": "Порядок слів у реченні з weil німецька B1",
        "summary_ua": "Гарна робота!",
    }
    fetched_attempt.user_answer = "Ich kam zu spät, weil der Zug Verspätung hatte."
    fetched_attempt.used_hint = True
    fetched_attempt.is_correct = True
    fetched_attempt.grammar_score = 92
    fetched_attempt.fsrs_ratings = ratings_payload
    fetched_attempt.evaluation_payload = evaluation_payload
    fetched_attempt.youtube_topic = "Порядок слів у реченні з weil німецька B1"
    fetched_session.status = "completed"
    await db_session.commit()

    updated_attempt = await db_session.get(Attempt, unfinished_attempt.id)
    assert updated_attempt is not None
    assert updated_attempt.used_hint is True
    assert updated_attempt.is_correct is True
    assert updated_attempt.grammar_score == 92
    assert updated_attempt.fsrs_ratings == ratings_payload
    assert updated_attempt.evaluation_payload == evaluation_payload
    assert updated_attempt.youtube_topic == "Порядок слів у реченні з weil німецька B1"

    session_id = training_session.id
    attempt_id = unfinished_attempt.id

    await db_session.delete(fetched_session)
    await db_session.commit()
    db_session.expire_all()
    assert await db_session.get(TrainingSession, session_id) is None
    assert await db_session.get(Attempt, attempt_id) is None


async def test_weekly_snapshots_crud(db_session: AsyncSession) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    snapshot = WeeklySnapshot(
        user_id=user.telegram_id,
        week_start=FIXED_WEEK_START,
        vocab_score=42,
        grammar_score=68,
        consistency_score=85,
        writing_score=0,
        listening_score=0,
    )
    db_session.add(snapshot)
    await db_session.commit()

    fetched = await db_session.get(WeeklySnapshot, snapshot.id)
    assert fetched is not None
    assert fetched.week_start == FIXED_WEEK_START
    assert fetched.vocab_score == 42
    assert fetched.grammar_score == 68
    assert fetched.consistency_score == 85
    assert fetched.writing_score == 0
    assert fetched.listening_score == 0

    fetched.vocab_score = 55
    await db_session.commit()
    updated = await db_session.get(WeeklySnapshot, snapshot.id)
    assert updated is not None
    assert updated.vocab_score == 55

    await db_session.delete(updated)
    await db_session.commit()
    assert await db_session.get(WeeklySnapshot, snapshot.id) is None


async def test_words_unique_case_trim_within_deck_and_cross_user_isolation(
    db_session: AsyncSession,
) -> None:
    user_a = User(telegram_id=LARGE_TELEGRAM_ID_A)
    user_b = User(telegram_id=LARGE_TELEGRAM_ID_B)
    db_session.add_all([user_a, user_b])
    await db_session.flush()

    deck_a = Deck(owner_id=user_a.telegram_id, title="User A Deck", level="A1")
    deck_b = Deck(owner_id=user_b.telegram_id, title="User B Deck", level="A1")
    db_session.add_all([deck_a, deck_b])
    await db_session.flush()
    deck_a_id = deck_a.id
    deck_b_id = deck_b.id

    db_session.add(
        Word(
            deck_id=deck_a_id,
            word_de="  Der Tisch ",
            translation_ua="стіл",
            source="text",
        ),
    )
    await db_session.commit()

    # Duplicate in the SAME deck differing only by case/whitespace must fail
    db_session.add(
        Word(
            deck_id=deck_a_id,
            word_de="der tisch",
            translation_ua="стіл (дубль)",
            source="text",
        ),
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # Same word in ANOTHER user's deck must succeed cleanly
    other_user_word = Word(
        deck_id=deck_b_id,
        word_de="der tisch",
        translation_ua="стіл",
        source="text",
    )
    db_session.add(other_user_word)
    await db_session.commit()

    saved = await db_session.execute(select(Word).where(Word.deck_id == deck_b_id))
    assert saved.scalar_one().word_de == "der tisch"


async def test_weekly_snapshots_unique_per_user_week_and_cross_user_isolation(
    db_session: AsyncSession,
) -> None:
    user_a = User(telegram_id=LARGE_TELEGRAM_ID_A)
    user_b = User(telegram_id=LARGE_TELEGRAM_ID_B)
    db_session.add_all([user_a, user_b])
    await db_session.flush()

    db_session.add(
        WeeklySnapshot(
            user_id=user_a.telegram_id,
            week_start=FIXED_WEEK_START,
            vocab_score=30,
            grammar_score=40,
            consistency_score=50,
        ),
    )
    await db_session.commit()

    # Duplicate (user_a, week_start) must fail
    db_session.add(
        WeeklySnapshot(
            user_id=user_a.telegram_id,
            week_start=FIXED_WEEK_START,
            vocab_score=35,
            grammar_score=45,
            consistency_score=55,
        ),
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # Same week_start for user_b must succeed
    user_b_snapshot = WeeklySnapshot(
        user_id=LARGE_TELEGRAM_ID_B,
        week_start=FIXED_WEEK_START,
        vocab_score=20,
        grammar_score=25,
        consistency_score=90,
    )
    db_session.add(user_b_snapshot)
    await db_session.commit()

    fetched = await db_session.get(WeeklySnapshot, user_b_snapshot.id)
    assert fetched is not None
    assert fetched.user_id == LARGE_TELEGRAM_ID_B
    assert fetched.week_start == FIXED_WEEK_START


async def test_check_constraints_reject_invalid_values(db_session: AsyncSession) -> None:
    # Invalid user values
    for invalid_user in (
        User(telegram_id=1001, level="C1"),
        User(telegram_id=1002, theme="neon"),
        User(telegram_id=1003, reminder_hour=-1),
        User(telegram_id=1004, reminder_hour=24),
        User(telegram_id=1005, exercises_per_set=0),
        User(telegram_id=1006, exercises_per_set=31),
        User(telegram_id=1007, daily_llm_calls=-1),
    ):
        db_session.add(invalid_user)
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await db_session.rollback()

    # Create valid parent entities for child CHECK constraint tests
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.commit()

    # Invalid deck level
    db_session.add(Deck(owner_id=LARGE_TELEGRAM_ID_A, title="Bad", level="C2"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()

    deck = Deck(owner_id=LARGE_TELEGRAM_ID_A, title="Valid", level="A1")
    db_session.add(deck)
    await db_session.commit()
    deck_id = deck.id

    # Invalid word source
    db_session.add(
        Word(deck_id=deck_id, word_de="das Haus", translation_ua="дім", source="clipboard"),
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()

    # Invalid word cefr_level values rejected by ck_words_cefr_level_valid
    for idx, bad_cefr in enumerate(("A3", "a1", "", "B1+", "A0", "   ")):
        db_session.add(
            Word(
                deck_id=deck_id,
                word_de=f"das BadCefr{idx}",
                translation_ua="невалідний рівень",
                cefr_level=bad_cefr,
                source="text",
            ),
        )
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await db_session.rollback()

    # Valid word cefr_level values (NULL and A1..C2) and example_de are accepted
    for idx, valid_cefr in enumerate((None, "A1", "A2", "B1", "B2", "C1", "C2")):
        db_session.add(
            Word(
                deck_id=deck_id,
                word_de=f"das ValidCefr{idx}",
                translation_ua="валідний рівень",
                cefr_level=valid_cefr,
                example_de=(
                    f"Das ist ein **ValidCefr{idx}** mit Umlauten äöüß."
                    if valid_cefr is not None
                    else None
                ),
                source="text",
            ),
        )
    await db_session.commit()

    # Invalid session mode / status / total_exercises
    for invalid_session in (
        TrainingSession(user_id=LARGE_TELEGRAM_ID_A, mode="random"),
        TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="paused"),
        TrainingSession(user_id=LARGE_TELEGRAM_ID_A, total_exercises=0),
    ):
        db_session.add(invalid_session)
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await db_session.rollback()

    valid_session = TrainingSession(user_id=LARGE_TELEGRAM_ID_A)
    db_session.add(valid_session)
    await db_session.commit()
    session_id = valid_session.id

    # Invalid attempt exercise_type / level / grammar_score
    for invalid_attempt in (
        Attempt(
            session_id=session_id,
            user_id=LARGE_TELEGRAM_ID_A,
            word_ids=[1],
            exercise_type="speaking",
            level="A1",
            grammar_topic="Artikel",
            question_payload={"task_text": "test"},
        ),
        Attempt(
            session_id=session_id,
            user_id=LARGE_TELEGRAM_ID_A,
            word_ids=[1],
            exercise_type="translation",
            level="C1",
            grammar_topic="Artikel",
            question_payload={"task_text": "test"},
        ),
        Attempt(
            session_id=session_id,
            user_id=LARGE_TELEGRAM_ID_A,
            word_ids=[1],
            exercise_type="translation",
            level="A1",
            grammar_topic="Artikel",
            question_payload={"task_text": "test"},
            grammar_score=-1,
        ),
        Attempt(
            session_id=session_id,
            user_id=LARGE_TELEGRAM_ID_A,
            word_ids=[1],
            exercise_type="translation",
            level="A1",
            grammar_topic="Artikel",
            question_payload={"task_text": "test"},
            grammar_score=101,
        ),
    ):
        db_session.add(invalid_attempt)
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await db_session.rollback()

    # Invalid weekly_snapshots score out of 0..100
    db_session.add(
        WeeklySnapshot(
            user_id=LARGE_TELEGRAM_ID_A,
            week_start=FIXED_WEEK_START,
            vocab_score=101,
        ),
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_deleting_user_cascades_personal_data_and_preserves_shared_deck(
    db_session: AsyncSession,
) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    personal_deck = Deck(owner_id=user.telegram_id, title="Personal", level="A1")
    shared_deck = Deck(owner_id=None, title="Shared A1", level="A1")
    db_session.add_all([personal_deck, shared_deck])
    await db_session.flush()

    word = Word(deck_id=shared_deck.id, word_de="das Buch", translation_ua="книга", source="system")
    db_session.add(word)
    await db_session.flush()

    card = UserWordFSRS(user_id=user.telegram_id, word_id=word.id, due_at=FIXED_UTC_1)
    snapshot = WeeklySnapshot(user_id=user.telegram_id, week_start=FIXED_WEEK_START)
    db_session.add_all([card, snapshot])
    await db_session.commit()

    personal_deck_id = personal_deck.id
    shared_deck_id = shared_deck.id
    word_id = word.id
    snapshot_id = snapshot.id

    await db_session.delete(user)
    await db_session.commit()
    db_session.expire_all()

    assert await db_session.get(Deck, personal_deck_id) is None
    assert await db_session.get(UserWordFSRS, (LARGE_TELEGRAM_ID_A, word_id)) is None
    assert await db_session.get(WeeklySnapshot, snapshot_id) is None
    # Shared deck and its system words must remain intact
    assert await db_session.get(Deck, shared_deck_id) is not None
    assert await db_session.get(Word, word_id) is not None


async def test_word_grammar_note_accepts_null_and_200_chars_and_rejects_over_200(
    db_session: AsyncSession,
) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    deck = Deck(owner_id=user.telegram_id, title="Grammar Note Deck", level="B1")
    db_session.add(deck)
    await db_session.commit()
    deck_id = deck.id

    exact_200 = ("sich interessieren für + Akk. — äöüß " * 6)[:200]
    assert len(exact_200) == 200

    w_null = Word(
        deck_id=deck_id,
        word_de="der Tisch",
        translation_ua="стіл",
        grammar_note=None,
        source="text",
    )
    w_umlauts = Word(
        deck_id=deck_id,
        word_de="sich interessieren",
        translation_ua="цікавитися",
        grammar_note="sich interessieren für + Akk. (über Größe & Maß)",
        source="text",
    )
    w_exact_200 = Word(
        deck_id=deck_id,
        word_de="gratulieren",
        translation_ua="вітати",
        grammar_note=exact_200,
        source="text",
    )
    db_session.add_all([w_null, w_umlauts, w_exact_200])
    await db_session.commit()

    fetched_null = await db_session.get(Word, w_null.id)
    fetched_umlauts = await db_session.get(Word, w_umlauts.id)
    fetched_200 = await db_session.get(Word, w_exact_200.id)
    assert fetched_null is not None and fetched_null.grammar_note is None
    assert fetched_umlauts is not None
    assert fetched_umlauts.grammar_note == "sich interessieren für + Akk. (über Größe & Maß)"
    assert fetched_200 is not None and fetched_200.grammar_note == exact_200

    # 201 characters must be rejected by PostgreSQL VARCHAR(200)
    db_session.add(
        Word(
            deck_id=deck_id,
            word_de="warten",
            translation_ua="чекати",
            grammar_note="a" * 201,
            source="text",
        ),
    )
    with pytest.raises(DBAPIError, match=r"value too long for type character varying\(200\)"):
        await db_session.flush()
    await db_session.rollback()


async def test_word_translation_en_accepts_null_and_255_chars_and_rejects_over_255(
    db_session: AsyncSession,
) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    deck = Deck(owner_id=user.telegram_id, title="Translation EN Deck", level="B1")
    db_session.add(deck)
    await db_session.commit()
    deck_id = deck.id

    exact_255 = ("High school / secondary diploma - mother-in-law's note " * 6)[:255]
    assert len(exact_255) == 255

    w_null = Word(
        deck_id=deck_id,
        word_de="der Tisch",
        translation_ua="стіл",
        translation_en=None,
        source="text",
    )
    w_punct = Word(
        deck_id=deck_id,
        word_de="das Abitur",
        translation_ua="атестат про середню освіту",
        translation_en="High school / secondary diploma",
        source="text",
    )
    w_apostrophe = Word(
        deck_id=deck_id,
        word_de="die Schwiegermutter",
        translation_ua="теща / свекруха",
        translation_en="Mother-in-law's house",
        source="text",
    )
    w_exact_255 = Word(
        deck_id=deck_id,
        word_de="die Spätschicht",
        translation_ua="пізня зміна",
        translation_en=exact_255,
        source="text",
    )
    db_session.add_all([w_null, w_punct, w_apostrophe, w_exact_255])
    await db_session.commit()

    fetched_null = await db_session.get(Word, w_null.id)
    fetched_punct = await db_session.get(Word, w_punct.id)
    fetched_apostrophe = await db_session.get(Word, w_apostrophe.id)
    fetched_255 = await db_session.get(Word, w_exact_255.id)

    assert fetched_null is not None and fetched_null.translation_en is None
    assert fetched_punct is not None
    assert fetched_punct.translation_en == "High school / secondary diploma"
    assert fetched_apostrophe is not None
    assert fetched_apostrophe.translation_en == "Mother-in-law's house"
    assert fetched_255 is not None and fetched_255.translation_en == exact_255

    # 256 characters must be rejected by PostgreSQL VARCHAR(255)
    db_session.add(
        Word(
            deck_id=deck_id,
            word_de="feiern",
            translation_ua="святкувати",
            translation_en="a" * 256,
            source="text",
        ),
    )
    with pytest.raises(DBAPIError, match=r"value too long for type character varying\(255\)"):
        await db_session.flush()
    await db_session.rollback()


async def test_review_log_crud_check_constraints_and_64bit_user_id(
    db_session: AsyncSession,
) -> None:
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    deck = Deck(owner_id=user.telegram_id, title="ReviewLog Deck", level="A2")
    db_session.add(deck)
    await db_session.flush()

    word = Word(deck_id=deck.id, word_de="die Zeit", translation_ua="час", source="text")
    db_session.add(word)
    await db_session.commit()
    word_id = word.id

    # Valid boundary combinations across rating 1..4, source cards/session, states 0..3
    valid_logs = [
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=1,
            source="cards",
            state_before=0,
            state_after=1,
            reviewed_at=FIXED_UTC_1,
        ),
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=4,
            source="session",
            state_before=2,
            state_after=3,
            reviewed_at=FIXED_UTC_2,
        ),
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=3,
            source="cards",
            state_before=3,
            state_after=0,
        ),
    ]
    db_session.add_all(valid_logs)
    await db_session.commit()

    fetched_first = await db_session.get(ReviewLog, valid_logs[0].id)
    assert fetched_first is not None
    assert fetched_first.user_id == LARGE_TELEGRAM_ID_A
    assert fetched_first.word_id == word_id
    assert fetched_first.rating == 1
    assert fetched_first.source == "cards"
    assert fetched_first.state_before == 0
    assert fetched_first.state_after == 1
    assert fetched_first.reviewed_at == FIXED_UTC_1

    fetched_default_ts = await db_session.get(ReviewLog, valid_logs[2].id)
    assert fetched_default_ts is not None
    assert fetched_default_ts.reviewed_at.tzinfo is not None

    # Invalid rating, source, state_before, and state_after must fail PostgreSQL CHECK constraints
    invalid_logs = [
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=0,
            source="cards",
            state_before=0,
            state_after=1,
        ),
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=5,
            source="session",
            state_before=0,
            state_after=1,
        ),
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=3,
            source="quiz",
            state_before=0,
            state_after=1,
        ),
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=3,
            source="",
            state_before=0,
            state_after=1,
        ),
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=3,
            source="cards",
            state_before=-1,
            state_after=1,
        ),
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=3,
            source="cards",
            state_before=4,
            state_after=1,
        ),
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=3,
            source="session",
            state_before=0,
            state_after=-1,
        ),
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            rating=3,
            source="session",
            state_before=0,
            state_after=4,
        ),
    ]
    for bad_log in invalid_logs:
        db_session.add(bad_log)
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await db_session.rollback()


async def test_review_log_cascade_delete_on_word_and_user_orm_and_sql(
    db_session: AsyncSession,
) -> None:
    user_orm = User(telegram_id=LARGE_TELEGRAM_ID_A)
    user_sql = User(telegram_id=LARGE_TELEGRAM_ID_B)
    db_session.add_all([user_orm, user_sql])
    await db_session.flush()

    personal_deck = Deck(owner_id=user_orm.telegram_id, title="Personal", level="A1")
    shared_deck = Deck(owner_id=None, title="Shared Goethe A1", level="A1")
    db_session.add_all([personal_deck, shared_deck])
    await db_session.flush()

    word_orm_del = Word(
        deck_id=personal_deck.id,
        word_de="der Apfel",
        translation_ua="яблуко",
        source="text",
    )
    word_sql_del = Word(
        deck_id=personal_deck.id,
        word_de="die Birne",
        translation_ua="груша",
        source="text",
    )
    shared_word = Word(
        deck_id=shared_deck.id,
        word_de="das Wasser",
        translation_ua="вода",
        source="system",
    )
    db_session.add_all([word_orm_del, word_sql_del, shared_word])
    await db_session.flush()

    log_word_orm = ReviewLog(
        user_id=user_orm.telegram_id,
        word_id=word_orm_del.id,
        rating=3,
        source="cards",
        state_before=0,
        state_after=1,
        reviewed_at=FIXED_UTC_1,
    )
    log_word_sql = ReviewLog(
        user_id=user_orm.telegram_id,
        word_id=word_sql_del.id,
        rating=4,
        source="session",
        state_before=0,
        state_after=2,
        reviewed_at=FIXED_UTC_1,
    )
    log_user_orm = ReviewLog(
        user_id=user_orm.telegram_id,
        word_id=shared_word.id,
        rating=2,
        source="cards",
        state_before=0,
        state_after=1,
        reviewed_at=FIXED_UTC_2,
    )
    log_user_sql = ReviewLog(
        user_id=user_sql.telegram_id,
        word_id=shared_word.id,
        rating=3,
        source="session",
        state_before=0,
        state_after=1,
        reviewed_at=FIXED_UTC_2,
    )
    db_session.add_all([log_word_orm, log_word_sql, log_user_orm, log_user_sql])
    await db_session.commit()

    log_word_orm_id = log_word_orm.id
    log_word_sql_id = log_word_sql.id
    log_user_orm_id = log_user_orm.id
    log_user_sql_id = log_user_sql.id
    word_sql_del_id = word_sql_del.id
    shared_deck_id = shared_deck.id
    shared_word_id = shared_word.id

    # 1. ORM delete of Word cascades its ReviewLog rows
    await db_session.delete(word_orm_del)
    await db_session.commit()
    db_session.expire_all()
    assert await db_session.get(ReviewLog, log_word_orm_id) is None

    # 2. Direct SQL DELETE of Word cascades its ReviewLog rows
    await db_session.execute(delete(Word).where(Word.id == word_sql_del_id))
    await db_session.commit()
    db_session.expire_all()
    assert await db_session.get(ReviewLog, log_word_sql_id) is None

    # 3. ORM delete of User cascades its ReviewLog rows without touching shared deck/word
    fetched_user_orm = await db_session.get(User, LARGE_TELEGRAM_ID_A)
    assert fetched_user_orm is not None
    await db_session.delete(fetched_user_orm)
    await db_session.commit()
    db_session.expire_all()
    assert await db_session.get(ReviewLog, log_user_orm_id) is None
    assert await db_session.get(Deck, shared_deck_id) is not None
    assert await db_session.get(Word, shared_word_id) is not None
    assert await db_session.get(ReviewLog, log_user_sql_id) is not None

    # 4. Direct SQL DELETE of User cascades its ReviewLog rows without touching shared deck/word
    await db_session.execute(delete(User).where(User.telegram_id == LARGE_TELEGRAM_ID_B))
    await db_session.commit()
    db_session.expire_all()
    assert await db_session.get(ReviewLog, log_user_sql_id) is None
    assert await db_session.get(Deck, shared_deck_id) is not None
    assert await db_session.get(Word, shared_word_id) is not None


async def test_sessions_partial_unique_index_enforces_single_active_or_generating_per_user(
    db_session: AsyncSession,
) -> None:
    """Partial unique index blocks active+active, active+generating, generating+generating."""
    db_session.add_all(
        [
            User(telegram_id=LARGE_TELEGRAM_ID_A),
            User(telegram_id=LARGE_TELEGRAM_ID_B),
        ],
    )
    await db_session.commit()

    # 1. Multiple 'completed' and 'abandoned' sessions for the same user are always allowed
    db_session.add_all(
        [
            TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="completed"),
            TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="completed"),
            TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="abandoned"),
            TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="abandoned"),
        ],
    )
    await db_session.commit()

    # 2. Insert one 'active' session for User A -> succeeds alongside completed/abandoned
    active_a = TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="active")
    db_session.add(active_a)
    await db_session.commit()
    active_a_id = active_a.id

    # 2a. active + active for User A -> IntegrityError
    db_session.add(TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="active"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()

    # 2b. active + generating for User A -> IntegrityError
    db_session.add(TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="generating"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()

    # 2c. Different user (User B) CAN insert 'generating' concurrently while User A is 'active'
    gen_b = TrainingSession(user_id=LARGE_TELEGRAM_ID_B, status="generating")
    db_session.add(gen_b)
    await db_session.commit()

    # 3. Flip User A's active session to 'completed', then insert 'generating' for User A
    fetched_active_a = await db_session.get(TrainingSession, active_a_id)
    assert fetched_active_a is not None
    fetched_active_a.status = "completed"
    await db_session.commit()

    # Both User A and User B now simultaneously have 'generating' sessions -> allowed!
    gen_a = TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="generating")
    db_session.add(gen_a)
    await db_session.commit()

    # 3a. generating + generating for User A -> IntegrityError
    db_session.add(TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="generating"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()

    # 3b. generating + active for User A -> IntegrityError
    db_session.add(TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="active"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()

    # 3c. Additional 'completed'/'abandoned' sessions remain allowed while 'generating' exists
    db_session.add_all(
        [
            TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="completed"),
            TrainingSession(user_id=LARGE_TELEGRAM_ID_A, status="abandoned"),
        ],
    )
    await db_session.commit()


async def test_review_log_attempt_id_set_null_on_delete_orm_and_sql(
    db_session: AsyncSession,
) -> None:
    """Deleting an Attempt (ORM or raw SQL) preserves ReviewLog rows with attempt_id=NULL."""
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    deck = Deck(owner_id=user.telegram_id, title="Attempt SetNull Deck", level="A2")
    training_session = TrainingSession(
        user_id=user.telegram_id,
        mode="mix",
        total_exercises=3,
        status="completed",
        created_at=FIXED_UTC_1,
    )
    db_session.add_all([deck, training_session])
    await db_session.flush()

    word = Word(deck_id=deck.id, word_de="das Beispiel", translation_ua="приклад", source="text")
    db_session.add(word)
    await db_session.flush()

    attempt_orm_unloaded = Attempt(
        session_id=training_session.id,
        user_id=user.telegram_id,
        word_ids=[word.id],
        exercise_type="translation",
        level="A2",
        grammar_topic="Perfekt",
        question_payload={"task_text": "q1"},
        user_answer="a1",
        created_at=FIXED_UTC_1,
    )
    attempt_orm_loaded = Attempt(
        session_id=training_session.id,
        user_id=user.telegram_id,
        word_ids=[word.id],
        exercise_type="translation",
        level="A2",
        grammar_topic="Perfekt",
        question_payload={"task_text": "q2"},
        user_answer="a2",
        created_at=FIXED_UTC_1,
    )
    attempt_sql = Attempt(
        session_id=training_session.id,
        user_id=user.telegram_id,
        word_ids=[word.id],
        exercise_type="translation",
        level="A2",
        grammar_topic="Perfekt",
        question_payload={"task_text": "q3"},
        user_answer="a3",
        created_at=FIXED_UTC_1,
    )
    db_session.add_all([attempt_orm_unloaded, attempt_orm_loaded, attempt_sql])
    await db_session.flush()

    log_orm_unloaded = ReviewLog(
        user_id=user.telegram_id,
        word_id=word.id,
        attempt_id=attempt_orm_unloaded.id,
        rating=3,
        source="session",
        state_before=0,
        state_after=1,
        reviewed_at=FIXED_UTC_1,
    )
    log_orm_loaded = ReviewLog(
        user_id=user.telegram_id,
        word_id=word.id,
        attempt_id=attempt_orm_loaded.id,
        rating=4,
        source="session",
        state_before=1,
        state_after=2,
        reviewed_at=FIXED_UTC_1,
    )
    log_sql = ReviewLog(
        user_id=user.telegram_id,
        word_id=word.id,
        attempt_id=attempt_sql.id,
        rating=2,
        source="session",
        state_before=2,
        state_after=2,
        reviewed_at=FIXED_UTC_2,
    )
    db_session.add_all([log_orm_unloaded, log_orm_loaded, log_sql])
    await db_session.commit()

    log_orm_unloaded_id = log_orm_unloaded.id
    log_orm_loaded_id = log_orm_loaded.id
    log_sql_id = log_sql.id
    attempt_orm_unloaded_id = attempt_orm_unloaded.id
    attempt_orm_loaded_id = attempt_orm_loaded.id
    attempt_sql_id = attempt_sql.id

    # 1. ORM delete when attempt.review_logs is NOT loaded -> DB ON DELETE SET NULL preserves row
    db_session.expire_all()
    fetched_unloaded = await db_session.get(Attempt, attempt_orm_unloaded_id)
    assert fetched_unloaded is not None
    await db_session.delete(fetched_unloaded)
    await db_session.commit()
    db_session.expire_all()

    preserved_unloaded = await db_session.get(ReviewLog, log_orm_unloaded_id)
    assert preserved_unloaded is not None
    assert preserved_unloaded.attempt_id is None
    assert preserved_unloaded.rating == 3

    # 2. ORM delete when attempt.review_logs IS eagerly loaded -> still SET NULL, no cascade delete
    fetched_loaded = await db_session.get(Attempt, attempt_orm_loaded_id)
    assert fetched_loaded is not None
    loaded_logs = (
        (
            await db_session.execute(
                select(ReviewLog).where(ReviewLog.attempt_id == attempt_orm_loaded_id),
            )
        )
        .scalars()
        .all()
    )
    assert len(loaded_logs) == 1
    assert loaded_logs[0].attempt_id == attempt_orm_loaded_id
    await db_session.delete(fetched_loaded)
    await db_session.commit()
    db_session.expire_all()

    preserved_loaded = await db_session.get(ReviewLog, log_orm_loaded_id)
    assert preserved_loaded is not None
    assert preserved_loaded.attempt_id is None
    assert preserved_loaded.rating == 4

    # 3. Direct SQL DELETE FROM attempts -> PostgreSQL ON DELETE SET NULL preserves row
    await db_session.execute(delete(Attempt).where(Attempt.id == attempt_sql_id))
    await db_session.commit()
    db_session.expire_all()

    preserved_sql = await db_session.get(ReviewLog, log_sql_id)
    assert preserved_sql is not None
    assert preserved_sql.attempt_id is None
    assert preserved_sql.rating == 2


async def test_review_log_duration_ms_check_constraint_boundaries(
    db_session: AsyncSession,
) -> None:
    """ck_review_log_duration_ms_range accepts NULL, 0, mid, 3600000 and rejects -1 & 3600001."""
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    deck = Deck(owner_id=user.telegram_id, title="Duration Check Deck", level="A1")
    db_session.add(deck)
    await db_session.flush()

    word = Word(deck_id=deck.id, word_de="die Sekunde", translation_ua="секунда", source="text")
    db_session.add(word)
    await db_session.commit()
    word_id = word.id

    valid_durations = (None, 0, 1500, 3_600_000)
    valid_rows = [
        ReviewLog(
            user_id=LARGE_TELEGRAM_ID_A,
            word_id=word_id,
            duration_ms=dur,
            rating=3,
            source="cards",
            state_before=0,
            state_after=1,
            reviewed_at=FIXED_UTC_1,
        )
        for dur in valid_durations
    ]
    db_session.add_all(valid_rows)
    await db_session.commit()

    persisted_durations = [
        (await db_session.get(ReviewLog, row.id)).duration_ms  # type: ignore[union-attr]
        for row in valid_rows
    ]
    assert persisted_durations == [None, 0, 1500, 3_600_000]

    for invalid_duration in (-1, 3_600_001):
        db_session.add(
            ReviewLog(
                user_id=LARGE_TELEGRAM_ID_A,
                word_id=word_id,
                duration_ms=invalid_duration,
                rating=3,
                source="cards",
                state_before=0,
                state_after=1,
                reviewed_at=FIXED_UTC_1,
            ),
        )
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await db_session.rollback()


async def test_llm_usage_log_crud_64bit_user_id_and_defaults(
    db_session: AsyncSession,
) -> None:
    """LLMUsageLog supports 64-bit user_id, nullable fields, and server defaults."""
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.flush()

    full_row = LLMUsageLog(
        user_id=LARGE_TELEGRAM_ID_A,
        call_type="exercise_generate",
        model="mock-chat-model",
        prompt_tokens=320,
        prompt_cache_hit_tokens=256,
        completion_tokens=80,
        total_tokens=400,
        duration_ms=412,
    )
    minimal_row = LLMUsageLog(
        user_id=None,
        call_type="other",
        model="mock-chat-model",
        prompt_tokens=None,
        prompt_cache_hit_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        duration_ms=None,
        parse_succeeded=False,
    )
    db_session.add_all([full_row, minimal_row])
    await db_session.commit()

    fetched_full = await db_session.get(LLMUsageLog, full_row.id)
    assert fetched_full is not None
    assert fetched_full.user_id == LARGE_TELEGRAM_ID_A
    assert fetched_full.call_type == "exercise_generate"
    assert fetched_full.model == "mock-chat-model"
    assert fetched_full.prompt_tokens == 320
    assert fetched_full.prompt_cache_hit_tokens == 256
    assert fetched_full.completion_tokens == 80
    assert fetched_full.total_tokens == 400
    assert fetched_full.duration_ms == 412
    assert fetched_full.parse_succeeded is True
    assert fetched_full.created_at is not None
    assert fetched_full.created_at.tzinfo is not None

    fetched_min = await db_session.get(LLMUsageLog, minimal_row.id)
    assert fetched_min is not None
    assert fetched_min.user_id is None
    assert fetched_min.call_type == "other"
    assert fetched_min.prompt_tokens is None
    assert fetched_min.prompt_cache_hit_tokens is None
    assert fetched_min.completion_tokens is None
    assert fetched_min.total_tokens is None
    assert fetched_min.duration_ms is None
    assert fetched_min.parse_succeeded is False


async def test_llm_usage_log_check_constraints_reject_invalid_call_type_and_negatives(
    db_session: AsyncSession,
) -> None:
    """PostgreSQL CHECK constraints enforce valid call_type and non-negative numeric columns."""
    user = User(telegram_id=LARGE_TELEGRAM_ID_A)
    db_session.add(user)
    await db_session.commit()

    # All 5 valid call_types and boundary 0 values must succeed
    for valid_call_type in (
        "exercise_generate",
        "exercise_generate_batch",
        "answer_evaluate",
        "vocab_enrich",
        "other",
    ):
        db_session.add(
            LLMUsageLog(
                user_id=LARGE_TELEGRAM_ID_A,
                call_type=valid_call_type,
                model="test-model",
                prompt_tokens=0,
                prompt_cache_hit_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                duration_ms=0,
                parse_succeeded=True,
                created_at=FIXED_UTC_1,
            ),
        )
    await db_session.commit()

    # Invalid call_types -> IntegrityError
    for bad_call_type in ("invalid", "", "EXERCISE_GENERATE", "chat"):
        db_session.add(
            LLMUsageLog(
                user_id=LARGE_TELEGRAM_ID_A,
                call_type=bad_call_type,
                model="test-model",
            ),
        )
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await db_session.rollback()

    # Negative values in each numeric column -> IntegrityError
    for numeric_col in (
        "prompt_tokens",
        "prompt_cache_hit_tokens",
        "completion_tokens",
        "total_tokens",
        "duration_ms",
    ):
        kwargs: dict[str, Any] = {
            "user_id": LARGE_TELEGRAM_ID_A,
            "call_type": "other",
            "model": "test-model",
            numeric_col: -1,
        }
        db_session.add(LLMUsageLog(**kwargs))
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await db_session.rollback()


async def test_llm_usage_log_user_delete_sets_null_orm_and_sql(
    db_session: AsyncSession,
) -> None:
    """Deleting a User via ORM or direct SQL sets llm_usage_log.user_id=NULL and preserves rows."""
    user_unloaded = User(telegram_id=LARGE_TELEGRAM_ID_A)
    user_loaded = User(telegram_id=LARGE_TELEGRAM_ID_B)
    user_sql = User(telegram_id=LARGE_TELEGRAM_ID_B + 1)
    db_session.add_all([user_unloaded, user_loaded, user_sql])
    await db_session.flush()

    log_unloaded = LLMUsageLog(
        user_id=user_unloaded.telegram_id,
        call_type="exercise_generate",
        model="m1",
        prompt_tokens=100,
        completion_tokens=20,
        total_tokens=120,
        duration_ms=150,
    )
    log_loaded = LLMUsageLog(
        user_id=user_loaded.telegram_id,
        call_type="answer_evaluate",
        model="m2",
        prompt_tokens=200,
        completion_tokens=40,
        total_tokens=240,
        duration_ms=250,
    )
    log_sql = LLMUsageLog(
        user_id=user_sql.telegram_id,
        call_type="vocab_enrich",
        model="m3",
        prompt_tokens=300,
        completion_tokens=60,
        total_tokens=360,
        duration_ms=350,
    )
    db_session.add_all([log_unloaded, log_loaded, log_sql])
    await db_session.commit()

    log_unloaded_id = log_unloaded.id
    log_loaded_id = log_loaded.id
    log_sql_id = log_sql.id
    user_sql_id = user_sql.telegram_id

    # 1. ORM delete when llm_usage_logs is NOT loaded
    db_session.expire_all()
    fetched_unloaded = await db_session.get(User, LARGE_TELEGRAM_ID_A)
    assert fetched_unloaded is not None
    await db_session.delete(fetched_unloaded)
    await db_session.commit()
    db_session.expire_all()

    preserved_unloaded = await db_session.get(LLMUsageLog, log_unloaded_id)
    assert preserved_unloaded is not None
    assert preserved_unloaded.user_id is None
    assert preserved_unloaded.total_tokens == 120

    # 2. ORM delete when llm_usage_logs IS loaded
    fetched_loaded = await db_session.get(User, LARGE_TELEGRAM_ID_B)
    assert fetched_loaded is not None
    loaded_rows = (
        (
            await db_session.execute(
                select(LLMUsageLog).where(LLMUsageLog.user_id == LARGE_TELEGRAM_ID_B),
            )
        )
        .scalars()
        .all()
    )
    assert len(loaded_rows) == 1
    await db_session.delete(fetched_loaded)
    await db_session.commit()
    db_session.expire_all()

    preserved_loaded = await db_session.get(LLMUsageLog, log_loaded_id)
    assert preserved_loaded is not None
    assert preserved_loaded.user_id is None
    assert preserved_loaded.total_tokens == 240

    # 3. Direct SQL DELETE FROM users -> PostgreSQL ON DELETE SET NULL preserves row
    await db_session.execute(delete(User).where(User.telegram_id == user_sql_id))
    await db_session.commit()
    db_session.expire_all()

    preserved_sql = await db_session.get(LLMUsageLog, log_sql_id)
    assert preserved_sql is not None
    assert preserved_sql.user_id is None
    assert preserved_sql.total_tokens == 360
