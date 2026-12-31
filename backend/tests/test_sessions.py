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

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from app.api.deps import get_session_prefetcher, get_utc_now
from app.api.sessions import get_llm_service
from app.config import Settings, get_settings
from app.core.auth import TELEGRAM_WEBAPP_HMAC_KEY
from app.core.fsrs_engine import review_card
from app.core.llm_service import (
    LLMConfigurationError,
    LLMInvalidResponseError,
    LLMService,
    LLMUnavailableError,
    LLMUsageRecord,
)
from app.core.prompts import GRAMMAR_TOPICS
from app.core.rate_limit import DailyLLMLimitExceededError, check_and_increment_llm_quota
from app.core.session_prefetch import SessionPrefetcher
from app.core.sessions_service import (
    EXERCISE_GENERATION_BATCH_SIZE,
    apply_hint_anticheat_to_evaluation,
    build_session_summary,
    choose_grammar_topic,
    choose_next_exercise_type,
    generate_exercises_batch_for_session,
    plan_session_exercises,
)
from app.db.base import create_async_db_engine, create_session_factory, dispose_engine, get_db
from app.db.llm_usage import record_llm_usage
from app.db.models import (
    Attempt,
    Deck,
    LLMUsageLog,
    ReviewLog,
    TrainingSession,
    User,
    UserWordFSRS,
    Word,
)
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
    call_type: str | None = None
    user_id: int | None = None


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
        call_type: str | None = None,
        user_id: int | None = None,
    ) -> BaseModel:
        del messages, temperature, max_tokens
        self.calls.append(
            RecordedLLMCall(
                response_model=response_model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                call_type=call_type,
                user_id=user_id,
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


class _NoOpSessionPrefetcher(SessionPrefetcher):
    """Test double for single-connection rolled-back ``db_session`` tests."""

    async def _prefetch_next_exercise(
        self,
        *,
        session_id: int,
        user_id: int,
        llm_service: LLMService | None,
        settings: Settings,
        now: datetime,
    ) -> None:
        del session_id, user_id, llm_service, settings, now
        return None


def _create_sessions_test_app(
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
    *,
    daily_llm_limit: int = 50,
    now_provider: Callable[[], datetime] | None = None,
    prefetcher: SessionPrefetcher | None = None,
) -> Any:
    resolved_prefetcher = prefetcher if prefetcher is not None else _NoOpSessionPrefetcher()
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
    test_app.state.session_prefetcher = resolved_prefetcher

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_utc_now] = now_provider or (lambda: FIXED_NOW)
    test_app.dependency_overrides[get_llm_service] = lambda: fake_llm
    test_app.dependency_overrides[get_session_prefetcher] = lambda: resolved_prefetcher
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
    prefetcher = _NoOpSessionPrefetcher()
    test_app = _create_sessions_test_app(db_session, fake_llm, prefetcher=prefetcher)
    transport = ASGITransport(app=test_app)
    try:
        async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
            yield async_client
    finally:
        await prefetcher.shutdown()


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
    valid_answer = SessionAnswerRequest(user_answer="  Ich komme mit. ")
    assert valid_answer.user_answer == "Ich komme mit."
    assert valid_answer.attempt_id is None

    assert SessionAnswerRequest(user_answer="Ja.", attempt_id=None).attempt_id is None
    assert SessionAnswerRequest(user_answer="Ja.", attempt_id=1).attempt_id == 1
    assert (
        SessionAnswerRequest(user_answer="Ja.", attempt_id=2_147_483_647).attempt_id
        == 2_147_483_647
    )

    for invalid_attempt_id in (0, -1, 2_147_483_648, True, False, 1.0, 1.5, "1"):
        with pytest.raises(ValidationError):
            SessionAnswerRequest(
                user_answer="Ja.",
                attempt_id=invalid_attempt_id,  # type: ignore[arg-type]
            )
    with pytest.raises(ValidationError):
        SessionAnswerRequest(
            user_answer="Ja.",
            attempt_id=1,
            unexpected="boom",  # type: ignore[call-arg]
        )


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
    migrated_test_db_url: str,
    fake_llm: FakeLLMService,
) -> None:
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    lifecycle_user_id = 7_310_000_001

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
    fake_llm.evaluation_script = [
        {"is_correct": True, "grammar_score": 100, "fsrs_rating": 4},
        {"is_correct": False, "grammar_score": 50, "fsrs_rating": 2},
        {"is_correct": True, "grammar_score": 90, "fsrs_rating": 3},
        {"is_correct": False, "grammar_score": 60, "fsrs_rating": 2},
        {"is_correct": True, "grammar_score": 85, "fsrs_rating": 4},
    ]

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id == lifecycle_user_id))
            await setup_db.commit()
            _, seeded_words = await seed_user_with_words(
                setup_db,
                telegram_id=lifecycle_user_id,
                words_data=vocab,
                level="B1",
                exercises_per_set=5,
            )
            seeded_word_ids = {w.id for w in seeded_words}

        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            prefetcher=prefetcher,
        )
        headers = build_tma_headers(lifecycle_user_id)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            # 1. Fast /start synchronously generates ONLY Exercise #1 & schedules prefetch #2
            start_resp = await client.post("/api/sessions/start", json={}, headers=headers)
            assert start_resp.status_code == 201
            start_body = start_resp.json()
            session_id = start_body["session_id"]

            # Secrets must never leak in start response
            assert "reference_answer" not in start_body["exercise"]
            assert "hint_ua" not in start_body["exercise"]
            assert "hint_ua" not in start_body
            assert "SECRET_REF_" not in start_resp.text
            assert "SECRET_HINT_UA_" not in start_resp.text

            # Wait for background lookahead prefetch #2 to persist Attempt #2
            await prefetcher.wait_for(session_id, timeout=5.0)

            async with session_factory() as check_db:
                seeded_attempts_db = (
                    (
                        await check_db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == session_id)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(seeded_attempts_db) == 2
            assert seeded_attempts_db[0].id == start_body["attempt_id"]
            for attempt_row in seeded_attempts_db:
                assert "reference_answer" in attempt_row.question_payload
                assert "hint_ua" in attempt_row.question_payload
                assert attempt_row.user_answer is None
                assert attempt_row.used_hint is False

            exercise_types: list[str] = [start_body["exercise"]["exercise_type"]]
            exercise_topics: list[str] = [start_body["exercise"]["grammar_topic"]]
            word_batches: list[list[int]] = [list(start_body["exercise"]["target_word_ids"])]

            # 2. Answer all 5 exercises, letting lookahead prefetch prepare the next exercise
            last_answer_data: dict[str, Any] = {}
            for step in range(1, 6):
                ans_resp = await client.post(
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
                    if step + 1 < 5:
                        await prefetcher.wait_for(session_id, timeout=5.0)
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
            assert first_four_union == seeded_word_ids
            assert len(word_batches[4]) == 3  # Fallback reused full dictionary

            # Verify summary accuracy
            summary = last_answer_data["summary"]
            assert summary["total_exercises"] == 5
            assert summary["correct_count"] == 3
            assert summary["avg_grammar_score"] == 77.0  # (100+50+90+60+85)/5 = 77.0
            # Step 2 (score 50) was worse than step 4 (score 60)
            assert summary["weak_topics"] == [exercise_topics[1], exercise_topics[3]]

            # Exact LLM call count: 5 single-exercise generations + 5 evaluations = 10 (0 batch)
            assert len(fake_llm.calls) == 10
            assert sum(1 for c in fake_llm.calls if c.response_model is GeneratedExercise) == 5
            assert sum(1 for c in fake_llm.calls if c.response_model is ExerciseEvaluation) == 5
            assert sum(1 for c in fake_llm.calls if c.response_model is GeneratedExerciseBatch) == 0

            async with session_factory() as check_db:
                user_after_set = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == lifecycle_user_id),
                    )
                ).scalar_one()
                assert user_after_set.daily_llm_calls == 10

                fsrs_rows = (
                    (
                        await check_db.execute(
                            select(UserWordFSRS).where(UserWordFSRS.user_id == lifecycle_user_id),
                        )
                    )
                    .scalars()
                    .all()
                )
            assert all(card.reps >= 1 for card in fsrs_rows)
            assert all(card.last_review == FIXED_NOW for card in fsrs_rows)

            # Active session is now gone (404)
            active_after = await client.get("/api/sessions/active", headers=headers)
            assert active_after.status_code == 404

            # User can immediately start a brand-new session after completing the previous one
            restart_resp = await client.post(
                "/api/sessions/start",
                json={"mode": "topic", "target_topic": "Nebensätze mit weil", "total_exercises": 1},
                headers=headers,
            )
            assert restart_resp.status_code == 201
            assert restart_resp.json()["mode"] == "topic"
            assert restart_resp.json()["target_topic"] == "Nebensätze mit weil"
            assert restart_resp.json()["exercise"]["grammar_topic"] == "Nebensätze mit weil"
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id == lifecycle_user_id))
            await cleanup_db.commit()
        await engine.dispose()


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

    # 2. Now allow daily_llm_limit = 3 starting from 0 calls (no-op prefetcher -> fallback path):
    # start takes 1 call (1/3); answer #1 uses 2 calls (eval + fallback gen #2 -> 3/3);
    # answer #2 needs 1 call -> 429 rollback without losing progress!
    user = (
        await db_session.execute(select(User).where(User.telegram_id == USER_A_ID))
    ).scalar_one()
    user.daily_llm_calls = 0
    await db_session.commit()

    prefetcher_3 = _NoOpSessionPrefetcher()
    test_app_limit_3 = _create_sessions_test_app(
        db_session,
        fake_llm,
        daily_llm_limit=3,
        prefetcher=prefetcher_3,
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=test_app_limit_3),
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

            # Fallback answer #1 uses 2 LLM calls (eval + gen #2) -> succeeds (3/3)
            resp_ans_1 = await client.post(
                f"/api/sessions/{session_id}/answer",
                json={"user_answer": "Der Tisch ist neu."},
                headers=headers,
            )
            assert resp_ans_1.status_code == 200
            assert resp_ans_1.json()["status"] == "active"
            attempt_2_id = resp_ans_1.json()["next_attempt_id"]
            assert attempt_2_id is not None
            assert len(fake_llm.calls) == 3

            # Answer #2 needs 1 LLM call, but quota is now 3/3 -> 429 without calling LLM
            resp_ans_429 = await client.post(
                f"/api/sessions/{session_id}/answer",
                json={"user_answer": "Der Stuhl ist alt."},
                headers=headers,
            )
            assert resp_ans_429.status_code == 429
            assert len(fake_llm.calls) == 3  # No wasted LLM call

            # Verify rollback: quota remains 3, attempt #2 remains unfinished, active session intact
            refreshed_user = (
                await db_session.execute(
                    select(User)
                    .where(User.telegram_id == USER_A_ID)
                    .execution_options(populate_existing=True),
                )
            ).scalar_one()
            assert refreshed_user.daily_llm_calls == 3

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
    finally:
        await prefetcher_3.shutdown()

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

    # 2. LLMInvalidResponseError on start -> 502, no session/attempt, quota stays incremented (1)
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
    user_after_502 = (
        await db_session.execute(
            select(User)
            .where(User.telegram_id == USER_A_ID)
            .execution_options(populate_existing=True),
        )
    ).scalar_one()
    assert user_after_502.daily_llm_calls == 1

    # 3. Valid start succeeds (+1 LLM call -> daily_llm_calls == 2)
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

    # Check DB invariants after all rollbacks: attempt #1 stays untouched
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
    assert len(attempts_after) == 1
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
    # 1 (start 502 invalid response) + 1 (valid start) + 1 (eval 502 invalid response) = 3;
    # both 503 LLMUnavailableError calls were refunded
    assert user_after_rollback.daily_llm_calls == 3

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
        call_type: str | None = None,
        user_id: int | None = None,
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
            call_type=call_type,
            user_id=user_id,
        )


def _create_multiconn_sessions_app(
    session_factory: async_sessionmaker[AsyncSession],
    llm_service: FakeLLMService,
    *,
    daily_llm_limit: int = 50,
    llm_timeout_seconds: float = 20.0,
    now_provider: Callable[[], datetime] | None = None,
    prefetcher: SessionPrefetcher | None = None,
) -> Any:
    resolved_prefetcher = (
        prefetcher if prefetcher is not None else SessionPrefetcher(session_factory=session_factory)
    )
    test_app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            database_url=None,
            bot_token=TEST_BOT_TOKEN,
            internal_api_key=TEST_INTERNAL_API_KEY,
            daily_llm_limit=daily_llm_limit,
            llm_timeout_seconds=llm_timeout_seconds,
        ),
    )
    test_app.state.session_prefetcher = resolved_prefetcher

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
    test_app.dependency_overrides[get_session_prefetcher] = lambda: resolved_prefetcher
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
    """Prove /start, background prefetch, and /answer release DB tx and row locks during LLM."""
    from contextlib import asynccontextmanager

    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_CONC_LOCKS_ID,)

    @asynccontextmanager
    async def _tracked_prefetch_session_factory() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            token = _ACTIVE_REQUEST_DB.set(session)
            try:
                yield session
            finally:
                _ACTIVE_REQUEST_DB.reset(token)

    prefetcher = SessionPrefetcher(session_factory=_tracked_prefetch_session_factory)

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
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            prefetcher=prefetcher,
        )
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
            session_id = start_resp.json()["session_id"]
            active_session_id_box["session_id"] = session_id
            active_session_id_box["attempt_id"] = start_resp.json()["attempt_id"]

            # Wait for background prefetch #2 (also verified via _verify_unlocked_during_llm!)
            await prefetcher.wait_for(session_id, timeout=5.0)

            # Answer #1 triggers ONLY 1 LLM call: ExerciseEvaluation (next exercise prefetched)
            ans_1 = await client.post(
                f"/api/sessions/{session_id}/answer",
                json={"user_answer": "Der Zug fährt pünktlich ab."},
                headers=headers,
            )
            assert ans_1.status_code == 200
            assert ans_1.json()["status"] == "active"

            # Answer #2 (last exercise) triggers 1 LLM call: ExerciseEvaluation
            active_session_id_box["attempt_id"] = ans_1.json()["next_attempt_id"]
            ans_2 = await client.post(
                f"/api/sessions/{session_id}/answer",
                json={"user_answer": "Der Koffer ist schwer."},
                headers=headers,
            )
            assert ans_2.status_code == 200
            assert ans_2.json()["status"] == "completed"

        # 1 (/start) + 1 (prefetch #2) + 1 (/answer #1) + 1 (/answer #2) = 4 LLM calls verified
        assert [model for model, _, _ in observed_calls] == [
            GeneratedExercise,
            GeneratedExercise,
            ExerciseEvaluation,
            ExerciseEvaluation,
        ]
        assert all(in_tx is False and nowait_ok is True for _, in_tx, nowait_ok in observed_calls)
    finally:
        await prefetcher.shutdown()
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
        prefetcher = SessionPrefetcher(session_factory=session_factory)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )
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
            await prefetcher.wait_for(session_id, timeout=5.0)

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
            # 1 (/start) + 1 (prefetch #2) + 2 (both /answer Phase-1 eval reservations; 409 does
            # not refund already-executed LLM evaluation) = 4
            assert user_row.daily_llm_calls == 4
    finally:
        await prefetcher.shutdown()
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
        prefetcher = SessionPrefetcher(session_factory=session_factory)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            prefetcher=prefetcher,
        )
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
            await prefetcher.wait_for(session_id, timeout=5.0)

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
            # 1 (/start) + 1 (prefetch #2) + 1 (/answer Phase-1 eval kept on Phase-3 409)
            assert user_row.daily_llm_calls == 3
    finally:
        await prefetcher.shutdown()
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
        prefetcher = SessionPrefetcher(session_factory=session_factory)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            prefetcher=prefetcher,
        )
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
            await prefetcher.wait_for(session_id, timeout=5.0)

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
        await prefetcher.shutdown()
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

        first_start_in_llm = asyncio.Event()
        release_first_start = asyncio.Event()
        start_gen_calls = 0

        async def _pause_winning_start(response_model: type[BaseModel], call_index: int) -> None:
            nonlocal start_gen_calls
            assert response_model is GeneratedExercise
            if call_index == 0:
                start_gen_calls += 1
                first_start_in_llm.set()
                await asyncio.wait_for(release_first_start.wait(), timeout=5.0)

        hooked_llm = HookedFakeLLMService(on_call=_pause_winning_start)
        prefetcher = SessionPrefetcher(session_factory=session_factory)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            prefetcher=prefetcher,
        )
        headers = build_bot_headers(USER_CONC_START_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            task_1 = asyncio.create_task(
                client.post("/api/sessions/start", json={"total_exercises": 2}, headers=headers),
            )
            await asyncio.wait_for(first_start_in_llm.wait(), timeout=5.0)
            # While request 1 holds the 'generating' row in Phase 2, request 2 hits 409 immediately
            resp_2 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            release_first_start.set()
            resp_1 = await task_1

        assert [resp_1.status_code, resp_2.status_code] == [201, 409]
        assert start_gen_calls == 1
        winning_sid = resp_1.json()["session_id"]
        await prefetcher.wait_for(winning_sid, timeout=5.0)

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
            # 1 (winning /start) + 1 (background prefetch #2); losing 409 deducted 0 quota
            assert user_row.daily_llm_calls == 2
    finally:
        await prefetcher.shutdown()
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

        # Part A: /start (daily_llm_limit=1) reserves its slot atomically in Phase 1 before LLM,
        # so a concurrent racer trying to claim slot 1/1 during Phase 2 gets 429 immediately!
        racer_rejected_429 = False

        async def _racer_attempts_quota_during_start(
            response_model: type[BaseModel],
            _call_index: int,
        ) -> None:
            nonlocal racer_rejected_429
            assert response_model is GeneratedExercise
            async with session_factory() as racer_db:
                with pytest.raises(DailyLLMLimitExceededError) as exc_info:
                    await check_and_increment_llm_quota(
                        racer_db,
                        USER_CONC_QUOTA_START_ID,
                        daily_limit=1,
                        today=FIXED_NOW,
                    )
                assert exc_info.value.status_code == 429
                await racer_db.rollback()
                racer_rejected_429 = True

        prefetcher_start = SessionPrefetcher(session_factory=session_factory)
        app_start = _create_multiconn_sessions_app(
            session_factory,
            HookedFakeLLMService(on_call=_racer_attempts_quota_during_start),
            daily_llm_limit=1,
            prefetcher=prefetcher_start,
        )
        async with AsyncClient(
            transport=ASGITransport(app=app_start),
            base_url="http://testserver",
        ) as client:
            start_ok_a = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=build_bot_headers(USER_CONC_QUOTA_START_ID),
            )
            assert start_ok_a.status_code == 201
        await prefetcher_start.shutdown()
        assert racer_rejected_429 is True

        async with session_factory() as verify_db:
            sessions_a = (
                (
                    await verify_db.execute(
                        select(TrainingSession).where(
                            TrainingSession.user_id == USER_CONC_QUOTA_START_ID,
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert len(sessions_a) == 1
            assert sessions_a[0].status == "active"
            u_start = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_CONC_QUOTA_START_ID),
                )
            ).scalar_one()
            assert u_start.daily_llm_calls == 1

        # Part B: /answer needing fallback (daily_llm_limit=3; seeded 1-attempt session, 1 used ->
        # Phase 1 passes required_calls=2 pre-check & reserves eval slot 2/3; racer takes slot 3/3
        # during eval -> fallback reservation rejects with 429 BEFORE calling fallback LLM and
        # keeps the 1st eval call deducted without mutating attempts/FSRS)
        racer_fired = False
        fallback_gen_called = False

        async def _exhaust_fallback_quota_during_eval(
            response_model: type[BaseModel],
            _call_index: int,
        ) -> None:
            nonlocal racer_fired, fallback_gen_called
            if response_model is ExerciseEvaluation and not racer_fired:
                racer_fired = True
                async with session_factory() as racer_db:
                    await check_and_increment_llm_quota(
                        racer_db,
                        USER_CONC_QUOTA_ANSWER_ID,
                        daily_limit=3,
                        today=FIXED_NOW,
                    )
                    await racer_db.commit()
            elif response_model is GeneratedExercise and racer_fired:
                fallback_gen_called = True

        async with session_factory() as seed_ans_db:
            ans_user = (
                await seed_ans_db.execute(
                    select(User).where(User.telegram_id == USER_CONC_QUOTA_ANSWER_ID),
                )
            ).scalar_one()
            ans_user.daily_llm_calls = 1
            ans_user.llm_calls_reset_date = FIXED_NOW.date()
            sess_b = TrainingSession(
                user_id=USER_CONC_QUOTA_ANSWER_ID,
                mode="mix",
                target_topic=None,
                total_exercises=2,
                status="active",
                created_at=FIXED_NOW,
            )
            seed_ans_db.add(sess_b)
            await seed_ans_db.flush()
            first_ex_b = GeneratedExercise(
                exercise_type="translation",
                level="B1",
                grammar_topic=GRAMMAR_TOPICS["B1"][0],
                target_word_ids=ans_word_ids,
                instruction_ua="Переклади:",
                task_text="Сад гарний.",
                hint_ua="Підказка",
                reference_answer="Der Garten ist schön.",
            )
            att_b = Attempt(
                session_id=sess_b.id,
                user_id=USER_CONC_QUOTA_ANSWER_ID,
                word_ids=ans_word_ids,
                exercise_type=first_ex_b.exercise_type,
                level=first_ex_b.level,
                grammar_topic=first_ex_b.grammar_topic,
                question_payload=first_ex_b.model_dump(),
                user_answer=None,
                used_hint=False,
                created_at=FIXED_NOW,
            )
            seed_ans_db.add(att_b)
            await seed_ans_db.commit()
            sid = sess_b.id
            aid = att_b.id

        prefetcher_ans = SessionPrefetcher(session_factory=session_factory)
        app_answer = _create_multiconn_sessions_app(
            session_factory,
            HookedFakeLLMService(on_call=_exhaust_fallback_quota_during_eval),
            daily_llm_limit=3,
            prefetcher=prefetcher_ans,
        )
        headers_ans = build_tma_headers(USER_CONC_QUOTA_ANSWER_ID)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app_answer),
                base_url="http://testserver",
            ) as client:
                ans_429 = await client.post(
                    f"/api/sessions/{sid}/answer",
                    json={"user_answer": "Der Garten ist schön."},
                    headers=headers_ans,
                )
                assert ans_429.status_code == 429
        finally:
            await prefetcher_ans.shutdown()

        assert fallback_gen_called is False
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
            assert len(attempts) == 1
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
            # 1 (initial) + 1 (eval reserved in Phase 1, kept on fallback 429) + 1 (racer) = 3
            assert u_ans.daily_llm_calls == 3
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
        prefetcher = SessionPrefetcher(session_factory=session_factory)
        test_app_limit_1 = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            daily_llm_limit=1,
            prefetcher=prefetcher,
        )
        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            daily_llm_limit=2,
            prefetcher=prefetcher,
        )
        headers = build_bot_headers(USER_CONC_PRECHECK_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app_limit_1),
            base_url="http://testserver",
        ) as client:
            # Case A: /start requires 1 call, 0 left (1/1 used) -> 429 in Phase 1 with 0 LLM calls
            start_429 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 5},
                headers=headers,
            )
            assert start_429.status_code == 429
            assert len(fake_llm.calls) == 0

        # Case B: legacy/fallback session (only 1 attempt in DB, no active prefetch,
        # total_exercises=2) needs 2 calls on /answer, only 1 left (1/2 used) -> 429, 0 LLM calls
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
        await prefetcher.shutdown()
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


async def test_generate_exercises_batch_helper_chunking_mismatch_and_word_reconciliation(
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    """Verify legacy batch helper still chunks (10+2), rejects mismatches, and reconciles IDs."""
    vocab_15 = [(f"das Wort{i}", f"слово {i}") for i in range(1, 16)]
    _, words = await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=vocab_15,
        level="B1",
    )
    owned_ids = {w.id for w in words}

    plans_12 = await plan_session_exercises(
        db_session,
        USER_A_ID,
        total_exercises=12,
        level="B1",
        mode="mix",
        target_topic=None,
        now=FIXED_NOW,
    )
    assert len(plans_12) == 12

    # 1. Chunking: 12 slots -> 2 calls (10 + 2)
    batch_results = await generate_exercises_batch_for_session(
        fake_llm,  # type: ignore[arg-type]
        level="B1",
        plans=plans_12,
    )
    assert len(batch_results) == 12
    assert len(fake_llm.calls) == 2
    assert [c.response_model for c in fake_llm.calls] == [
        GeneratedExerciseBatch,
        GeneratedExerciseBatch,
    ]
    assert "- total_exercises: 10" in (fake_llm.calls[0].user_prompt or "")
    assert "- total_exercises: 2" in (fake_llm.calls[1].user_prompt or "")

    # 2. Count & type mismatches raise LLMInvalidResponseError
    plans_5 = plans_12[:5]
    fake_llm.batch_drop_last = True
    with pytest.raises(LLMInvalidResponseError):
        await generate_exercises_batch_for_session(
            fake_llm,  # type: ignore[arg-type]
            level="B1",
            plans=plans_5,
        )
    fake_llm.batch_drop_last = False

    fake_llm.batch_duplicate_last = True
    with pytest.raises(LLMInvalidResponseError):
        await generate_exercises_batch_for_session(
            fake_llm,  # type: ignore[arg-type]
            level="B1",
            plans=plans_5,
        )
    fake_llm.batch_duplicate_last = False

    fake_llm.batch_type_override_at = {1: "translation"}
    with pytest.raises(LLMInvalidResponseError):
        await generate_exercises_batch_for_session(
            fake_llm,  # type: ignore[arg-type]
            level="B1",
            plans=plans_5,
        )
    fake_llm.batch_type_override_at = {}

    # 3. Hallucinated word IDs reconcile strictly to each slot's owned words
    fake_llm.batch_hallucinate_word_ids = [888_888, 999_999]
    reconciled = await generate_exercises_batch_for_session(
        fake_llm,  # type: ignore[arg-type]
        level="B1",
        plans=plans_12[:2],
    )
    fake_llm.batch_hallucinate_word_ids = None
    for generated, word_ids in reconciled:
        assert word_ids
        assert set(word_ids).issubset(owned_ids)
        assert generated.target_word_ids == word_ids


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
    # Call 1 (503 fallback): eval kept (+1), fallback refunded (+0) -> 1
    # Call 2 (502 invalid response fallback): eval kept (+1), fallback kept (+1) -> 3
    assert user_after_errors.daily_llm_calls == 3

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
    # 3 (prior evals + invalid-response fallback) + 2 + 2 + 1 = 8
    assert final_user.daily_llm_calls == 8


async def test_pregenerated_unfinished_attempts_do_not_skew_radar_stats_or_abandon_count(
    migrated_test_db_url: str,
    fake_llm: FakeLLMService,
) -> None:
    """Prefetched attempts with user_answer=NULL never pollute radar stats or abandon counts."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    radar_user_id = 7_320_000_001

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id == radar_user_id))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=radar_user_id,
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

        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            prefetcher=prefetcher,
        )
        headers = build_tma_headers(radar_user_id)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            # 1. Start 5-exercise session and let background prefetch create Attempt #2 (NULL)
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 5},
                headers=headers,
            )
            assert start_resp.status_code == 201
            session_id = start_resp.json()["session_id"]
            await prefetcher.wait_for(session_id, timeout=5.0)

            async with session_factory() as check_db:
                attempts_now = (
                    (
                        await check_db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == session_id)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(attempts_now) == 2
            assert all(item.user_answer is None for item in attempts_now)

            # Radar while active with 2 NULL attempts (current + prefetched) must stay strictly 0
            radar_before_answers = await client.get("/api/stats/radar", headers=headers)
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

            # 2. Answer 2 of 5 exercises (1 perfect, 1 weak) while prefetched attempts stay NULL
            fake_llm.evaluation_script = [
                {"is_correct": True, "grammar_score": 100, "fsrs_rating": 4},
                {"is_correct": False, "grammar_score": 50, "fsrs_rating": 2},
            ]
            for step in range(1, 3):
                ans_resp = await client.post(
                    f"/api/sessions/{session_id}/answer",
                    json={"user_answer": f"Antwort {step}."},
                    headers=headers,
                )
                assert ans_resp.status_code == 200
                await prefetcher.wait_for(session_id, timeout=5.0)

            radar_mid_session = await client.get("/api/stats/radar", headers=headers)
            assert radar_mid_session.status_code == 200
            mid_data = radar_mid_session.json()
            assert len(mid_data["weak_topics"]) == 1
            assert mid_data["weak_topics"][0]["attempts_count"] == 1
            assert mid_data["weak_topics"][0]["avg_grammar_score"] == pytest.approx(50.0)

            # 3. Abandon mid-session -> completed_exercises MUST be 2 (ignoring prefetched #3 & #4)
            abandon_resp = await client.post(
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

            # 4. Radar after abandon is identical to mid-session snapshot (NULL attempts ignored)
            radar_after_abandon = await client.get("/api/stats/radar", headers=headers)
            assert radar_after_abandon.status_code == 200
            assert radar_after_abandon.json() == mid_data
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id == radar_user_id))
            await cleanup_db.commit()
        await engine.dispose()


async def test_hint_on_pregenerated_session_marks_only_current_attempt(
    migrated_test_db_url: str,
    fake_llm: FakeLLMService,
) -> None:
    """POST /hint marks only the first unfinished attempt, never a prefetched next attempt."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    hint_user_id = 7_320_000_002

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id == hint_user_id))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=hint_user_id,
                words_data=[
                    ("der Zug", "потяг"),
                    ("die Zeit", "час"),
                    ("das Buch", "книга"),
                    ("der Tisch", "стіл"),
                ],
            )

        fake_llm.custom_rating_override = 4
        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            prefetcher=prefetcher,
        )
        headers = build_bot_headers(hint_user_id)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 3},
                headers=headers,
            )
            assert start_resp.status_code == 201
            session_id = start_resp.json()["session_id"]
            await prefetcher.wait_for(session_id, timeout=5.0)

            async with session_factory() as check_db:
                attempts = (
                    (
                        await check_db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == session_id)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(attempts) == 2
            attempt_1_id, attempt_2_id = attempts[0].id, attempts[1].id
            assert start_resp.json()["attempt_id"] == attempt_1_id

            # Request hint -> only attempt #1 gets used_hint=True; prefetched #2 stays False
            hint_resp = await client.post(f"/api/sessions/{session_id}/hint", headers=headers)
            assert hint_resp.status_code == 200
            assert hint_resp.json()["used_hint"] is True
            assert "SECRET_HINT_UA_1" in hint_resp.json()["hint_ua"]

            async with session_factory() as check_db:
                refreshed_attempts = (
                    (
                        await check_db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == session_id)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
            assert [a.used_hint for a in refreshed_attempts] == [True, False]

            # Answer #1 -> capped at <= 2, advances to prefetched #2 & schedules prefetch #3
            ans_1 = await client.post(
                f"/api/sessions/{session_id}/answer",
                json={"user_answer": "Antwort eins."},
                headers=headers,
            )
            assert ans_1.status_code == 200
            assert ans_1.json()["used_hint"] is True
            assert ans_1.json()["next_attempt_id"] == attempt_2_id
            assert all(r["fsrs_rating"] <= 2 for r in ans_1.json()["evaluation"]["word_ratings"])
            await prefetcher.wait_for(session_id, timeout=5.0)

            # /active now points to attempt #2 with used_hint=False and no hint_ua
            active_2 = await client.get("/api/sessions/active", headers=headers)
            assert active_2.status_code == 200
            assert active_2.json()["attempt_id"] == attempt_2_id
            assert active_2.json()["used_hint"] is False
            assert "hint_ua" not in active_2.json()

            # Answer #2 without hint -> full Easy (4), advances to prefetched attempt #3
            ans_2 = await client.post(
                f"/api/sessions/{session_id}/answer",
                json={"user_answer": "Antwort zwei."},
                headers=headers,
            )
            assert ans_2.status_code == 200
            assert ans_2.json()["used_hint"] is False
            assert ans_2.json()["next_attempt_id"] is not None
            assert ans_2.json()["next_attempt_id"] > attempt_2_id
            assert all(r["fsrs_rating"] == 4 for r in ans_2.json()["evaluation"]["word_ratings"])
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id == hint_user_id))
            await cleanup_db.commit()
        await engine.dispose()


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


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: #47 fast /start + SessionPrefetcher lookahead
# ---------------------------------------------------------------------------

USER_PREFETCH_START_ID = 7_950_000_001
USER_PREFETCH_SINGLE_ID = 7_950_000_002
USER_PREFETCH_CHAIN_ID = 7_950_000_003
USER_PREFETCH_FAST_ANS_ID = 7_950_000_004
USER_PREFETCH_SF_ID = 7_950_000_005
USER_PREFETCH_FAIL_ID = 7_950_000_006
USER_PREFETCH_ABANDON_ID = 7_950_000_007
USER_PREFETCH_LIFESPAN_ID = 7_950_000_008


async def test_prefetch_start_generates_one_exercise_and_background_adds_second(
    migrated_test_db_url: str,
) -> None:
    """/start makes 1 GeneratedExercise call + Attempt #1; background prefetch adds Attempt #2."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_PREFETCH_START_ID, USER_PREFETCH_SINGLE_ID)

    prefetch_entered = asyncio.Event()
    release_prefetch = asyncio.Event()

    async def _pause_second_gen(response_model: type[BaseModel], call_index: int) -> None:
        if response_model is GeneratedExercise and call_index == 1:
            prefetch_entered.set()
            await asyncio.wait_for(release_prefetch.wait(), timeout=5.0)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_PREFETCH_START_ID,
                words_data=[
                    ("der Zug", "потяг"),
                    ("die Zeit", "час"),
                    ("das Buch", "книга"),
                    ("der Tisch", "стіл"),
                ],
            )
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_PREFETCH_SINGLE_ID,
                words_data=[("das Haus", "дім")],
            )

        hooked_llm = HookedFakeLLMService(on_call=_pause_second_gen)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            prefetcher=prefetcher,
        )
        headers_multi = build_bot_headers(USER_PREFETCH_START_ID)
        headers_single = build_bot_headers(USER_PREFETCH_SINGLE_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            # 1. total_exercises == 3 -> /start returns immediately with ONLY Attempt #1
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 3},
                headers=headers_multi,
            )
            assert start_resp.status_code == 201
            session_id = start_resp.json()["session_id"]
            attempt_1_id = start_resp.json()["attempt_id"]

            await asyncio.wait_for(prefetch_entered.wait(), timeout=5.0)
            assert prefetcher.is_running(session_id) is True

            # Before prefetch finishes, DB holds 1 Attempt and quota == 2 (1 /start + 1 reserved
            # by prefetch in Phase 1 before calling LLM)
            async with session_factory() as mid_db:
                attempts_before = (
                    (
                        await mid_db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == session_id)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
                user_before = (
                    await mid_db.execute(
                        select(User).where(User.telegram_id == USER_PREFETCH_START_ID),
                    )
                ).scalar_one()
            assert [a.id for a in attempts_before] == [attempt_1_id]
            assert user_before.daily_llm_calls == 2

            # Release prefetch -> Attempt #2 is added in background & quota becomes 2
            release_prefetch.set()
            finished = await prefetcher.wait_for(session_id, timeout=5.0)
            assert finished is True
            assert prefetcher.is_running(session_id) is False
            assert session_id not in prefetcher._tasks

            async with session_factory() as after_db:
                attempts_after = (
                    (
                        await after_db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == session_id)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
                user_after = (
                    await after_db.execute(
                        select(User).where(User.telegram_id == USER_PREFETCH_START_ID),
                    )
                ).scalar_one()
            assert len(attempts_after) == 2
            assert attempts_after[0].id == attempt_1_id
            assert attempts_after[1].user_answer is None
            assert attempts_after[1].used_hint is False
            assert attempts_after[1].exercise_type != attempts_after[0].exercise_type
            assert user_after.daily_llm_calls == 2
            assert [c.response_model for c in hooked_llm.calls] == [
                GeneratedExercise,
                GeneratedExercise,
            ]

            # 2. total_exercises == 1 -> /start does NOT schedule prefetch
            calls_before_single = len(hooked_llm.calls)
            single_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers_single,
            )
            assert single_resp.status_code == 201
            single_sid = single_resp.json()["session_id"]
            assert prefetcher.is_running(single_sid) is False
            assert single_sid not in prefetcher._tasks
            await asyncio.sleep(0)
            assert len(hooked_llm.calls) - calls_before_single == 1
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_prefetch_answer_uses_prefetched_attempt_and_skips_over_prefetch_before_final(
    migrated_test_db_url: str,
) -> None:
    """/answer uses prefetched Attempt #2 (1 LLM call, quota +1), prefetches #3, never #4."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    fake_llm = FakeLLMService()

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id == USER_PREFETCH_CHAIN_ID))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_PREFETCH_CHAIN_ID,
                words_data=[
                    ("der Zug", "потяг"),
                    ("die Reise", "подорож"),
                    ("das Hotel", "готель"),
                    ("der Koffer", "валіза"),
                ],
            )

        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            prefetcher=prefetcher,
        )
        headers = build_tma_headers(USER_PREFETCH_CHAIN_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 3},
                headers=headers,
            )
            assert start_resp.status_code == 201
            sid = start_resp.json()["session_id"]
            await prefetcher.wait_for(sid, timeout=5.0)
            assert len(fake_llm.calls) == 2  # /start (#1) + prefetch (#2)

            async with session_factory() as check_db:
                attempts_2 = (
                    (
                        await check_db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == sid)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
            assert len(attempts_2) == 2
            prefetched_2_id = attempts_2[1].id

            # Answer #1 -> uses prefetched Attempt #2 (1 eval call) and schedules prefetch #3
            calls_before_ans1 = len(fake_llm.calls)
            ans_1 = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Antwort eins."},
                headers=headers,
            )
            assert ans_1.status_code == 200
            assert ans_1.json()["next_attempt_id"] == prefetched_2_id
            assert prefetcher.is_running(sid) is True

            await prefetcher.wait_for(sid, timeout=5.0)
            # Only 1 eval during /answer #1 + 1 background prefetch for #3
            assert [c.response_model for c in fake_llm.calls[calls_before_ans1:]] == [
                ExerciseEvaluation,
                GeneratedExercise,
            ]

            async with session_factory() as check_db:
                attempts_3 = (
                    (
                        await check_db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == sid)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
                user_mid = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == USER_PREFETCH_CHAIN_ID),
                    )
                ).scalar_one()
            assert len(attempts_3) == 3
            assert user_mid.daily_llm_calls == 4  # #1 + prefetch #2 + eval #1 + prefetch #3
            prefetched_3_id = attempts_3[2].id

            # Answer #2 -> uses prefetched Attempt #3 (1 eval call) & MUST NOT schedule #4
            calls_before_ans2 = len(fake_llm.calls)
            ans_2 = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Antwort zwei."},
                headers=headers,
            )
            assert ans_2.status_code == 200
            assert ans_2.json()["next_attempt_id"] == prefetched_3_id
            assert prefetcher.is_running(sid) is False
            assert [c.response_model for c in fake_llm.calls[calls_before_ans2:]] == [
                ExerciseEvaluation,
            ]

            # Answer #3 (final) -> 1 eval call, completes session
            calls_before_ans3 = len(fake_llm.calls)
            ans_3 = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Antwort drei."},
                headers=headers,
            )
            assert ans_3.status_code == 200
            assert ans_3.json()["status"] == "completed"
            assert ans_3.json()["summary"]["total_exercises"] == 3
            assert [c.response_model for c in fake_llm.calls[calls_before_ans3:]] == [
                ExerciseEvaluation,
            ]

        async with session_factory() as final_db:
            final_attempts = (
                (await final_db.execute(select(Attempt).where(Attempt.session_id == sid)))
                .scalars()
                .all()
            )
            final_user = (
                await final_db.execute(
                    select(User).where(User.telegram_id == USER_PREFETCH_CHAIN_ID),
                )
            ).scalar_one()
        assert len(final_attempts) == 3
        assert final_user.daily_llm_calls == 6
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id == USER_PREFETCH_CHAIN_ID))
            await cleanup_db.commit()
        await engine.dispose()


async def test_fast_answer_cooperates_with_inflight_prefetch_via_wait_for_without_duplicates(
    migrated_test_db_url: str,
) -> None:
    """Fast /answer while prefetch #2 is in flight evaluates concurrently and awaits prefetch."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)

    prefetch_started = asyncio.Event()
    eval_started = asyncio.Event()
    release_prefetch = asyncio.Event()
    eval_saw_prefetch_running = False

    async def _coordinate(response_model: type[BaseModel], call_index: int) -> None:
        nonlocal eval_saw_prefetch_running
        if response_model is GeneratedExercise and call_index == 1:
            prefetch_started.set()
            await asyncio.wait_for(release_prefetch.wait(), timeout=5.0)
        elif response_model is ExerciseEvaluation:
            eval_saw_prefetch_running = prefetch_started.is_set() and not release_prefetch.is_set()
            eval_started.set()

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(
                delete(User).where(User.telegram_id == USER_PREFETCH_FAST_ANS_ID),
            )
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_PREFETCH_FAST_ANS_ID,
                words_data=[
                    ("der Bahnhof", "вокзал"),
                    ("die Fahrkarte", "квиток"),
                    ("der Koffer", "валіза"),
                ],
            )

        hooked_llm = HookedFakeLLMService(on_call=_coordinate)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            prefetcher=prefetcher,
        )
        headers = build_bot_headers(USER_PREFETCH_FAST_ANS_ID)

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
            sid = start_resp.json()["session_id"]

            # Wait until background prefetch #2 is actively inside its LLM call
            await asyncio.wait_for(prefetch_started.wait(), timeout=5.0)
            assert prefetcher.is_running(sid) is True

            # Fire /answer #1 immediately while prefetch #2 is still running
            answer_task = asyncio.create_task(
                client.post(
                    f"/api/sessions/{sid}/answer",
                    json={"user_answer": "Ich bin am Bahnhof."},
                    headers=headers,
                ),
            )
            # Evaluation runs concurrently while prefetch #2 is still in flight
            await asyncio.wait_for(eval_started.wait(), timeout=5.0)
            assert eval_saw_prefetch_running is True

            # Release prefetch #2 -> /answer finishes wait_for and consumes Attempt #2
            release_prefetch.set()
            ans_resp = await answer_task
            assert ans_resp.status_code == 200
            ans_body = ans_resp.json()
            assert ans_body["status"] == "active"
            assert ans_body["next_attempt_id"] is not None
            assert ans_body["next_exercise"] is not None

        # Exactly 3 total LLM calls (start #1 + prefetch #2 + eval #1); zero duplicate generation!
        assert len(hooked_llm.calls) == 3
        assert sum(1 for c in hooked_llm.calls if c.response_model is GeneratedExercise) == 2
        assert sum(1 for c in hooked_llm.calls if c.response_model is ExerciseEvaluation) == 1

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
            user_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_PREFETCH_FAST_ANS_ID),
                )
            ).scalar_one()
        assert len(attempts) == 2
        assert attempts[0].user_answer is not None
        assert attempts[1].id == ans_body["next_attempt_id"]
        assert attempts[1].user_answer is None
        assert user_row.daily_llm_calls == 3
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(
                delete(User).where(User.telegram_id == USER_PREFETCH_FAST_ANS_ID),
            )
            await cleanup_db.commit()
        await engine.dispose()


async def test_prefetcher_single_flight_schedule_deduplication_and_cleanup(
    migrated_test_db_url: str,
) -> None:
    """Repeated schedule() for active session_id returns the same Task and cleans up on done."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    settings = Settings(_env_file=None, app_env="test", daily_llm_limit=20)

    entered_llm = asyncio.Event()
    release_llm = asyncio.Event()

    async def _pause_llm(_model: type[BaseModel], _idx: int) -> None:
        entered_llm.set()
        await asyncio.wait_for(release_llm.wait(), timeout=5.0)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id == USER_PREFETCH_SF_ID))
            await setup_db.commit()
            _, words = await seed_user_with_words(
                setup_db,
                telegram_id=USER_PREFETCH_SF_ID,
                words_data=[("der Apfel", "яблуко"), ("die Birne", "груша")],
            )
            session = TrainingSession(
                user_id=USER_PREFETCH_SF_ID,
                mode="mix",
                target_topic=None,
                total_exercises=3,
                status="active",
                created_at=FIXED_NOW,
            )
            setup_db.add(session)
            await setup_db.flush()
            setup_db.add(
                Attempt(
                    session_id=session.id,
                    user_id=USER_PREFETCH_SF_ID,
                    word_ids=[words[0].id],
                    exercise_type="translation",
                    level="B1",
                    grammar_topic=GRAMMAR_TOPICS["B1"][0],
                    question_payload=GeneratedExercise(
                        exercise_type="translation",
                        level="B1",
                        grammar_topic=GRAMMAR_TOPICS["B1"][0],
                        target_word_ids=[words[0].id],
                        instruction_ua="Переклади:",
                        task_text="Я їм яблуко.",
                        hint_ua="Підказка",
                        reference_answer="Ich esse einen Apfel.",
                    ).model_dump(),
                    user_answer=None,
                    used_hint=False,
                    created_at=FIXED_NOW,
                ),
            )
            await setup_db.commit()
            sid = session.id

        hooked_llm = HookedFakeLLMService(on_call=_pause_llm)
        task_1 = prefetcher.schedule(
            session_id=sid,
            user_id=USER_PREFETCH_SF_ID,
            llm_service=hooked_llm,  # type: ignore[arg-type]
            settings=settings,
            now=FIXED_NOW,
        )
        await asyncio.wait_for(entered_llm.wait(), timeout=5.0)

        # Single-flight: second schedule returns the exact same in-flight task
        task_2 = prefetcher.schedule(
            session_id=sid,
            user_id=USER_PREFETCH_SF_ID,
            llm_service=hooked_llm,  # type: ignore[arg-type]
            settings=settings,
            now=FIXED_NOW,
        )
        assert task_2 is task_1
        assert prefetcher.is_running(sid) is True

        # wait_for safely returns False on timeout without cancelling or crashing
        assert await prefetcher.wait_for(sid, timeout=0.02) is False
        assert prefetcher.is_running(sid) is True

        release_llm.set()
        assert await prefetcher.wait_for(sid, timeout=5.0) is True
        await asyncio.sleep(0)

        # add_done_callback automatically cleaned up _tasks registry
        assert prefetcher.is_running(sid) is False
        assert sid not in prefetcher._tasks
        assert len(hooked_llm.calls) == 1

        # wait_for on unknown session_id safely returns False
        assert await prefetcher.wait_for(999_999, timeout=0.05) is False
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id == USER_PREFETCH_SF_ID))
            await cleanup_db.commit()
        await engine.dispose()


async def test_prefetch_failures_and_quota_429_preserve_quota_and_answer_falls_back(
    migrated_test_db_url: str,
) -> None:
    """Isolated prefetch failures (503/502/429) charge 0 quota & /answer falls back seamlessly."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id == USER_PREFETCH_FAIL_ID))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_PREFETCH_FAIL_ID,
                words_data=[
                    ("das Fenster", "вікно"),
                    ("die Tür", "двері"),
                    ("der Tisch", "стіл"),
                ],
            )

        headers = build_tma_headers(USER_PREFETCH_FAIL_ID)

        # Case 1: Prefetch fails with LLMUnavailableError -> 0 quota charged, /answer falls back
        llm_1 = FakeLLMService()
        app_1 = _create_multiconn_sessions_app(
            session_factory,
            llm_1,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )
        # Queue error strictly for the 2nd generation call (background prefetch #2)
        orig_gen = llm_1.generate_structured
        gen_seen = 0

        async def _fail_second_gen_503(**kwargs: Any) -> BaseModel:
            nonlocal gen_seen
            if kwargs.get("response_model") is GeneratedExercise:
                gen_seen += 1
                if gen_seen == 2:
                    raise LLMUnavailableError("Prefetch transient 503")
            return await orig_gen(**kwargs)

        llm_1.generate_structured = _fail_second_gen_503  # type: ignore[method-assign]

        async with AsyncClient(
            transport=ASGITransport(app=app_1),
            base_url="http://testserver",
        ) as client:
            start_1 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            assert start_1.status_code == 201
            sid_1 = start_1.json()["session_id"]
            await prefetcher.wait_for(sid_1, timeout=5.0)

            async with session_factory() as check_db:
                attempts_after_fail = (
                    (await check_db.execute(select(Attempt).where(Attempt.session_id == sid_1)))
                    .scalars()
                    .all()
                )
                user_after_fail = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == USER_PREFETCH_FAIL_ID),
                    )
                ).scalar_one()
            assert len(attempts_after_fail) == 1  # Prefetch inserted nothing
            assert user_after_fail.daily_llm_calls == 1  # Prefetch charged 0 quota

            # /answer #1 seamlessly falls back to synchronous 1-exercise generation (quota +2)
            ans_1 = await client.post(
                f"/api/sessions/{sid_1}/answer",
                json={"user_answer": "Das Fenster ist offen."},
                headers=headers,
            )
            assert ans_1.status_code == 200
            assert ans_1.json()["status"] == "active"
            assert ans_1.json()["next_exercise"] is not None

            async with session_factory() as check_db:
                user_after_fb = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == USER_PREFETCH_FAIL_ID),
                    )
                ).scalar_one()
            assert user_after_fb.daily_llm_calls == 3  # 1 (/start) + 2 (fallback /answer)

            await client.post(f"/api/sessions/{sid_1}/abandon", headers=headers)

        # Case 2: Prefetch fails with LLMInvalidResponseError -> 0 quota, /answer falls back
        llm_2 = FakeLLMService()
        app_2 = _create_multiconn_sessions_app(
            session_factory,
            llm_2,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )
        orig_gen_2 = llm_2.generate_structured
        gen_seen_2 = 0

        async def _fail_second_gen_502(**kwargs: Any) -> BaseModel:
            nonlocal gen_seen_2
            if kwargs.get("response_model") is GeneratedExercise:
                gen_seen_2 += 1
                if gen_seen_2 == 2:
                    raise LLMInvalidResponseError("Prefetch invalid JSON")
            return await orig_gen_2(**kwargs)

        llm_2.generate_structured = _fail_second_gen_502  # type: ignore[method-assign]

        async with AsyncClient(
            transport=ASGITransport(app=app_2),
            base_url="http://testserver",
        ) as client:
            start_2 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            assert start_2.status_code == 201
            sid_2 = start_2.json()["session_id"]
            await prefetcher.wait_for(sid_2, timeout=5.0)

            async with session_factory() as check_db:
                attempts_2 = (
                    (await check_db.execute(select(Attempt).where(Attempt.session_id == sid_2)))
                    .scalars()
                    .all()
                )
                user_2 = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == USER_PREFETCH_FAIL_ID),
                    )
                ).scalar_one()
            assert len(attempts_2) == 1
            # 3 + 1 (/start) + 1 (prefetch LLMInvalidResponseError stays deducted!) = 5
            assert user_2.daily_llm_calls == 5

            ans_2 = await client.post(
                f"/api/sessions/{sid_2}/answer",
                json={"user_answer": "Die Tür ist zu."},
                headers=headers,
            )
            assert ans_2.status_code == 200
            assert ans_2.json()["next_exercise"] is not None
            await client.post(f"/api/sessions/{sid_2}/abandon", headers=headers)

        # Case 3: Quota exhausted after /start (daily_llm_limit == current + 1) -> prefetch skips
        # silently with 0 LLM calls and 0 exceptions
        async with session_factory() as quota_db:
            user_row = (
                await quota_db.execute(
                    select(User).where(User.telegram_id == USER_PREFETCH_FAIL_ID),
                )
            ).scalar_one()
            user_row.daily_llm_calls = 0
            user_row.llm_calls_reset_date = FIXED_NOW.date()
            await quota_db.commit()

        llm_3 = FakeLLMService()
        app_3 = _create_multiconn_sessions_app(
            session_factory,
            llm_3,
            daily_llm_limit=1,
            prefetcher=prefetcher,
        )
        async with AsyncClient(
            transport=ASGITransport(app=app_3),
            base_url="http://testserver",
        ) as client:
            start_3 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            assert start_3.status_code == 201
            sid_3 = start_3.json()["session_id"]
            await prefetcher.wait_for(sid_3, timeout=5.0)

        assert len(llm_3.calls) == 1  # Prefetch exited in Phase 1 before calling LLM!
        async with session_factory() as verify_db:
            attempts_3 = (
                (await verify_db.execute(select(Attempt).where(Attempt.session_id == sid_3)))
                .scalars()
                .all()
            )
            user_3 = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_PREFETCH_FAIL_ID),
                )
            ).scalar_one()
        assert len(attempts_3) == 1
        assert user_3.daily_llm_calls == 1
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id == USER_PREFETCH_FAIL_ID))
            await cleanup_db.commit()
        await engine.dispose()


async def test_abandon_cancels_inflight_prefetch_and_prevents_attempt_insertion(
    migrated_test_db_url: str,
) -> None:
    """POST /abandon cancels active prefetch and prevents Attempt #2 insertion or quota charge."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)

    prefetch_in_llm = asyncio.Event()
    prefetch_cancelled = asyncio.Event()

    async def _hang_on_prefetch(response_model: type[BaseModel], call_index: int) -> None:
        if response_model is GeneratedExercise and call_index == 1:
            prefetch_in_llm.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                prefetch_cancelled.set()
                raise

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(
                delete(User).where(User.telegram_id == USER_PREFETCH_ABANDON_ID),
            )
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_PREFETCH_ABANDON_ID,
                words_data=[("der Hund", "собака"), ("die Katze", "кіт")],
            )

        hooked_llm = HookedFakeLLMService(on_call=_hang_on_prefetch)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            prefetcher=prefetcher,
        )
        headers = build_bot_headers(USER_PREFETCH_ABANDON_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 3},
                headers=headers,
            )
            assert start_resp.status_code == 201
            sid = start_resp.json()["session_id"]

            await asyncio.wait_for(prefetch_in_llm.wait(), timeout=5.0)
            assert prefetcher.is_running(sid) is True

            abandon_resp = await client.post(f"/api/sessions/{sid}/abandon", headers=headers)
            assert abandon_resp.status_code == 200
            assert abandon_resp.json() == {
                "session_id": sid,
                "status": "abandoned",
                "completed_exercises": 0,
                "total_exercises": 3,
            }
            assert prefetcher.is_running(sid) is False

            await asyncio.wait_for(prefetch_cancelled.wait(), timeout=5.0)
            await prefetcher.shutdown()

        async with session_factory() as verify_db:
            attempts = (
                (await verify_db.execute(select(Attempt).where(Attempt.session_id == sid)))
                .scalars()
                .all()
            )
            user_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_PREFETCH_ABANDON_ID),
                )
            ).scalar_one()
        assert len(attempts) == 1
        assert user_row.daily_llm_calls == 1
        assert prefetcher._tasks == {}
        assert prefetcher._cancelling == set()
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(
                delete(User).where(User.telegram_id == USER_PREFETCH_ABANDON_ID),
            )
            await cleanup_db.commit()
        await engine.dispose()


async def test_lifespan_shutdown_drains_prefetcher_before_dispose_engine_and_task_scoped_llm(
    migrated_test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lifespan creates SessionPrefetcher, drains it BEFORE dispose_engine, and closes task LLM."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    lifecycle_events: list[str] = []

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(
                delete(User).where(User.telegram_id == USER_PREFETCH_LIFESPAN_ID),
            )
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_PREFETCH_LIFESPAN_ID,
                words_data=[("das Buch", "книга"), ("der Stift", "ручка")],
            )

        # 1. Verify FastAPI lifespan mounts SessionPrefetcher and shuts it down BEFORE dispose
        test_app = create_app(
            settings=Settings(
                _env_file=None,
                app_env="test",
                database_url=None,
                bot_token=TEST_BOT_TOKEN,
                internal_api_key=TEST_INTERNAL_API_KEY,
            ),
        )
        prefetcher = SessionPrefetcher(session_factory=session_factory)
        original_shutdown = prefetcher.shutdown

        async def _tracked_shutdown(timeout: float = 5.0) -> None:
            lifecycle_events.append("prefetcher.shutdown:start")
            await original_shutdown(timeout=timeout)
            lifecycle_events.append("prefetcher.shutdown:end")

        async def _tracked_dispose_engine() -> None:
            lifecycle_events.append("dispose_engine")

        prefetcher.shutdown = _tracked_shutdown  # type: ignore[method-assign]
        test_app.state.session_prefetcher = prefetcher
        monkeypatch.setattr("app.main.dispose_engine", _tracked_dispose_engine)

        hanging_started = asyncio.Event()

        async def _hang(_model: type[BaseModel], _idx: int) -> None:
            hanging_started.set()
            await asyncio.sleep(30.0)

        hanging_llm = HookedFakeLLMService(on_call=_hang)
        async with test_app.router.lifespan_context(test_app):
            assert test_app.state.session_prefetcher is prefetcher

            # Seed an active session and schedule an in-flight prefetch task
            async with session_factory() as seed_db:
                sess = TrainingSession(
                    user_id=USER_PREFETCH_LIFESPAN_ID,
                    mode="mix",
                    target_topic=None,
                    total_exercises=2,
                    status="active",
                    created_at=FIXED_NOW,
                )
                seed_db.add(sess)
                await seed_db.flush()
                word_row = (
                    await seed_db.execute(
                        select(Word)
                        .join(Deck, Word.deck_id == Deck.id)
                        .where(Deck.owner_id == USER_PREFETCH_LIFESPAN_ID)
                        .limit(1),
                    )
                ).scalar_one()
                seed_db.add(
                    Attempt(
                        session_id=sess.id,
                        user_id=USER_PREFETCH_LIFESPAN_ID,
                        word_ids=[word_row.id],
                        exercise_type="translation",
                        level="B1",
                        grammar_topic=GRAMMAR_TOPICS["B1"][0],
                        question_payload=GeneratedExercise(
                            exercise_type="translation",
                            level="B1",
                            grammar_topic=GRAMMAR_TOPICS["B1"][0],
                            target_word_ids=[word_row.id],
                            instruction_ua="Переклади:",
                            task_text="Книга лежить на столі.",
                            hint_ua="Підказка",
                            reference_answer="Das Buch liegt auf dem Tisch.",
                        ).model_dump(),
                        user_answer=None,
                        used_hint=False,
                        created_at=FIXED_NOW,
                    ),
                )
                await seed_db.commit()
                sid = sess.id

            task = prefetcher.schedule(
                session_id=sid,
                user_id=USER_PREFETCH_LIFESPAN_ID,
                llm_service=hanging_llm,  # type: ignore[arg-type]
                settings=Settings(_env_file=None, app_env="test"),
                now=FIXED_NOW,
            )
            await asyncio.wait_for(hanging_started.wait(), timeout=5.0)
            assert prefetcher.is_running(sid) is True

        # After lifespan exit: task is done/cancelled, zero pending tasks, strict shutdown order
        assert task.done() is True
        assert prefetcher._tasks == {}
        assert prefetcher._cancelling == set()
        assert lifecycle_events == [
            "prefetcher.shutdown:start",
            "prefetcher.shutdown:end",
            "dispose_engine",
        ]

        # 2. Verify production task-scoped LLMService lifecycle (opens & closes its own client)
        created_instances: list[str] = []

        class _FakeTaskScopedLLM:
            def __init__(self, *, settings: Settings, usage_recorder: Any = None) -> None:
                del settings
                assert callable(usage_recorder)
                created_instances.append("init")

            async def __aenter__(self) -> _FakeTaskScopedLLM:
                created_instances.append("aenter")
                return self

            async def __aexit__(self, *args: Any) -> None:
                created_instances.append("aexit")

            async def generate_structured(self, **kwargs: Any) -> BaseModel:
                created_instances.append("generate")
                return await FakeLLMService().generate_structured(**kwargs)

        monkeypatch.setattr("app.core.session_prefetch.LLMService", _FakeTaskScopedLLM)
        prod_prefetcher = SessionPrefetcher(session_factory=session_factory)
        try:
            prod_prefetcher.schedule(
                session_id=sid,
                user_id=USER_PREFETCH_LIFESPAN_ID,
                llm_service=None,
                settings=Settings(_env_file=None, app_env="test", daily_llm_limit=20),
                now=FIXED_NOW,
            )
            assert await prod_prefetcher.wait_for(sid, timeout=5.0) is True
        finally:
            await prod_prefetcher.shutdown()

        assert created_instances == ["init", "aenter", "generate", "aexit"]
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(
                delete(User).where(User.telegram_id == USER_PREFETCH_LIFESPAN_ID),
            )
            await cleanup_db.commit()
        await engine.dispose()


USER_PREFETCH_DEDUP_ID = 7_950_000_009


async def test_prefetch_phase3_for_update_dedup_on_concurrent_insert_and_abandon(
    migrated_test_db_url: str,
) -> None:
    """Phase 3 FOR UPDATE discards stale prefetch on len(attempts) drift or post-LLM abandon."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    settings = Settings(_env_file=None, app_env="test", daily_llm_limit=20)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id == USER_PREFETCH_DEDUP_ID))
            await setup_db.commit()
            _, words = await seed_user_with_words(
                setup_db,
                telegram_id=USER_PREFETCH_DEDUP_ID,
                words_data=[("der Zug", "потяг"), ("die Zeit", "час")],
            )
            word_ids = [w.id for w in words]

        # Case A: While prefetch is in Phase 2, another writer inserts Attempt #2 (drift in len)
        # -> Phase 3 FOR UPDATE sees len(attempts) != expected_attempts_count -> rollback, 0 quota
        in_llm_a = asyncio.Event()
        release_a = asyncio.Event()

        async def _pause_a(_model: type[BaseModel], _idx: int) -> None:
            in_llm_a.set()
            await asyncio.wait_for(release_a.wait(), timeout=5.0)

        async with session_factory() as seed_db:
            sess_a = TrainingSession(
                user_id=USER_PREFETCH_DEDUP_ID,
                mode="mix",
                target_topic=None,
                total_exercises=3,
                status="active",
                created_at=FIXED_NOW,
            )
            seed_db.add(sess_a)
            await seed_db.flush()
            base_ex = GeneratedExercise(
                exercise_type="translation",
                level="B1",
                grammar_topic=GRAMMAR_TOPICS["B1"][0],
                target_word_ids=word_ids,
                instruction_ua="Переклади:",
                task_text="Потяг їде.",
                hint_ua="Підказка",
                reference_answer="Der Zug fährt.",
            )
            seed_db.add(
                Attempt(
                    session_id=sess_a.id,
                    user_id=USER_PREFETCH_DEDUP_ID,
                    word_ids=word_ids,
                    exercise_type=base_ex.exercise_type,
                    level=base_ex.level,
                    grammar_topic=base_ex.grammar_topic,
                    question_payload=base_ex.model_dump(),
                    user_answer=None,
                    used_hint=False,
                    created_at=FIXED_NOW,
                ),
            )
            await seed_db.commit()
            sid_a = sess_a.id

        llm_a = HookedFakeLLMService(on_call=_pause_a)
        prefetcher.schedule(
            session_id=sid_a,
            user_id=USER_PREFETCH_DEDUP_ID,
            llm_service=llm_a,  # type: ignore[arg-type]
            settings=settings,
            now=FIXED_NOW,
        )
        await asyncio.wait_for(in_llm_a.wait(), timeout=5.0)

        # Simulate concurrent synchronous fallback inserting Attempt #2 before prefetch Phase 3
        async with session_factory() as racer_db:
            racer_db.add(
                Attempt(
                    session_id=sid_a,
                    user_id=USER_PREFETCH_DEDUP_ID,
                    word_ids=word_ids,
                    exercise_type="fill_blank",
                    level="B1",
                    grammar_topic=GRAMMAR_TOPICS["B1"][1],
                    question_payload=GeneratedExercise(
                        exercise_type="fill_blank",
                        level="B1",
                        grammar_topic=GRAMMAR_TOPICS["B1"][1],
                        target_word_ids=word_ids,
                        instruction_ua="Заповни пропуск:",
                        task_text="Der Zug kommt ___ Zeit.",
                        hint_ua="Підказка",
                        reference_answer="Der Zug kommt zur Zeit.",
                    ).model_dump(),
                    user_answer=None,
                    used_hint=False,
                    created_at=FIXED_NOW,
                ),
            )
            await racer_db.commit()

        release_a.set()
        assert await prefetcher.wait_for(sid_a, timeout=5.0) is True

        async with session_factory() as check_db:
            attempts_a = (
                (await check_db.execute(select(Attempt).where(Attempt.session_id == sid_a)))
                .scalars()
                .all()
            )
            user_a = (
                await check_db.execute(
                    select(User).where(User.telegram_id == USER_PREFETCH_DEDUP_ID),
                )
            ).scalar_one()
        assert len(attempts_a) == 2  # No duplicate 3rd attempt inserted
        # Prefetch reserved 1 quota call in Phase 1 and called LLM; Phase 3 discard does NOT refund
        assert user_a.daily_llm_calls == 1

        # Case B: Session abandoned in DB right before prefetch enters Phase 3 -> 0 attempts added
        in_llm_b = asyncio.Event()
        release_b = asyncio.Event()

        async def _pause_b(_model: type[BaseModel], _idx: int) -> None:
            in_llm_b.set()
            await asyncio.wait_for(release_b.wait(), timeout=5.0)

        async with session_factory() as seed_db:
            prev_sess_a = (
                await seed_db.execute(
                    select(TrainingSession).where(TrainingSession.id == sid_a),
                )
            ).scalar_one()
            prev_sess_a.status = "abandoned"
            await seed_db.flush()

            sess_b = TrainingSession(
                user_id=USER_PREFETCH_DEDUP_ID,
                mode="mix",
                target_topic=None,
                total_exercises=3,
                status="active",
                created_at=FIXED_NOW,
            )
            seed_db.add(sess_b)
            await seed_db.flush()
            seed_db.add(
                Attempt(
                    session_id=sess_b.id,
                    user_id=USER_PREFETCH_DEDUP_ID,
                    word_ids=word_ids,
                    exercise_type=base_ex.exercise_type,
                    level=base_ex.level,
                    grammar_topic=base_ex.grammar_topic,
                    question_payload=base_ex.model_dump(),
                    user_answer=None,
                    used_hint=False,
                    created_at=FIXED_NOW,
                ),
            )
            await seed_db.commit()
            sid_b = sess_b.id

        llm_b = HookedFakeLLMService(on_call=_pause_b)
        prefetcher.schedule(
            session_id=sid_b,
            user_id=USER_PREFETCH_DEDUP_ID,
            llm_service=llm_b,  # type: ignore[arg-type]
            settings=settings,
            now=FIXED_NOW,
        )
        await asyncio.wait_for(in_llm_b.wait(), timeout=5.0)

        async with session_factory() as abandon_db:
            row_b = (
                await abandon_db.execute(
                    select(TrainingSession).where(TrainingSession.id == sid_b),
                )
            ).scalar_one()
            row_b.status = "abandoned"
            await abandon_db.commit()

        release_b.set()
        assert await prefetcher.wait_for(sid_b, timeout=5.0) is True

        async with session_factory() as check_db:
            attempts_b = (
                (await check_db.execute(select(Attempt).where(Attempt.session_id == sid_b)))
                .scalars()
                .all()
            )
            user_b = (
                await check_db.execute(
                    select(User).where(User.telegram_id == USER_PREFETCH_DEDUP_ID),
                )
            ).scalar_one()
        assert len(attempts_b) == 1
        # 1 (Case A) + 1 (Case B reserved in Phase 1 and called LLM; Phase 3 discard keeps charged)
        assert user_b.daily_llm_calls == 2
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id == USER_PREFETCH_DEDUP_ID))
            await cleanup_db.commit()
        await engine.dispose()


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: #48 Phase-1 quota reservation & DB single-flight
# ---------------------------------------------------------------------------

USER_STRESS_START_ID = 7_960_000_001
USER_STALE_GEN_A_ID = 7_960_000_002
USER_STALE_GEN_B_ID = 7_960_000_003
USER_CONFIG_ERR_ID = 7_960_000_004


async def test_parallel_start_stress_single_flight_and_zero_extra_llm_calls(
    migrated_test_db_url: str,
) -> None:
    """8 parallel /start calls for one user -> 1x 201 (1 LLM call, quota=1 pre-prefetch), 7x 409."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_STRESS_START_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_STRESS_START_ID,
                words_data=[
                    ("der Bahnhof", "вокзал"),
                    ("die Abfahrt", "відправлення"),
                    ("das Gleis", "колія"),
                    ("der Zug", "потяг"),
                ],
                exercises_per_set=2,
            )

        start_llm_calls = 0
        prefetch_entered = asyncio.Event()
        release_prefetch = asyncio.Event()

        async def _track_start_and_pause_prefetch(
            response_model: type[BaseModel],
            call_index: int,
        ) -> None:
            nonlocal start_llm_calls
            assert response_model is GeneratedExercise
            if call_index == 0:
                start_llm_calls += 1
                await asyncio.sleep(0.05)
            else:
                prefetch_entered.set()
                await asyncio.wait_for(release_prefetch.wait(), timeout=5.0)

        hooked_llm = HookedFakeLLMService(on_call=_track_start_and_pause_prefetch)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )
        headers = build_tma_headers(USER_STRESS_START_ID)

        # Gate prefetch scheduling until we verify exact pre-prefetch quota == 1
        scheduled_args: list[dict[str, Any]] = []
        orig_schedule = prefetcher.schedule

        def _capture_schedule(**kwargs: Any) -> Any:
            scheduled_args.append(kwargs)
            return None

        prefetcher.schedule = _capture_schedule  # type: ignore[method-assign]

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            responses = await asyncio.gather(
                *[
                    client.post(
                        "/api/sessions/start",
                        json={"total_exercises": 2},
                        headers=headers,
                    )
                    for _ in range(8)
                ],
            )

        status_codes = [resp.status_code for resp in responses]
        assert status_codes.count(201) == 1
        assert status_codes.count(409) == 7
        assert start_llm_calls == 1
        assert len(hooked_llm.calls) == 1
        assert len(scheduled_args) == 1

        async with session_factory() as verify_db:
            sessions_rows = (
                (
                    await verify_db.execute(
                        select(TrainingSession).where(
                            TrainingSession.user_id == USER_STRESS_START_ID,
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
                        select(Attempt).where(Attempt.user_id == USER_STRESS_START_ID),
                    )
                )
                .scalars()
                .all()
            )
            assert len(attempts_rows) == 1

            user_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_STRESS_START_ID),
                )
            ).scalar_one()
            # Strictly 1 LLM call deducted before prefetch; 7 rejected 409s charged 0 quota
            assert user_row.daily_llm_calls == 1

        # Now run the captured prefetch and verify it cleanly adds Attempt #2 (quota == 2)
        prefetcher.schedule = orig_schedule  # type: ignore[method-assign]
        orig_schedule(**scheduled_args[0])
        await asyncio.wait_for(prefetch_entered.wait(), timeout=5.0)
        release_prefetch.set()
        assert await prefetcher.wait_for(sessions_rows[0].id, timeout=5.0) is True

        async with session_factory() as after_db:
            final_attempts = (
                (
                    await after_db.execute(
                        select(Attempt).where(Attempt.session_id == sessions_rows[0].id),
                    )
                )
                .scalars()
                .all()
            )
            final_user = (
                await after_db.execute(
                    select(User).where(User.telegram_id == USER_STRESS_START_ID),
                )
            ).scalar_one()
            assert len(final_attempts) == 2
            assert final_user.daily_llm_calls == 2
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_generating_session_endpoint_isolation_stale_cleanup_and_user_isolation(
    migrated_test_db_url: str,
) -> None:
    """Verify 'generating' isolation on all endpoints, fresh 409, stale >2m cleanup & user_id."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_STALE_GEN_A_ID, USER_STALE_GEN_B_ID)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, words_a = await seed_user_with_words(
                setup_db,
                telegram_id=USER_STALE_GEN_A_ID,
                words_data=[("das Buch", "книга"), ("der Stift", "ручка")],
            )
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_STALE_GEN_B_ID,
                words_data=[("der Apfel", "яблуко"), ("die Birne", "груша")],
            )
            # Seed a fresh (< 2 min) 'generating' session for User A
            fresh_gen_a = TrainingSession(
                user_id=USER_STALE_GEN_A_ID,
                mode="mix",
                target_topic=None,
                total_exercises=2,
                status="generating",
                created_at=FIXED_NOW - timedelta(seconds=60),
            )
            setup_db.add(fresh_gen_a)
            await setup_db.commit()
            fresh_gen_a_id = fresh_gen_a.id
            word_a_id = words_a[0].id

        fake_llm = FakeLLMService()
        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )
        headers_a = build_tma_headers(USER_STALE_GEN_A_ID)
        headers_b = build_bot_headers(USER_STALE_GEN_B_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            # 1. Endpoint isolation for fresh 'generating' session
            assert (await client.get("/api/sessions/active", headers=headers_a)).status_code == 404
            assert (
                await client.post(f"/api/sessions/{fresh_gen_a_id}/hint", headers=headers_a)
            ).status_code == 409
            assert (
                await client.post(
                    f"/api/sessions/{fresh_gen_a_id}/answer",
                    json={"user_answer": "Das Buch."},
                    headers=headers_a,
                )
            ).status_code == 409
            assert (
                await client.post(f"/api/sessions/{fresh_gen_a_id}/abandon", headers=headers_a)
            ).status_code == 409
            # Fresh (< 2 min) 'generating' blocks /start with 409 and 0 LLM calls / 0 quota
            start_blocked = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers_a,
            )
            assert start_blocked.status_code == 409
            assert len(fake_llm.calls) == 0

            # Verify status was NOT silently changed by /abandon or any other endpoint
            async with session_factory() as check_db:
                row_a = (
                    await check_db.execute(
                        select(TrainingSession).where(TrainingSession.id == fresh_gen_a_id),
                    )
                ).scalar_one()
                assert row_a.status == "generating"
                u_a = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == USER_STALE_GEN_A_ID),
                    )
                ).scalar_one()
                assert u_a.daily_llm_calls == 0

            # 2. User B is completely unaffected by User A's 'generating' session
            start_b = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers_b,
            )
            assert start_b.status_code == 201
            await client.post(
                f"/api/sessions/{start_b.json()['session_id']}/abandon",
                headers=headers_b,
            )

            # 3. Age User A's 'generating' row beyond 2 min AND seed stale 'generating' for User B
            async with session_factory() as age_db:
                row_a = (
                    await age_db.execute(
                        select(TrainingSession).where(TrainingSession.id == fresh_gen_a_id),
                    )
                ).scalar_one()
                row_a.created_at = FIXED_NOW - timedelta(minutes=3)

                stale_gen_b = TrainingSession(
                    user_id=USER_STALE_GEN_B_ID,
                    mode="mix",
                    target_topic=None,
                    total_exercises=2,
                    status="generating",
                    created_at=FIXED_NOW - timedelta(minutes=5),
                )
                age_db.add(stale_gen_b)
                await age_db.commit()
                stale_gen_b_id = stale_gen_b.id

            # User A's /start cleans up ONLY User A's stale 'generating' row and succeeds (201)
            start_a_recovered = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers_a,
            )
            assert start_a_recovered.status_code == 201
            recovered_sid = start_a_recovered.json()["session_id"]
            assert recovered_sid != fresh_gen_a_id

            async with session_factory() as check_db:
                assert await check_db.get(TrainingSession, fresh_gen_a_id) is None
                # User B's stale 'generating' row must NOT be touched by User A!
                still_b = await check_db.get(TrainingSession, stale_gen_b_id)
                assert still_b is not None
                assert still_b.status == "generating"

            # Abandon recovered session so we can test stale 'generating' WITH an attempt (>0)
            await client.post(f"/api/sessions/{recovered_sid}/abandon", headers=headers_a)

            # 4. Stale 'generating' row WITH an existing Attempt must NOT be auto-deleted
            async with session_factory() as seed_with_attempt_db:
                stale_with_att = TrainingSession(
                    user_id=USER_STALE_GEN_A_ID,
                    mode="mix",
                    target_topic=None,
                    total_exercises=1,
                    status="generating",
                    created_at=FIXED_NOW - timedelta(minutes=5),
                )
                seed_with_attempt_db.add(stale_with_att)
                await seed_with_attempt_db.flush()
                seed_with_attempt_db.add(
                    Attempt(
                        session_id=stale_with_att.id,
                        user_id=USER_STALE_GEN_A_ID,
                        word_ids=[word_a_id],
                        exercise_type="translation",
                        level="B1",
                        grammar_topic=GRAMMAR_TOPICS["B1"][0],
                        question_payload=GeneratedExercise(
                            exercise_type="translation",
                            level="B1",
                            grammar_topic=GRAMMAR_TOPICS["B1"][0],
                            target_word_ids=[word_a_id],
                            instruction_ua="Переклади:",
                            task_text="Книга тут.",
                            hint_ua="Підказка",
                            reference_answer="Das Buch ist hier.",
                        ).model_dump(),
                        created_at=FIXED_NOW - timedelta(minutes=5),
                    ),
                )
                await seed_with_attempt_db.commit()
                stale_with_att_id = stale_with_att.id

            calls_before = len(fake_llm.calls)
            blocked_with_att = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers_a,
            )
            assert blocked_with_att.status_code == 409
            assert len(fake_llm.calls) == calls_before

            async with session_factory() as check_db:
                assert await check_db.get(TrainingSession, stale_with_att_id) is not None
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_llm_configuration_error_and_phase3_generating_drift_quota_policy(
    migrated_test_db_url: str,
) -> None:
    """Verify LLMConfigurationError refunds across /start, /answer, fallback, prefetch & drift."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_CONFIG_ERR_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_CONFIG_ERR_ID,
                words_data=[("das Haus", "будинок"), ("der Baum", "дерево")],
            )

        fake_llm = FakeLLMService()
        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )
        headers = build_bot_headers(USER_CONFIG_ERR_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            # 1. LLMConfigurationError on /start -> 503, 'generating' deleted, quota refunded to 0
            fake_llm.generation_errors.append(LLMConfigurationError("Missing API key"))
            start_503 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            assert start_503.status_code == 503

            async with session_factory() as check_db:
                assert (
                    await check_db.execute(
                        select(TrainingSession).where(
                            TrainingSession.user_id == USER_CONFIG_ERR_ID,
                        ),
                    )
                ).scalars().all() == []
                u = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == USER_CONFIG_ERR_ID),
                    )
                ).scalar_one()
                assert u.daily_llm_calls == 0

            # 2. Valid /start with total_exercises=2; queue LLMConfigurationError for prefetch #2
            # -> /start succeeds (quota=1), prefetch fails and refunds back to quota=1!
            orig_gen = fake_llm.generate_structured
            gen_calls = 0

            async def _fail_prefetch_with_config_err(**kwargs: Any) -> BaseModel:
                nonlocal gen_calls
                if kwargs.get("response_model") is GeneratedExercise:
                    gen_calls += 1
                    if gen_calls == 2:
                        raise LLMConfigurationError("Prefetch missing key")
                return await orig_gen(**kwargs)

            fake_llm.generate_structured = _fail_prefetch_with_config_err  # type: ignore[method-assign]
            start_ok = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers,
            )
            assert start_ok.status_code == 201
            sid = start_ok.json()["session_id"]
            await prefetcher.wait_for(sid, timeout=5.0)
            fake_llm.generate_structured = orig_gen  # type: ignore[method-assign]

            async with session_factory() as check_db:
                u = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == USER_CONFIG_ERR_ID),
                    )
                ).scalar_one()
                assert u.daily_llm_calls == 1  # Prefetch LLMConfigurationError refunded cleanly

            # 3. LLMConfigurationError on /answer evaluation -> 503, quota refunded (stays 1)
            fake_llm.evaluation_errors.append(LLMConfigurationError("Eval missing key"))
            ans_eval_503 = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Das Haus ist groß."},
                headers=headers,
            )
            assert ans_eval_503.status_code == 503

            async with session_factory() as check_db:
                u = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == USER_CONFIG_ERR_ID),
                    )
                ).scalar_one()
                assert u.daily_llm_calls == 1

            # 4. LLMConfigurationError on /answer fallback generation -> 503, ONLY 2nd call refunded
            # (1st evaluation call stays charged -> quota == 2!)
            fake_llm.generation_errors.append(LLMConfigurationError("Fallback missing key"))
            ans_fb_503 = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Das Haus ist groß."},
                headers=headers,
            )
            assert ans_fb_503.status_code == 503

            async with session_factory() as check_db:
                u = (
                    await check_db.execute(
                        select(User).where(User.telegram_id == USER_CONFIG_ERR_ID),
                    )
                ).scalar_one()
                assert u.daily_llm_calls == 2

            # Abandon session to test Phase-3 generating drift on /start
            await client.post(f"/api/sessions/{sid}/abandon", headers=headers)

        # 5. If 'generating' row disappears externally during Phase 2 -> Phase 3 returns 409
        # WITHOUT refunding the spent LLM quota (2 -> 3)!
        async def _delete_generating_during_phase_2(
            response_model: type[BaseModel],
            _call_index: int,
        ) -> None:
            if response_model is GeneratedExercise:
                async with session_factory() as ext_db:
                    await ext_db.execute(
                        delete(TrainingSession).where(
                            TrainingSession.user_id == USER_CONFIG_ERR_ID,
                            TrainingSession.status == "generating",
                        ),
                    )
                    await ext_db.commit()

        drift_app = _create_multiconn_sessions_app(
            session_factory,
            HookedFakeLLMService(on_call=_delete_generating_during_phase_2),
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )
        async with AsyncClient(
            transport=ASGITransport(app=drift_app),
            base_url="http://testserver",
        ) as client:
            drift_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers,
            )
            assert drift_resp.status_code == 409

        async with session_factory() as check_db:
            u = (
                await check_db.execute(
                    select(User).where(User.telegram_id == USER_CONFIG_ERR_ID),
                )
            ).scalar_one()
            assert u.daily_llm_calls == 3  # Phase-3 409 keeps spent LLM quota deducted
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: #50 evaluation_payload & idempotent /answer
# ---------------------------------------------------------------------------

USER_IDEMP_A_ID = 7_970_000_001
USER_IDEMP_B_ID = 7_970_000_002
USER_IDEMP_CONC_ACTIVE_ID = 7_970_000_003
USER_IDEMP_CONC_COMPLETED_ID = 7_970_000_004
USER_IDEMP_CONC_HINT_ID = 7_970_000_005
USER_IDEMP_PHASE3_CONFLICT_ID = 7_970_000_006


async def test_answer_attempt_id_http_422_validation_without_llm_or_quota(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
    fake_llm: FakeLLMService,
) -> None:
    """Invalid attempt_id values and unknown fields return 422 with 0 LLM calls and 0 quota."""
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[("das Buch", "книга")],
    )
    headers = build_tma_headers(USER_A_ID)

    start_resp = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 1},
        headers=headers,
    )
    assert start_resp.status_code == 201
    session_id = start_resp.json()["session_id"]

    calls_before = len(fake_llm.calls)
    invalid_payloads: list[dict[str, Any]] = [
        {"user_answer": "Das Buch.", "attempt_id": 0},
        {"user_answer": "Das Buch.", "attempt_id": -5},
        {"user_answer": "Das Buch.", "attempt_id": 2_147_483_648},
        {"user_answer": "Das Buch.", "attempt_id": True},
        {"user_answer": "Das Buch.", "attempt_id": False},
        {"user_answer": "Das Buch.", "attempt_id": 1.0},
        {"user_answer": "Das Buch.", "attempt_id": 1.5},
        {"user_answer": "Das Buch.", "attempt_id": "1"},
        {"user_answer": "Das Buch.", "attempt_id": 1, "extra_field": "nope"},
    ]
    for bad_payload in invalid_payloads:
        resp = await sessions_client.post(
            f"/api/sessions/{session_id}/answer",
            json=bad_payload,
            headers=headers,
        )
        assert resp.status_code == 422, f"Expected 422 for payload {bad_payload!r}"

    assert len(fake_llm.calls) == calls_before
    user_row = await db_session.get(User, USER_A_ID)
    assert user_row is not None
    assert user_row.daily_llm_calls == 1


async def test_answer_persists_full_evaluation_payload_with_word_filter_and_concurrent_hint(
    migrated_test_db_url: str,
) -> None:
    """Phase 3 persists full ExerciseEvaluation after word filtering & Phase-3 hint anti-cheat."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_IDEMP_CONC_HINT_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_IDEMP_CONC_HINT_ID,
                words_data=[("der Schlüssel", "ключ"), ("die Tür", "двері")],
                exercises_per_set=1,
            )

        session_id_box: dict[str, int | None] = {"session_id": None}
        headers = build_tma_headers(USER_IDEMP_CONC_HINT_ID)
        eval_started = asyncio.Event()
        release_eval = asyncio.Event()

        async def _pause_during_eval(response_model: type[BaseModel], _call_index: int) -> None:
            if response_model is ExerciseEvaluation:
                eval_started.set()
                await asyncio.wait_for(release_eval.wait(), timeout=5.0)

        hooked_llm = HookedFakeLLMService(on_call=_pause_during_eval)
        hooked_llm.extra_rating_word_ids = [999_999]
        hooked_llm.custom_rating_override = 4
        hooked_llm.evaluation_script = [
            {
                "is_correct": False,
                "grammar_score": 68,
                "corrected_answer": "Der Schlüssel öffnet die Tür.",
                "youtube_topic": "Akkusativ nach Verben A2",
                "summary_ua": "Зверни увагу на артикль у знахідному відмінку.",
            },
        ]
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers,
            )
            assert start_resp.status_code == 201
            sid = start_resp.json()["session_id"]
            aid = start_resp.json()["attempt_id"]
            session_id_box["session_id"] = sid

            # Before answering, evaluation_payload must be None
            async with session_factory() as before_db:
                attempt_before = await before_db.get(Attempt, aid)
                assert attempt_before is not None
                assert attempt_before.evaluation_payload is None

            answer_task = asyncio.create_task(
                client.post(
                    f"/api/sessions/{sid}/answer",
                    json={"user_answer": "Der Schlüssel öffnet der Tür.", "attempt_id": aid},
                    headers=headers,
                ),
            )
            await asyncio.wait_for(eval_started.wait(), timeout=5.0)

            # Call /hint while /answer is inside Phase 2 (LLM evaluation)
            hint_resp = await client.post(f"/api/sessions/{sid}/hint", headers=headers)
            assert hint_resp.status_code == 200
            release_eval.set()

            answer_resp = await answer_task
            assert answer_resp.status_code == 200
            body = answer_resp.json()
            assert body["used_hint"] is True

        async with session_factory() as verify_db:
            saved_attempt = await verify_db.get(Attempt, aid)
            assert saved_attempt is not None
            assert saved_attempt.evaluation_payload is not None
            assert saved_attempt.evaluation_payload == body["evaluation"]

            # Verify full ExerciseEvaluation structure, filtered word_ids, and min(rating, 2) cap
            revalidated = ExerciseEvaluation.model_validate(saved_attempt.evaluation_payload)
            assert revalidated.is_correct is False
            assert revalidated.grammar_score == 68
            assert revalidated.corrected_answer == "Der Schlüssel öffnet die Tür."
            assert len(revalidated.errors) == 1
            assert revalidated.youtube_topic == "Akkusativ nach Verben A2"
            assert revalidated.summary_ua == "Зверни увагу на артикль у знахідному відмінку."
            assert revalidated.word_ratings
            assert all(r.word_id in saved_attempt.word_ids for r in revalidated.word_ratings)
            assert all(r.word_id != 999_999 for r in revalidated.word_ratings)
            assert all(r.fsrs_rating <= 2 for r in revalidated.word_ratings)
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_answer_phase1_idempotent_replay_with_attempt_id_active_completed_and_isolation(
    migrated_test_db_url: str,
) -> None:
    """Phase 1 replay with attempt_id works for active & completed even at exhausted quota."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_IDEMP_A_ID, USER_IDEMP_B_ID)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_IDEMP_A_ID,
                words_data=[
                    ("der Bahnhof", "вокзал"),
                    ("die Fahrkarte", "квиток"),
                    ("das Gleis", "колія"),
                    ("der Koffer", "валіза"),
                ],
                exercises_per_set=2,
            )
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_IDEMP_B_ID,
                words_data=[("das Buch", "книга")],
            )

        fake_llm = FakeLLMService()
        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            daily_llm_limit=10,
            prefetcher=prefetcher,
        )
        headers_a = build_tma_headers(USER_IDEMP_A_ID)
        headers_b = build_tma_headers(USER_IDEMP_B_ID)

        schedule_calls = 0
        orig_schedule = prefetcher.schedule

        def _counting_schedule(**kwargs: Any) -> Any:
            nonlocal schedule_calls
            schedule_calls += 1
            return orig_schedule(**kwargs)

        prefetcher.schedule = _counting_schedule  # type: ignore[method-assign]

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 2},
                headers=headers_a,
            )
            assert start_resp.status_code == 201
            sid = start_resp.json()["session_id"]
            att1_id = start_resp.json()["attempt_id"]
            await prefetcher.wait_for(sid, timeout=5.0)

            # Use hint on attempt #1 so replay verifies used_hint=True & capped ratings
            hint_resp = await client.post(f"/api/sessions/{sid}/hint", headers=headers_a)
            assert hint_resp.status_code == 200

            ans1_resp = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Ich komme zum Bahnhof.", "attempt_id": att1_id},
                headers=headers_a,
            )
            assert ans1_resp.status_code == 200
            ans1_body = ans1_resp.json()
            assert ans1_body["status"] == "active"
            assert ans1_body["completed_exercises"] == 1
            assert ans1_body["used_hint"] is True
            assert ans1_body["summary"] is None
            att2_id = ans1_body["next_attempt_id"]
            assert att2_id is not None
            assert "reference_answer" not in ans1_body["next_exercise"]
            assert "hint_ua" not in ans1_body["next_exercise"]

            # Exhaust daily LLM quota to prove replay runs BEFORE quota reservation
            async with session_factory() as quota_db:
                u = await quota_db.get(User, USER_IDEMP_A_ID)
                assert u is not None
                u.daily_llm_calls = 10
                u.llm_calls_reset_date = FIXED_NOW.date()
                await quota_db.commit()

                cards_before = {
                    c.word_id: (c.reps, c.stability, c.difficulty, c.last_review)
                    for c in (
                        await quota_db.execute(
                            select(UserWordFSRS).where(UserWordFSRS.user_id == USER_IDEMP_A_ID),
                        )
                    )
                    .scalars()
                    .all()
                }
                logs_before = (
                    (
                        await quota_db.execute(
                            select(ReviewLog).where(ReviewLog.user_id == USER_IDEMP_A_ID),
                        )
                    )
                    .scalars()
                    .all()
                )

            llm_calls_before_replay = len(fake_llm.calls)
            schedules_before_replay = schedule_calls

            # Replay attempt #1 with leading/trailing whitespace while quota is exhausted
            replay1_resp = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "   Ich komme zum Bahnhof.  ", "attempt_id": att1_id},
                headers=headers_a,
            )
            assert replay1_resp.status_code == 200
            assert replay1_resp.json() == ans1_body
            assert len(fake_llm.calls) == llm_calls_before_replay
            assert schedule_calls == schedules_before_replay

            # Auth & user_id isolation checks on replay with valid attempt_id
            unauth_replay = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Ich komme zum Bahnhof.", "attempt_id": att1_id},
            )
            assert unauth_replay.status_code == 401

            cross_user_replay = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Ich komme zum Bahnhof.", "attempt_id": att1_id},
                headers=headers_b,
            )
            assert cross_user_replay.status_code == 404
            assert len(fake_llm.calls) == llm_calls_before_replay

            async with session_factory() as check_db:
                u = await check_db.get(User, USER_IDEMP_A_ID)
                assert u is not None
                assert u.daily_llm_calls == 10

                cards_after = {
                    c.word_id: (c.reps, c.stability, c.difficulty, c.last_review)
                    for c in (
                        await check_db.execute(
                            select(UserWordFSRS).where(UserWordFSRS.user_id == USER_IDEMP_A_ID),
                        )
                    )
                    .scalars()
                    .all()
                }
                assert cards_after == cards_before

                logs_after = (
                    (
                        await check_db.execute(
                            select(ReviewLog).where(ReviewLog.user_id == USER_IDEMP_A_ID),
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(logs_after) == len(logs_before)

                # Restore quota so we can complete exercise #2
                u.daily_llm_calls = 3
                await check_db.commit()

            ans2_resp = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Der Koffer ist schwer.", "attempt_id": att2_id},
                headers=headers_a,
            )
            assert ans2_resp.status_code == 200
            ans2_body = ans2_resp.json()
            assert ans2_body["status"] == "completed"
            assert ans2_body["completed_exercises"] == 2
            assert ans2_body["next_attempt_id"] is None
            assert ans2_body["next_exercise"] is None
            assert ans2_body["summary"] is not None

            # Exhaust quota again & snapshot FSRS + review_log
            async with session_factory() as quota_db:
                u = await quota_db.get(User, USER_IDEMP_A_ID)
                assert u is not None
                u.daily_llm_calls = 10
                await quota_db.commit()
                logs_count_completed = len(
                    (
                        await quota_db.execute(
                            select(ReviewLog).where(ReviewLog.user_id == USER_IDEMP_A_ID),
                        )
                    )
                    .scalars()
                    .all(),
                )

            llm_calls_after_complete = len(fake_llm.calls)

            # Replay final exercise #2 with attempt_id at exhausted quota -> exact 200 + summary
            replay2_resp = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "  Der Koffer ist schwer. ", "attempt_id": att2_id},
                headers=headers_a,
            )
            assert replay2_resp.status_code == 200
            assert replay2_resp.json() == ans2_body
            assert len(fake_llm.calls) == llm_calls_after_complete

            # Replay non-final exercise #1 AFTER session is already completed -> exact original
            # non-final response (status="active", completed_exercises=1, next_attempt_id=att2)
            replay1_after_complete = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Ich komme zum Bahnhof.", "attempt_id": att1_id},
                headers=headers_a,
            )
            assert replay1_after_complete.status_code == 200
            assert replay1_after_complete.json() == ans1_body
            assert len(fake_llm.calls) == llm_calls_after_complete

            async with session_factory() as final_db:
                u = await final_db.get(User, USER_IDEMP_A_ID)
                assert u is not None
                assert u.daily_llm_calls == 10
                logs_final = (
                    (
                        await final_db.execute(
                            select(ReviewLog).where(ReviewLog.user_id == USER_IDEMP_A_ID),
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(logs_final) == logs_count_completed
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_answer_phase1_with_attempt_id_conflict_guards_409_without_llm_or_quota(
    migrated_test_db_url: str,
) -> None:
    """All Phase 1 attempt_id conflict edge cases return 409 with 0 LLM calls and 0 quota."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_IDEMP_A_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, words = await seed_user_with_words(
                setup_db,
                telegram_id=USER_IDEMP_A_ID,
                words_data=[
                    ("das Haus", "будинок"),
                    ("der Garten", "сад"),
                    ("die Straße", "вулиця"),
                ],
                exercises_per_set=3,
            )
            word_id = words[0].id

        fake_llm = FakeLLMService()
        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            daily_llm_limit=30,
            prefetcher=prefetcher,
        )
        headers = build_tma_headers(USER_IDEMP_A_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            # Start 3-exercise session and wait for prefetched attempt #2
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 3},
                headers=headers,
            )
            assert start_resp.status_code == 201
            sid = start_resp.json()["session_id"]
            att1_id = start_resp.json()["attempt_id"]
            await prefetcher.wait_for(sid, timeout=5.0)

            async with session_factory() as check_db:
                attempts = (
                    (
                        await check_db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == sid)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(attempts) == 2
                att2_id = attempts[1].id
                user_before = await check_db.get(User, USER_IDEMP_A_ID)
                assert user_before is not None
                quota_before = user_before.daily_llm_calls

            calls_before = len(fake_llm.calls)

            # 1. Unknown attempt_id not belonging to this session -> 409
            resp_unknown = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Das Haus.", "attempt_id": 999_999_999},
                headers=headers,
            )
            assert resp_unknown.status_code == 409

            # 2. Future prefetched unfinished attempt (att2_id != current att1_id) -> 409
            resp_future = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Der Garten.", "attempt_id": att2_id},
                headers=headers,
            )
            assert resp_future.status_code == 409

            assert len(fake_llm.calls) == calls_before
            async with session_factory() as check_db:
                user_still = await check_db.get(User, USER_IDEMP_A_ID)
                assert user_still is not None
                assert user_still.daily_llm_calls == quota_before

            # Answer attempt #1 validly
            ans1_resp = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Das Haus ist neu.", "attempt_id": att1_id},
                headers=headers,
            )
            assert ans1_resp.status_code == 200
            await prefetcher.wait_for(sid, timeout=5.0)

            calls_after_ans1 = len(fake_llm.calls)
            async with session_factory() as check_db:
                user_after_ans1 = await check_db.get(User, USER_IDEMP_A_ID)
                assert user_after_ans1 is not None
                quota_after_ans1 = user_after_ans1.daily_llm_calls

            # 3. Already answered attempt #1 with DIFFERENT user_answer -> 409
            resp_mismatch = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Eine andere Antwort.", "attempt_id": att1_id},
                headers=headers,
            )
            assert resp_mismatch.status_code == 409

            # 4. Legacy pre-migration row (evaluation_payload IS NULL) with matching answer -> 409
            async with session_factory() as legacy_db:
                att1_row = await legacy_db.get(Attempt, att1_id)
                assert att1_row is not None
                saved_payload = att1_row.evaluation_payload
                att1_row.evaluation_payload = None
                await legacy_db.commit()

            resp_legacy = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Das Haus ist neu.", "attempt_id": att1_id},
                headers=headers,
            )
            assert resp_legacy.status_code == 409

            # Restore evaluation_payload, then simulate inconsistent DB state (active without next)
            async with session_factory() as inc_db:
                att1_row = await inc_db.get(Attempt, att1_id)
                assert att1_row is not None
                att1_row.evaluation_payload = saved_payload
                await inc_db.execute(
                    delete(Attempt).where(Attempt.session_id == sid, Attempt.id > att1_id),
                )
                await inc_db.commit()

            # 5. Inconsistent active session with missing next_attempt -> 409 (NOT 500!)
            resp_missing_next = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Das Haus ist neu.", "attempt_id": att1_id},
                headers=headers,
            )
            assert resp_missing_next.status_code == 409

            # 6. Abandoned session with matching attempt_id & user_answer -> 409
            abandon_resp = await client.post(f"/api/sessions/{sid}/abandon", headers=headers)
            assert abandon_resp.status_code == 200
            resp_abandoned = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Das Haus ist neu.", "attempt_id": att1_id},
                headers=headers,
            )
            assert resp_abandoned.status_code == 409

            # 7. Seed a 'generating' session & a 'completed' session with an unfinished attempt
            async with session_factory() as seed_db:
                gen_session = TrainingSession(
                    user_id=USER_IDEMP_A_ID,
                    mode="mix",
                    total_exercises=1,
                    status="generating",
                    created_at=FIXED_NOW,
                )
                comp_session = TrainingSession(
                    user_id=USER_IDEMP_A_ID,
                    mode="mix",
                    total_exercises=2,
                    status="completed",
                    created_at=FIXED_NOW,
                )
                seed_db.add_all([gen_session, comp_session])
                await seed_db.flush()
                unfinished_in_comp = Attempt(
                    session_id=comp_session.id,
                    user_id=USER_IDEMP_A_ID,
                    word_ids=[word_id],
                    exercise_type="translation",
                    level="B1",
                    grammar_topic=GRAMMAR_TOPICS["B1"][0],
                    question_payload=GeneratedExercise(
                        exercise_type="translation",
                        level="B1",
                        grammar_topic=GRAMMAR_TOPICS["B1"][0],
                        target_word_ids=[word_id],
                        instruction_ua="Переклади:",
                        task_text="Будинок великий.",
                        hint_ua="Підказка",
                        reference_answer="Das Haus ist groß.",
                    ).model_dump(),
                    user_answer=None,
                    evaluation_payload=None,
                    created_at=FIXED_NOW,
                )
                seed_db.add(unfinished_in_comp)
                await seed_db.commit()
                gen_sid = gen_session.id
                comp_sid = comp_session.id
                unfinished_comp_aid = unfinished_in_comp.id

            resp_generating = await client.post(
                f"/api/sessions/{gen_sid}/answer",
                json={"user_answer": "Das Haus ist neu.", "attempt_id": att1_id},
                headers=headers,
            )
            assert resp_generating.status_code == 409

            resp_unanswered_in_completed = await client.post(
                f"/api/sessions/{comp_sid}/answer",
                json={"user_answer": "Das Haus ist groß.", "attempt_id": unfinished_comp_aid},
                headers=headers,
            )
            assert resp_unanswered_in_completed.status_code == 409

            # Verify ZERO extra LLM calls and ZERO quota changes across all 409 guards
            assert len(fake_llm.calls) == calls_after_ans1
            async with session_factory() as check_db:
                user_final = await check_db.get(User, USER_IDEMP_A_ID)
                assert user_final is not None
                assert user_final.daily_llm_calls == quota_after_ans1
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_answer_phase1_without_attempt_id_completed_replay_and_active_no_false_replay(
    migrated_test_db_url: str,
) -> None:
    """Without attempt_id: active evaluates next exercise (same text); completed replays last."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_IDEMP_A_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_IDEMP_A_ID,
                words_data=[
                    ("die Frage", "питання"),
                    ("die Antwort", "відповідь"),
                    ("das Wort", "слово"),
                ],
                exercises_per_set=2,
            )

        fake_llm = FakeLLMService()
        test_app = _create_multiconn_sessions_app(
            session_factory,
            fake_llm,
            daily_llm_limit=10,
            prefetcher=prefetcher,
        )
        headers = build_bot_headers(USER_IDEMP_A_ID)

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
            sid = start_resp.json()["session_id"]
            att1_id = start_resp.json()["attempt_id"]
            await prefetcher.wait_for(sid, timeout=5.0)

            # Submit "Ich weiß nicht" on exercise #1 WITHOUT attempt_id
            ans1_resp = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Ich weiß nicht"},
                headers=headers,
            )
            assert ans1_resp.status_code == 200
            ans1_body = ans1_resp.json()
            assert ans1_body["attempt_id"] == att1_id
            assert ans1_body["status"] == "active"
            att2_id = ans1_body["next_attempt_id"]
            assert att2_id is not None and att2_id != att1_id

            eval_calls_after_1 = fake_llm.evaluation_counter

            # Submit IDENTICAL text "Ich weiß nicht" on exercise #2 WITHOUT attempt_id
            # -> MUST evaluate exercise #2 (NOT falsely replay exercise #1!)
            ans2_resp = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Ich weiß nicht"},
                headers=headers,
            )
            assert ans2_resp.status_code == 200
            ans2_body = ans2_resp.json()
            assert fake_llm.evaluation_counter == eval_calls_after_1 + 1
            assert ans2_body["attempt_id"] == att2_id
            assert ans2_body["status"] == "completed"
            assert ans2_body["completed_exercises"] == 2
            assert ans2_body["summary"] is not None

            # Exhaust daily LLM quota and snapshot review_log count
            async with session_factory() as quota_db:
                u = await quota_db.get(User, USER_IDEMP_A_ID)
                assert u is not None
                u.daily_llm_calls = 10
                u.llm_calls_reset_date = FIXED_NOW.date()
                await quota_db.commit()
                logs_count_before = len(
                    (
                        await quota_db.execute(
                            select(ReviewLog).where(ReviewLog.user_id == USER_IDEMP_A_ID),
                        )
                    )
                    .scalars()
                    .all(),
                )

            llm_calls_before = len(fake_llm.calls)

            # Replay completed session WITHOUT attempt_id with matching last answer -> 200 + summary
            replay_completed = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "  Ich weiß nicht  "},
                headers=headers,
            )
            assert replay_completed.status_code == 200
            assert replay_completed.json() == ans2_body
            assert len(fake_llm.calls) == llm_calls_before

            # Different answer on completed session without attempt_id -> 409
            mismatch_completed = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Etwas anderes."},
                headers=headers,
            )
            assert mismatch_completed.status_code == 409
            assert len(fake_llm.calls) == llm_calls_before

            # Legacy evaluation_payload IS NULL on completed last attempt -> 409
            async with session_factory() as legacy_db:
                att2_row = await legacy_db.get(Attempt, att2_id)
                assert att2_row is not None
                att2_row.evaluation_payload = None
                await legacy_db.commit()

            legacy_completed = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Ich weiß nicht"},
                headers=headers,
            )
            assert legacy_completed.status_code == 409

            # Completed session with zero answered attempts -> 409
            async with session_factory() as empty_comp_db:
                empty_comp = TrainingSession(
                    user_id=USER_IDEMP_A_ID,
                    mode="mix",
                    total_exercises=1,
                    status="completed",
                    created_at=FIXED_NOW,
                )
                empty_comp_db.add(empty_comp)
                await empty_comp_db.commit()
                empty_comp_sid = empty_comp.id

            resp_empty_comp = await client.post(
                f"/api/sessions/{empty_comp_sid}/answer",
                json={"user_answer": "Ich weiß nicht"},
                headers=headers,
            )
            assert resp_empty_comp.status_code == 409

            async with session_factory() as final_db:
                u = await final_db.get(User, USER_IDEMP_A_ID)
                assert u is not None
                assert u.daily_llm_calls == 10
                logs_count_after = len(
                    (
                        await final_db.execute(
                            select(ReviewLog).where(ReviewLog.user_id == USER_IDEMP_A_ID),
                        )
                    )
                    .scalars()
                    .all(),
                )
                assert logs_count_after == logs_count_before
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_answer_phase3_concurrent_duplicate_active_returns_200_without_double_updates(
    migrated_test_db_url: str,
) -> None:
    """Two concurrent identical /answer requests on active session -> both 200, zero duplicates."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_IDEMP_CONC_ACTIVE_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, words = await seed_user_with_words(
                setup_db,
                telegram_id=USER_IDEMP_CONC_ACTIVE_ID,
                words_data=[
                    ("der Bahnhof", "вокзал"),
                    ("die Fahrkarte", "квиток"),
                    ("der Koffer", "валіза"),
                    ("das Hotel", "готель"),
                ],
                exercises_per_set=3,
            )
            seeded_word_ids = [w.id for w in words]

        eval_arrivals = 0
        both_in_eval = asyncio.Event()
        barrier_enabled = False

        async def _sync_evals(response_model: type[BaseModel], _call_index: int) -> None:
            nonlocal eval_arrivals
            if barrier_enabled and response_model is ExerciseEvaluation:
                eval_arrivals += 1
                if eval_arrivals == 2:
                    both_in_eval.set()
                await asyncio.wait_for(both_in_eval.wait(), timeout=5.0)

        hooked_llm = HookedFakeLLMService(on_call=_sync_evals)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )
        headers = build_tma_headers(USER_IDEMP_CONC_ACTIVE_ID)

        schedule_calls = 0
        orig_schedule = prefetcher.schedule

        def _counting_schedule(**kwargs: Any) -> Any:
            nonlocal schedule_calls
            schedule_calls += 1
            return orig_schedule(**kwargs)

        prefetcher.schedule = _counting_schedule  # type: ignore[method-assign]

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 3},
                headers=headers,
            )
            assert start_resp.status_code == 201
            sid = start_resp.json()["session_id"]
            att1_id = start_resp.json()["attempt_id"]
            await prefetcher.wait_for(sid, timeout=5.0)
            assert schedule_calls == 1

            barrier_enabled = True
            resp_a, resp_b = await asyncio.gather(
                client.post(
                    f"/api/sessions/{sid}/answer",
                    json={"user_answer": "Ich fahre zum Bahnhof.", "attempt_id": att1_id},
                    headers=headers,
                ),
                client.post(
                    f"/api/sessions/{sid}/answer",
                    json={"user_answer": "  Ich fahre zum Bahnhof. ", "attempt_id": att1_id},
                    headers=headers,
                ),
            )
            await prefetcher.wait_for(sid, timeout=5.0)

        assert resp_a.status_code == 200
        assert resp_b.status_code == 200
        assert resp_a.json() == resp_b.json()
        assert resp_a.json()["status"] == "active"
        assert resp_a.json()["attempt_id"] == att1_id
        assert resp_a.json()["completed_exercises"] == 1
        assert resp_a.json()["next_attempt_id"] is not None
        assert resp_a.json()["summary"] is None
        # Only winner A triggered lookahead prefetch for #3 (1 from /start + 1 from winner A = 2)
        assert schedule_calls == 2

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
            # Attempts: #1 (answered), #2 (prefetched), #3 (prefetched by winner A) -> no duplicate
            assert len(attempts) == 3
            assert attempts[0].user_answer == "Ich fahre zum Bahnhof."
            assert attempts[0].evaluation_payload == resp_a.json()["evaluation"]
            assert attempts[1].user_answer is None
            assert attempts[2].user_answer is None

            cards = (
                (
                    await verify_db.execute(
                        select(UserWordFSRS).where(
                            UserWordFSRS.user_id == USER_IDEMP_CONC_ACTIVE_ID,
                            UserWordFSRS.word_id.in_(seeded_word_ids),
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert all(card.reps <= 1 for card in cards)
            assert sum(card.reps for card in cards) == len(attempts[0].word_ids)

            logs = (
                (
                    await verify_db.execute(
                        select(ReviewLog).where(ReviewLog.user_id == USER_IDEMP_CONC_ACTIVE_ID),
                    )
                )
                .scalars()
                .all()
            )
            assert len(logs) == len(attempts[0].word_ids)

            user_row = await verify_db.get(User, USER_IDEMP_CONC_ACTIVE_ID)
            assert user_row is not None
            # 1 (/start) + 1 (prefetch #2) + 2 (both concurrent /answer evals) + 1 (prefetch #3) = 5
            assert user_row.daily_llm_calls == 5
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_answer_phase3_concurrent_duplicate_completed_returns_200_without_double_updates(
    migrated_test_db_url: str,
) -> None:
    """Two concurrent identical /answer requests on final exercise -> both 200 with summary."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_IDEMP_CONC_COMPLETED_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, words = await seed_user_with_words(
                setup_db,
                telegram_id=USER_IDEMP_CONC_COMPLETED_ID,
                words_data=[("der Zug", "потяг"), ("die Reise", "подорож")],
                exercises_per_set=1,
            )
            seeded_word_ids = [w.id for w in words]

        eval_arrivals = 0
        both_in_eval = asyncio.Event()
        barrier_enabled = False

        async def _sync_evals(response_model: type[BaseModel], _call_index: int) -> None:
            nonlocal eval_arrivals
            if barrier_enabled and response_model is ExerciseEvaluation:
                eval_arrivals += 1
                if eval_arrivals == 2:
                    both_in_eval.set()
                await asyncio.wait_for(both_in_eval.wait(), timeout=5.0)

        hooked_llm = HookedFakeLLMService(on_call=_sync_evals)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )
        headers = build_bot_headers(USER_IDEMP_CONC_COMPLETED_ID)

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            start_resp = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers,
            )
            assert start_resp.status_code == 201
            sid = start_resp.json()["session_id"]

            barrier_enabled = True
            # Test concurrent duplicate WITHOUT attempt_id on final exercise
            resp_a, resp_b = await asyncio.gather(
                client.post(
                    f"/api/sessions/{sid}/answer",
                    json={"user_answer": "Der Zug fährt ab."},
                    headers=headers,
                ),
                client.post(
                    f"/api/sessions/{sid}/answer",
                    json={"user_answer": "Der Zug fährt ab."},
                    headers=headers,
                ),
            )

        assert resp_a.status_code == 200
        assert resp_b.status_code == 200
        assert resp_a.json() == resp_b.json()
        assert resp_a.json()["status"] == "completed"
        assert resp_a.json()["completed_exercises"] == 1
        assert resp_a.json()["next_attempt_id"] is None
        assert resp_a.json()["next_exercise"] is None
        assert resp_a.json()["summary"] is not None

        async with session_factory() as verify_db:
            attempts = (
                (await verify_db.execute(select(Attempt).where(Attempt.session_id == sid)))
                .scalars()
                .all()
            )
            assert len(attempts) == 1

            cards = (
                (
                    await verify_db.execute(
                        select(UserWordFSRS).where(
                            UserWordFSRS.user_id == USER_IDEMP_CONC_COMPLETED_ID,
                            UserWordFSRS.word_id.in_(seeded_word_ids),
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert all(card.reps <= 1 for card in cards)
            assert sum(card.reps for card in cards) == len(attempts[0].word_ids)

            logs = (
                (
                    await verify_db.execute(
                        select(ReviewLog).where(ReviewLog.user_id == USER_IDEMP_CONC_COMPLETED_ID),
                    )
                )
                .scalars()
                .all()
            )
            assert len(logs) == len(attempts[0].word_ids)

            user_row = await verify_db.get(User, USER_IDEMP_CONC_COMPLETED_ID)
            assert user_row is not None
            # 1 (/start) + 2 (both concurrent /answer evals stay charged) = 3
            assert user_row.daily_llm_calls == 3
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_answer_phase3_incompatible_conflicts_legacy_null_and_abandoned_return_409(
    migrated_test_db_url: str,
) -> None:
    """Phase 3 returns 409 & rolls back when attempt has evaluation_payload=None or abandoned."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    test_ids = (USER_IDEMP_PHASE3_CONFLICT_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            await seed_user_with_words(
                setup_db,
                telegram_id=USER_IDEMP_PHASE3_CONFLICT_ID,
                words_data=[("der Tisch", "стіл"), ("der Stuhl", "стілець")],
                exercises_per_set=1,
            )

        headers = build_tma_headers(USER_IDEMP_PHASE3_CONFLICT_ID)
        mutation_mode: dict[str, str] = {"mode": "legacy_null"}
        target_ids: dict[str, int] = {}

        async def _mutate_during_eval(response_model: type[BaseModel], _call_index: int) -> None:
            if response_model is not ExerciseEvaluation:
                return
            async with session_factory() as ext_db:
                att = await ext_db.get(Attempt, target_ids["attempt_id"])
                sess = await ext_db.get(TrainingSession, target_ids["session_id"])
                assert att is not None and sess is not None
                if mutation_mode["mode"] == "legacy_null":
                    att.user_answer = "Der Tisch ist groß."
                    att.evaluation_payload = None
                    sess.status = "completed"
                elif mutation_mode["mode"] == "abandoned_same_answer":
                    att.user_answer = "Der Stuhl ist alt."
                    att.evaluation_payload = {
                        "is_correct": True,
                        "grammar_score": 90,
                        "corrected_answer": "Der Stuhl ist alt.",
                        "word_ratings": [],
                        "errors": [],
                        "youtube_topic": "Präsens A1",
                        "summary_ua": "Добре.",
                    }
                    sess.status = "abandoned"
                await ext_db.commit()

        hooked_llm = HookedFakeLLMService(on_call=_mutate_during_eval)
        test_app = _create_multiconn_sessions_app(
            session_factory,
            hooked_llm,
            daily_llm_limit=20,
            prefetcher=prefetcher,
        )

        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            # Case 1: Same user_answer written during Phase 2, but evaluation_payload IS NULL -> 409
            start_1 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers,
            )
            assert start_1.status_code == 201
            target_ids["session_id"] = start_1.json()["session_id"]
            target_ids["attempt_id"] = start_1.json()["attempt_id"]
            mutation_mode["mode"] = "legacy_null"

            resp_1 = await client.post(
                f"/api/sessions/{target_ids['session_id']}/answer",
                json={
                    "user_answer": "Der Tisch ist groß.",
                    "attempt_id": target_ids["attempt_id"],
                },
                headers=headers,
            )
            assert resp_1.status_code == 409

            # Case 2: Same user_answer + valid evaluation_payload, but session became abandoned
            start_2 = await client.post(
                "/api/sessions/start",
                json={"total_exercises": 1},
                headers=headers,
            )
            assert start_2.status_code == 201
            target_ids["session_id"] = start_2.json()["session_id"]
            target_ids["attempt_id"] = start_2.json()["attempt_id"]
            mutation_mode["mode"] = "abandoned_same_answer"

            resp_2 = await client.post(
                f"/api/sessions/{target_ids['session_id']}/answer",
                json={
                    "user_answer": "Der Stuhl ist alt.",
                    "attempt_id": target_ids["attempt_id"],
                },
                headers=headers,
            )
            assert resp_2.status_code == 409

        async with session_factory() as verify_db:
            logs = (
                (
                    await verify_db.execute(
                        select(ReviewLog).where(
                            ReviewLog.user_id == USER_IDEMP_PHASE3_CONFLICT_ID,
                        ),
                    )
                )
                .scalars()
                .all()
            )
            assert logs == []
    finally:
        await prefetcher.shutdown()
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_session_answer_records_attempt_id_enforces_hint_cap_and_avoids_replay_duplicates(
    sessions_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """POST /sessions/{id}/answer writes ReviewLog.attempt_id (duration_ms=None), caps hint,
    and idempotent replay does not duplicate ReviewLog rows."""
    await seed_user_with_words(
        db_session,
        telegram_id=USER_A_ID,
        words_data=[
            ("der Bahnhof", "вокзал"),
            ("die Abfahrt", "відправлення"),
            ("das Gleis", "колія"),
        ],
        exercises_per_set=2,
    )
    headers = build_tma_headers(USER_A_ID)

    start_resp = await sessions_client.post(
        "/api/sessions/start",
        json={"total_exercises": 2},
        headers=headers,
    )
    assert start_resp.status_code == 201
    sid = start_resp.json()["session_id"]
    attempt_1_id = start_resp.json()["attempt_id"]

    # Exercise 1: request hint first -> backend must cap review_log.rating <= 2 AND set attempt_id
    hint_resp = await sessions_client.post(f"/api/sessions/{sid}/hint", headers=headers)
    assert hint_resp.status_code == 200
    assert hint_resp.json()["used_hint"] is True

    answer_1 = await sessions_client.post(
        f"/api/sessions/{sid}/answer",
        json={"user_answer": "Ich bin am Bahnhof.", "attempt_id": attempt_1_id},
        headers=headers,
    )
    assert answer_1.status_code == 200
    assert answer_1.json()["used_hint"] is True
    attempt_2_id = answer_1.json()["next_attempt_id"]
    assert attempt_2_id is not None

    # Idempotent replay for exercise 1 must return 200 and NOT add duplicate review_log rows
    replay_1 = await sessions_client.post(
        f"/api/sessions/{sid}/answer",
        json={"user_answer": "Ich bin am Bahnhof.", "attempt_id": attempt_1_id},
        headers=headers,
    )
    assert replay_1.status_code == 200
    assert replay_1.json() == answer_1.json()

    # Exercise 2 (final, no hint): completes session and links ReviewLog to attempt_2_id
    answer_2 = await sessions_client.post(
        f"/api/sessions/{sid}/answer",
        json={"user_answer": "Der Zug fährt von Gleis 3 ab.", "attempt_id": attempt_2_id},
        headers=headers,
    )
    assert answer_2.status_code == 200
    assert answer_2.json()["status"] == "completed"

    # Idempotent replay for completed exercise 2 must NOT add duplicate review_log rows
    replay_2 = await sessions_client.post(
        f"/api/sessions/{sid}/answer",
        json={"user_answer": "Der Zug fährt von Gleis 3 ab.", "attempt_id": attempt_2_id},
        headers=headers,
    )
    assert replay_2.status_code == 200
    assert replay_2.json() == answer_2.json()

    logs_1 = (
        (
            await db_session.execute(
                select(ReviewLog)
                .where(ReviewLog.user_id == USER_A_ID, ReviewLog.attempt_id == attempt_1_id)
                .order_by(ReviewLog.id.asc()),
            )
        )
        .scalars()
        .all()
    )
    logs_2 = (
        (
            await db_session.execute(
                select(ReviewLog)
                .where(ReviewLog.user_id == USER_A_ID, ReviewLog.attempt_id == attempt_2_id)
                .order_by(ReviewLog.id.asc()),
            )
        )
        .scalars()
        .all()
    )
    all_logs = (
        (await db_session.execute(select(ReviewLog).where(ReviewLog.user_id == USER_A_ID)))
        .scalars()
        .all()
    )

    assert len(logs_1) == len(answer_1.json()["evaluation"]["word_ratings"])
    assert len(logs_1) > 0
    assert all(log.source == "session" for log in logs_1)
    assert all(log.attempt_id == attempt_1_id for log in logs_1)
    assert all(log.duration_ms is None for log in logs_1)
    assert all(log.rating <= 2 for log in logs_1)

    assert len(logs_2) == len(answer_2.json()["evaluation"]["word_ratings"])
    assert len(logs_2) > 0
    assert all(log.source == "session" for log in logs_2)
    assert all(log.attempt_id == attempt_2_id for log in logs_2)
    assert all(log.duration_ms is None for log in logs_2)

    assert len(all_logs) == len(logs_1) + len(logs_2)


async def test_session_call_sites_pass_exact_call_type_and_user_id(
    migrated_test_db_url: str,
) -> None:
    """Verify /start, prefetch, /answer (eval + fallback), and batch pass call_type & user_id."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    fake_llm = FakeLLMService()
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    app = _create_multiconn_sessions_app(session_factory, fake_llm)
    app.state.session_prefetcher = prefetcher
    app.dependency_overrides[get_session_prefetcher] = lambda: prefetcher

    uid = 7_300_000_701
    try:
        sample_words = [
            ("der Zug", "потяг"),
            ("der Bahnhof", "вокзал"),
            ("die Verspätung", "затримка"),
            ("das Treffen", "зустріч"),
        ]
        async with session_factory() as db:
            await db.execute(delete(User).where(User.telegram_id == uid))
            await seed_user_with_words(
                db,
                telegram_id=uid,
                words_data=sample_words,
                level="A2",
            )
            await db.commit()

            # 1. Batch helper explicitly passes exercise_generate_batch + user_id
            plans = await plan_session_exercises(
                db,
                uid,
                total_exercises=2,
                level="A2",
                mode="mix",
                target_topic=None,
                now=FIXED_NOW,
            )
            await generate_exercises_batch_for_session(
                fake_llm,  # type: ignore[arg-type]
                level="A2",
                plans=plans,
                user_id=uid,
            )

        assert fake_llm.calls[-1].call_type == "exercise_generate_batch"
        assert fake_llm.calls[-1].user_id == uid
        fake_llm.calls.clear()

        headers = build_bot_headers(uid)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 2. /start (exercise_generate) + background prefetch (exercise_generate)
            start_resp = await client.post(
                "/api/sessions/start",
                json={"mode": "mix", "total_exercises": 3},
                headers=headers,
            )
            assert start_resp.status_code == 201
            sid = start_resp.json()["session_id"]
            await prefetcher.wait_for(sid, timeout=5.0)

            assert [(c.call_type, c.user_id) for c in fake_llm.calls] == [
                ("exercise_generate", uid),
                ("exercise_generate", uid),
            ]
            fake_llm.calls.clear()

            # Remove prefetched attempt #2 to force synchronous fallback generation on /answer
            async with session_factory() as db:
                attempts = (
                    (
                        await db.execute(
                            select(Attempt)
                            .where(Attempt.session_id == sid)
                            .order_by(Attempt.id.asc()),
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(attempts) == 2
                await db.delete(attempts[1])
                await db.commit()

            # 3. /answer runs answer_evaluate + fallback exercise_generate, then schedules prefetch
            ans_resp = await client.post(
                f"/api/sessions/{sid}/answer",
                json={"user_answer": "Ich bin am Bahnhof."},
                headers=headers,
            )
            assert ans_resp.status_code == 200
            await prefetcher.wait_for(sid, timeout=5.0)

            assert [(c.call_type, c.user_id) for c in fake_llm.calls] == [
                ("answer_evaluate", uid),
                ("exercise_generate", uid),
                ("exercise_generate", uid),
            ]
    finally:
        await prefetcher.shutdown()
        async with session_factory() as db:
            await db.execute(delete(User).where(User.telegram_id == uid))
            await db.commit()
        await engine.dispose()


async def test_record_llm_usage_uses_independent_session_and_handles_missing_user(
    migrated_test_db_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DB recorder commits in its own short session and safely logs FK errors on unknown user."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    uid = 7_300_000_702
    missing_uid = 7_300_000_799

    try:
        async with session_factory() as db:
            await db.execute(delete(LLMUsageLog).where(LLMUsageLog.user_id == uid))
            await db.execute(delete(User).where(User.telegram_id.in_((uid, missing_uid))))
            db.add(User(telegram_id=uid))
            await db.commit()

        # Simulate a caller opening a transaction and rolling it back;
        # record_llm_usage must commit independently and survive caller rollback!
        async with session_factory() as caller_db:
            caller_db.add(Deck(owner_id=uid, title="Rolled Back Deck", level="A1"))
            await caller_db.flush()
            await record_llm_usage(
                LLMUsageRecord(
                    user_id=uid,
                    call_type="exercise_generate",
                    model="independent-model",
                    prompt_tokens=111,
                    prompt_cache_hit_tokens=64,
                    completion_tokens=22,
                    total_tokens=133,
                    duration_ms=190,
                    parse_succeeded=True,
                ),
                session_factory=session_factory,
            )
            await caller_db.rollback()

        async with session_factory() as verify_db:
            decks = (
                (await verify_db.execute(select(Deck).where(Deck.owner_id == uid))).scalars().all()
            )
            assert decks == []

            logs = (
                (await verify_db.execute(select(LLMUsageLog).where(LLMUsageLog.user_id == uid)))
                .scalars()
                .all()
            )
            assert len(logs) == 1
            assert logs[0].call_type == "exercise_generate"
            assert logs[0].model == "independent-model"
            assert logs[0].prompt_tokens == 111
            assert logs[0].prompt_cache_hit_tokens == 64
            assert logs[0].completion_tokens == 22
            assert logs[0].total_tokens == 133
            assert logs[0].duration_ms == 190
            assert logs[0].parse_succeeded is True

        # Missing user_id violates FK -> logged as warning, must NOT raise
        with caplog.at_level("WARNING", logger="app.db.llm_usage"):
            await record_llm_usage(
                LLMUsageRecord(
                    user_id=missing_uid,
                    call_type="other",
                    model="independent-model",
                    prompt_tokens=10,
                    prompt_cache_hit_tokens=None,
                    completion_tokens=5,
                    total_tokens=15,
                    duration_ms=50,
                    parse_succeeded=True,
                ),
                session_factory=session_factory,
            )
        assert "Failed to persist llm_usage_log row" in caplog.text
    finally:
        async with session_factory() as db:
            await db.execute(delete(LLMUsageLog).where(LLMUsageLog.user_id == uid))
            await db.execute(delete(User).where(User.telegram_id.in_((uid, missing_uid))))
            await db.commit()
        await engine.dispose()


async def test_sessions_and_prefetch_persist_llm_usage_log_with_user_isolation(
    migrated_test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real get_llm_service + task-scoped SessionPrefetcher persist isolated rows per user_id."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    prefetcher = SessionPrefetcher(session_factory=session_factory)
    uid_a = 7_300_000_801
    uid_b = 7_300_000_802
    mock_base_url = "https://mock-sessions-usage.test/v1"
    mock_endpoint = f"{mock_base_url}/chat/completions"
    mock_model = "sessions-usage-model"

    monkeypatch.setenv("DATABASE_URL", migrated_test_db_url)
    get_settings.cache_clear()
    await dispose_engine()

    test_settings = Settings(
        _env_file=None,
        app_env="test",
        database_url=migrated_test_db_url,
        bot_token=TEST_BOT_TOKEN,
        internal_api_key=TEST_INTERNAL_API_KEY,
        llm_base_url=mock_base_url,
        llm_api_key="sk-sessions-usage-test-key",
        llm_model=mock_model,
        daily_llm_limit=50,
    )
    app = create_app(settings=test_settings)
    app.state.session_prefetcher = prefetcher

    async def _override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    # Deliberately do NOT override get_llm_service so production DB recorder runs end-to-end!
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_session_prefetcher] = lambda: prefetcher
    app.dependency_overrides[get_utc_now] = lambda: FIXED_NOW

    fake_builder = FakeLLMService()

    def _mock_provider(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_prompt = next(
            (m["content"] for m in body["messages"] if m["role"] == "user"),
            "",
        )
        if "- expected target_word_ids:" in user_prompt:
            fake_builder.generation_counter += 1
            payload = fake_builder._build_generated_exercise(
                user_prompt,
                fake_builder.generation_counter,
            ).model_dump_json()
            usage = {
                "prompt_tokens": 220,
                "prompt_cache_hit_tokens": 128,
                "completion_tokens": 75,
                "total_tokens": 295,
            }
        else:
            fake_builder.evaluation_counter += 1
            payload = fake_builder._build_evaluation(
                user_prompt,
                fake_builder.evaluation_counter,
            ).model_dump_json()
            usage = {
                "prompt_tokens": 310,
                "prompt_tokens_details": {"cached_tokens": 192},
                "completion_tokens": 90,
                "total_tokens": 400,
            }
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-sessions-usage",
                "object": "chat.completion",
                "created": 1_777_000_000,
                "model": mock_model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": payload},
                        "finish_reason": "stop",
                    },
                ],
                "usage": usage,
            },
        )

    try:
        sample_words = [
            ("der Zug", "потяг"),
            ("der Bahnhof", "вокзал"),
            ("die Verspätung", "затримка"),
            ("das Treffen", "зустріч"),
        ]
        async with session_factory() as db:
            await db.execute(delete(LLMUsageLog).where(LLMUsageLog.user_id.in_((uid_a, uid_b))))
            await db.execute(delete(User).where(User.telegram_id.in_((uid_a, uid_b))))
            await seed_user_with_words(
                db,
                telegram_id=uid_a,
                words_data=sample_words,
                level="A2",
            )
            await seed_user_with_words(
                db,
                telegram_id=uid_b,
                words_data=sample_words,
                level="B1",
            )
            await db.commit()

        with respx.mock(assert_all_called=True) as mock:
            mock.post(mock_endpoint).mock(side_effect=_mock_provider)
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                # Start sessions for User A & B concurrently (each triggers /start + prefetch)
                start_a, start_b = await asyncio.gather(
                    client.post(
                        "/api/sessions/start",
                        json={"mode": "mix", "total_exercises": 2},
                        headers=build_bot_headers(uid_a),
                    ),
                    client.post(
                        "/api/sessions/start",
                        json={"mode": "mix", "total_exercises": 2},
                        headers=build_bot_headers(uid_b),
                    ),
                )
                assert start_a.status_code == 201
                assert start_b.status_code == 201
                sid_a = start_a.json()["session_id"]
                sid_b = start_b.json()["session_id"]

                await asyncio.gather(
                    prefetcher.wait_for(sid_a, timeout=5.0),
                    prefetcher.wait_for(sid_b, timeout=5.0),
                )

                # Submit answer #1 for both users concurrently
                ans_a, ans_b = await asyncio.gather(
                    client.post(
                        f"/api/sessions/{sid_a}/answer",
                        json={"user_answer": "Der Zug kommt pünktlich."},
                        headers=build_bot_headers(uid_a),
                    ),
                    client.post(
                        f"/api/sessions/{sid_b}/answer",
                        json={"user_answer": "Der Zug hat Verspätung."},
                        headers=build_bot_headers(uid_b),
                    ),
                )
                assert ans_a.status_code == 200
                assert ans_b.status_code == 200

        async with session_factory() as db:
            logs_a = (
                (
                    await db.execute(
                        select(LLMUsageLog)
                        .where(LLMUsageLog.user_id == uid_a)
                        .order_by(LLMUsageLog.id.asc()),
                    )
                )
                .scalars()
                .all()
            )
            logs_b = (
                (
                    await db.execute(
                        select(LLMUsageLog)
                        .where(LLMUsageLog.user_id == uid_b)
                        .order_by(LLMUsageLog.id.asc()),
                    )
                )
                .scalars()
                .all()
            )

        # Each user ran: /start (exercise_generate) + task-scoped prefetch (exercise_generate)
        # + /answer (answer_evaluate) -> strictly 3 isolated rows per user!
        for uid, user_logs in ((uid_a, logs_a), (uid_b, logs_b)):
            assert len(user_logs) == 3
            assert all(row.user_id == uid for row in user_logs)
            assert all(row.model == mock_model for row in user_logs)
            assert all(row.parse_succeeded is True for row in user_logs)
            assert all(row.duration_ms is not None and row.duration_ms >= 0 for row in user_logs)

            gen_rows = [r for r in user_logs if r.call_type == "exercise_generate"]
            eval_rows = [r for r in user_logs if r.call_type == "answer_evaluate"]
            assert len(gen_rows) == 2
            assert len(eval_rows) == 1
            for row in gen_rows:
                assert row.prompt_tokens == 220
                assert row.prompt_cache_hit_tokens == 128
                assert row.completion_tokens == 75
                assert row.total_tokens == 295
            assert eval_rows[0].prompt_tokens == 310
            assert eval_rows[0].prompt_cache_hit_tokens == 192
            assert eval_rows[0].completion_tokens == 90
            assert eval_rows[0].total_tokens == 400
    finally:
        await prefetcher.shutdown()
        async with session_factory() as db:
            await db.execute(delete(LLMUsageLog).where(LLMUsageLog.user_id.in_((uid_a, uid_b))))
            await db.execute(delete(User).where(User.telegram_id.in_((uid_a, uid_b))))
            await db.commit()
        await dispose_engine()
        await engine.dispose()
        get_settings.cache_clear()
