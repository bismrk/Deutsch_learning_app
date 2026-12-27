"""Unit and PostgreSQL integration tests for training sessions, hints, answers, and abandon."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from app.api.deps import get_utc_now
from app.api.sessions import get_llm_service
from app.config import Settings
from app.core.auth import TELEGRAM_WEBAPP_HMAC_KEY
from app.core.fsrs_engine import review_card
from app.core.llm_service import LLMInvalidResponseError, LLMUnavailableError
from app.core.prompts import GRAMMAR_TOPICS
from app.core.rate_limit import check_and_increment_llm_quota
from app.core.sessions_service import (
    EXERCISE_GENERATION_BATCH_SIZE,
    apply_hint_anticheat_to_evaluation,
    build_session_summary,
    choose_grammar_topic,
    choose_next_exercise_type,
    plan_session_exercises,
)
from app.db.base import create_async_db_engine, create_session_factory, get_db
from app.db.models import Attempt, Deck, ReviewLog, TrainingSession, User, UserWordFSRS, Word
from app.db.users import DEFAULT_DECK_LEVEL, DEFAULT_DECK_TITLE
from app.main import create_app
from app.schemas.exercises import (
    EXERCISE_TYPES,
    ExerciseError,
    ExerciseEvaluation,
    ExerciseType,
    GeneratedExercise,
    GeneratedExerciseBatch,
    WordRating,
)
from app.schemas.sessions import SessionAnswerRequest, SessionStartRequest

TEST_BOT_TOKEN = "123456789:AAH_sessions_test_bot_token_secret_XYZ"
TEST_INTERNAL_API_KEY = "sessions-test-internal-api-key-987654"
FIXED_NOW = datetime(2026, 7, 20, 12, 0, 0, tzinfo=UTC)
FIXED_NOW_TS = int(FIXED_NOW.timestamp())

USER_A_ID = 7_300_000_001
USER_B_ID = 7_300_000_002

_EXERCISE_TYPE_RE = re.compile(r"- exercise_type:\s*(\w+)")
_LEVEL_RE = re.compile(r"- level:\s*(A1|A2|B1)")
_TOPIC_RE = re.compile(r"- grammar_topic:\s*(.+)")
_WORD_IDS_RE = re.compile(r"- expected target_word_ids:\s*(\[[^\]]*\])")
_WORD_LINE_RE = re.compile(r"- id=(\d+)\s*\|\s*word_de=([^|]+?)\s*\|\s*translation_ua=")
_SLOT_SPLIT_RE = re.compile(r"(?=^Слот \d+:)", re.MULTILINE)


def build_tma_headers(
    telegram_id: int,
    *,
    bot_token: str = TEST_BOT_TOKEN,
    auth_date: int = FIXED_NOW_TS,
    hash_override: str | None = None,
) -> dict[str, str]:
    """Build an ``Authorization: tma <initData>`` header signed with HMAC-SHA256."""
    fields: dict[str, str] = {
        "user": json.dumps(
            {"id": telegram_id, "first_name": "Олена", "language_code": "uk"},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        "auth_date": str(auth_date),
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret_key = hmac.new(
        TELEGRAM_WEBAPP_HMAC_KEY,
        bot_token.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    digest = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    pairs: list[tuple[str, str]] = [
        *fields.items(),
        ("hash", hash_override if hash_override is not None else digest),
    ]
    return {"Authorization": f"tma {urlencode(pairs, encoding='utf-8')}"}


def build_bot_headers(
    telegram_id: int | str,
    *,
    api_key: str = TEST_INTERNAL_API_KEY,
) -> dict[str, str]:
    """Build internal Telegram bot authentication headers."""
    return {
        "X-Internal-API-Key": api_key,
        "X-Telegram-User-Id": str(telegram_id),
    }


@dataclass
class RecordedLLMCall:
    """Captured invocation passed into ``FakeLLMService.generate_structured``."""

    response_model: type[BaseModel]
    system_prompt: str | None
    user_prompt: str | None


@dataclass
class FakeLLMService:
    """Deterministic in-memory mock of ``LLMService`` with zero external network calls."""

    calls: list[RecordedLLMCall] = field(default_factory=list)
    generation_counter: int = 0
    evaluation_counter: int = 0
    next_errors: list[Exception] = field(default_factory=list)
    generation_errors: list[Exception] = field(default_factory=list)
    evaluation_errors: list[Exception] = field(default_factory=list)
    evaluation_script: list[dict[str, Any]] = field(default_factory=list)
    extra_rating_word_ids: list[int] = field(default_factory=list)
    custom_rating_override: int | None = None
    batch_drop_last: bool = False
    batch_duplicate_last: bool = False
    batch_type_override_at: dict[int, ExerciseType] = field(default_factory=dict)
    batch_hallucinate_word_ids: list[int] | None = None

    async def generate_structured(
        self,
        *,
        response_model: type[BaseModel],
        messages: Any = None,
        system_prompt: str | None = None,
        user_prompt: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> BaseModel:
        del messages, temperature, max_tokens
        self.calls.append(
            RecordedLLMCall(
                response_model=response_model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            ),
        )

        if self.next_errors:
            raise self.next_errors.pop(0)

        prompt_text = user_prompt or ""

        if response_model is GeneratedExercise:
            if self.generation_errors:
                raise self.generation_errors.pop(0)
            self.generation_counter += 1
            return self._build_generated_exercise(prompt_text, self.generation_counter)

        if response_model is GeneratedExerciseBatch:
            if self.generation_errors:
                raise self.generation_errors.pop(0)
            return self._build_generated_batch(prompt_text)

        if response_model is ExerciseEvaluation:
            if self.evaluation_errors:
                raise self.evaluation_errors.pop(0)
            self.evaluation_counter += 1
            return self._build_evaluation(prompt_text, self.evaluation_counter)

        raise AssertionError(f"Unexpected response_model: {response_model!r}")

    def _build_generated_batch(self, prompt_text: str) -> GeneratedExerciseBatch:
        slot_chunks = [
            chunk for chunk in _SLOT_SPLIT_RE.split(prompt_text) if chunk.startswith("Слот ")
        ]
        assert slot_chunks, "Expected slot sections in batch generation user prompt"

        exercises: list[GeneratedExercise] = []
        for slot_idx, slot_text in enumerate(slot_chunks):
            self.generation_counter += 1
            override_type = self.batch_type_override_at.get(slot_idx)
            exercise = self._build_generated_exercise(
                slot_text,
                self.generation_counter,
                override_type=override_type,
            )
            if self.batch_hallucinate_word_ids is not None:
                exercise = exercise.model_copy(
                    update={"target_word_ids": list(self.batch_hallucinate_word_ids)},
                )
            exercises.append(exercise)

        if self.batch_drop_last and len(exercises) > 1:
            exercises.pop()
        elif self.batch_duplicate_last and exercises:
            exercises.append(exercises[-1])

        return GeneratedExerciseBatch(exercises=exercises)

    def _build_generated_exercise(
        self,
        prompt_text: str,
        index: int,
        *,
        override_type: ExerciseType | None = None,
    ) -> GeneratedExercise:
        ex_type_match = _EXERCISE_TYPE_RE.search(prompt_text)
        level_match = _LEVEL_RE.search(prompt_text)
        topic_match = _TOPIC_RE.search(prompt_text)
        ids_match = _WORD_IDS_RE.search(prompt_text)

        exercise_type: ExerciseType = (
            override_type
            if override_type is not None
            else (
                ex_type_match.group(1)  # type: ignore[assignment]
                if ex_type_match
                else "translation"
            )
        )
        level = level_match.group(1) if level_match else "A1"
        grammar_topic = topic_match.group(1).strip() if topic_match else "Präsens"
        word_ids = json.loads(ids_match.group(1)) if ids_match else []

        if exercise_type == "fill_blank":
            task_text = f"Der Zug kommt ___ Verspätung an ({index})."
            reference_answer = f"SECRET_REF_FILL_BLANK_{index}: Der Zug kommt mit Verspätung an."
            instruction_ua = "Заповни пропуск правильним прийменником:"
        elif exercise_type == "find_error":
            task_text = f"Gestern habe ich mit dem Zug gefahren ({index})."
            reference_answer = (
                f"SECRET_REF_FIND_ERROR_{index}: Gestern bin ich mit dem Zug gefahren."
            )
            instruction_ua = "Знайди й виправ одну граматичну помилку:"
        elif exercise_type == "combine_sentences":
            task_text = f"Es regnet stark. Wir gehen spazieren ({index}). (obwohl)"
            reference_answer = (
                f"SECRET_REF_COMBINE_{index}: Obwohl es stark regnet, gehen wir spazieren."
            )
            instruction_ua = "Об'єднай два речення в одне:"
        else:
            task_text = f"Переклади речення #{index} німецькою."
            reference_answer = f"SECRET_REF_TRANSLATION_{index}: Ich fahre heute mit dem Zug."
            instruction_ua = "Переклади речення німецькою:"

        return GeneratedExercise(
            exercise_type=exercise_type,
            level=level,  # type: ignore[arg-type]
            grammar_topic=grammar_topic,
            target_word_ids=word_ids,
            instruction_ua=instruction_ua,
            task_text=task_text,
            hint_ua=f"SECRET_HINT_UA_{index}: Зверни увагу на порядок слів і артикль.",
            reference_answer=reference_answer,
        )

    def _build_evaluation(self, prompt_text: str, index: int) -> ExerciseEvaluation:
        script_entry: dict[str, Any] = (
            self.evaluation_script[index - 1] if index - 1 < len(self.evaluation_script) else {}
        )
        parsed_words = [
            (int(match.group(1)), match.group(2).strip())
            for match in _WORD_LINE_RE.finditer(prompt_text)
        ]

        default_rating = (
            self.custom_rating_override
            if self.custom_rating_override is not None
            else script_entry.get("fsrs_rating", 4)
        )
        per_word_ratings: dict[int, int] = script_entry.get("per_word_ratings", {})

        word_ratings = [
            WordRating(
                word_id=wid,
                word_de=word_de,
                fsrs_rating=per_word_ratings.get(wid, default_rating),
                note_ua=f"Оцінка слова {word_de}.",
            )
            for wid, word_de in parsed_words
        ]

        for extra_wid in self.extra_rating_word_ids:
            word_ratings.append(
                WordRating(
                    word_id=extra_wid,
                    word_de="das Phantom",
                    fsrs_rating=4,
                    note_ua="Вигадане слово поза спробою.",
                ),
            )

        is_correct = script_entry.get("is_correct", True)
        grammar_score = script_entry.get("grammar_score", 95 if is_correct else 55)
        errors = (
            []
            if is_correct
            else [
                ExerciseError(
                    wrong_part="weil ich habe Zeit",
                    correct_part="weil ich Zeit habe",
                    explanation_ua="Після сполучника weil дієслово стоїть у кінці речення.",
                ),
            ]
        )

        return ExerciseEvaluation(
            is_correct=is_correct,
            grammar_score=grammar_score,
            corrected_answer=script_entry.get(
                "corrected_answer",
                f"Korrekte Antwort #{index}.",
            ),
            word_ratings=word_ratings,
            errors=errors,
            youtube_topic=script_entry.get(
                "youtube_topic",
                f"Граматична тема #{index} німецька",
            ),
            summary_ua=script_entry.get(
                "summary_ua",
                "Гарна робота!" if is_correct else "Є граматична помилка, варто повторити правило.",
            ),
        )


async def seed_user_with_words(
    db_session: AsyncSession,
    *,
    telegram_id: int,
    words_data: list[tuple[str, str]],
    level: str = "B1",
    exercises_per_set: int = 5,
    daily_llm_calls: int = 0,
    llm_calls_reset_date: datetime | None = None,
) -> tuple[User, list[Word]]:
    """Seed a user, personal deck, words, and FSRS cards inside the test transaction."""
    user = User(
        telegram_id=telegram_id,
        level=level,
        exercises_per_set=exercises_per_set,
        daily_llm_calls=daily_llm_calls,
        llm_calls_reset_date=(
            llm_calls_reset_date.date() if llm_calls_reset_date is not None else None
        ),
        created_at=FIXED_NOW,
    )
    db_session.add(user)
    await db_session.flush()

    deck = Deck(
        owner_id=telegram_id,
        title=DEFAULT_DECK_TITLE,
        level=DEFAULT_DECK_LEVEL,
    )
    db_session.add(deck)
    await db_session.flush()

    words: list[Word] = []
    for idx, (word_de, translation_ua) in enumerate(words_data):
        word = Word(
            deck_id=deck.id,
            word_de=word_de,
            translation_ua=translation_ua,
            part_of_speech="noun",
            source="text",
        )
        db_session.add(word)
        await db_session.flush()
        db_session.add(
            UserWordFSRS(
                user_id=telegram_id,
                word_id=word.id,
                state=0,
                stability=0.0,
                difficulty=0.0,
                due_at=FIXED_NOW - timedelta(minutes=len(words_data) - idx),
                reps=0,
                lapses=0,
                last_review=None,
            ),
        )
        words.append(word)

    await db_session.commit()
    return user, words


def _create_sessions_test_app(
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
    *,
    daily_llm_limit: int = 50,
    now_provider: Callable[[], datetime] | None = None,
) -> Any:
    test_app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            database_url=None,
            bot_token=TEST_BOT_TOKEN,
            internal_api_key=TEST_INTERNAL_API_KEY,
            daily_llm_limit=daily_llm_limit,
        ),
    )

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_utc_now] = now_provider or (lambda: FIXED_NOW)
    test_app.dependency_overrides[get_llm_service] = lambda: fake_llm
    return test_app


@pytest.fixture
def fake_llm() -> FakeLLMService:
    """Provide a fresh deterministic FakeLLMService for each test."""
    return FakeLLMService()


@pytest.fixture
async def sessions_client(
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> AsyncIterator[AsyncClient]:
    """ASGI AsyncClient wired to isolated PostgreSQL test session and mocked LLMService."""
    test_app = _create_sessions_test_app(db_session, fake_llm)
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client


# ---------------------------------------------------------------------------
# Unit tests: exercise alternation, grammar topics, summary, request schemas
# ---------------------------------------------------------------------------


def test_choose_next_exercise_type_evenly_alternates_without_repeats() -> None:
    history: list[str] = []
    for _ in range(8):
        nxt = choose_next_exercise_type(history)
        if history:
            assert nxt != history[-1]
        history.append(nxt)

    assert history[:4] == list(EXERCISE_TYPES)
    assert history[4:8] == list(EXERCISE_TYPES)

    # 5-exercise set covers all 4 types with counts differing by at most 1
    five = history[:5]
    counts = {ex_type: five.count(ex_type) for ex_type in EXERCISE_TYPES}
    assert set(counts.keys()) == set(EXERCISE_TYPES)
    assert max(counts.values()) - min(counts.values()) == 1


def test_choose_next_exercise_type_handles_skewed_history() -> None:
    nxt = choose_next_exercise_type(["translation", "translation", "fill_blank"])
    assert nxt in {"find_error", "combine_sentences"}
    assert nxt != "fill_blank"


def test_choose_grammar_topic_mix_and_topic_modes() -> None:
    assert (
        choose_grammar_topic(
            level="A2",
            mode="topic",
            target_topic="  Perfekt mit haben und sein  ",
            previous_topics=["Perfekt mit haben und sein"],
        )
        == "Perfekt mit haben und sein"
    )

    with pytest.raises(ValueError, match="target_topic"):
        choose_grammar_topic(level="A1", mode="topic", target_topic="   ", previous_topics=[])

    used_topics: list[str] = []
    catalog_a1 = GRAMMAR_TOPICS["A1"]
    for _ in range(len(catalog_a1) + 2):
        topic = choose_grammar_topic(
            level="A1",
            mode="mix",
            target_topic=None,
            previous_topics=used_topics,
        )
        if used_topics:
            assert topic != used_topics[-1]
        used_topics.append(topic)

    assert set(used_topics[: len(catalog_a1)]) == set(catalog_a1)


def test_build_session_summary_aggregates_metrics_and_weak_topics() -> None:
    def _make_attempt(topic: str, is_correct: bool, score: int) -> Attempt:
        return Attempt(
            session_id=1,
            user_id=USER_A_ID,
            word_ids=[1],
            exercise_type="translation",
            level="B1",
            grammar_topic=topic,
            question_payload={},
            user_answer="ans",
            used_hint=False,
            is_correct=is_correct,
            grammar_score=score,
            fsrs_ratings=[],
            youtube_topic="yt",
            created_at=FIXED_NOW,
        )

    perfect = build_session_summary(
        [
            _make_attempt("Topic A", True, 100),
            _make_attempt("Topic B", True, 90),
        ],
    )
    assert perfect.total_exercises == 2
    assert perfect.correct_count == 2
    assert perfect.avg_grammar_score == 95.0
    assert perfect.weak_topics == []

    mixed = build_session_summary(
        [
            _make_attempt("Topic Strong", True, 95),
            _make_attempt("Topic Medium", False, 70),
            _make_attempt("Topic Worst", False, 30),
            _make_attempt("Topic Weak Low", True, 65),
            _make_attempt("Topic Fourth Weak", False, 75),
        ],
    )
    assert mixed.total_exercises == 5
    assert mixed.correct_count == 2
    assert mixed.avg_grammar_score == 67.0
    assert mixed.weak_topics == ["Topic Worst", "Topic Weak Low", "Topic Medium"]


def test_session_request_schema_validations() -> None:
    default_req = SessionStartRequest()
    assert default_req.mode == "mix"
    assert default_req.target_topic is None
    assert default_req.total_exercises is None

    topic_req = SessionStartRequest(mode="topic", target_topic="  Passiv  ", total_exercises=10)
    assert topic_req.target_topic == "Passiv"
    assert topic_req.total_exercises == 10

    with pytest.raises(ValidationError):
        SessionStartRequest(mode="topic")
    with pytest.raises(ValidationError):
        SessionStartRequest(mode="topic", target_topic="   ")
    with pytest.raises(ValidationError):
        SessionStartRequest(total_exercises=0)
    with pytest.raises(ValidationError):
        SessionStartRequest(total_exercises=31)
    with pytest.raises(ValidationError):
        SessionStartRequest(total_exercises=True)  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        SessionAnswerRequest(user_answer="")
    with pytest.raises(ValidationError):
        SessionAnswerRequest(user_answer="   \n\t ")
    assert SessionAnswerRequest(user_answer="  Ich komme mit. ").user_answer == "Ich komme mit."


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: auth & start preconditions
# ---------------------------------------------------------------------------


async def test_all_session_endpoints_require_auth(sessions_client: AsyncClient) -> None:
    endpoints = [
        ("POST", "/api/sessions/start", {}),
        ("GET", "/api/sessions/active", None),
        ("POST", "/api/sessions/1/hint", None),
        ("POST", "/api/sessions/1/answer", {"user_answer": "Ich bin da."}),
        ("POST", "/api/sessions/1/abandon", None),
    ]
    for method, url, body in endpoints:
        resp = await sessions_client.request(method, url, json=body)
        assert resp.status_code == 401, f"{method} {url} should return 401 without auth"

        bad_resp = await sessions_client.request(
            method,
            url,
            json=body,
            headers=build_bot_headers(USER_A_ID, api_key="wrong-key"),
        )
        assert bad_resp.status_code == 401, f"{method} {url} should return 401 on wrong key"


async def test_start_empty_dictionary_returns_400_without_quota_or_session(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    await seed_user_with_words(db_session, telegram_id=USER_A_ID, words_data=[])

    resp = await sessions_client.post(
        "/api/sessions/start",
        json={},
        headers=build_tma_headers(USER_A_ID),
    )
    assert resp.status_code == 400
    assert len(fake_llm.calls) == 0

    user = (
        await db_session.execute(select(User).where(User.telegram_id == USER_A_ID))
    ).scalar_one()
    assert user.daily_llm_calls == 0

    sessions_rows = (
        (
            await db_session.execute(
                select(TrainingSession).where(TrainingSession.user_id == USER_A_ID),
            )
        )
        .scalars()
        .all()
    )
    assert sessions_rows == []


async def test_start_validation_errors_and_conflict_on_existing_active_session(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[("der Zug", "потяг"), ("die Zeit", "час")],
        exercises_per_set=4,
    )
    headers = build_bot_headers(USER_A_ID)

    # mode="topic" without target_topic -> 422, no LLM call
    resp_missing = await sessions_client.post(
        "/api/sessions/start",
        json={"mode": "topic"},
        headers=headers,
    )
    assert resp_missing.status_code == 422

    resp_blank = await sessions_client.post(
        "/api/sessions/start",
        json={"mode": "topic", "target_topic": "   "},
        headers=headers,
    )
    assert resp_blank.status_code == 422

    resp_oob = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 31},
        headers=headers,
    )
    assert resp_oob.status_code == 422
    assert len(fake_llm.calls) == 0

    # Valid start with default total_exercises from user.exercises_per_set (4)
    resp_start = await sessions_client.post("/api/sessions/start", headers=headers)
    assert resp_start.status_code == 201
    start_data = resp_start.json()
    assert start_data["total_exercises"] == 4
    assert start_data["mode"] == "mix"
    assert start_data["target_topic"] is None
    assert start_data["status"] == "active"
    assert start_data["completed_exercises"] == 0
    assert start_data["current_exercise_number"] == 1
    assert len(fake_llm.calls) == 1

    # Second start while active -> 409 without calling LLM or incrementing quota
    resp_conflict = await sessions_client.post("/api/sessions/start", json={}, headers=headers)
    assert resp_conflict.status_code == 409
    assert len(fake_llm.calls) == 1

    user = (
        await db_session.execute(select(User).where(User.telegram_id == USER_A_ID))
    ).scalar_one()
    assert user.daily_llm_calls == 1


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: full lifecycle, alternation, small dictionary
# ---------------------------------------------------------------------------


async def test_full_5_exercise_lifecycle_alternation_hiding_and_summary(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    vocab = [
        ("der Zug", "потяг"),
        ("die Verspätung", "затримка"),
        ("das Treffen", "зустріч"),
        ("der Bahnhof", "вокзал"),
        ("die Fahrkarte", "квиток"),
        ("der Koffer", "валіза"),
        ("die Reise", "подорож"),
        ("das Hotel", "готель"),
        ("der Flug", "переліт"),
        ("die Stadt", "місто"),
    ]
    _, seeded_words = await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=vocab,
        level="B1",
        exercises_per_set=5,
    )
    headers = build_tma_headers(USER_A_ID)

    fake_llm.evaluation_script = [
        {"is_correct": True, "grammar_score": 100, "fsrs_rating": 4},
        {"is_correct": False, "grammar_score": 50, "fsrs_rating": 2},
        {"is_correct": True, "grammar_score": 90, "fsrs_rating": 3},
        {"is_correct": False, "grammar_score": 60, "fsrs_rating": 2},
        {"is_correct": True, "grammar_score": 85, "fsrs_rating": 4},
    ]

    # 1. Start session
    start_resp = await sessions_client.post("/api/sessions/start", json={}, headers=headers)
    assert start_resp.status_code == 201
    start_body = start_resp.json()
    session_id = start_body["session_id"]

    # Secrets must never leak in start response
    assert "reference_answer" not in start_body["exercise"]
    assert "hint_ua" not in start_body["exercise"]
    assert "hint_ua" not in start_body
    assert "SECRET_REF_" not in start_resp.text
    assert "SECRET_HINT_UA_" not in start_resp.text

    # DB stores all 5 pre-generated attempts in slot order with hidden reference_answer & hint_ua
    seeded_attempts_db = (
        (
            await db_session.execute(
                select(Attempt).where(Attempt.session_id == session_id).order_by(Attempt.id.asc()),
            )
        )
        .scalars()
        .all()
    )
    assert len(seeded_attempts_db) == 5
    assert seeded_attempts_db[0].id == start_body["attempt_id"]
    for attempt_row in seeded_attempts_db:
        assert "reference_answer" in attempt_row.question_payload
        assert "hint_ua" in attempt_row.question_payload
        assert attempt_row.user_answer is None
        assert attempt_row.used_hint is False

    exercise_types: list[str] = [start_body["exercise"]["exercise_type"]]
    exercise_topics: list[str] = [start_body["exercise"]["grammar_topic"]]
    word_batches: list[list[int]] = [list(start_body["exercise"]["target_word_ids"])]

    # 2. Answer all 5 exercises
    last_answer_data: dict[str, Any] = {}
    for step in range(1, 6):
        ans_resp = await sessions_client.post(
            f"/api/sessions/{session_id}/answer",
            json={"user_answer": f"  Meine Antwort Nummer {step}.  "},
            headers=headers,
        )
        assert ans_resp.status_code == 200
        ans_data = ans_resp.json()
        last_answer_data = ans_data
        assert ans_data["completed_exercises"] == step
        assert ans_data["total_exercises"] == 5

        if step < 5:
            assert ans_data["status"] == "active"
            assert ans_data["summary"] is None
            assert ans_data["next_exercise"] is not None
            assert ans_data["next_attempt_id"] is not None
            assert "reference_answer" not in ans_data["next_exercise"]
            assert "hint_ua" not in ans_data["next_exercise"]
            assert "SECRET_REF_" not in json.dumps(ans_data["next_exercise"])
            assert "SECRET_HINT_UA_" not in json.dumps(ans_data["next_exercise"])

            exercise_types.append(ans_data["next_exercise"]["exercise_type"])
            exercise_topics.append(ans_data["next_exercise"]["grammar_topic"])
            word_batches.append(list(ans_data["next_exercise"]["target_word_ids"]))
        else:
            assert ans_data["status"] == "completed"
            assert ans_data["next_exercise"] is None
            assert ans_data["next_attempt_id"] is None
            assert ans_data["summary"] is not None

    # Verify all 4 exercise types alternated evenly without consecutive repeats
    assert set(exercise_types) == set(EXERCISE_TYPES)
    for prev_type, curr_type in zip(exercise_types, exercise_types[1:], strict=False):
        assert prev_type != curr_type
    type_counts = {t: exercise_types.count(t) for t in EXERCISE_TYPES}
    assert max(type_counts.values()) - min(type_counts.values()) <= 1

    # First 4 exercises cover all 10 words without repeats (3 + 3 + 3 + 1), 5th falls back
    assert len(word_batches[0]) == 3
    assert len(word_batches[1]) == 3
    assert len(word_batches[2]) == 3
    assert len(word_batches[3]) == 1
    first_four_union = set().union(*word_batches[:4])
    assert first_four_union == {w.id for w in seeded_words}
    assert len(word_batches[4]) == 3  # Fallback reused full dictionary

    # Verify summary accuracy
    summary = last_answer_data["summary"]
    assert summary["total_exercises"] == 5
    assert summary["correct_count"] == 3
    assert summary["avg_grammar_score"] == 77.0  # (100+50+90+60+85)/5 = 77.0
    # Step 2 (score 50) was worse than step 4 (score 60)
    assert summary["weak_topics"] == [exercise_topics[1], exercise_topics[3]]

    # Exact LLM call count: 1 batch /start + 5 /answer evaluations = 6 (saved 4 calls vs legacy 10)
    assert len(fake_llm.calls) == 6
    assert [call.response_model for call in fake_llm.calls] == [
        GeneratedExerciseBatch,
        ExerciseEvaluation,
        ExerciseEvaluation,
        ExerciseEvaluation,
        ExerciseEvaluation,
        ExerciseEvaluation,
    ]
    user_after_set = (
        await db_session.execute(
            select(User)
            .where(User.telegram_id == USER_A_ID)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert user_after_set.daily_llm_calls == 6

    # Active session is now gone (404)
    active_after = await sessions_client.get("/api/sessions/active", headers=headers)
    assert active_after.status_code == 404

    # All FSRS cards were reviewed at least once
    fsrs_rows = (
        (
            await db_session.execute(
                select(UserWordFSRS).where(UserWordFSRS.user_id == USER_A_ID),
            )
        )
        .scalars()
        .all()
    )
    assert all(card.reps >= 1 for card in fsrs_rows)
    assert all(card.last_review == FIXED_NOW for card in fsrs_rows)

    # User can immediately start a brand-new session after completing the previous one
    restart_resp = await sessions_client.post(
        "/api/sessions/start",
        json={"mode": "topic", "target_topic": "Nebensätze mit weil", "total_exercises": 1},
        headers=headers,
    )
    assert restart_resp.status_code == 201
    assert restart_resp.json()["mode"] == "topic"
    assert restart_resp.json()["target_topic"] == "Nebensätze mit weil"
    assert restart_resp.json()["exercise"]["grammar_topic"] == "Nebensätze mit weil"


async def test_single_exercise_and_small_dictionary_fallback(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    # User A has only ONE word in dictionary and runs a 3-exercise topic set
    _, words_a = await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[("der Apfel", "яблуко")],
        level="A1",
    )
    headers_a = build_bot_headers(USER_A_ID)

    start_resp = await sessions_client.post(
        "/api/sessions/start",
        json={
            "mode": "topic",
            "target_topic": "Akkusativ nach Verben",
            "total_exercises": 3,
        },
        headers=headers_a,
    )
    assert start_resp.status_code == 201
    session_id = start_resp.json()["session_id"]
    assert start_resp.json()["exercise"]["target_word_ids"] == [words_a[0].id]

    for step in range(1, 4):
        ans_resp = await sessions_client.post(
            f"/api/sessions/{session_id}/answer",
            json={"user_answer": f"Ich esse einen Apfel ({step})."},
            headers=headers_a,
        )
        assert ans_resp.status_code == 200
        body = ans_resp.json()
        if step < 3:
            # Fallback kept picking the single word and preserved custom target_topic
            assert body["next_exercise"]["target_word_ids"] == [words_a[0].id]
            assert body["next_exercise"]["grammar_topic"] == "Akkusativ nach Verben"
        else:
            assert body["status"] == "completed"
            assert body["summary"]["total_exercises"] == 3

    # User B runs a 1-exercise set (only 1 gen + 1 eval = 2 LLM calls)
    await seed_user_with_words(
        db_session,
        telegram_id=USER_B_ID,
        words_data=[("das Buch", "книга"), ("der Tisch", "стіл")],
        level="A2",
    )
    calls_before = len(fake_llm.calls)
    headers_b = build_tma_headers(USER_B_ID)
    start_b = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 1},
        headers=headers_b,
    )
    assert start_b.status_code == 201
    ans_b = await sessions_client.post(
        f"/api/sessions/{start_b.json()['session_id']}/answer",
        json={"user_answer": "Das Buch liegt auf dem Tisch."},
        headers=headers_b,
    )
    assert ans_b.status_code == 200
    assert ans_b.json()["status"] == "completed"
    assert ans_b.json()["next_exercise"] is None
    assert ans_b.json()["summary"]["total_exercises"] == 1
    assert len(fake_llm.calls) - calls_before == 2


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: active session, hint, anti-cheat min(rating, 2)
# ---------------------------------------------------------------------------


async def test_active_session_restoration_and_hint_visibility(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[("der Hund", "собака"), ("die Katze", "кіт")],
    )
    headers = build_tma_headers(USER_A_ID)

    # No active session -> 404
    assert (await sessions_client.get("/api/sessions/active", headers=headers)).status_code == 404

    start_resp = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers,
    )
    assert start_resp.status_code == 201
    session_id = start_resp.json()["session_id"]

    # Active before hint: no reference_answer and no hint_ua
    active_before = await sessions_client.get("/api/sessions/active", headers=headers)
    assert active_before.status_code == 200
    before_json = active_before.json()
    assert before_json["session_id"] == session_id
    assert before_json["used_hint"] is False
    assert "hint_ua" not in before_json
    assert "reference_answer" not in before_json["exercise"]
    assert "hint_ua" not in before_json["exercise"]
    assert "SECRET_REF_" not in active_before.text
    assert "SECRET_HINT_UA_" not in active_before.text

    # Request hint (idempotent, 0 LLM calls, no reference_answer)
    calls_before_hint = len(fake_llm.calls)
    hint_1 = await sessions_client.post(f"/api/sessions/{session_id}/hint", headers=headers)
    assert hint_1.status_code == 200
    assert hint_1.json() == {
        "hint_ua": "SECRET_HINT_UA_1: Зверни увагу на порядок слів і артикль.",
        "used_hint": True,
    }
    assert "reference_answer" not in hint_1.text
    assert "SECRET_REF_" not in hint_1.text

    hint_2 = await sessions_client.post(f"/api/sessions/{session_id}/hint", headers=headers)
    assert hint_2.status_code == 200
    assert hint_2.json() == hint_1.json()
    assert len(fake_llm.calls) == calls_before_hint

    # Active after hint: hint_ua is included, reference_answer STILL hidden
    active_after = await sessions_client.get("/api/sessions/active", headers=headers)
    assert active_after.status_code == 200
    after_json = active_after.json()
    assert after_json["used_hint"] is True
    assert after_json["hint_ua"] == hint_1.json()["hint_ua"]
    assert "reference_answer" not in after_json["exercise"]
    assert "SECRET_REF_" not in active_after.text

    # Answer exercise 1 -> active now shows exercise 2 with used_hint=False and no hint_ua
    ans_1 = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Der Hund spielt."},
        headers=headers,
    )
    assert ans_1.status_code == 200

    active_ex2 = await sessions_client.get("/api/sessions/active", headers=headers)
    assert active_ex2.status_code == 200
    ex2_json = active_ex2.json()
    assert ex2_json["completed_exercises"] == 1
    assert ex2_json["current_exercise_number"] == 2
    assert ex2_json["used_hint"] is False
    assert "hint_ua" not in ex2_json
    assert "SECRET_HINT_UA_" not in active_ex2.text
    assert "SECRET_REF_" not in active_ex2.text


async def test_hint_backend_anticheat_caps_fsrs_rating_at_hard_2(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    _, words = await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[("der Bahnhof", "вокзал"), ("die Reise", "подорож")],
    )
    headers = build_bot_headers(USER_A_ID)

    # Start 2-exercise set; exercise 1 uses hint with ratings 4 and 1, exercise 2 has no hint
    start_resp = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers,
    )
    assert start_resp.status_code == 201
    session_id = start_resp.json()["session_id"]
    attempt_1_id = start_resp.json()["attempt_id"]
    word_1_id, word_2_id = words[0].id, words[1].id

    # Request hint -> sets used_hint=True in DB
    hint_resp = await sessions_client.post(f"/api/sessions/{session_id}/hint", headers=headers)
    assert hint_resp.status_code == 200

    # LLM awards rating=4 (Easy) to word_1 and rating=1 (Again) to word_2, plus hallucinated id
    fake_llm.evaluation_script = [
        {
            "is_correct": True,
            "grammar_score": 100,
            "per_word_ratings": {word_1_id: 4, word_2_id: 1},
        },
    ]
    fake_llm.extra_rating_word_ids = [999_999]

    ans_resp = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Der Bahnhof ist groß."},
        headers=headers,
    )
    assert ans_resp.status_code == 200
    ans_data = ans_resp.json()
    assert ans_data["used_hint"] is True

    # Effective ratings in API response: word_1 capped 4 -> 2, word_2 stays 1, phantom stripped
    ratings_by_id = {
        item["word_id"]: item["fsrs_rating"] for item in ans_data["evaluation"]["word_ratings"]
    }
    assert ratings_by_id == {word_1_id: 2, word_2_id: 1}

    # Effective ratings persisted in attempts.fsrs_ratings
    attempt_row = (
        await db_session.execute(select(Attempt).where(Attempt.id == attempt_1_id))
    ).scalar_one()
    assert attempt_row.used_hint is True
    assert isinstance(attempt_row.fsrs_ratings, list)
    saved_ratings = {item["word_id"]: item["fsrs_rating"] for item in attempt_row.fsrs_ratings}
    assert saved_ratings == {word_1_id: 2, word_2_id: 1}

    # Verify user_word_fsrs for word_1 matches exact FSRS Hard (2), NOT Easy (4)
    card_1 = (
        await db_session.execute(
            select(UserWordFSRS).where(
                UserWordFSRS.user_id == USER_A_ID,
                UserWordFSRS.word_id == word_1_id,
            ),
        )
    ).scalar_one()

    expected_hard = review_card(
        UserWordFSRS(
            user_id=USER_A_ID,
            word_id=word_1_id,
            state=0,
            stability=0.0,
            difficulty=0.0,
            due_at=FIXED_NOW,
            reps=0,
            lapses=0,
            last_review=None,
        ),
        rating=2,
        used_hint=False,
        now=FIXED_NOW,
    )
    unrestricted_easy = review_card(
        UserWordFSRS(
            user_id=USER_A_ID,
            word_id=word_1_id,
            state=0,
            stability=0.0,
            difficulty=0.0,
            due_at=FIXED_NOW,
            reps=0,
            lapses=0,
            last_review=None,
        ),
        rating=4,
        used_hint=False,
        now=FIXED_NOW,
    )
    assert card_1.state == expected_hard.state
    assert card_1.stability == pytest.approx(expected_hard.stability)
    assert card_1.difficulty == pytest.approx(expected_hard.difficulty)
    assert card_1.due_at == expected_hard.due_at
    assert card_1.reps == 1
    assert card_1.stability != pytest.approx(unrestricted_easy.stability)


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: abandon, closed sessions, invalid inputs
# ---------------------------------------------------------------------------


async def test_abandon_idempotency_and_closed_session_409_guards(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[("das Haus", "будинок")],
    )
    headers = build_tma_headers(USER_A_ID)

    # 1. Start and abandon an active session
    start_1 = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 3},
        headers=headers,
    )
    assert start_1.status_code == 201
    sid_1 = start_1.json()["session_id"]

    abandon_1 = await sessions_client.post(f"/api/sessions/{sid_1}/abandon", headers=headers)
    assert abandon_1.status_code == 200
    assert abandon_1.json() == {
        "session_id": sid_1,
        "status": "abandoned",
        "completed_exercises": 0,
        "total_exercises": 3,
    }

    # Idempotent abandon on already abandoned session -> 200
    abandon_again = await sessions_client.post(f"/api/sessions/{sid_1}/abandon", headers=headers)
    assert abandon_again.status_code == 200
    assert abandon_again.json()["status"] == "abandoned"

    # Active session cleared -> 404
    assert (await sessions_client.get("/api/sessions/active", headers=headers)).status_code == 404

    # Hint and answer on abandoned session -> 409
    assert (
        await sessions_client.post(f"/api/sessions/{sid_1}/hint", headers=headers)
    ).status_code == 409
    assert (
        await sessions_client.post(
            f"/api/sessions/{sid_1}/answer",
            json={"user_answer": "Das Haus."},
            headers=headers,
        )
    ).status_code == 409

    # 2. Start a 1-exercise session, complete it, then test 409 on abandon/hint/answer
    start_2 = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 1},
        headers=headers,
    )
    assert start_2.status_code == 201
    sid_2 = start_2.json()["session_id"]

    # Blank / whitespace user_answer rejected with 422 before touching LLM
    calls_before_422 = len(fake_llm.calls)
    assert (
        await sessions_client.post(
            f"/api/sessions/{sid_2}/answer",
            json={"user_answer": "   "},
            headers=headers,
        )
    ).status_code == 422
    assert len(fake_llm.calls) == calls_before_422

    # Complete session 2
    ans_2 = await sessions_client.post(
        f"/api/sessions/{sid_2}/answer",
        json={"user_answer": "Das Haus ist groß."},
        headers=headers,
    )
    assert ans_2.status_code == 200
    assert ans_2.json()["status"] == "completed"

    # Abandon, hint, and answer on completed session -> 409
    assert (
        await sessions_client.post(f"/api/sessions/{sid_2}/abandon", headers=headers)
    ).status_code == 409
    assert (
        await sessions_client.post(f"/api/sessions/{sid_2}/hint", headers=headers)
    ).status_code == 409
    assert (
        await sessions_client.post(
            f"/api/sessions/{sid_2}/answer",
            json={"user_answer": "Noch einmal."},
            headers=headers,
        )
    ).status_code == 409


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: quota 429 & transactional LLM failure rollback
# ---------------------------------------------------------------------------


async def test_daily_llm_quota_429_on_start_and_answer_without_losing_progress(
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[("der Tisch", "стіл"), ("der Stuhl", "стілець")],
        daily_llm_calls=2,
        llm_calls_reset_date=FIXED_NOW,
    )
    # Configure strict daily_llm_limit = 2 (user already at 2/2)
    test_app = _create_sessions_test_app(db_session, fake_llm, daily_llm_limit=2)
    headers = build_bot_headers(USER_A_ID)

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        # 1. Start fails with 429 when quota exhausted, leaving 0 sessions in DB
        resp_start_429 = await client.post(
            "/api/sessions/start",
            json={"total_exercises": 2},
            headers=headers,
        )
        assert resp_start_429.status_code == 429
        assert len(fake_llm.calls) == 0
        sessions_count = (
            (
                await db_session.execute(
                    select(TrainingSession).where(TrainingSession.user_id == USER_A_ID),
                )
            )
            .scalars()
            .all()
        )
        assert sessions_count == []

    # 2. Now allow daily_llm_limit = 2 starting from 0 calls:
    # start takes 1 batch call (1/2) pre-generating both exercises;
    # answer #1 uses ONLY 1 call (2/2) -> 200; answer #2 needs 1 call -> 429 rollback!
    user = (
        await db_session.execute(select(User).where(User.telegram_id == USER_A_ID))
    ).scalar_one()
    user.daily_llm_calls = 0
    await db_session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        resp_start = await client.post(
            "/api/sessions/start",
            json={"total_exercises": 2},
            headers=headers,
        )
        assert resp_start.status_code == 201
        session_id = resp_start.json()["session_id"]
        assert len(fake_llm.calls) == 1

        # Pre-generated answer #1 requires only 1 LLM call (evaluation) -> succeeds (2/2)
        resp_ans_1 = await client.post(
            f"/api/sessions/{session_id}/answer",
            json={"user_answer": "Der Tisch ist neu."},
            headers=headers,
        )
        assert resp_ans_1.status_code == 200
        assert resp_ans_1.json()["status"] == "active"
        attempt_2_id = resp_ans_1.json()["next_attempt_id"]
        assert attempt_2_id is not None
        assert len(fake_llm.calls) == 2

        # Answer #2 needs 1 LLM call, but quota is now 2/2 -> 429 without calling LLM
        resp_ans_429 = await client.post(
            f"/api/sessions/{session_id}/answer",
            json={"user_answer": "Der Stuhl ist alt."},
            headers=headers,
        )
        assert resp_ans_429.status_code == 429
        assert len(fake_llm.calls) == 2  # No wasted LLM call

        # Verify rollback: quota remains 2, attempt #2 remains unfinished, active session intact
        refreshed_user = (
            await db_session.execute(
                select(User)
                .where(User.telegram_id == USER_A_ID)
                .execution_options(populate_existing=True),
            )
        ).scalar_one()
        assert refreshed_user.daily_llm_calls == 2

        refreshed_attempt = (
            await db_session.execute(
                select(Attempt)
                .where(Attempt.id == attempt_2_id)
                .execution_options(populate_existing=True),
            )
        ).scalar_one()
        assert refreshed_attempt.user_answer is None

        active_resp = await client.get("/api/sessions/active", headers=headers)
        assert active_resp.status_code == 200
        assert active_resp.json()["attempt_id"] == attempt_2_id

    # 3. Single remaining quota call IS enough for a 1-exercise final answer (eval only)
    await seed_user_with_words(
        db_session,
        telegram_id=USER_B_ID,
        words_data=[("der Stuhl", "стілець")],
        daily_llm_calls=0,
        llm_calls_reset_date=FIXED_NOW,
    )
    headers_b = build_bot_headers(USER_B_ID)
    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        start_b = await client.post(
            "/api/sessions/start",
            json={"total_exercises": 1},
            headers=headers_b,
        )
        assert start_b.status_code == 201  # Uses 1/2 quota
        ans_b = await client.post(
            f"/api/sessions/{start_b.json()['session_id']}/answer",
            json={"user_answer": "Der Stuhl ist bequem."},
            headers=headers_b,
        )
        assert ans_b.status_code == 200  # Uses 2/2 quota (final exercise needs only 1 call)
        assert ans_b.json()["status"] == "completed"


async def test_llm_failures_rollback_cleanly_preserving_transactional_invariant(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    _, words = await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[("das Fenster", "вікно"), ("die Tür", "двері")],
    )
    seeded_word_ids = [w.id for w in words]
    headers = build_tma_headers(USER_A_ID)

    # 1. LLMUnavailableError on start -> 503, no session/attempt, quota rolled back to 0
    fake_llm.generation_errors.append(LLMUnavailableError("Provider timeout"))
    resp_503 = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers,
    )
    assert resp_503.status_code == 503
    assert (
        await db_session.execute(
            select(TrainingSession).where(TrainingSession.user_id == USER_A_ID),
        )
    ).scalars().all() == []
    user_after_503 = (
        await db_session.execute(
            select(User)
            .where(User.telegram_id == USER_A_ID)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert user_after_503.daily_llm_calls == 0

    # 2. LLMInvalidResponseError on start -> 502, no session/attempt, quota rolled back to 0
    fake_llm.generation_errors.append(LLMInvalidResponseError("Malformed JSON"))
    resp_502 = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers,
    )
    assert resp_502.status_code == 502
    assert (
        await db_session.execute(
            select(TrainingSession).where(TrainingSession.user_id == USER_A_ID),
        )
    ).scalars().all() == []

    # 3. Valid start succeeds (1 LLM call used)
    start_resp = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers,
    )
    assert start_resp.status_code == 201
    session_id = start_resp.json()["session_id"]
    attempt_1_id = start_resp.json()["attempt_id"]

    # 4. Evaluation fails with LLMUnavailableError -> 503 with full rollback
    fake_llm.evaluation_errors.append(LLMUnavailableError("Provider 503 on evaluation"))
    fail_eval_503 = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Das Fenster ist offen."},
        headers=headers,
    )
    assert fail_eval_503.status_code == 503

    # 5. Evaluation fails with LLMInvalidResponseError -> 502 with full rollback
    fake_llm.evaluation_errors.append(LLMInvalidResponseError("Invalid JSON on evaluation"))
    fail_eval_502 = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Das Fenster ist offen."},
        headers=headers,
    )
    assert fail_eval_502.status_code == 502

    # Check DB invariants after all rollbacks: both pre-generated attempts stay untouched
    attempts_after = (
        (
            await db_session.execute(
                select(Attempt)
                .where(Attempt.session_id == session_id)
                .order_by(Attempt.id.asc())
                .execution_options(populate_existing=True),
            )
        )
        .scalars()
        .all()
    )
    assert len(attempts_after) == 2
    assert attempts_after[0].id == attempt_1_id
    assert all(attempt.user_answer is None for attempt in attempts_after)
    assert all(attempt.is_correct is None for attempt in attempts_after)
    assert all(attempt.fsrs_ratings is None for attempt in attempts_after)

    cards_after = (
        (
            await db_session.execute(
                select(UserWordFSRS)
                .where(
                    UserWordFSRS.user_id == USER_A_ID,
                    UserWordFSRS.word_id.in_(seeded_word_ids),
                )
                .execution_options(populate_existing=True),
            )
        )
        .scalars()
        .all()
    )
    assert all(card.reps == 0 for card in cards_after)

    user_after_rollback = (
        await db_session.execute(
            select(User)
            .where(User.telegram_id == USER_A_ID)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert user_after_rollback.daily_llm_calls == 1

    # Active session is still recoverable and retrying the answer succeeds cleanly!
    active_resp = await sessions_client.get("/api/sessions/active", headers=headers)
    assert active_resp.status_code == 200
    assert active_resp.json()["attempt_id"] == attempt_1_id

    retry_ans = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Das Fenster ist offen."},
        headers=headers,
    )
    assert retry_ans.status_code == 200
    assert retry_ans.json()["status"] == "active"
    assert retry_ans.json()["next_exercise"] is not None


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: int32 bounds & strict user_id isolation
# ---------------------------------------------------------------------------


async def test_out_of_range_and_non_positive_session_ids_return_404(
    sessions_client: AsyncClient,
) -> None:
    headers = build_bot_headers(USER_A_ID)
    invalid_ids = [0, -1, -999, 2_147_483_648, 999_999_999_999]

    for bad_id in invalid_ids:
        assert (
            await sessions_client.post(f"/api/sessions/{bad_id}/hint", headers=headers)
        ).status_code == 404
        assert (
            await sessions_client.post(
                f"/api/sessions/{bad_id}/answer",
                json={"user_answer": "Hallo Welt."},
                headers=headers,
            )
        ).status_code == 404
        assert (
            await sessions_client.post(f"/api/sessions/{bad_id}/abandon", headers=headers)
        ).status_code == 404


async def test_strict_user_id_isolation_between_user_a_and_user_b(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[("der Freund", "друг")],
    )
    await seed_user_with_words(
        db_session,
        telegram_id=USER_B_ID,
        words_data=[("die Freundin", "подруга")],
    )
    headers_a = build_tma_headers(USER_A_ID)
    headers_b = build_tma_headers(USER_B_ID)

    # User A starts a session
    start_a = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers_a,
    )
    assert start_a.status_code == 201
    session_a_id = start_a.json()["session_id"]
    attempt_a_id = start_a.json()["attempt_id"]
    calls_after_a_start = len(fake_llm.calls)

    # User B sees 404 on active and 404 on all operations targeting User A's session
    assert (await sessions_client.get("/api/sessions/active", headers=headers_b)).status_code == 404
    assert (
        await sessions_client.post(f"/api/sessions/{session_a_id}/hint", headers=headers_b)
    ).status_code == 404
    assert (
        await sessions_client.post(
            f"/api/sessions/{session_a_id}/answer",
            json={"user_answer": "Der Freund kommt."},
            headers=headers_b,
        )
    ).status_code == 404
    assert (
        await sessions_client.post(f"/api/sessions/{session_a_id}/abandon", headers=headers_b)
    ).status_code == 404

    # Zero LLM calls triggered by User B's unauthorized attempts
    assert len(fake_llm.calls) == calls_after_a_start

    # User A's session and attempt remain completely untouched
    active_a = await sessions_client.get("/api/sessions/active", headers=headers_a)
    assert active_a.status_code == 200
    assert active_a.json()["session_id"] == session_a_id
    assert active_a.json()["attempt_id"] == attempt_a_id
    assert active_a.json()["used_hint"] is False

    # User B can start and manage their own completely isolated session
    start_b = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers_b,
    )
    assert start_b.status_code == 201
    session_b_id = start_b.json()["session_id"]
    assert session_b_id != session_a_id

    active_b = await sessions_client.get("/api/sessions/active", headers=headers_b)
    assert active_b.status_code == 200
    assert active_b.json()["session_id"] == session_b_id

    # User A still sees only User A's session
    active_a_again = await sessions_client.get("/api/sessions/active", headers=headers_a)
    assert active_a_again.status_code == 200
    assert active_a_again.json()["session_id"] == session_a_id


# ---------------------------------------------------------------------------
# Unit & multi-connection PostgreSQL concurrency / transaction-isolation tests
# ---------------------------------------------------------------------------

_ACTIVE_REQUEST_DB: ContextVar[AsyncSession | None] = ContextVar(
    "_ACTIVE_REQUEST_DB",
    default=None,
)

USER_CONC_LOCKS_ID = 7_900_000_101
USER_CONC_ANSWER_ID = 7_900_000_102
USER_CONC_ABANDON_ID = 7_900_000_103
USER_CONC_HINT_ID = 7_900_000_104
USER_CONC_START_ID = 7_900_000_105
USER_CONC_QUOTA_START_ID = 7_900_000_106
USER_CONC_QUOTA_ANSWER_ID = 7_900_000_107
USER_CONC_PRECHECK_ID = 7_900_000_108


class HookedFakeLLMService(FakeLLMService):
    """FakeLLMService that awaits an async hook during each LLM invocation."""

    def __init__(
        self,
        *,
        on_call: Callable[[type[BaseModel], int], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__()
        self.on_call = on_call

    async def generate_structured(
        self,
        *,
        response_model: type[BaseModel],
        messages: Any = None,
        system_prompt: str | None = None,
        user_prompt: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> BaseModel:
        call_index = len(self.calls)
        if self.on_call is not None:
            await self.on_call(response_model, call_index)
        return await super().generate_structured(
            response_model=response_model,
            messages=messages,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
        )


def _create_multiconn_sessions_app(
    session_factory: async_sessionmaker[AsyncSession],
    llm_service: FakeLLMService,
    *,
    daily_llm_limit: int = 50,
    now_provider: Callable[[], datetime] | None = None,
) -> Any:
    test_app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            database_url=None,
            bot_token=TEST_BOT_TOKEN,
            internal_api_key=TEST_INTERNAL_API_KEY,
            daily_llm_limit=daily_llm_limit,
        ),
    )

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            token = _ACTIVE_REQUEST_DB.set(session)
            try:
                yield session
            except Exception:
                await session.rollback()
                raise
            finally:
                _ACTIVE_REQUEST_DB.reset(token)

    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_utc_now] = now_provider or (lambda: FIXED_NOW)
    test_app.dependency_overrides[get_llm_service] = lambda: llm_service
    return test_app


def test_apply_hint_anticheat_to_evaluation_caps_ratings_at_2() -> None:
    evaluation = ExerciseEvaluation(
        is_correct=True,
        grammar_score=100,
        corrected_answer="Der Bahnhof ist groß.",
        word_ratings=[
            WordRating(word_id=1, word_de="der Bahnhof", fsrs_rating=4, note_ua="Чудово"),
            WordRating(word_id=2, word_de="die Reise", fsrs_rating=3, note_ua="Добре"),
            WordRating(word_id=3, word_de="der Zug", fsrs_rating=2, note_ua="Нормально"),
            WordRating(word_id=4, word_de="das Ticket", fsrs_rating=1, note_ua="Повторити"),
        ],
        errors=[],
        youtube_topic="Artikel im Nominativ",
        summary_ua="Гарно.",
    )

    unchanged = apply_hint_anticheat_to_evaluation(evaluation, used_hint=False)
    assert [r.fsrs_rating for r in unchanged.word_ratings] == [4, 3, 2, 1]

    capped = apply_hint_anticheat_to_evaluation(evaluation, used_hint=True)
    assert [r.fsrs_rating for r in capped.word_ratings] == [2, 2, 2, 1]
    # Original model remains unmodified
    assert [r.fsrs_rating for r in evaluation.word_ratings] == [4, 3, 2, 1]


async def test_start_and_answer_release_db_transaction_and_row_locks_during_llm_calls(
    migrated_test_db_url: str,
) -> None:
    """Prove /start and /answer execute LLM calls with no open DB tx and no row locks."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_CONC_LOCKS_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_CONC_LOCKS_ID,
                words_data=[
                    ("der Zug", "потяг"),
                    ("die Reise", "подорож"),
                    ("das Hotel", "готель"),
                    ("der Koffer", "валіза"),
                ],
                exercises_per_set=2,
            )

        observed_calls: list[tuple[type[BaseModel], bool, bool]] = []
        active_session_id_box: dict[str, int | None] = {"session_id": None, "attempt_id": None}

        async def _verify_unlocked_during_llm(
            response_model: type[BaseModel],
            _call_index: int,
        ) -> None:
            request_db = _ACTIVE_REQUEST_DB.get()
            assert request_db is not None
            in_tx = request_db.in_transaction()
            assert in_tx is False

            # Separate PostgreSQL connection must acquire FOR UPDATE NOWAIT without LockNotAvailable
            async with session_factory() as probe_db:
                locked_user_id = (
                    await probe_db.execute(
                        select(User.telegram_id)
                        .where(User.telegram_id == USER_CONC_LOCKS_ID)
                        .with_for_update(nowait=True),
                    )
                ).scalar_one()
                assert locked_user_id == USER_CONC_LOCKS_ID

                sid = active_session_id_box["session_id"]
                aid = active_session_id_box["attempt_id"]
                if sid is not None:
                    locked_sid = (
                        await probe_db.execute(
                            select(TrainingSession.id)
                            .where(TrainingSession.id == sid)
                            .with_for_update(nowait=True),
                        )
                    ).scalar_one()
                    assert locked_sid == sid
                if aid is not None:
                    locked_aid = (
                        await probe_db.execute(
                            select(Attempt.id)
                            .where(Attempt.id == aid)
                            .with_for_update(nowait=True),
                        )
                    ).scalar_one()
                    assert locked_aid == aid

                await probe_db.rollback()

            observed_calls.append((response_model, in_tx, True))

        hooked_llm = HookedFakeLLMService(on_call=_verify_unlocked_during_llm)
        test_app = _create_multiconn_sessions_app(session_factory, hooked_llm)
        headers = build_bot_headers(USER_CONC_LOCKS_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            assert start_resp.status_code == 201
            active_session_id_box["session_id"] = start_resp.json()["session_id"]
            active_session_id_box["attempt_id"] = start_resp.json()["attempt_id"]

            # Answer #1 triggers ONLY 1 LLM call: ExerciseEvaluation (next exercise pre-generated)
            ans_1 = await client.post(
                f"/api/sessions/{active_session_id_box['session_id']}/answer",
                json={"user_answer": "Der Zug fährt pünktlich ab."},
                headers=headers,
            )
            assert ans_1.status_code == 200
            assert ans_1.json()["status"] == "active"

            # Answer #2 (last exercise) triggers 1 LLM call: ExerciseEvaluation
            active_session_id_box["attempt_id"] = ans_1.json()["next_attempt_id"]
            ans_2 = await client.post(
                f"/api/sessions/{active_session_id_box['session_id']}/answer",
                json={"user_answer": "Der Koffer ist schwer."},
                headers=headers,
            )
            assert ans_2.status_code == 200
            assert ans_2.json()["status"] == "completed"

        # 1 (/start batch gen) + 1 (/answer #1 eval) + 1 (/answer #2 eval) = 3 LLM calls verified
        assert [model for model, _, _ in observed_calls] == [
            GeneratedExerciseBatch,
            ExerciseEvaluation,
            ExerciseEvaluation,
        ]
        assert all(in_tx is False and nowait_ok is True for _, in_tx, nowait_ok in observed_calls)
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_concurrent_answer_same_attempt_returns_200_and_409_without_double_updates(
    migrated_test_db_url: str,
) -> None:
    """Two concurrent /answer calls on the same attempt -> one 200, one 409, no duplicates."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_CONC_ANSWER_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, words = await seed_user_with_words(
                setup_db,
                telegram_id=USER_CONC_ANSWER_ID,
                words_data=[
                    ("der Bahnhof", "вокзал"),
                    ("die Fahrkarte", "квиток"),
                    ("der Koffer", "валіза"),
                    ("das Hotel", "готель"),
                ],
                exercises_per_set=2,
            )
            seeded_word_ids = [w.id for w in words]

        eval_arrivals = 0
        both_in_eval = asyncio.Event()
        barrier_enabled = False

        async def _sync_answers(response_model: type[BaseModel], _call_index: int) -> None:
            nonlocal eval_arrivals
            if barrier_enabled and response_model is ExerciseEvaluation:
                eval_arrivals += 1
                if eval_arrivals == 2:
                    both_in_eval.set()
                await asyncio.wait_for(both_in_eval.wait(), timeout=5.0)

        hooked_llm = HookedFakeLLMService(on_call=_sync_answers)
        test_app = _create_multiconn_sessions_app(session_factory, hooked_llm, daily_llm_limit=20)
        headers = build_tma_headers(USER_CONC_ANSWER_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            assert start_resp.status_code == 201
            session_id = start_resp.json()["session_id"]

            barrier_enabled = True
            resp_a, resp_b = await asyncio.gather(
                client.post(
                    f"/api/sessions/{session_id}/answer",
                    json={"user_answer": "Antwort eins."},
                    headers=headers,
                ),
                client.post(
                    f"/api/sessions/{session_id}/answer",
                    json={"user_answer": "Antwort zwei."},
                    headers=headers,
                ),
            )

        assert sorted([resp_a.status_code, resp_b.status_code]) == [200, 409]

        async with session_factory() as verify_db:
            attempts = (
                (
                    await verify_db.execute(
                        select(Attempt)
                        .where(Attempt.session_id == session_id)
                        .order_by(Attempt.id.asc()),
                    )
                )
                .scalars()
                .all()
            )
            assert len(attempts) == 2
            assert attempts[0].user_answer is not None
            assert attempts[1].user_answer is None

            cards = (
                (
                    await verify_db.execute(
                        select(UserWordFSRS).where(
                            UserWordFSRS.user_id == USER_CONC_ANSWER_ID,
                            UserWordFSRS.word_id.in_(seeded_word_ids),
                        ),
                    )
                )
                .scalars()
                .all()
            )
            # Every reviewed card was updated AT MOST once (never double-reviewed)
            assert all(card.reps <= 1 for card in cards)
            assert sum(card.reps for card in cards) == len(attempts[0].word_ids)

            user_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_CONC_ANSWER_ID),
                )
            ).scalar_one()
            # 1 (/start batch) + 1 (winning pre-generated /answer) = 2; losing 409 deducted 0 quota
            assert user_row.daily_llm_calls == 2
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_abandon_during_answer_llm_causes_409_without_fsrs_or_quota_mutation(
    migrated_test_db_url: str,
) -> None:
    """Abandoning a session while /answer awaits LLM makes /answer return 409 cleanly."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_CONC_ABANDON_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, words = await seed_user_with_words(
                setup_db,
                telegram_id=USER_CONC_ABANDON_ID,
                words_data=[("der Hund", "собака"), ("die Katze", "кіт")],
                exercises_per_set=2,
            )
            seeded_word_ids = [w.id for w in words]

        entered_eval = asyncio.Event()
        release_eval = asyncio.Event()

        async def _pause_on_eval(response_model: type[BaseModel], _call_index: int) -> None:
            if response_model is ExerciseEvaluation:
                entered_eval.set()
                await asyncio.wait_for(release_eval.wait(), timeout=5.0)

        hooked_llm = HookedFakeLLMService(on_call=_pause_on_eval)
        test_app = _create_multiconn_sessions_app(session_factory, hooked_llm)
        headers = build_bot_headers(USER_CONC_ABANDON_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            assert start_resp.status_code == 201
            session_id = start_resp.json()["session_id"]

            answer_task = asyncio.create_task(
                client.post(
                    f"/api/sessions/{session_id}/answer",
                    json={"user_answer": "Der Hund läuft."},
                    headers=headers,
                ),
            )
            await asyncio.wait_for(entered_eval.wait(), timeout=5.0)

            # /abandon must NOT block on /answer and succeeds immediately
            abandon_resp = await client.post(
                f"/api/sessions/{session_id}/abandon",
                headers=headers,
            )
            assert abandon_resp.status_code == 200
            assert abandon_resp.json()["status"] == "abandoned"

            release_eval.set()
            answer_resp = await answer_task
            assert answer_resp.status_code == 409

        async with session_factory() as verify_db:
            session_row = (
                await verify_db.execute(
                    select(TrainingSession).where(TrainingSession.id == session_id),
                )
            ).scalar_one()
            assert session_row.status == "abandoned"

            attempts = (
                (
                    await verify_db.execute(
                        select(Attempt)
                        .where(Attempt.session_id == session_id)
                        .order_by(Attempt.id.asc()),
                    )
                )
                .scalars()
                .all()
            )
            assert len(attempts) == 2
            assert all(attempt.user_answer is None for attempt in attempts)

            cards = (
                (
                    await verify_db.execute(
                        select(UserWordFSRS).where(
                            UserWordFSRS.user_id == USER_CONC_ABANDON_ID,
                            UserWordFSRS.word_id.in_(seeded_word_ids),
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert all(card.reps == 0 for card in cards)

            user_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_CONC_ABANDON_ID),
                )
            ).scalar_one()
            assert user_row.daily_llm_calls == 1
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_hint_during_answer_llm_enforces_anticheat_cap_in_phase_3(
    migrated_test_db_url: str,
) -> None:
    """Concurrent /hint during /answer Phase 2 caps FSRS rating <= 2 in Phase 3."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_CONC_HINT_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, words = await seed_user_with_words(
                setup_db,
                telegram_id=USER_CONC_HINT_ID,
                words_data=[("der Tisch", "стіл"), ("der Stuhl", "стілець")],
                exercises_per_set=2,
            )
            word_1_id = words[0].id

        entered_eval = asyncio.Event()
        release_eval = asyncio.Event()

        async def _pause_on_eval(response_model: type[BaseModel], _call_index: int) -> None:
            if response_model is ExerciseEvaluation:
                entered_eval.set()
                await asyncio.wait_for(release_eval.wait(), timeout=5.0)

        hooked_llm = HookedFakeLLMService(on_call=_pause_on_eval)
        hooked_llm.custom_rating_override = 4  # LLM awards Easy (4)
        test_app = _create_multiconn_sessions_app(session_factory, hooked_llm)
        headers = build_tma_headers(USER_CONC_HINT_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            assert start_resp.status_code == 201
            session_id = start_resp.json()["session_id"]
            attempt_1_id = start_resp.json()["attempt_id"]

            # Start /answer while used_hint is still False in Phase 1
            answer_task = asyncio.create_task(
                client.post(
                    f"/api/sessions/{session_id}/answer",
                    json={"user_answer": "Der Tisch und der Stuhl sind neu."},
                    headers=headers,
                ),
            )
            await asyncio.wait_for(entered_eval.wait(), timeout=5.0)

            # Request /hint concurrently while /answer awaits LLM -> must succeed immediately!
            hint_resp = await client.post(
                f"/api/sessions/{session_id}/hint",
                headers=headers,
            )
            assert hint_resp.status_code == 200
            assert hint_resp.json()["used_hint"] is True

            release_eval.set()
            answer_resp = await answer_task
            assert answer_resp.status_code == 200
            body = answer_resp.json()
            assert body["used_hint"] is True
            assert body["evaluation"]["word_ratings"]
            assert all(item["fsrs_rating"] <= 2 for item in body["evaluation"]["word_ratings"])

        async with session_factory() as verify_db:
            attempt_row = (
                await verify_db.execute(select(Attempt).where(Attempt.id == attempt_1_id))
            ).scalar_one()
            assert attempt_row.used_hint is True
            assert isinstance(attempt_row.fsrs_ratings, list)
            assert all(item["fsrs_rating"] <= 2 for item in attempt_row.fsrs_ratings)

            card_1 = (
                await verify_db.execute(
                    select(UserWordFSRS).where(
                        UserWordFSRS.user_id == USER_CONC_HINT_ID,
                        UserWordFSRS.word_id == word_1_id,
                    ),
                )
            ).scalar_one()

            expected_hard = review_card(
                UserWordFSRS(
                    user_id=USER_CONC_HINT_ID,
                    word_id=word_1_id,
                    state=0,
                    stability=0.0,
                    difficulty=0.0,
                    due_at=FIXED_NOW,
                    reps=0,
                    lapses=0,
                    last_review=None,
                ),
                rating=2,
                used_hint=False,
                now=FIXED_NOW,
            )
            assert card_1.state == expected_hard.state
            assert card_1.stability == pytest.approx(expected_hard.stability)
            assert card_1.difficulty == pytest.approx(expected_hard.difficulty)
            assert card_1.due_at == expected_hard.due_at
            assert card_1.reps == 1
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_concurrent_start_same_user_returns_201_and_409_with_single_active_session(
    migrated_test_db_url: str,
) -> None:
    """Two concurrent /start requests for one user -> one 201, one 409, 1 active session."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_CONC_START_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_CONC_START_ID,
                words_data=[("das Buch", "книга"), ("der Stift", "ручка")],
                exercises_per_set=2,
            )

        arrivals = 0
        both_in_gen = asyncio.Event()

        async def _sync_starts(response_model: type[BaseModel], _call_index: int) -> None:
            nonlocal arrivals
            assert response_model is GeneratedExerciseBatch
            arrivals += 1
            if arrivals == 2:
                both_in_gen.set()
            await asyncio.wait_for(both_in_gen.wait(), timeout=5.0)

        hooked_llm = HookedFakeLLMService(on_call=_sync_starts)
        test_app = _create_multiconn_sessions_app(session_factory, hooked_llm)
        headers = build_bot_headers(USER_CONC_START_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            resp_1, resp_2 = await asyncio.gather(
                client.post("/api/sessions/start", json={"total_exercises": 2}, headers=headers),
                client.post("/api/sessions/start", json={"total_exercises": 2}, headers=headers),
            )

        assert sorted([resp_1.status_code, resp_2.status_code]) == [201, 409]

        async with session_factory() as verify_db:
            sessions_rows = (
                (
                    await verify_db.execute(
                        select(TrainingSession).where(
                            TrainingSession.user_id == USER_CONC_START_ID,
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert len(sessions_rows) == 1
            assert sessions_rows[0].status == "active"

            attempts_rows = (
                (
                    await verify_db.execute(
                        select(Attempt).where(Attempt.user_id == USER_CONC_START_ID),
                    )
                )
                .scalars()
                .all()
            )
            assert len(attempts_rows) == 2

            user_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_CONC_START_ID),
                )
            ).scalar_one()
            assert user_row.daily_llm_calls == 1
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_quota_exhausted_concurrently_during_phase_2_rolls_back_phase_3_with_429(
    migrated_test_db_url: str,
) -> None:
    """Concurrent quota exhaustion during Phase 2 causes Phase 3 rollback and HTTP 429."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_CONC_QUOTA_START_ID, USER_CONC_QUOTA_ANSWER_ID)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_CONC_QUOTA_START_ID,
                words_data=[("das Haus", "будинок")],
                daily_llm_calls=0,
                llm_calls_reset_date=FIXED_NOW,
            )
            _, words_ans = await seed_user_with_words(
                setup_db,
                telegram_id=USER_CONC_QUOTA_ANSWER_ID,
                words_data=[("der Garten", "сад"), ("der Baum", "дерево")],
                daily_llm_calls=0,
                llm_calls_reset_date=FIXED_NOW,
            )
            ans_word_ids = [w.id for w in words_ans]

        # Part A: /start (daily_llm_limit=1) -> quota consumed concurrently during Phase 2
        async def _exhaust_start_quota(response_model: type[BaseModel], _call_index: int) -> None:
            assert response_model is GeneratedExerciseBatch
            async with session_factory() as racer_db:
                await check_and_increment_llm_quota(
                    racer_db,
                    USER_CONC_QUOTA_START_ID,
                    daily_limit=1,
                    today=FIXED_NOW,
                )
                await racer_db.commit()

        app_start = _create_multiconn_sessions_app(
            session_factory,
            HookedFakeLLMService(on_call=_exhaust_start_quota),
            daily_llm_limit=1,
        )
        async with AsyncClient(
            transport=ASGITransport(app=app_start),
            base_url="http://testserver",
        ) as client:
            start_429 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=build_bot_headers(USER_CONC_QUOTA_START_ID),
            )
            assert start_429.status_code == 429

        async with session_factory() as verify_db:
            assert (
                await verify_db.execute(
                    select(TrainingSession).where(
                        TrainingSession.user_id == USER_CONC_QUOTA_START_ID,
                    ),
                )
            ).scalars().all() == []
            u_start = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_CONC_QUOTA_START_ID),
                )
            ).scalar_one()
            assert u_start.daily_llm_calls == 1

        # Part B: /answer (daily_llm_limit=2; /start uses 1 -> 1 left; racer takes 1 during Phase 2)
        racer_fired = False

        async def _exhaust_answer_quota(response_model: type[BaseModel], _call_index: int) -> None:
            nonlocal racer_fired
            if response_model is ExerciseEvaluation and not racer_fired:
                racer_fired = True
                async with session_factory() as racer_db:
                    await check_and_increment_llm_quota(
                        racer_db,
                        USER_CONC_QUOTA_ANSWER_ID,
                        daily_limit=2,
                        today=FIXED_NOW,
                    )
                    await racer_db.commit()

        app_answer = _create_multiconn_sessions_app(
            session_factory,
            HookedFakeLLMService(on_call=_exhaust_answer_quota),
            daily_llm_limit=2,
        )
        headers_ans = build_tma_headers(USER_CONC_QUOTA_ANSWER_ID)
        async with AsyncClient(
            transport=ASGITransport(app=app_answer),
            base_url="http://testserver",
        ) as client:
            start_ok = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers_ans,
            )
            assert start_ok.status_code == 201
            sid = start_ok.json()["session_id"]
            aid = start_ok.json()["attempt_id"]

            # Pre-generated /answer needs 1 quota slot; racer leaves 0 -> Phase 3 rollback & 429
            ans_429 = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Der Garten ist schön."},
                headers=headers_ans,
            )
            assert ans_429.status_code == 429

        async with session_factory() as verify_db:
            attempts = (
                (
                    await verify_db.execute(
                        select(Attempt).where(Attempt.session_id == sid).order_by(Attempt.id.asc()),
                    )
                )
                .scalars()
                .all()
            )
            assert len(attempts) == 2
            assert attempts[0].id == aid
            assert all(attempt.user_answer is None for attempt in attempts)

            cards = (
                (
                    await verify_db.execute(
                        select(UserWordFSRS).where(
                            UserWordFSRS.user_id == USER_CONC_QUOTA_ANSWER_ID,
                            UserWordFSRS.word_id.in_(ans_word_ids),
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert all(card.reps == 0 for card in cards)

            u_ans = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_CONC_QUOTA_ANSWER_ID),
                )
            ).scalar_one()
            # 1 (/start) + 1 (racer) = 2; Phase 3 rolled back both of its increments cleanly
            assert u_ans.daily_llm_calls == 2
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_phase_1_precheck_rejects_required_calls_2_with_1_remaining_without_llm_call(
    migrated_test_db_url: str,
) -> None:
    """When only 1 quota call remains, required_calls=2 rejects 429 in Phase 1 with 0 LLM calls."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_CONC_PRECHECK_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, words = await seed_user_with_words(
                setup_db,
                telegram_id=USER_CONC_PRECHECK_ID,
                words_data=[("das Wasser", "вода"), ("das Brot", "хліб")],
                daily_llm_calls=1,
                llm_calls_reset_date=FIXED_NOW,
            )
            seeded_word_ids = [w.id for w in words]

        fake_llm = FakeLLMService()
        test_app = _create_multiconn_sessions_app(session_factory, fake_llm, daily_llm_limit=2)
        headers = build_bot_headers(USER_CONC_PRECHECK_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            # Case A: /start with total_exercises=12 requires 2 batch calls, only 1 left -> 429
            start_429 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 12},
                headers=headers,
            )
            assert start_429.status_code == 429
            assert len(fake_llm.calls) == 0

        # Case B: legacy session (only 1 attempt in DB, total_exercises=2) needs 2 calls on /answer
        async with session_factory() as legacy_db:
            legacy_session = TrainingSession(
                user_id=USER_CONC_PRECHECK_ID,
                mode="mix",
                target_topic=None,
                total_exercises=2,
                status="active",
                created_at=FIXED_NOW,
            )
            legacy_db.add(legacy_session)
            await legacy_db.flush()
            legacy_exercise = GeneratedExercise(
                exercise_type="translation",
                level="B1",
                grammar_topic=GRAMMAR_TOPICS["B1"][0],
                target_word_ids=seeded_word_ids,
                instruction_ua="Переклади речення німецькою:",
                task_text="Я п'ю воду і їм хліб.",
                hint_ua="SECRET_LEGACY_HINT",
                reference_answer="SECRET_LEGACY_REF: Ich trinke Wasser und esse Brot.",
            )
            legacy_db.add(
                Attempt(
                    session_id=legacy_session.id,
                    user_id=USER_CONC_PRECHECK_ID,
                    word_ids=seeded_word_ids,
                    exercise_type=legacy_exercise.exercise_type,
                    level=legacy_exercise.level,
                    grammar_topic=legacy_exercise.grammar_topic,
                    question_payload=legacy_exercise.model_dump(),
                    user_answer=None,
                    used_hint=False,
                    created_at=FIXED_NOW,
                ),
            )
            await legacy_db.commit()
            legacy_sid = legacy_session.id

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            ans_429 = await client.post(
                f"/api/sessions/{legacy_sid}/answer",
                json={"user_answer": "Ich trinke Wasser."},
                headers=headers,
            )
            assert ans_429.status_code == 429
            assert len(fake_llm.calls) == 0

        async with session_factory() as verify_db:
            u_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_CONC_PRECHECK_ID),
                )
            ).scalar_one()
            assert u_row.daily_llm_calls == 1
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: #42 batch planning, chunking, mismatch, legacy, radar
# ---------------------------------------------------------------------------


async def test_plan_session_exercises_small_dictionary_cycling_and_no_duplicates(
    db_session: AsyncSession,
) -> None:
    """Verify slot planning cycles cleanly on 1, 2, and 4 words with zero duplicates per slot."""
    assert EXERCISE_GENERATION_BATCH_SIZE == 10

    # Empty dictionary -> []
    await seed_user_with_words(db_session, telegram_id=7_400_000_000, words_data=[])
    empty_plans = await plan_session_exercises(
        db_session,
        7_400_000_000,
        total_exercises=5,
        level="A1",
        mode="mix",
        target_topic=None,
        now=FIXED_NOW,
    )
    assert empty_plans == []

    # 1-word dictionary -> every slot gets [w1]
    _, words_1 = await seed_user_with_words(
        db_session,
        telegram_id=7_400_000_001,
        words_data=[("der Apfel", "яблуко")],
    )
    plans_1 = await plan_session_exercises(
        db_session,
        7_400_000_001,
        total_exercises=5,
        level="A1",
        mode="mix",
        target_topic=None,
        now=FIXED_NOW,
    )
    assert len(plans_1) == 5
    for idx, plan in enumerate(plans_1):
        assert plan.slot_index == idx
        assert [w.word_id for w in plan.selected_words] == [words_1[0].id]

    # 2-word dictionary -> every slot gets [w1, w2] with zero duplicate word_id inside any slot
    _, words_2 = await seed_user_with_words(
        db_session,
        telegram_id=7_400_000_002,
        words_data=[("der Hund", "собака"), ("die Katze", "кіт")],
    )
    plans_2 = await plan_session_exercises(
        db_session,
        7_400_000_002,
        total_exercises=5,
        level="A2",
        mode="mix",
        target_topic=None,
        now=FIXED_NOW,
    )
    assert len(plans_2) == 5
    expected_2_ids = [w.id for w in words_2]
    for plan in plans_2:
        slot_ids = [w.word_id for w in plan.selected_words]
        assert slot_ids == expected_2_ids
        assert len(set(slot_ids)) == len(slot_ids)

    # 4-word dictionary -> non-overlapping passes [w1,w2,w3], [w4], then cycles cleanly
    _, words_4 = await seed_user_with_words(
        db_session,
        telegram_id=7_400_000_004,
        words_data=[
            ("das Haus", "дім"),
            ("der Baum", "дерево"),
            ("das Buch", "книга"),
            ("der Stuhl", "стілець"),
        ],
    )
    plans_4 = await plan_session_exercises(
        db_session,
        7_400_000_004,
        total_exercises=5,
        level="B1",
        mode="mix",
        target_topic=None,
        now=FIXED_NOW,
    )
    assert len(plans_4) == 5
    ids_4 = [w.id for w in words_4]
    assert [[w.word_id for w in p.selected_words] for p in plans_4] == [
        ids_4[:3],
        ids_4[3:4],
        ids_4[:3],
        ids_4[3:4],
        ids_4[:3],
    ]
    # Types alternate without consecutive repeats
    for prev_plan, curr_plan in zip(plans_4, plans_4[1:], strict=False):
        assert prev_plan.exercise_type != curr_plan.exercise_type


async def test_batch_chunking_12_exercises_calls_llm_twice_quota_429_and_chunk2_failure(
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    """total_exercises=12 splits into 2 chunks (10 + 2), checks quota=2, rolls back chunk 2."""
    vocab_15 = [(f"das Wort{i}", f"слово {i}") for i in range(1, 16)]
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=vocab_15,
        level="B1",
        daily_llm_calls=1,
        llm_calls_reset_date=FIXED_NOW,
    )
    headers = build_bot_headers(USER_A_ID)

    # 1. With daily_llm_limit=2 and 1 used (1 remaining), total_exercises=12 needs 2 -> 429
    strict_app = _create_sessions_test_app(db_session, fake_llm, daily_llm_limit=2)
    async with AsyncClient(
        transport=ASGITransport(app=strict_app),
        base_url="http://testserver",
    ) as client:
        resp_429 = await client.post(
            "/api/sessions/start",
            json={"total_exercises": 12},
            headers=headers,
        )
        assert resp_429.status_code == 429
        assert len(fake_llm.calls) == 0

    # 2. Chunk #2 failure (chunk #1 ok, chunk #2 LLMUnavailableError) -> 503, 0 mutations
    user = (
        await db_session.execute(select(User).where(User.telegram_id == USER_A_ID))
    ).scalar_one()
    user.daily_llm_calls = 0
    await db_session.commit()

    chunk2_fail_llm = FakeLLMService()
    original_build_batch = chunk2_fail_llm._build_generated_batch
    chunk_calls_seen = 0

    def _fail_on_second_chunk(prompt_text: str) -> GeneratedExerciseBatch:
        nonlocal chunk_calls_seen
        chunk_calls_seen += 1
        if chunk_calls_seen == 2:
            raise LLMUnavailableError("Chunk 2 timeout")
        return original_build_batch(prompt_text)

    chunk2_fail_llm._build_generated_batch = _fail_on_second_chunk  # type: ignore[method-assign]

    app_chunk2_fail = _create_sessions_test_app(db_session, chunk2_fail_llm, daily_llm_limit=10)
    async with AsyncClient(
        transport=ASGITransport(app=app_chunk2_fail),
        base_url="http://testserver",
    ) as client:
        resp_503 = await client.post(
            "/api/sessions/start",
            json={"total_exercises": 12},
            headers=headers,
        )
        assert resp_503.status_code == 503
        assert len(chunk2_fail_llm.calls) == 2

    assert (
        await db_session.execute(
            select(TrainingSession).where(TrainingSession.user_id == USER_A_ID),
        )
    ).scalars().all() == []
    assert (
        await db_session.execute(select(Attempt).where(Attempt.user_id == USER_A_ID))
    ).scalars().all() == []
    refreshed_user = (
        await db_session.execute(
            select(User)
            .where(User.telegram_id == USER_A_ID)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert refreshed_user.daily_llm_calls == 0

    # 3. Happy path: total_exercises=12 -> 2 batch calls (10 + 2), 12 attempts in order, quota=2
    ok_llm = FakeLLMService()
    app_ok = _create_sessions_test_app(db_session, ok_llm, daily_llm_limit=10)
    async with AsyncClient(
        transport=ASGITransport(app=app_ok),
        base_url="http://testserver",
    ) as client:
        resp_ok = await client.post(
            "/api/sessions/start",
            json={"total_exercises": 12},
            headers=headers,
        )
        assert resp_ok.status_code == 201
        body = resp_ok.json()
        session_id = body["session_id"]
        assert body["total_exercises"] == 12

    assert len(ok_llm.calls) == 2
    assert [c.response_model for c in ok_llm.calls] == [
        GeneratedExerciseBatch,
        GeneratedExerciseBatch,
    ]
    assert "- total_exercises: 10" in (ok_llm.calls[0].user_prompt or "")
    assert "- total_exercises: 2" in (ok_llm.calls[1].user_prompt or "")

    attempts = (
        (
            await db_session.execute(
                select(Attempt).where(Attempt.session_id == session_id).order_by(Attempt.id.asc()),
            )
        )
        .scalars()
        .all()
    )
    assert len(attempts) == 12
    assert attempts[0].id == body["attempt_id"]
    assert all(attempt.user_answer is None for attempt in attempts)
    assert all(attempt.used_hint is False for attempt in attempts)
    # Types strictly alternate without consecutive repeats across chunk boundary (slot 10 -> 11)
    for prev_a, curr_a in zip(attempts, attempts[1:], strict=False):
        assert prev_a.exercise_type != curr_a.exercise_type

    final_user = (
        await db_session.execute(
            select(User)
            .where(User.telegram_id == USER_A_ID)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert final_user.daily_llm_calls == 2


async def test_batch_mismatch_count_and_type_returns_502_and_reconciles_word_ids(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    """Count or exercise_type mismatch returns 502 with 0 DB/quota mutations; word IDs reconcile."""
    _, words = await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[
            ("der Zug", "потяг"),
            ("die Zeit", "час"),
            ("das Buch", "книга"),
            ("der Tisch", "стіл"),
        ],
    )
    owned_ids = {w.id for w in words}
    headers = build_tma_headers(USER_A_ID)

    # 1. Fewer exercises than requested (4 instead of 5) -> 502, no DB or quota mutations
    fake_llm.batch_drop_last = True
    resp_short = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 5},
        headers=headers,
    )
    assert resp_short.status_code == 502
    fake_llm.batch_drop_last = False

    # 2. More exercises than requested (6 instead of 5) -> 502, no DB or quota mutations
    fake_llm.batch_duplicate_last = True
    resp_long = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 5},
        headers=headers,
    )
    assert resp_long.status_code == 502
    fake_llm.batch_duplicate_last = False

    # 3. Wrong exercise_type at slot 2 (index 1 expects fill_blank, LLM returns translation) -> 502
    fake_llm.batch_type_override_at = {1: "translation"}
    resp_type = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 5},
        headers=headers,
    )
    assert resp_type.status_code == 502
    fake_llm.batch_type_override_at = {}

    # Verify zero sessions, zero attempts, and zero quota deducted after all 3 failed attempts
    assert (
        await db_session.execute(
            select(TrainingSession).where(TrainingSession.user_id == USER_A_ID),
        )
    ).scalars().all() == []
    assert (
        await db_session.execute(select(Attempt).where(Attempt.user_id == USER_A_ID))
    ).scalars().all() == []
    user_row = (
        await db_session.execute(
            select(User)
            .where(User.telegram_id == USER_A_ID)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert user_row.daily_llm_calls == 0

    # 4. Hallucinated target_word_ids in batch response are reconciled strictly to each slot's words
    fake_llm.batch_hallucinate_word_ids = [888_888, 999_999]
    resp_ok = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers,
    )
    assert resp_ok.status_code == 201
    fake_llm.batch_hallucinate_word_ids = None

    attempts = (
        (
            await db_session.execute(
                select(Attempt)
                .where(Attempt.session_id == resp_ok.json()["session_id"])
                .order_by(Attempt.id.asc()),
            )
        )
        .scalars()
        .all()
    )
    assert len(attempts) == 2
    for attempt in attempts:
        assert attempt.word_ids
        assert set(attempt.word_ids).issubset(owned_ids)
        assert attempt.question_payload["target_word_ids"] == attempt.word_ids


async def test_legacy_session_fallback_generates_next_exercise_and_rolls_back_on_error(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    """Legacy sessions without pre-generated next attempts seamlessly fall back to 2 LLM calls."""
    _, words = await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[
            ("der Zug", "потяг"),
            ("die Reise", "подорож"),
            ("der Koffer", "валіза"),
            ("das Hotel", "готель"),
        ],
        level="B1",
    )
    headers = build_bot_headers(USER_A_ID)

    # Seed an active legacy session with total_exercises=3 and ONLY 1 pre-existing attempt
    legacy_session = TrainingSession(
        user_id=USER_A_ID,
        mode="mix",
        target_topic=None,
        total_exercises=3,
        status="active",
        created_at=FIXED_NOW,
    )
    db_session.add(legacy_session)
    await db_session.flush()

    initial_word_ids = [words[0].id, words[1].id, words[2].id]
    first_ex = GeneratedExercise(
        exercise_type="translation",
        level="B1",
        grammar_topic=GRAMMAR_TOPICS["B1"][0],
        target_word_ids=initial_word_ids,
        instruction_ua="Переклади речення німецькою:",
        task_text="Потяг прибуває вчасно.",
        hint_ua="SECRET_LEGACY_HINT_1",
        reference_answer="SECRET_LEGACY_REF_1: Der Zug kommt pünktlich an.",
    )
    first_attempt = Attempt(
        session_id=legacy_session.id,
        user_id=USER_A_ID,
        word_ids=initial_word_ids,
        exercise_type=first_ex.exercise_type,
        level=first_ex.level,
        grammar_topic=first_ex.grammar_topic,
        question_payload=first_ex.model_dump(),
        user_answer=None,
        used_hint=False,
        created_at=FIXED_NOW,
    )
    db_session.add(first_attempt)
    await db_session.commit()
    sid = legacy_session.id

    # 1. Legacy next-exercise generation failure -> 503 and 502 roll back cleanly (0 mutations)
    fake_llm.generation_errors.append(LLMUnavailableError("Legacy next gen 503"))
    resp_503 = await sessions_client.post(
        f"/api/sessions/{sid}/answer",
        json={"user_answer": "Der Zug kommt pünktlich an."},
        headers=headers,
    )
    assert resp_503.status_code == 503

    fake_llm.generation_errors.append(LLMInvalidResponseError("Legacy next gen 502"))
    resp_502 = await sessions_client.post(
        f"/api/sessions/{sid}/answer",
        json={"user_answer": "Der Zug kommt pünktlich an."},
        headers=headers,
    )
    assert resp_502.status_code == 502

    refreshed_first = (
        await db_session.execute(
            select(Attempt)
            .where(Attempt.id == first_attempt.id)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert refreshed_first.user_answer is None
    user_after_errors = (
        await db_session.execute(
            select(User)
            .where(User.telegram_id == USER_A_ID)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert user_after_errors.daily_llm_calls == 0

    # 2. Answer #1 on legacy session -> 2 LLM calls (eval + GeneratedExercise), quota +2
    calls_before = len(fake_llm.calls)
    ans_1 = await sessions_client.post(
        f"/api/sessions/{sid}/answer",
        json={"user_answer": "Der Zug kommt pünktlich an."},
        headers=headers,
    )
    assert ans_1.status_code == 200
    ans_1_body = ans_1.json()
    assert ans_1_body["status"] == "active"
    assert ans_1_body["next_attempt_id"] is not None
    assert ans_1_body["next_exercise"] is not None
    assert "reference_answer" not in ans_1_body["next_exercise"]
    assert "hint_ua" not in ans_1_body["next_exercise"]
    assert [c.response_model for c in fake_llm.calls[calls_before:]] == [
        ExerciseEvaluation,
        GeneratedExercise,
    ]

    # 3. Answer #2 on legacy session -> 2 LLM calls (eval + GeneratedExercise), quota +2
    calls_before_2 = len(fake_llm.calls)
    ans_2 = await sessions_client.post(
        f"/api/sessions/{sid}/answer",
        json={"user_answer": "Das Hotel ist groß."},
        headers=headers,
    )
    assert ans_2.status_code == 200
    assert ans_2.json()["status"] == "active"
    assert [c.response_model for c in fake_llm.calls[calls_before_2:]] == [
        ExerciseEvaluation,
        GeneratedExercise,
    ]

    # 4. Answer #3 (final) -> 1 LLM call (eval only), quota +1, session completed
    calls_before_3 = len(fake_llm.calls)
    ans_3 = await sessions_client.post(
        f"/api/sessions/{sid}/answer",
        json={"user_answer": "Der Koffer ist leicht."},
        headers=headers,
    )
    assert ans_3.status_code == 200
    assert ans_3.json()["status"] == "completed"
    assert ans_3.json()["summary"]["total_exercises"] == 3
    assert [c.response_model for c in fake_llm.calls[calls_before_3:]] == [ExerciseEvaluation]

    final_user = (
        await db_session.execute(
            select(User)
            .where(User.telegram_id == USER_A_ID)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert final_user.daily_llm_calls == 5


async def test_pregenerated_unfinished_attempts_do_not_skew_radar_stats_or_abandon_count(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    """Pre-generated attempts with user_answer=NULL never pollute radar stats or abandon counts."""
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[
            ("der Zug", "потяг"),
            ("die Zeit", "час"),
            ("das Buch", "книга"),
            ("der Tisch", "стіл"),
            ("die Lampe", "лампа"),
            ("der Stuhl", "стілець"),
        ],
        level="B1",
    )
    headers = build_tma_headers(USER_A_ID)

    # 1. Start 5-exercise session (creates 5 pre-generated attempts with user_answer=NULL)
    start_resp = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 5},
        headers=headers,
    )
    assert start_resp.status_code == 201
    session_id = start_resp.json()["session_id"]

    # Radar while active with 0 answered must remain strictly 0 with empty weak_topics
    radar_before_answers = await sessions_client.get("/api/stats/radar", headers=headers)
    assert radar_before_answers.status_code == 200
    axes_before = {a["axis"]: a["score"] for a in radar_before_answers.json()["axes"]}
    assert axes_before == {
        "vocab": 0,
        "grammar": 0,
        "consistency": 0,
        "writing": 0,
        "listening": 0,
    }
    assert radar_before_answers.json()["weak_topics"] == []

    # 2. Answer 2 of 5 exercises (1 perfect, 1 weak) while 3 remain pre-generated & unanswered
    fake_llm.evaluation_script = [
        {"is_correct": True, "grammar_score": 100, "fsrs_rating": 4},
        {"is_correct": False, "grammar_score": 50, "fsrs_rating": 2},
    ]
    for step in range(1, 3):
        ans_resp = await sessions_client.post(
            f"/api/sessions/{session_id}/answer",
            json={"user_answer": f"Antwort {step}."},
            headers=headers,
        )
        assert ans_resp.status_code == 200

    radar_mid_session = await sessions_client.get("/api/stats/radar", headers=headers)
    assert radar_mid_session.status_code == 200
    mid_data = radar_mid_session.json()
    assert len(mid_data["weak_topics"]) == 1
    assert mid_data["weak_topics"][0]["attempts_count"] == 1
    assert mid_data["weak_topics"][0]["avg_grammar_score"] == pytest.approx(50.0)

    # 3. Abandon mid-session -> completed_exercises MUST be 2 (not 5)
    abandon_resp = await sessions_client.post(
        f"/api/sessions/{session_id}/abandon",
        headers=headers,
    )
    assert abandon_resp.status_code == 200
    assert abandon_resp.json() == {
        "session_id": session_id,
        "status": "abandoned",
        "completed_exercises": 2,
        "total_exercises": 5,
    }

    # 4. Radar after abandon is identical to mid-session snapshot (3 NULL attempts ignored)
    radar_after_abandon = await sessions_client.get("/api/stats/radar", headers=headers)
    assert radar_after_abandon.status_code == 200
    assert radar_after_abandon.json() == mid_data


async def test_hint_on_pregenerated_session_marks_only_current_attempt(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    """POST /hint marks only the first unfinished pre-generated attempt, never later slots."""
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[
            ("der Zug", "потяг"),
            ("die Zeit", "час"),
            ("das Buch", "книга"),
            ("der Tisch", "стіл"),
        ],
    )
    headers = build_bot_headers(USER_A_ID)
    fake_llm.custom_rating_override = 4

    start_resp = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 3},
        headers=headers,
    )
    assert start_resp.status_code == 201
    session_id = start_resp.json()["session_id"]

    attempts = (
        (
            await db_session.execute(
                select(Attempt).where(Attempt.session_id == session_id).order_by(Attempt.id.asc()),
            )
        )
        .scalars()
        .all()
    )
    assert len(attempts) == 3
    attempt_ids = [a.id for a in attempts]
    assert start_resp.json()["attempt_id"] == attempt_ids[0]

    # Request hint -> only attempt #1 gets used_hint=True
    hint_resp = await sessions_client.post(f"/api/sessions/{session_id}/hint", headers=headers)
    assert hint_resp.status_code == 200
    assert hint_resp.json()["used_hint"] is True
    assert "SECRET_HINT_UA_1" in hint_resp.json()["hint_ua"]

    refreshed_attempts = (
        (
            await db_session.execute(
                select(Attempt)
                .where(Attempt.session_id == session_id)
                .order_by(Attempt.id.asc())
                .execution_options(populate_existing=True),
            )
        )
        .scalars()
        .all()
    )
    assert [a.used_hint for a in refreshed_attempts] == [True, False, False]

    # Answer #1 -> capped at <= 2, advances directly to pre-generated attempt #2
    ans_1 = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Antwort eins."},
        headers=headers,
    )
    assert ans_1.status_code == 200
    assert ans_1.json()["used_hint"] is True
    assert ans_1.json()["next_attempt_id"] == attempt_ids[1]
    assert all(r["fsrs_rating"] <= 2 for r in ans_1.json()["evaluation"]["word_ratings"])

    # /active now points to attempt #2 with used_hint=False and no hint_ua
    active_2 = await sessions_client.get("/api/sessions/active", headers=headers)
    assert active_2.status_code == 200
    assert active_2.json()["attempt_id"] == attempt_ids[1]
    assert active_2.json()["used_hint"] is False
    assert "hint_ua" not in active_2.json()

    # Answer #2 without hint -> full Easy (4), advances to pre-generated attempt #3
    ans_2 = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Antwort zwei."},
        headers=headers,
    )
    assert ans_2.status_code == 200
    assert ans_2.json()["used_hint"] is False
    assert ans_2.json()["next_attempt_id"] == attempt_ids[2]
    assert all(r["fsrs_rating"] == 4 for r in ans_2.json()["evaluation"]["word_ratings"])


async def test_session_answer_writes_review_log_with_source_session_and_hint_anticheat(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[
            ("der Bahnhof", "вокзал"),
            ("die Fahrkarte", "квиток"),
            ("der Koffer", "валіза"),
        ],
    )
    headers = build_bot_headers(USER_A_ID)

    start_resp = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers,
    )
    assert start_resp.status_code == 201
    session_id = start_resp.json()["session_id"]

    # Exercise 1: request hint, LLM returns raw rating 4 -> review_log records capped rating 2
    fake_llm.custom_rating_override = 4
    hint_resp = await sessions_client.post(f"/api/sessions/{session_id}/hint", headers=headers)
    assert hint_resp.status_code == 200

    ans_1 = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Ich bin am Bahnhof."},
        headers=headers,
    )
    assert ans_1.status_code == 200
    rated_words_1 = [item["word_id"] for item in ans_1.json()["evaluation"]["word_ratings"]]
    assert len(rated_words_1) >= 1

    # Exercise 2: no hint, LLM returns raw rating 4 -> review_log records full rating 4
    ans_2 = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Die Fahrkarte ist im Koffer."},
        headers=headers,
    )
    assert ans_2.status_code == 200
    assert ans_2.json()["status"] == "completed"
    rated_words_2 = [item["word_id"] for item in ans_2.json()["evaluation"]["word_ratings"]]
    assert len(rated_words_2) >= 1

    logs = (
        (
            await db_session.execute(
                select(ReviewLog)
                .where(ReviewLog.user_id == USER_A_ID)
                .order_by(ReviewLog.id.asc()),
            )
        )
        .scalars()
        .all()
    )
    assert len(logs) == len(rated_words_1) + len(rated_words_2)

    first_batch_logs = logs[: len(rated_words_1)]
    second_batch_logs = logs[len(rated_words_1) :]

    for log, expected_wid in zip(first_batch_logs, rated_words_1, strict=True):
        assert log.word_id == expected_wid
        assert log.rating == 2  # anti-cheat capped 4 -> 2
        assert log.source == "session"
        assert log.state_before == 0
        assert log.state_after in (1, 2)
        assert log.reviewed_at == FIXED_NOW

    for log, expected_wid in zip(second_batch_logs, rated_words_2, strict=True):
        assert log.word_id == expected_wid
        assert log.rating == 4
        assert log.source == "session"
        assert log.state_after in (1, 2)
        assert log.reviewed_at == FIXED_NOW


async def test_session_answer_409_429_and_phase3_exception_leave_zero_orphan_review_logs(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[
            ("das Flugzeug", "літак"),
            ("der Flughafen", "аеропорт"),
        ],
    )
    headers = build_bot_headers(USER_A_ID)

    # 1. Start a 1-exercise session, then abandon it -> POST /answer returns 409 and 0 logs
    start_abandoned = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 1},
        headers=headers,
    )
    assert start_abandoned.status_code == 201
    abandoned_id = start_abandoned.json()["session_id"]

    abandon_resp = await sessions_client.post(
        f"/api/sessions/{abandoned_id}/abandon",
        headers=headers,
    )
    assert abandon_resp.status_code == 200

    resp_409 = await sessions_client.post(
        f"/api/sessions/{abandoned_id}/answer",
        json={"user_answer": "Zu spät."},
        headers=headers,
    )
    assert resp_409.status_code == 409
    assert (await db_session.execute(select(ReviewLog))).scalars().all() == []

    # 2. Start a fresh 1-exercise session, exhaust daily LLM quota -> 429 and 0 logs
    start_quota = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 1},
        headers=headers,
    )
    assert start_quota.status_code == 201
    session_id = start_quota.json()["session_id"]

    user_row = await db_session.get(User, USER_A_ID)
    assert user_row is not None
    user_row.daily_llm_calls = 50
    user_row.llm_calls_reset_date = FIXED_NOW.date()
    await db_session.commit()

    resp_429 = await sessions_client.post(
        f"/api/sessions/{session_id}/answer",
        json={"user_answer": "Das Flugzeug landet."},
        headers=headers,
    )
    assert resp_429.status_code == 429
    assert (await db_session.execute(select(ReviewLog))).scalars().all() == []

    # Restore quota for Phase 3 rollback test
    user_row = await db_session.get(User, USER_A_ID)
    assert user_row is not None
    user_row.daily_llm_calls = 0
    await db_session.commit()

    # 3. Force an unexpected exception in Phase 3 AFTER apply_word_ratings(...) -> full rollback
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated Phase 3 failure after apply_word_ratings")

    monkeypatch.setattr("app.api.sessions.build_session_summary", _boom)

    with pytest.raises(RuntimeError, match="simulated Phase 3 failure"):
        await sessions_client.post(
            f"/api/sessions/{session_id}/answer",
            json={"user_answer": "Das Flugzeug landet am Flughafen."},
            headers=headers,
        )

    db_session.expire_all()
    assert (await db_session.execute(select(ReviewLog))).scalars().all() == []

    cards = (
        (
            await db_session.execute(
                select(UserWordFSRS).where(UserWordFSRS.user_id == USER_A_ID),
            )
        )
        .scalars()
        .all()
    )
    assert all(card.reps == 0 and card.last_review is None for card in cards)
