"""Unit and PostgreSQL integration tests for LLM vocabulary enrichment and Partizip II."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.api.deps import get_llm_service, get_utc_now
from app.api.sessions import get_llm_service as sessions_get_llm_service
from app.config import Settings, get_settings
from app.core.auth import TELEGRAM_WEBAPP_HMAC_KEY
from app.core.llm_service import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMInvalidResponseError,
    LLMRequestError,
    LLMService,
    LLMUnavailableError,
)
from app.core.rate_limit import DailyLLMLimitExceededError, check_and_increment_llm_quota
from app.core.vocab_enrichment import (
    ALLOWED_CEFR_LEVELS,
    ALLOWED_NOUN_ARTICLES,
    AUTO_ENRICH_MAX_WORDS,
    DEFAULT_ENRICH_BATCH_SIZE,
    MAX_EXAMPLE_DE_LENGTH,
    MAX_GRAMMAR_NOTE_LENGTH,
    MAX_TRANSLATION_EN_LENGTH,
    MAX_WORD_DE_LENGTH,
    EnrichmentResult,
    WordEnrichmentBatchResponse,
    WordEnrichmentLLMItem,
    _run_cli,
    build_enrichment_prompts,
    count_words_needing_enrichment,
    enrich_user_vocabulary,
    format_noun_with_article,
    has_leading_definite_article,
    normalize_cefr_level,
    normalize_noun_article,
    normalize_part_of_speech,
    sanitize_example_de,
    sanitize_grammar_note,
    sanitize_partizip_ii,
    sanitize_translation_en,
    select_word_ids_for_enrichment,
)
from app.core.vocab_enrichment import main as cli_main
from app.db.base import create_async_db_engine, create_session_factory, dispose_engine, get_db
from app.db.models import Deck, LLMUsageLog, User, UserWordFSRS, Word
from app.db.users import DEFAULT_DECK_LEVEL, DEFAULT_DECK_TITLE
from app.main import create_app

TEST_BOT_TOKEN = "123456789:AAH_enrich_test_bot_token_secret_XYZ"
TEST_INTERNAL_API_KEY = "enrich-test-internal-api-key-987654"
FIXED_NOW = datetime(2026, 8, 12, 14, 0, 0, tzinfo=UTC)
FIXED_NOW_TS = int(FIXED_NOW.timestamp())

USER_A_ID = 7_500_000_001
USER_B_ID = 7_500_000_002
SHEET_ID = "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms"


def build_tma_headers(
    telegram_id: int,
    *,
    bot_token: str = TEST_BOT_TOKEN,
    auth_date: int = FIXED_NOW_TS,
) -> dict[str, str]:
    """Build a valid HMAC-SHA256 ``Authorization: tma <initData>`` header."""
    fields: dict[str, str] = {
        "user": json.dumps(
            {"id": telegram_id, "first_name": "Оксана", "language_code": "uk"},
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
    pairs = [*fields.items(), ("hash", digest)]
    return {"Authorization": f"tma {urlencode(pairs, encoding='utf-8')}"}


def build_bot_headers(
    telegram_id: int,
    *,
    api_key: str = TEST_INTERNAL_API_KEY,
) -> dict[str, str]:
    """Build valid internal bot authentication headers."""
    return {
        "X-Internal-API-Key": api_key,
        "X-Telegram-User-Id": str(telegram_id),
    }


def _extract_prompt_words(user_prompt: str | None) -> list[dict[str, Any]]:
    assert user_prompt is not None
    json_start = user_prompt.index("{")
    parsed = json.loads(user_prompt[json_start:])
    return list(parsed["words"])


@dataclass
class FakeEnrichmentLLM:
    """Deterministic in-memory LLM stub for vocabulary enrichment tests."""

    handler: Callable[[list[dict[str, Any]], int], WordEnrichmentBatchResponse]
    calls: list[list[dict[str, Any]]] = field(default_factory=list)
    telemetry: list[tuple[str | None, int | None]] = field(default_factory=list)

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
        del messages, system_prompt, temperature, max_tokens
        assert response_model is WordEnrichmentBatchResponse
        words_batch = _extract_prompt_words(user_prompt)
        call_index = len(self.calls)
        self.calls.append(words_batch)
        self.telemetry.append((call_type, user_id))
        return self.handler(words_batch, call_index)


async def _seed_user_and_deck(
    db_session: AsyncSession,
    user_id: int,
    *,
    daily_llm_calls: int = 0,
    llm_calls_reset_date: date | None = None,
) -> tuple[User, Deck]:
    user = await db_session.get(User, user_id)
    if user is None:
        user = User(
            telegram_id=user_id,
            daily_llm_calls=daily_llm_calls,
            llm_calls_reset_date=llm_calls_reset_date,
        )
        db_session.add(user)
        await db_session.flush()
    else:
        user.daily_llm_calls = daily_llm_calls
        user.llm_calls_reset_date = llm_calls_reset_date
        await db_session.flush()

    deck = (
        await db_session.execute(
            select(Deck).where(Deck.owner_id == user_id, Deck.title == DEFAULT_DECK_TITLE).limit(1),
        )
    ).scalar_one_or_none()
    if deck is None:
        deck = Deck(owner_id=user_id, title=DEFAULT_DECK_TITLE, level=DEFAULT_DECK_LEVEL)
        db_session.add(deck)
        await db_session.flush()
    return user, deck


async def _add_word(
    db_session: AsyncSession,
    *,
    deck_id: int,
    word_de: str,
    translation_ua: str,
    translation_en: str | None = None,
    part_of_speech: str | None = None,
    partizip_ii: str | None = None,
    cefr_level: str | None = None,
    example_de: str | None = None,
    grammar_note: str | None = None,
) -> Word:
    word = Word(
        deck_id=deck_id,
        word_de=word_de,
        translation_ua=translation_ua,
        translation_en=translation_en,
        part_of_speech=part_of_speech,
        partizip_ii=partizip_ii,
        cefr_level=cefr_level,
        example_de=example_de,
        grammar_note=grammar_note,
        source="text",
    )
    db_session.add(word)
    await db_session.flush()
    return word


def _build_test_client_app(
    db_session: AsyncSession,
    *,
    llm_override: Any | None = None,
    llm_api_key: str | None = "test-llm-key",
    daily_llm_limit: int = 50,
) -> Any:
    test_app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            database_url=None,
            bot_token=TEST_BOT_TOKEN,
            internal_api_key=TEST_INTERNAL_API_KEY,
            llm_api_key=llm_api_key,
            daily_llm_limit=daily_llm_limit,
        ),
    )

    async def _override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    test_app.dependency_overrides[get_db] = _override_get_db
    test_app.dependency_overrides[get_utc_now] = lambda: FIXED_NOW
    if llm_override is not None:
        test_app.dependency_overrides[get_llm_service] = lambda: llm_override
    return test_app


# ---------------------------------------------------------------------------
# Offline unit tests: normalization, sanitization, schemas, prompts, CLI
# ---------------------------------------------------------------------------


def test_shared_get_llm_service_dependency_identity() -> None:
    assert get_llm_service is sessions_get_llm_service


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("verb", "verb"),
        ("  VERB  ", "verb"),
        ("Noun", "noun"),
        ("Adjective", "adjective"),
        ("ADVERB", "adverb"),
        ("phrase", "phrase"),
        ("other", "other"),
        ("preposition", "other"),
        ("conjunction", "other"),
        ("   ", None),
        (None, None),
    ],
)
def test_normalize_part_of_speech(raw: str | None, expected: str | None) -> None:
    assert normalize_part_of_speech(raw) == expected


@pytest.mark.parametrize(
    ("raw", "pos", "expected"),
    [
        ("hat gegeben", "verb", "hat gegeben"),
        ("ist gekommen", "verb", "ist gekommen"),
        ("  Hat   begonnen  ", "verb", "hat begonnen"),
        ("IST   aufgestanden", "verb", "ist aufgestanden"),
        ("hat sich gefreut", "verb", "hat sich gefreut"),
        ("hat geäußert", "verb", "hat geäußert"),
        ("hat gegeben", "noun", None),
        ("ist gekommen", "adjective", None),
        ("hat gegeben", "other", None),
        ("hat gegeben", None, None),
        ("gegeben", "verb", None),
        ("hat", "verb", None),
        ("ist   ", "verb", None),
        ("hat ...", "verb", None),
        ("haben gegeben", "verb", None),
        ("sein gekommen", "verb", None),
        ("", "verb", None),
        ("   ", "verb", None),
        (None, "verb", None),
    ],
)
def test_sanitize_partizip_ii(raw: str | None, pos: str | None, expected: str | None) -> None:
    assert sanitize_partizip_ii(raw, part_of_speech=pos) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("A1", "A1"),
        ("A2", "A2"),
        ("B1", "B1"),
        ("B2", "B2"),
        ("C1", "C1"),
        ("C2", "C2"),
        ("  b1  ", "B1"),
        ("a2", "A2"),
        ("\tc1\n", "C1"),
        ("c2 ", "C2"),
        (None, None),
        ("", None),
        ("   ", None),
        ("A0", None),
        ("A3", None),
        ("B1+", None),
        ("A1/A2", None),
        ("intermediate", None),
        ("B 1", None),
    ],
)
def test_normalize_cefr_level(raw: str | None, expected: str | None) -> None:
    assert normalize_cefr_level(raw) == expected
    assert set(ALLOWED_CEFR_LEVELS) == {"A1", "A2", "B1", "B2", "C1", "C2"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "Der **Zug** fährt pünktlich ab.",
            "Der **Zug** fährt pünktlich ab.",
        ),
        (
            "  Ich gehe\n\tzur   großen **Straße**  für eine Übung.\r\n ",
            "Ich gehe zur großen **Straße** für eine Übung.",
        ),
        (
            "Ärger mit **Öl** und **Übung** auf der Straße.",
            "Ärger mit **Öl** und **Übung** auf der Straße.",
        ),
        ("a" * MAX_EXAMPLE_DE_LENGTH, "a" * MAX_EXAMPLE_DE_LENGTH),
        ("a" * (MAX_EXAMPLE_DE_LENGTH + 1), None),
        (None, None),
        ("", None),
        ("   \n\t  ", None),
        ("...", None),
        ("123", None),
        ("**123**", None),
        ("Привіт світ", None),
    ],
)
def test_sanitize_example_de(raw: str | None, expected: str | None) -> None:
    assert MAX_EXAMPLE_DE_LENGTH == 500
    assert sanitize_example_de(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Dativ (jdm. gratulieren zu + Dat.)", "Dativ (jdm. gratulieren zu + Dat.)"),
        ("sich + Akk. (sich bewegen)", "sich + Akk. (sich bewegen)"),
        ("auf + Akk. (auf jdn./etw. warten)", "auf + Akk. (auf jdn./etw. warten)"),
        ("sich interessieren für + Akk.", "sich interessieren für + Akk."),
        (
            "  Dativ\n\t(jdm.  helfen   —  über   Maße & Grüße) \r\n ",
            "Dativ (jdm. helfen — über Maße & Grüße)",
        ),
        ("a" * MAX_GRAMMAR_NOTE_LENGTH, "a" * MAX_GRAMMAR_NOTE_LENGTH),
        ("  " + "a" * 100 + "   \n\t   " + "b" * 99 + "  ", "a" * 100 + " " + "b" * 99),
        ("a" * (MAX_GRAMMAR_NOTE_LENGTH + 1), None),
        (None, None),
        ("", None),
        ("   \n\t  ", None),
        ("none", None),
        ("None", None),
        ("NONE", None),
        ("null", None),
        ("NULL", None),
        ("n/a", None),
        ("N/A", None),
        ("  n/a  ", None),
        ("na", None),
        ("NA", None),
        ("-", None),
        ("—", None),
        ("–", None),
        ("...", None),
        ("123", None),
        ("немає", None),
        ("відсутній", None),
    ],
)
def test_sanitize_grammar_note(raw: str | None, expected: str | None) -> None:
    assert MAX_GRAMMAR_NOTE_LENGTH == 200
    assert sanitize_grammar_note(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Late shift", "Late shift"),
        ("To celebrate", "To celebrate"),
        ("School diploma", "School diploma"),
        ("High school / secondary diploma", "High school / secondary diploma"),
        (
            "  High   school\n/\tsecondary   diploma  ",
            "High school / secondary diploma",
        ),
        ("  Mother-in-law's\thouse  ", "Mother-in-law's house"),
        ("a" * MAX_TRANSLATION_EN_LENGTH, "a" * MAX_TRANSLATION_EN_LENGTH),
        (
            "  " + "a" * 100 + "   \n\t   " + "b" * 154 + "  ",
            "a" * 100 + " " + "b" * 154,
        ),
        ("a" * (MAX_TRANSLATION_EN_LENGTH + 1), None),
        (None, None),
        ("", None),
        ("   \n\t  ", None),
        ("none", None),
        ("None", None),
        ("NONE", None),
        ("null", None),
        ("NULL", None),
        ("n/a", None),
        ("N/A", None),
        ("  n/a  ", None),
        ("na", None),
        ("NA", None),
        ("-", None),
        ("—", None),
        ("–", None),
        ("...", None),
        ("123", None),
        ("немає", None),
        ("потяг", None),
    ],
)
def test_sanitize_translation_en(raw: str | None, expected: str | None) -> None:
    assert MAX_TRANSLATION_EN_LENGTH == 255
    assert sanitize_translation_en(raw) == expected


def test_enrichment_pydantic_schemas_are_strict() -> None:
    valid = WordEnrichmentBatchResponse.model_validate(
        {
            "items": [
                {
                    "word_id": 1,
                    "part_of_speech": "verb",
                    "partizip_ii": "hat gegeben",
                    "cefr_level": "A1",
                    "example_de": "Ich **gebe** dir das Buch.",
                    "grammar_note": "Dativ + Akk. (jdm. etw. geben)",
                    "translation_en": "To give",
                },
                {
                    "word_id": 2,
                    "part_of_speech": "noun",
                    "partizip_ii": None,
                    "cefr_level": "A2",
                    "example_de": "Der **Zug** kommt gleich.",
                    "grammar_note": None,
                    "translation_en": None,
                },
                {"word_id": 3, "part_of_speech": "other"},
            ],
        },
    )
    assert len(valid.items) == 3
    assert valid.items[0].cefr_level == "A1"
    assert valid.items[0].example_de == "Ich **gebe** dir das Buch."
    assert valid.items[0].grammar_note == "Dativ + Akk. (jdm. etw. geben)"
    assert valid.items[0].translation_en == "To give"
    assert valid.items[1].grammar_note is None
    assert valid.items[1].translation_en is None
    assert valid.items[2].cefr_level is None
    assert valid.items[2].example_de is None
    assert valid.items[2].grammar_note is None
    assert valid.items[2].translation_en is None

    with pytest.raises(ValidationError):
        WordEnrichmentBatchResponse.model_validate({"items": [], "unexpected": 1})

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate(
            {"word_id": 1, "part_of_speech": "verb", "extra_field": "nope"},
        )

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate({"word_id": 0, "part_of_speech": "verb"})

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate({"word_id": 1, "part_of_speech": "   "})

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate(
            {"word_id": 1, "part_of_speech": "verb", "cefr_level": 1},
        )

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate(
            {"word_id": 1, "part_of_speech": "verb", "example_de": ["not a string"]},
        )

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate(
            {"word_id": 1, "part_of_speech": "verb", "grammar_note": 123},
        )

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate(
            {"word_id": 1, "part_of_speech": "verb", "grammar_note": ["Dativ"]},
        )

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate(
            {"word_id": 1, "part_of_speech": "verb", "translation_en": 123},
        )

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate(
            {"word_id": 1, "part_of_speech": "verb", "translation_en": ["School diploma"]},
        )

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate(
            {"word_id": 1, "part_of_speech": "verb", "translation_en": True},
        )


def test_build_enrichment_prompts_instructs_ukrainian_perfekt_cefr_and_examples() -> None:
    words = [
        Word(
            id=10,
            deck_id=1,
            word_de="Beginnen",
            translation_ua="починати",
            translation_en=None,
            part_of_speech=None,
            partizip_ii=None,
            cefr_level=None,
            example_de=None,
            grammar_note=None,
        ),
        Word(
            id=11,
            deck_id=1,
            word_de="gratulieren",
            translation_ua="вітати",
            translation_en="To congratulate",
            part_of_speech="verb",
            partizip_ii="hat gratuliert",
            cefr_level="A2",
            example_de=None,
            grammar_note="Dativ (jdm. gratulieren zu + Dat.)",
        ),
    ]
    system_prompt, user_prompt = build_enrichment_prompts(words)

    assert "Beginnen" in system_prompt
    assert "hat <Partizip II>" in system_prompt
    assert "ist <Partizip II>" in system_prompt
    assert "cefr_level" in system_prompt
    assert "example_de" in system_prompt
    assert "grammar_note" in system_prompt
    assert "translation_en" in system_prompt
    assert "Late shift" in system_prompt
    assert "To celebrate" in system_prompt
    assert "School diploma" in system_prompt
    assert "Dativ (jdm. gratulieren zu + Dat.)" in system_prompt
    assert "sich + Akk. (sich bewegen)" in system_prompt
    assert "sich interessieren für + Akk." in system_prompt
    assert "auf + Akk. (auf jdn./etw. warten)" in system_prompt
    assert "Dativ (jdm. helfen)" in system_prompt
    assert "**...**" in system_prompt
    for pos in ("verb", "noun", "adjective", "adverb", "phrase", "other"):
        assert pos in system_prompt
    for cefr in ("A1", "A2", "B1", "B2", "C1", "C2"):
        assert cefr in system_prompt

    assert "grammar_note" in user_prompt
    assert "translation_en" in user_prompt
    parsed_words = _extract_prompt_words(user_prompt)
    assert parsed_words == [
        {
            "word_id": 10,
            "word_de": "Beginnen",
            "translation_ua": "починати",
            "translation_en": None,
            "part_of_speech": None,
            "partizip_ii": None,
            "cefr_level": None,
            "example_de": None,
            "grammar_note": None,
        },
        {
            "word_id": 11,
            "word_de": "gratulieren",
            "translation_ua": "вітати",
            "translation_en": "To congratulate",
            "part_of_speech": "verb",
            "partizip_ii": "hat gratuliert",
            "cefr_level": "A2",
            "example_de": None,
            "grammar_note": "Dativ (jdm. gratulieren zu + Dat.)",
        },
    ]


def test_cli_main_parses_arguments_and_prints_json_summary(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured_kwargs: dict[str, Any] = {}

    async def fake_run_cli(*, user_id: int, limit: int | None, batch_size: int) -> EnrichmentResult:
        captured_kwargs["user_id"] = user_id
        captured_kwargs["limit"] = limit
        captured_kwargs["batch_size"] = batch_size
        return EnrichmentResult(processed=42, verbs_updated=15, remaining=0)

    monkeypatch.setattr("app.core.vocab_enrichment._run_cli", fake_run_cli)

    exit_code = cli_main(["--user-id", "123456", "--limit", "100", "--batch-size", "25"])
    assert exit_code == 0
    assert captured_kwargs == {"user_id": 123456, "limit": 100, "batch_size": 25}

    output = json.loads(capsys.readouterr().out.strip())
    assert output == {"user_id": 123456, "processed": 42, "verbs_updated": 15, "remaining": 0}

    with pytest.raises(SystemExit) as exc_info:
        cli_main(["--user-id", "0"])
    assert exc_info.value.code != 0


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: service logic, batching, idempotency, respx
# ---------------------------------------------------------------------------


async def test_enrich_service_with_real_llm_service_via_respx_mock(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)
    w_beginnen = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Beginnen",
        translation_ua="починати",
        part_of_speech=None,
    )
    w_kommen = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Kommen",
        translation_ua="приходити",
        part_of_speech="  Verb  ",
    )
    w_zug = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="der Zug",
        translation_ua="потяг",
        part_of_speech=None,
    )
    await db_session.commit()

    llm_payload = {
        "items": [
            {
                "word_id": w_beginnen.id,
                "part_of_speech": "VERB",
                "partizip_ii": "hat begonnen",
                "cefr_level": " a1 ",
                "example_de": "Der Kurs **beginnt** heute um neun Uhr.",
                "translation_en": "To begin",
            },
            {
                "word_id": w_kommen.id,
                "part_of_speech": "verb",
                "partizip_ii": "ist gekommen",
                "cefr_level": "A1",
                "example_de": "Er ist pünktlich **gekommen**.",
                "translation_en": "To come",
            },
            {
                "word_id": w_zug.id,
                "part_of_speech": "Noun",
                "partizip_ii": "hat Zug",
                "cefr_level": "A2",
                "example_de": "Der **Zug** fährt gleich ab.",
                "translation_en": "Train",
            },
        ],
    }

    with respx.mock(assert_all_called=True) as mock_http:
        route = mock_http.post("https://mock-llm.local/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "chatcmpl-enrich-1",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": "mock-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(llm_payload, ensure_ascii=False),
                            },
                            "finish_reason": "stop",
                        },
                    ],
                },
            ),
        )
        async with httpx.AsyncClient() as http_client:
            llm_service = LLMService(
                base_url="https://mock-llm.local",
                api_key="mock-secret-key",
                model="mock-model",
                http_client=http_client,
                max_parse_retries=0,
                transport_max_attempts=1,
            )
            result = await enrich_user_vocabulary(
                db_session,
                llm_service,
                user_id=USER_A_ID,
            )
            assert route.call_count == 1

    assert result == EnrichmentResult(processed=3, verbs_updated=2, remaining=0)

    await db_session.refresh(w_beginnen)
    await db_session.refresh(w_kommen)
    await db_session.refresh(w_zug)

    # word_de and translation_ua are NEVER mutated or lowercased
    assert w_beginnen.word_de == "Beginnen"
    assert w_beginnen.translation_ua == "починати"
    assert w_beginnen.part_of_speech == "verb"
    assert w_beginnen.partizip_ii == "hat begonnen"
    assert w_beginnen.cefr_level == "A1"
    assert w_beginnen.example_de == "Der Kurs **beginnt** heute um neun Uhr."
    assert w_beginnen.translation_en == "To begin"

    # Already non-empty part_of_speech ("  Verb  ") is NOT overwritten while still treated as verb
    assert w_kommen.word_de == "Kommen"
    assert w_kommen.part_of_speech == "  Verb  "
    assert w_kommen.partizip_ii == "ist gekommen"
    assert w_kommen.cefr_level == "A1"
    assert w_kommen.example_de == "Er ist pünktlich **gekommen**."
    assert w_kommen.translation_en == "To come"

    assert w_zug.word_de == "der Zug"
    assert w_zug.part_of_speech == "noun"
    assert w_zug.partizip_ii is None
    assert w_zug.cefr_level == "A2"
    assert w_zug.example_de == "Der **Zug** fährt gleich ab."
    assert w_zug.translation_en == "Train"


async def test_enrich_service_idempotent_zero_calls_when_nothing_to_enrich(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)
    # Already-complete non-verb (partizip_ii & grammar_note NULL) + already-complete verb
    await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="der Tisch",
        translation_ua="стіл",
        translation_en="Table",
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level="A1",
        example_de="Der **Tisch** ist aus Holz.",
        grammar_note=None,
    )
    await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="geben",
        translation_ua="давати",
        translation_en="To give",
        part_of_speech="verb",
        partizip_ii="hat gegeben",
        cefr_level="A1",
        example_de="Ich **gebe** dir das Buch.",
        grammar_note=None,
    )
    await db_session.commit()

    def _forbid_call(_batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        raise AssertionError("LLM must not be called when no words need enrichment")

    fake_llm = FakeEnrichmentLLM(handler=_forbid_call)
    result = await enrich_user_vocabulary(
        db_session,
        fake_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert result == EnrichmentResult(processed=0, verbs_updated=0, remaining=0)
    assert fake_llm.calls == []


async def test_enrich_service_never_overwrites_existing_fields_and_backfills_only_missing(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)

    # 1. Existing verb with POS + Partizip II already filled -> only cefr_level & example_de filled
    w_legacy_verb = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="geben",
        translation_ua="давати",
        part_of_speech="verb",
        partizip_ii="hat gegeben",
        cefr_level=None,
        example_de=None,
    )
    # 2. Existing noun with POS + cefr_level already filled -> only example_de filled, no partizip
    w_legacy_noun = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="der Zug",
        translation_ua="потяг",
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level="A2",
        example_de=None,
    )
    # 3. Existing adjective with POS + example_de filled -> only cefr_level filled
    w_legacy_adj = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="schnell",
        translation_ua="швидкий",
        part_of_speech="adjective",
        partizip_ii=None,
        cefr_level=None,
        example_de="Das Auto ist **schnell**.",
    )
    # 4. Word with whitespace-only fields -> treated as missing and filled completely
    w_blank_fields = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="laufen",
        translation_ua="бігати",
        part_of_speech="   ",
        partizip_ii=" \t ",
        cefr_level=None,
        example_de=" \n ",
    )
    await db_session.commit()

    selected = await select_word_ids_for_enrichment(db_session, user_id=USER_A_ID)
    assert selected == [w_legacy_verb.id, w_legacy_noun.id, w_legacy_adj.id, w_blank_fields.id]

    def _conflicting_llm(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        # Verify existing fields are sent in user prompt as context
        by_id = {entry["word_id"]: entry for entry in batch}
        assert by_id[w_legacy_verb.id]["part_of_speech"] == "verb"
        assert by_id[w_legacy_verb.id]["partizip_ii"] == "hat gegeben"
        assert by_id[w_legacy_noun.id]["cefr_level"] == "A2"
        assert by_id[w_legacy_adj.id]["example_de"] == "Das Auto ist **schnell**."

        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=w_legacy_verb.id,
                    part_of_speech="noun",  # conflicting -> MUST NOT overwrite
                    partizip_ii="ist gegeben",  # conflicting -> MUST NOT overwrite
                    cefr_level="a1",
                    example_de="Ich **gebe** dir heute ein Buch.",
                    translation_en="To give",
                ),
                # Duplicate word_id for w_legacy_verb -> MUST be ignored
                WordEnrichmentLLMItem(
                    word_id=w_legacy_verb.id,
                    part_of_speech="other",
                    partizip_ii="hat falsch",
                    cefr_level="C2",
                    example_de="Zweiter Versuch.",
                    translation_en="Wrong duplicate",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_legacy_noun.id,
                    part_of_speech="verb",  # conflicting -> MUST NOT overwrite
                    partizip_ii="hat gezogen",  # MUST NOT be written for existing noun
                    cefr_level="C1",  # conflicting -> MUST NOT overwrite existing A2
                    example_de="Der **Zug** nach Berlin fährt gleich ab.",
                    translation_en="Train",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_legacy_adj.id,
                    part_of_speech="adverb",  # conflicting -> MUST NOT overwrite
                    partizip_ii=None,
                    cefr_level="  a1 ",
                    example_de="Er läuft sehr **schnell**.",  # conflicting -> MUST NOT overwrite
                    translation_en="Fast",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_blank_fields.id,
                    part_of_speech="verb",
                    partizip_ii="ist gelaufen",
                    cefr_level="A2",
                    example_de="Sie ist im Park **gelaufen**.",
                    translation_en="To run",
                ),
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_conflicting_llm)
    result = await enrich_user_vocabulary(
        db_session,
        fake_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    # Only w_blank_fields received a newly filled partizip_ii -> verbs_updated == 1 (NOT 2!)
    assert result == EnrichmentResult(processed=4, verbs_updated=1, remaining=0)

    for w in (w_legacy_verb, w_legacy_noun, w_legacy_adj, w_blank_fields):
        await db_session.refresh(w)

    assert w_legacy_verb.word_de == "geben"
    assert w_legacy_verb.translation_ua == "давати"
    assert w_legacy_verb.part_of_speech == "verb"
    assert w_legacy_verb.partizip_ii == "hat gegeben"
    assert w_legacy_verb.cefr_level == "A1"
    assert w_legacy_verb.example_de == "Ich **gebe** dir heute ein Buch."

    assert w_legacy_noun.part_of_speech == "noun"
    assert w_legacy_noun.partizip_ii is None
    assert w_legacy_noun.cefr_level == "A2"
    assert w_legacy_noun.example_de == "Der **Zug** nach Berlin fährt gleich ab."

    assert w_legacy_adj.part_of_speech == "adjective"
    assert w_legacy_adj.partizip_ii is None
    assert w_legacy_adj.cefr_level == "A1"
    assert w_legacy_adj.example_de == "Das Auto ist **schnell**."

    assert w_blank_fields.part_of_speech == "verb"
    assert w_blank_fields.partizip_ii == "ist gelaufen"
    assert w_blank_fields.cefr_level == "A2"
    assert w_blank_fields.example_de == "Sie ist im Park **gelaufen**."


async def test_enrich_service_sanitizes_invalid_cefr_and_example_without_db_error(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)
    w_bad_cefr = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="das Haus",
        translation_ua="будинок",
    )
    w_bad_example = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="die Straße",
        translation_ua="вулиця",
    )
    await db_session.commit()

    def _invalid_metadata_llm(
        _batch: list[dict[str, Any]],
        _idx: int,
    ) -> WordEnrichmentBatchResponse:
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=w_bad_cefr.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A3",  # invalid CEFR -> sanitized to None
                    example_de="Das **Haus** ist groß.",
                    translation_en="House",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_bad_example.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="12345...",  # no Latin/German letters -> sanitized to None
                    translation_en="Street",
                ),
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_invalid_metadata_llm)
    result = await enrich_user_vocabulary(
        db_session,
        fake_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    # Both still miss one field (cefr_level / example_de) -> remaining == 2
    assert result == EnrichmentResult(processed=2, verbs_updated=0, remaining=2)

    await db_session.refresh(w_bad_cefr)
    await db_session.refresh(w_bad_example)
    assert w_bad_cefr.part_of_speech == "noun"
    assert w_bad_cefr.cefr_level is None
    assert w_bad_cefr.example_de == "Das **Haus** ist groß."
    assert w_bad_example.part_of_speech == "noun"
    assert w_bad_example.cefr_level == "A1"
    assert w_bad_example.example_de is None


async def test_enrich_service_batching_and_partial_commit_on_mid_run_llm_failure(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)
    seeded_words: list[Word] = []
    for idx in range(65):
        w = await _add_word(
            db_session,
            deck_id=deck.id,
            word_de=f"Wort{idx:03d}",
            translation_ua=f"слово {idx}",
            part_of_speech=None,
        )
        seeded_words.append(w)
    await db_session.commit()

    def _fail_on_second_batch(
        batch: list[dict[str, Any]],
        call_index: int,
    ) -> WordEnrichmentBatchResponse:
        if call_index == 1:
            raise LLMUnavailableError("simulated timeout on batch 2")
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech="verb" if item["word_id"] % 2 == 0 else "noun",
                    partizip_ii="hat getestet" if item["word_id"] % 2 == 0 else None,
                    cefr_level="A2",
                    example_de=f"Das ist **{item['word_de']}** im Satz.",
                    translation_en=f"Word {item['word_id']}",
                )
                for item in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_fail_on_second_batch)
    with pytest.raises(LLMUnavailableError):
        await enrich_user_vocabulary(
            db_session,
            fake_llm,  # type: ignore[arg-type]
            user_id=USER_A_ID,
            batch_size=DEFAULT_ENRICH_BATCH_SIZE,
        )

    # Batch 1 (30 words) and batch 2 attempt (30 words) were invoked; batch 3 never ran
    assert [len(batch) for batch in fake_llm.calls] == [30, 30]

    # Batch 1's 30 words MUST remain committed despite batch 2 failing
    remaining = await count_words_needing_enrichment(db_session, user_id=USER_A_ID)
    assert remaining == 35

    first_30 = seeded_words[:30]
    rest_35 = seeded_words[30:]
    for word in first_30:
        await db_session.refresh(word)
        assert word.part_of_speech in {"verb", "noun"}
    for word in rest_35:
        await db_session.refresh(word)
        assert word.part_of_speech is None
        assert word.partizip_ii is None


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: POST /api/words/enrich-partizip endpoint
# ---------------------------------------------------------------------------


async def test_enrich_endpoint_success_idempotency_limit_and_auth_modes(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)
    words = [
        await _add_word(db_session, deck_id=deck.id, word_de="Beginnen", translation_ua="починати"),
        await _add_word(db_session, deck_id=deck.id, word_de="Kommen", translation_ua="приходити"),
        await _add_word(db_session, deck_id=deck.id, word_de="der Zug", translation_ua="потяг"),
        await _add_word(db_session, deck_id=deck.id, word_de="schnell", translation_ua="швидкий"),
    ]
    await db_session.commit()

    def _classify(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        mapping = {
            "Beginnen": ("verb", "hat begonnen", "A1", "Der Kurs **beginnt** morgen.", "To begin"),
            "Kommen": ("verb", "ist gekommen", "A1", "Sie ist spät **gekommen**.", "To come"),
            "der Zug": ("noun", None, "A2", "Der **Zug** hat Verspätung.", "Train"),
            "schnell": ("adjective", None, "A1", "Das Fahrrad ist **schnell**.", "Fast"),
        }
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech=mapping[item["word_de"]][0],
                    partizip_ii=mapping[item["word_de"]][1],
                    cefr_level=mapping[item["word_de"]][2],
                    example_de=mapping[item["word_de"]][3],
                    translation_en=mapping[item["word_de"]][4],
                )
                for item in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_classify)
    test_app = _build_test_client_app(db_session, llm_override=fake_llm)

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        # Validation: limit < 1 or limit > 500 -> 422
        assert (
            await client.post(
                "/api/words/enrich-partizip",
                headers=build_tma_headers(USER_A_ID),
                params={"limit": 0},
            )
        ).status_code == 422
        assert (
            await client.post(
                "/api/words/enrich-partizip",
                headers=build_tma_headers(USER_A_ID),
                params={"limit": 501},
            )
        ).status_code == 422

        # First call with limit=2 via TMA headers (no body!) -> processes 2, 2 remaining
        resp_1 = await client.post(
            "/api/words/enrich-partizip",
            headers=build_tma_headers(USER_A_ID),
            params={"limit": 2},
        )
        assert resp_1.status_code == 200
        assert resp_1.json() == {"processed": 2, "verbs_updated": 2, "remaining": 2}
        assert len(fake_llm.calls) == 1

        # Second call with default limit via Bot headers -> processes remaining 2 (non-verbs)
        resp_2 = await client.post(
            "/api/words/enrich-partizip",
            headers=build_bot_headers(USER_A_ID),
        )
        assert resp_2.status_code == 200
        assert resp_2.json() == {"processed": 2, "verbs_updated": 0, "remaining": 0}
        assert len(fake_llm.calls) == 2

        # Third call (idempotency) -> 0 LLM calls, all zeros
        resp_3 = await client.post(
            "/api/words/enrich-partizip",
            headers=build_tma_headers(USER_A_ID),
        )
        assert resp_3.status_code == 200
        assert resp_3.json() == {"processed": 0, "verbs_updated": 0, "remaining": 0}
        assert len(fake_llm.calls) == 2

        # Verify GET /api/words reflects updated metadata and untouched word_de/translation_ua
        list_resp = await client.get("/api/words", headers=build_tma_headers(USER_A_ID))
        assert list_resp.status_code == 200
        by_word = {item["word_de"]: item for item in list_resp.json()["items"]}
        assert by_word["Beginnen"]["part_of_speech"] == "verb"
        assert by_word["Beginnen"]["partizip_ii"] == "hat begonnen"
        assert by_word["Beginnen"]["cefr_level"] == "A1"
        assert by_word["Beginnen"]["example_de"] == "Der Kurs **beginnt** morgen."
        assert by_word["Beginnen"]["translation_en"] == "To begin"
        assert by_word["Kommen"]["part_of_speech"] == "verb"
        assert by_word["Kommen"]["partizip_ii"] == "ist gekommen"
        assert by_word["Kommen"]["cefr_level"] == "A1"
        assert by_word["Kommen"]["example_de"] == "Sie ist spät **gekommen**."
        assert by_word["Kommen"]["translation_en"] == "To come"
        assert by_word["der Zug"]["part_of_speech"] == "noun"
        assert by_word["der Zug"]["partizip_ii"] is None
        assert by_word["der Zug"]["cefr_level"] == "A2"
        assert by_word["der Zug"]["example_de"] == "Der **Zug** hat Verspätung."
        assert by_word["der Zug"]["translation_en"] == "Train"
        assert by_word["schnell"]["part_of_speech"] == "adjective"
        assert by_word["schnell"]["partizip_ii"] is None
        assert by_word["schnell"]["cefr_level"] == "A1"
        assert by_word["schnell"]["example_de"] == "Das Fahrrad ist **schnell**."
        assert by_word["schnell"]["translation_en"] == "Fast"

    user_a = await db_session.get(User, USER_A_ID)
    assert user_a is not None
    assert user_a.daily_llm_calls == 2
    assert len(words) == 4


async def test_enrich_endpoint_user_isolation_shared_decks_and_foreign_word_id_defense(
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_and_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_and_deck(db_session, USER_B_ID)

    shared_deck = Deck(owner_id=None, title="Goethe A1 Shared", level="A1")
    db_session.add(shared_deck)
    await db_session.flush()

    w_a = await _add_word(db_session, deck_id=deck_a.id, word_de="geben", translation_ua="давати")
    w_a_bad_fmt = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="lesen",
        translation_ua="читати",
    )
    w_b = await _add_word(db_session, deck_id=deck_b.id, word_de="gehen", translation_ua="іти")
    w_shared = await _add_word(
        db_session,
        deck_id=shared_deck.id,
        word_de="machen",
        translation_ua="робити",
    )
    await db_session.commit()

    def _malicious_llm(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        # Ensure ONLY User A's words were ever sent to the LLM
        sent_ids = [item["word_id"] for item in batch]
        assert sent_ids == [w_a.id, w_a_bad_fmt.id]
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=w_a.id,
                    part_of_speech="verb",
                    partizip_ii="hat gegeben",
                    cefr_level="A1",
                    example_de="Ich **gebe** dir das Buch.",
                    translation_en="To give",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_a_bad_fmt.id,
                    part_of_speech="verb",
                    partizip_ii="gelesen",  # invalid: missing hat/ist -> must sanitize to None
                    cefr_level="A1",
                    example_de="Ich **lese** ein Buch.",
                    translation_en="To read",
                ),
                # Foreign / shared / nonexistent word_ids injected by LLM MUST be ignored
                WordEnrichmentLLMItem(
                    word_id=w_b.id,
                    part_of_speech="verb",
                    partizip_ii="ist gegangen",
                    cefr_level="A1",
                    example_de="Er **geht** nach Hause.",
                    translation_en="To go",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_shared.id,
                    part_of_speech="verb",
                    partizip_ii="hat gemacht",
                    cefr_level="A1",
                    example_de="Sie **macht** Sport.",
                    translation_en="To do",
                ),
                WordEnrichmentLLMItem(
                    word_id=999_999_999,
                    part_of_speech="verb",
                    partizip_ii="hat erfunden",
                    cefr_level="C1",
                    example_de="Das ist **erfunden**.",
                    translation_en="To invent",
                ),
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_malicious_llm)
    test_app = _build_test_client_app(db_session, llm_override=fake_llm)

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/api/words/enrich-partizip",
            headers=build_tma_headers(USER_A_ID),
        )

    assert resp.status_code == 200
    # w_a_bad_fmt had invalid partizip_ii -> sanitized to None -> still counted in remaining!
    assert resp.json() == {"processed": 2, "verbs_updated": 1, "remaining": 1}

    await db_session.refresh(w_a)
    await db_session.refresh(w_a_bad_fmt)
    await db_session.refresh(w_b)
    await db_session.refresh(w_shared)

    assert w_a.part_of_speech == "verb"
    assert w_a.partizip_ii == "hat gegeben"
    assert w_a_bad_fmt.part_of_speech == "verb"
    assert w_a_bad_fmt.partizip_ii is None

    # User B and shared deck rows are completely untouched
    assert w_b.part_of_speech is None
    assert w_b.partizip_ii is None
    assert w_b.cefr_level is None
    assert w_b.example_de is None
    assert w_b.translation_en is None
    assert w_shared.part_of_speech is None
    assert w_shared.partizip_ii is None
    assert w_shared.cefr_level is None
    assert w_shared.example_de is None
    assert w_shared.translation_en is None


async def test_enrich_endpoint_empty_user_makes_zero_llm_calls_and_keeps_quota_untouched(
    db_session: AsyncSession,
) -> None:
    def _forbid(_batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        raise AssertionError("LLM must not be called for a user with no words")

    fake_llm = FakeEnrichmentLLM(handler=_forbid)
    test_app = _build_test_client_app(db_session, llm_override=fake_llm)

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/api/words/enrich-partizip",
            headers=build_tma_headers(USER_A_ID),
        )

    assert resp.status_code == 200
    assert resp.json() == {"processed": 0, "verbs_updated": 0, "remaining": 0}
    assert fake_llm.calls == []
    user_a = await db_session.get(User, USER_A_ID)
    assert user_a is not None
    assert user_a.daily_llm_calls == 0


async def test_enrich_endpoint_quota_429_preserves_already_committed_batch(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(
        db_session,
        USER_A_ID,
        daily_llm_calls=1,
        llm_calls_reset_date=FIXED_NOW.date(),
    )
    # 40 words -> 2 batches of (30, 10); daily_llm_limit=2 allows only 1 more batch!
    seeded = [
        await _add_word(
            db_session,
            deck_id=deck.id,
            word_de=f"Verb{idx:02d}",
            translation_ua=f"дієслово {idx}",
        )
        for idx in range(40)
    ]
    await db_session.commit()

    def _ok_handler(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech="verb",
                    partizip_ii="hat gemacht",
                    cefr_level="A1",
                    example_de=f"Ich **mache** {item['word_de']}.",
                    translation_en=f"To do {item['word_de']}",
                )
                for item in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_ok_handler)
    test_app = _build_test_client_app(
        db_session,
        llm_override=fake_llm,
        daily_llm_limit=2,
    )

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/api/words/enrich-partizip",
            headers=build_tma_headers(USER_A_ID),
        )

    assert resp.status_code == 429
    assert len(fake_llm.calls) == 1  # Batch 1 ran; batch 2 blocked by quota BEFORE LLM call

    # Batch 1's 30 words MUST stay persisted in PostgreSQL
    assert await count_words_needing_enrichment(db_session, user_id=USER_A_ID) == 10
    await db_session.refresh(seeded[0])
    await db_session.refresh(seeded[29])
    await db_session.refresh(seeded[30])
    assert seeded[0].partizip_ii == "hat gemacht"
    assert seeded[29].partizip_ii == "hat gemacht"
    assert seeded[30].partizip_ii is None


@pytest.mark.parametrize(
    ("llm_exc", "expected_status"),
    [
        (LLMConfigurationError("missing key"), 503),
        (LLMUnavailableError("timeout"), 503),
        (LLMInvalidResponseError("bad json"), 502),
        (LLMAuthenticationError("invalid key", status_code=401), 502),
        (LLMRequestError("bad request", status_code=400), 502),
    ],
)
async def test_enrich_endpoint_maps_llm_errors_to_502_or_503_ukrainian(
    db_session: AsyncSession,
    llm_exc: Exception,
    expected_status: int,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)
    await _add_word(db_session, deck_id=deck.id, word_de="geben", translation_ua="давати")
    await db_session.commit()

    def _raise_error(_batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        raise llm_exc

    fake_llm = FakeEnrichmentLLM(handler=_raise_error)
    test_app = _build_test_client_app(db_session, llm_override=fake_llm)

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/api/words/enrich-partizip",
            headers=build_tma_headers(USER_A_ID),
        )

    assert resp.status_code == expected_status
    detail = resp.json()["detail"]
    assert isinstance(detail, str) and detail.strip()
    assert "AI-сервіс" in detail


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: best-effort auto-enrichment on import / sync
# ---------------------------------------------------------------------------


async def test_import_auto_enriches_up_to_one_batch_when_llm_configured(
    db_session: AsyncSession,
) -> None:
    def _classify(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech="verb",
                    partizip_ii="hat geübt",
                    cefr_level="A2",
                    example_de=f"Ich habe **{item['word_de']}** geübt.",
                    translation_en=f"To practice {item['word_de']}",
                )
                for item in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_classify)
    test_app = _build_test_client_app(
        db_session,
        llm_override=fake_llm,
        llm_api_key="configured-test-key",
    )

    # Import 35 uncategorized words -> auto-enrich MUST cap at 1 batch (30 words)
    lines = "\n".join(f"üben{idx:02d} - тренувати {idx}" for idx in range(35))
    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/api/words/import",
            headers=build_tma_headers(USER_A_ID),
            json={"text": lines},
        )

    assert resp.status_code == 200
    assert resp.json() == {"imported": 35, "duplicates": 0, "skipped": 0}
    assert len(fake_llm.calls) == 1
    assert len(fake_llm.calls[0]) == AUTO_ENRICH_MAX_WORDS
    assert await count_words_needing_enrichment(db_session, user_id=USER_A_ID) == 5

    all_words = (
        (
            await db_session.execute(
                select(Word)
                .join(Deck, Word.deck_id == Deck.id)
                .where(Deck.owner_id == USER_A_ID)
                .order_by(Word.id.asc()),
            )
        )
        .scalars()
        .all()
    )
    assert len(all_words) == 35
    for enriched in all_words[:30]:
        assert enriched.part_of_speech == "verb"
        assert enriched.partizip_ii == "hat geübt"
        assert enriched.cefr_level == "A2"
        assert enriched.example_de == f"Ich habe **{enriched.word_de}** geübt."
        assert enriched.translation_en == f"To practice {enriched.word_de}"
    for pending in all_words[30:]:
        assert pending.part_of_speech is None
        assert pending.partizip_ii is None
        assert pending.cefr_level is None
        assert pending.example_de is None
        assert pending.translation_en is None


async def test_import_and_sync_sheets_never_fail_when_llm_fails_or_unconfigured_or_quota_hit(
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Missing LLM_API_KEY -> spy LLM is NOT called, import succeeds
    def _forbid(_batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        raise AssertionError("LLM must not be called when LLM_API_KEY is missing")

    spy_llm = FakeEnrichmentLLM(handler=_forbid)
    app_no_key = _build_test_client_app(db_session, llm_override=spy_llm, llm_api_key=None)
    async with AsyncClient(
        transport=ASGITransport(app=app_no_key),
        base_url="http://testserver",
    ) as client:
        resp_no_key = await client.post(
            "/api/words/import",
            headers=build_tma_headers(USER_A_ID),
            json={"text": "geben - давати"},
        )
    assert resp_no_key.status_code == 200
    assert resp_no_key.json() == {"imported": 1, "duplicates": 0, "skipped": 0}
    assert spy_llm.calls == []

    # 2. LLM raises LLMUnavailableError on import -> logged warning, HTTP 200, word + FSRS saved!
    def _boom(_batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        raise LLMUnavailableError("upstream 503")

    failing_llm = FakeEnrichmentLLM(handler=_boom)
    app_failing = _build_test_client_app(
        db_session,
        llm_override=failing_llm,
        llm_api_key="configured-key",
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.api.words"):
        async with AsyncClient(
            transport=ASGITransport(app=app_failing),
            base_url="http://testserver",
        ) as client:
            resp_fail_import = await client.post(
                "/api/words/import",
                headers=build_tma_headers(USER_A_ID),
                json={"text": "kommen - приходити"},
            )
    assert resp_fail_import.status_code == 200
    assert resp_fail_import.json() == {"imported": 1, "duplicates": 0, "skipped": 0}
    assert len(failing_llm.calls) == 1
    assert any("Best-effort auto-enrichment" in rec.message for rec in caplog.records)

    # 3. Exhausted daily quota on sync-sheets -> HTTP 200, synced words + FSRS persisted!
    await _seed_user_and_deck(
        db_session,
        USER_A_ID,
        daily_llm_calls=5,
        llm_calls_reset_date=FIXED_NOW.date(),
    )
    await db_session.commit()

    app_quota_hit = _build_test_client_app(
        db_session,
        llm_override=spy_llm,
        llm_api_key="configured-key",
        daily_llm_limit=5,
    )
    sheets_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
    export_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv"
    with respx.mock(assert_all_called=True) as mock_http:
        mock_http.get(export_url).mock(
            return_value=httpx.Response(
                200,
                text="word_de,translation_ua\nfahren,їхати\n",
                headers={"content-type": "text/csv; charset=utf-8"},
            ),
        )
        async with AsyncClient(
            transport=ASGITransport(app=app_quota_hit),
            base_url="http://testserver",
        ) as client:
            resp_sync = await client.post(
                "/api/words/sync-sheets",
                headers=build_tma_headers(USER_A_ID),
                json={"sheets_url": sheets_url},
            )
    assert resp_sync.status_code == 200
    assert resp_sync.json() == {"imported": 1, "duplicates": 0, "skipped": 0}
    assert spy_llm.calls == []

    # Verify all 3 imported/synced words and their FSRS cards are intact in DB
    words = (
        (
            await db_session.execute(
                select(Word).join(Deck, Word.deck_id == Deck.id).where(Deck.owner_id == USER_A_ID),
            )
        )
        .scalars()
        .all()
    )
    assert {w.word_de for w in words} == {"geben", "kommen", "fahren"}
    fsrs_cards = (
        (
            await db_session.execute(
                select(UserWordFSRS).where(UserWordFSRS.user_id == USER_A_ID),
            )
        )
        .scalars()
        .all()
    )
    assert len(fsrs_cards) == 3


async def test_sync_sheets_auto_enriches_all_four_fields_without_overwriting_4col_rows(
    db_session: AsyncSession,
) -> None:
    def _classify(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        mapping = {
            "geben": ("noun", "ist gegeben", "A1", "Ich **gebe** dir das Buch.", "To give"),
            "der Zug": ("verb", "hat gezogen", "A2", "Der **Zug** kommt pünktlich.", "Train"),
            "lesen": ("verb", "hat gelesen", "A1", "Ich **lese** eine Zeitung.", "To read"),
        }
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech=mapping[item["word_de"]][0],
                    partizip_ii=mapping[item["word_de"]][1],
                    cefr_level=mapping[item["word_de"]][2],
                    example_de=mapping[item["word_de"]][3],
                    translation_en=mapping[item["word_de"]][4],
                )
                for item in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_classify)
    test_app = _build_test_client_app(
        db_session,
        llm_override=fake_llm,
        llm_api_key="configured-key",
    )

    sheets_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
    export_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv"
    csv_body = (
        "word_de,translation_ua,part_of_speech,partizip_ii\r\n"
        "geben,давати,verb,hat gegeben\r\n"
        "der Zug,потяг,noun,\r\n"
        "lesen,читати,,\r\n"
    )
    with respx.mock(assert_all_called=True) as mock_http:
        mock_http.get(export_url).mock(
            return_value=httpx.Response(
                200,
                text=csv_body,
                headers={"content-type": "text/csv; charset=utf-8"},
            ),
        )
        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            sync_resp = await client.post(
                "/api/words/sync-sheets",
                headers=build_tma_headers(USER_A_ID),
                json={"sheets_url": sheets_url},
            )
            assert sync_resp.status_code == 200
            assert sync_resp.json() == {"imported": 3, "duplicates": 0, "skipped": 0}

            # All 3 newly synced words need cefr_level & example_de, sent in 1 batch
            assert len(fake_llm.calls) == 1
            assert [w["word_de"] for w in fake_llm.calls[0]] == ["geben", "der Zug", "lesen"]

            list_resp = await client.get("/api/words", headers=build_tma_headers(USER_A_ID))
            by_word = {item["word_de"]: item for item in list_resp.json()["items"]}
            # Already-imported POS & Partizip II preserved, cefr_level & example_de filled!
            assert by_word["geben"]["part_of_speech"] == "verb"
            assert by_word["geben"]["partizip_ii"] == "hat gegeben"
            assert by_word["geben"]["cefr_level"] == "A1"
            assert by_word["geben"]["example_de"] == "Ich **gebe** dir das Buch."
            assert by_word["geben"]["translation_en"] == "To give"

            assert by_word["der Zug"]["part_of_speech"] == "noun"
            assert by_word["der Zug"]["partizip_ii"] is None
            assert by_word["der Zug"]["cefr_level"] == "A2"
            assert by_word["der Zug"]["example_de"] == "Der **Zug** kommt pünktlich."
            assert by_word["der Zug"]["translation_en"] == "Train"

            assert by_word["lesen"]["part_of_speech"] == "verb"
            assert by_word["lesen"]["partizip_ii"] == "hat gelesen"
            assert by_word["lesen"]["cefr_level"] == "A1"
            assert by_word["lesen"]["example_de"] == "Ich **lese** eine Zeitung."
            assert by_word["lesen"]["translation_en"] == "To read"


# ---------------------------------------------------------------------------
# Issue #35: grammar_note enrichment, non-overwrite, sanitization, idempotency
# ---------------------------------------------------------------------------


async def test_enrich_grammar_note_non_overwrite_sanitization_idempotency_and_user_isolation(
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_and_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_and_deck(db_session, USER_B_ID)

    # 1. Existing non-empty grammar_note (missing example_de) -> MUST NOT overwrite grammar_note
    w_existing_note = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="helfen",
        translation_ua="допомагати",
        part_of_speech="verb",
        partizip_ii="hat geholfen",
        cefr_level="A1",
        example_de=None,
        grammar_note="Dativ (jdm. helfen)",
    )
    # 2. Existing non-empty grammar_note where LLM returns null -> MUST NOT overwrite with None
    w_existing_note_null_llm = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="warten",
        translation_ua="чекати",
        part_of_speech="verb",
        partizip_ii="hat gewartet",
        cefr_level="A1",
        example_de=None,
        grammar_note="auf + Akk. (auf jdn./etw. warten)",
    )
    # 3. Blank/whitespace-only grammar_note -> filled with sanitized value
    w_blank_note = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="gratulieren",
        translation_ua="вітати",
        part_of_speech=None,
        grammar_note="   \t ",
    )
    # 4. Placeholder / overlong grammar_note from LLM -> sanitized to None without DB error
    w_placeholder_note = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="der Tisch",
        translation_ua="стіл",
        part_of_speech=None,
        grammar_note=None,
    )
    w_overlong_note = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="die Straße",
        translation_ua="вулиця",
        part_of_speech=None,
        grammar_note="   ",
    )
    # 5. Foreign user's word -> MUST NEVER be touched even if injected by LLM
    w_user_b = await _add_word(
        db_session,
        deck_id=deck_b.id,
        word_de="sich bewegen",
        translation_ua="рухатися",
        part_of_speech=None,
        grammar_note=None,
    )
    await db_session.commit()

    def _handler(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        by_id = {entry["word_id"]: entry for entry in batch}
        assert set(by_id.keys()) == {
            w_existing_note.id,
            w_existing_note_null_llm.id,
            w_blank_note.id,
            w_placeholder_note.id,
            w_overlong_note.id,
        }
        assert by_id[w_existing_note.id]["grammar_note"] == "Dativ (jdm. helfen)"
        assert (
            by_id[w_existing_note_null_llm.id]["grammar_note"]
            == "auf + Akk. (auf jdn./etw. warten)"
        )

        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=w_existing_note.id,
                    part_of_speech="verb",
                    partizip_ii="hat geholfen",
                    cefr_level="A1",
                    example_de="Ich **helfe** dir gern.",
                    grammar_note="Akkusativ (WRONG OVERWRITE)",
                    translation_en="To help",
                ),
                # Duplicate word_id -> MUST be ignored
                WordEnrichmentLLMItem(
                    word_id=w_existing_note.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="C2",
                    example_de="Duplikat.",
                    grammar_note="Genitiv",
                    translation_en="Wrong duplicate",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_existing_note_null_llm.id,
                    part_of_speech="verb",
                    partizip_ii="hat gewartet",
                    cefr_level="A1",
                    example_de="Ich **warte** auf den Bus.",
                    grammar_note=None,  # MUST NOT clear existing grammar_note
                    translation_en="To wait",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_blank_note.id,
                    part_of_speech="verb",
                    partizip_ii="hat gratuliert",
                    cefr_level="A2",
                    example_de="Ich **gratuliere** dir zum Geburtstag.",
                    grammar_note="  Dativ\n\t(jdm.  gratulieren zu + Dat.)  ",
                    translation_en="To congratulate",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_placeholder_note.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="Der **Tisch** steht im Zimmer.",
                    grammar_note="N/A",  # placeholder -> sanitized to None
                    translation_en="Table",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_overlong_note.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="Die **Straße** ist sehr breit.",
                    grammar_note="Dativ " + ("x" * 210),  # > 200 chars -> sanitized to None
                    translation_en="Street",
                ),
                # Foreign user's word injected by LLM -> MUST be ignored
                WordEnrichmentLLMItem(
                    word_id=w_user_b.id,
                    part_of_speech="verb",
                    partizip_ii="hat sich bewegt",
                    cefr_level="A2",
                    example_de="Er **bewegt** sich schnell.",
                    grammar_note="sich + Akk. (sich bewegen)",
                    translation_en="To move",
                ),
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_handler)
    result = await enrich_user_vocabulary(
        db_session,
        fake_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert result == EnrichmentResult(processed=5, verbs_updated=1, remaining=0)
    assert len(fake_llm.calls) == 1

    for w in (
        w_existing_note,
        w_existing_note_null_llm,
        w_blank_note,
        w_placeholder_note,
        w_overlong_note,
        w_user_b,
    ):
        await db_session.refresh(w)

    assert w_existing_note.grammar_note == "Dativ (jdm. helfen)"
    assert w_existing_note.example_de == "Ich **helfe** dir gern."
    assert w_existing_note_null_llm.grammar_note == "auf + Akk. (auf jdn./etw. warten)"
    assert w_existing_note_null_llm.example_de == "Ich **warte** auf den Bus."
    assert w_blank_note.grammar_note == "Dativ (jdm. gratulieren zu + Dat.)"
    assert w_placeholder_note.grammar_note is None
    assert w_overlong_note.grammar_note is None

    # Foreign user's word untouched
    assert w_user_b.part_of_speech is None
    assert w_user_b.grammar_note is None

    # Idempotency check: even though w_placeholder_note & w_overlong_note have grammar_note IS NULL,
    # repeated calls via service AND endpoint MUST perform ZERO LLM calls and return all zeros!
    def _forbid(_batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        raise AssertionError("LLM must not be called for already-enriched words with NULL grammar")

    forbid_llm = FakeEnrichmentLLM(handler=_forbid)
    second_result = await enrich_user_vocabulary(
        db_session,
        forbid_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert second_result == EnrichmentResult(processed=0, verbs_updated=0, remaining=0)
    assert forbid_llm.calls == []

    test_app = _build_test_client_app(db_session, llm_override=forbid_llm)
    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        ep_resp = await client.post(
            "/api/words/enrich-partizip",
            headers=build_tma_headers(USER_A_ID),
        )
    assert ep_resp.status_code == 200
    assert ep_resp.json() == {"processed": 0, "verbs_updated": 0, "remaining": 0}
    assert forbid_llm.calls == []


async def test_auto_enrichment_on_import_and_sync_sheets_populates_grammar_note(
    db_session: AsyncSession,
) -> None:
    def _classify(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        mapping = {
            "gratulieren": (
                "verb",
                "hat gratuliert",
                "A2",
                "Ich **gratuliere** dir zum Geburtstag.",
                "Dativ (jdm. gratulieren zu + Dat.)",
            ),
            "sich bewegen": (
                "verb",
                "hat sich bewegt",
                "A2",
                "Man sollte sich täglich **bewegen**.",
                "sich + Akk. (sich bewegen)",
            ),
            "der Tisch": (
                "noun",
                None,
                "A1",
                "Der **Tisch** ist neu.",
                None,
            ),
        }
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech=mapping[item["word_de"]][0],
                    partizip_ii=mapping[item["word_de"]][1],
                    cefr_level=mapping[item["word_de"]][2],
                    example_de=mapping[item["word_de"]][3],
                    grammar_note=mapping[item["word_de"]][4],
                )
                for item in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_classify)
    test_app = _build_test_client_app(
        db_session,
        llm_override=fake_llm,
        llm_api_key="configured-key",
    )

    sheets_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
    export_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv"
    with respx.mock(assert_all_called=True) as mock_http:
        mock_http.get(export_url).mock(
            return_value=httpx.Response(
                200,
                text="word_de,translation_ua\nsich bewegen,рухатися\n",
                headers={"content-type": "text/csv; charset=utf-8"},
            ),
        )
        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            imp_resp = await client.post(
                "/api/words/import",
                headers=build_tma_headers(USER_A_ID),
                json={"text": "gratulieren - вітати\nder Tisch - стіл\n"},
            )
            assert imp_resp.status_code == 200
            assert imp_resp.json() == {"imported": 2, "duplicates": 0, "skipped": 0}

            sync_resp = await client.post(
                "/api/words/sync-sheets",
                headers=build_tma_headers(USER_A_ID),
                json={"sheets_url": sheets_url},
            )
            assert sync_resp.status_code == 200
            assert sync_resp.json() == {"imported": 1, "duplicates": 0, "skipped": 0}

            list_resp = await client.get("/api/words", headers=build_tma_headers(USER_A_ID))
            assert list_resp.status_code == 200
            by_word = {item["word_de"]: item for item in list_resp.json()["items"]}
            assert by_word["gratulieren"]["grammar_note"] == "Dativ (jdm. gratulieren zu + Dat.)"
            assert by_word["sich bewegen"]["grammar_note"] == "sich + Akk. (sich bewegen)"
            assert by_word["der Tisch"]["grammar_note"] is None


# ---------------------------------------------------------------------------
# Issue #38: translation_en selection, non-overwrite, sanitization, idempotency
# ---------------------------------------------------------------------------


async def test_enrich_translation_en_selection_non_overwrite_sanitization_and_idempotency(
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_and_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_and_deck(db_session, USER_B_ID)

    shared_deck = Deck(owner_id=None, title="Goethe A2 Shared", level="A2")
    db_session.add(shared_deck)
    await db_session.flush()

    # 1. Fully-enriched verb missing ONLY translation_en (NULL) -> MUST be selected,
    #    translation_en filled, verbs_updated MUST stay 0!
    w_verb_only_en = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="feiern",
        translation_ua="святкувати",
        translation_en=None,
        part_of_speech="verb",
        partizip_ii="hat gefeiert",
        cefr_level="A1",
        example_de="Wir **feiern** heute Geburtstag.",
        grammar_note=None,
    )
    # 2. Fully-enriched noun with whitespace-only translation_en -> selected & filled
    w_blank_en = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="das Abitur",
        translation_ua="атестат про середню освіту",
        translation_en="  \t\n  ",
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level="B1",
        example_de="Sie hat ihr **Abitur** bestanden.",
        grammar_note=None,
    )
    # 3. Existing non-empty translation_en (missing example_de) -> MUST NOT overwrite on conflict
    w_existing_en_conflict = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="das Zeugnis",
        translation_ua="атестат",
        translation_en="School diploma",
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level="A2",
        example_de=None,
        grammar_note=None,
    )
    # 4. Existing non-empty translation_en (missing example_de) -> MUST NOT clear on LLM None
    w_existing_en_null = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="die Spätschicht",
        translation_ua="пізня зміна",
        translation_en="Late shift",
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level="B1",
        example_de=None,
        grammar_note=None,
    )
    # 5. Whitespace-only translation_en + LLM returns placeholder "N/A" -> cleared to None, remains
    w_placeholder_en = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="der Tisch",
        translation_ua="стіл",
        translation_en="   ",
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level="A1",
        example_de="Der **Tisch** ist neu.",
        grammar_note=None,
    )
    # 6. Missing translation_en + LLM returns Cyrillic / overlong -> sanitized to None, remains
    w_cyrillic_en = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="der Zug",
        translation_ua="потяг",
        translation_en=None,
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level="A1",
        example_de="Der **Zug** kommt gleich.",
        grammar_note=None,
    )
    w_overlong_en = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="die Straße",
        translation_ua="вулиця",
        translation_en=None,
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level="A1",
        example_de="Die **Straße** ist breit.",
        grammar_note=None,
    )
    # 7. Foreign user & shared deck words -> MUST NEVER be selected or touched
    w_user_b = await _add_word(
        db_session,
        deck_id=deck_b.id,
        word_de="das Haus",
        translation_ua="будинок",
        translation_en=None,
        part_of_speech="noun",
        cefr_level="A1",
        example_de="Das **Haus** ist groß.",
    )
    w_shared = await _add_word(
        db_session,
        deck_id=shared_deck.id,
        word_de="das Buch",
        translation_ua="книга",
        translation_en=None,
        part_of_speech="noun",
        cefr_level="A1",
        example_de="Das **Buch** ist spannend.",
    )
    await db_session.commit()

    selected_ids = await select_word_ids_for_enrichment(db_session, user_id=USER_A_ID)
    assert selected_ids == [
        w_verb_only_en.id,
        w_blank_en.id,
        w_existing_en_conflict.id,
        w_existing_en_null.id,
        w_placeholder_en.id,
        w_cyrillic_en.id,
        w_overlong_en.id,
    ]

    def _first_pass_handler(
        batch: list[dict[str, Any]],
        _idx: int,
    ) -> WordEnrichmentBatchResponse:
        by_id = {entry["word_id"]: entry for entry in batch}
        assert by_id[w_existing_en_conflict.id]["translation_en"] == "School diploma"
        assert by_id[w_existing_en_null.id]["translation_en"] == "Late shift"
        assert by_id[w_verb_only_en.id]["translation_en"] is None

        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=w_verb_only_en.id,
                    part_of_speech="verb",
                    partizip_ii="ist gefeiert",  # conflicting -> MUST NOT overwrite
                    cefr_level="C2",  # conflicting -> MUST NOT overwrite
                    example_de="Overwrite.",  # conflicting -> MUST NOT overwrite
                    translation_en="  To\tcelebrate  ",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_blank_en.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="B1",
                    example_de="Sie hat ihr **Abitur** bestanden.",
                    translation_en="  High   school\n/\tsecondary   diploma  ",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_existing_en_conflict.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A2",
                    example_de="Er zeigt stolz sein **Zeugnis**.",
                    translation_en="College degree (WRONG OVERWRITE)",
                ),
                # Duplicate word_id -> MUST be ignored
                WordEnrichmentLLMItem(
                    word_id=w_existing_en_conflict.id,
                    part_of_speech="verb",
                    partizip_ii="hat gezeugt",
                    cefr_level="C1",
                    example_de="Duplicate example.",
                    translation_en="Duplicate translation",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_existing_en_null.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="B1",
                    example_de="Heute habe ich **Spätschicht**.",
                    translation_en=None,  # MUST NOT clear existing "Late shift"
                ),
                WordEnrichmentLLMItem(
                    word_id=w_placeholder_en.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="Der **Tisch** ist neu.",
                    translation_en="N/A",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_cyrillic_en.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="Der **Zug** kommt gleich.",
                    translation_en="потяг",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_overlong_en.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="Die **Straße** ist breit.",
                    translation_en="Street " + ("x" * 255),  # > 255 chars -> sanitized to None
                ),
                # Foreign & shared word_ids injected by LLM -> MUST be ignored
                WordEnrichmentLLMItem(
                    word_id=w_user_b.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="Das **Haus** ist groß.",
                    translation_en="House",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_shared.id,
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="Das **Buch** ist spannend.",
                    translation_en="Book",
                ),
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_first_pass_handler)
    first_result = await enrich_user_vocabulary(
        db_session,
        fake_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    # 7 words processed, 0 verbs updated (w_verb_only_en already had partizip_ii),
    # 3 words remain needing translation_en (w_placeholder_en, w_cyrillic_en, w_overlong_en)
    assert first_result == EnrichmentResult(processed=7, verbs_updated=0, remaining=3)
    assert len(fake_llm.calls) == 1

    for w in (
        w_verb_only_en,
        w_blank_en,
        w_existing_en_conflict,
        w_existing_en_null,
        w_placeholder_en,
        w_cyrillic_en,
        w_overlong_en,
        w_user_b,
        w_shared,
    ):
        await db_session.refresh(w)

    assert w_verb_only_en.word_de == "feiern"
    assert w_verb_only_en.translation_ua == "святкувати"
    assert w_verb_only_en.translation_en == "To celebrate"
    assert w_verb_only_en.partizip_ii == "hat gefeiert"
    assert w_verb_only_en.cefr_level == "A1"
    assert w_verb_only_en.example_de == "Wir **feiern** heute Geburtstag."

    assert w_blank_en.translation_en == "High school / secondary diploma"
    assert w_existing_en_conflict.translation_en == "School diploma"
    assert w_existing_en_conflict.example_de == "Er zeigt stolz sein **Zeugnis**."
    assert w_existing_en_null.translation_en == "Late shift"
    assert w_existing_en_null.example_de == "Heute habe ich **Spätschicht**."

    # Invalid / placeholder / overlong values cleaned to None without DB error
    assert w_placeholder_en.translation_en is None
    assert w_cyrillic_en.translation_en is None
    assert w_overlong_en.translation_en is None

    # Foreign and shared words untouched
    assert w_user_b.translation_en is None
    assert w_shared.translation_en is None

    # Second pass fills the 3 remaining words with valid English translations
    def _second_pass_handler(
        batch: list[dict[str, Any]],
        _idx: int,
    ) -> WordEnrichmentBatchResponse:
        assert [item["word_id"] for item in batch] == [
            w_placeholder_en.id,
            w_cyrillic_en.id,
            w_overlong_en.id,
        ]
        en_map = {
            w_placeholder_en.id: "Table",
            w_cyrillic_en.id: "Train",
            w_overlong_en.id: "Street",
        }
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech="noun",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de=item["example_de"],
                    translation_en=en_map[item["word_id"]],
                )
                for item in batch
            ],
        )

    second_llm = FakeEnrichmentLLM(handler=_second_pass_handler)
    second_result = await enrich_user_vocabulary(
        db_session,
        second_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert second_result == EnrichmentResult(processed=3, verbs_updated=0, remaining=0)

    # Third pass (idempotency): all words have grammar_note IS NULL, yet ZERO LLM calls happen
    def _forbid(_batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        raise AssertionError("LLM must not be called once translation_en is filled")

    forbid_llm = FakeEnrichmentLLM(handler=_forbid)
    third_result = await enrich_user_vocabulary(
        db_session,
        forbid_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert third_result == EnrichmentResult(processed=0, verbs_updated=0, remaining=0)
    assert forbid_llm.calls == []

    test_app = _build_test_client_app(db_session, llm_override=forbid_llm)
    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        ep_resp = await client.post(
            "/api/words/enrich-partizip",
            headers=build_tma_headers(USER_A_ID),
        )
    assert ep_resp.status_code == 200
    assert ep_resp.json() == {"processed": 0, "verbs_updated": 0, "remaining": 0}
    assert forbid_llm.calls == []
    user_a = await db_session.get(User, USER_A_ID)
    assert user_a is not None
    assert user_a.daily_llm_calls == 0


async def test_auto_enrichment_on_import_and_sync_sheets_populates_translation_en(
    db_session: AsyncSession,
) -> None:
    def _classify(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        mapping = {
            "die Spätschicht": (
                "noun",
                None,
                "B1",
                "Er arbeitet diese Woche in der **Spätschicht**.",
                None,
                "Late shift",
            ),
            "feiern": (
                "verb",
                "hat gefeiert",
                "A1",
                "Wir **feiern** heute Abend zusammen.",
                None,
                "To celebrate",
            ),
            "das Abitur": (
                "noun",
                None,
                "B1",
                "Sie hat ihr **Abitur** mit guten Noten bestanden.",
                None,
                "High school / secondary diploma",
            ),
        }
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech=mapping[item["word_de"]][0],
                    partizip_ii=mapping[item["word_de"]][1],
                    cefr_level=mapping[item["word_de"]][2],
                    example_de=mapping[item["word_de"]][3],
                    grammar_note=mapping[item["word_de"]][4],
                    translation_en=mapping[item["word_de"]][5],
                )
                for item in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_classify)
    test_app = _build_test_client_app(
        db_session,
        llm_override=fake_llm,
        llm_api_key="configured-key",
    )

    sheets_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
    export_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv"
    with respx.mock(assert_all_called=True) as mock_http:
        mock_http.get(export_url).mock(
            return_value=httpx.Response(
                200,
                text="word_de,translation_ua\ndas Abitur,атестат про середню освіту\n",
                headers={"content-type": "text/csv; charset=utf-8"},
            ),
        )
        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            imp_resp = await client.post(
                "/api/words/import",
                headers=build_tma_headers(USER_A_ID),
                json={"text": "die Spätschicht - пізня зміна\nfeiern - святкувати\n"},
            )
            assert imp_resp.status_code == 200
            assert imp_resp.json() == {"imported": 2, "duplicates": 0, "skipped": 0}

            sync_resp = await client.post(
                "/api/words/sync-sheets",
                headers=build_tma_headers(USER_A_ID),
                json={"sheets_url": sheets_url},
            )
            assert sync_resp.status_code == 200
            assert sync_resp.json() == {"imported": 1, "duplicates": 0, "skipped": 0}

            list_resp = await client.get("/api/words", headers=build_tma_headers(USER_A_ID))
            assert list_resp.status_code == 200
            by_word = {item["word_de"]: item for item in list_resp.json()["items"]}
            assert by_word["die Spätschicht"]["translation_en"] == "Late shift"
            assert by_word["feiern"]["translation_en"] == "To celebrate"
            assert by_word["das Abitur"]["translation_en"] == "High school / secondary diploma"

    # Without LLM_API_KEY configured, newly imported words keep translation_en = None
    app_no_llm = _build_test_client_app(db_session, llm_api_key=None)
    async with AsyncClient(
        transport=ASGITransport(app=app_no_llm),
        base_url="http://testserver",
    ) as client:
        imp_no_llm = await client.post(
            "/api/words/import",
            headers=build_tma_headers(USER_B_ID),
            json={"text": "der Tisch - стіл\n"},
        )
        assert imp_no_llm.status_code == 200
        words_b = (await client.get("/api/words", headers=build_tma_headers(USER_B_ID))).json()
        assert words_b["total"] == 1
        assert words_b["items"][0]["translation_en"] is None


# ---------------------------------------------------------------------------
# Issue #40: automatic noun article (der/die/das) helpers, prompt, collisions, E2E
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("der", "der"),
        ("die", "die"),
        ("das", "das"),
        ("  DER  ", "der"),
        ("\tdie\n", "die"),
        ("Das", "das"),
        ("ein", None),
        ("eine", None),
        ("einen", None),
        ("den", None),
        ("dem", None),
        ("des", None),
        ("der/die", None),
        ("none", None),
        ("null", None),
        ("n/a", None),
        ("", None),
        ("   \t\n  ", None),
        (None, None),
    ],
)
def test_normalize_noun_article(raw: str | None, expected: str | None) -> None:
    assert isinstance(ALLOWED_NOUN_ARTICLES, frozenset)
    assert set(ALLOWED_NOUN_ARTICLES) == {"der", "die", "das"}
    assert MAX_WORD_DE_LENGTH == 255
    assert normalize_noun_article(raw) == expected


@pytest.mark.parametrize(
    ("word_de", "expected"),
    [
        ("der Zug", True),
        ("Die Lampe", True),
        ("DAS Haus", True),
        ("  der\tTisch", True),
        ("die\nStraße", True),
        ("das   Auto", True),
        ("Dienstag", False),
        ("Derivat", False),
        ("Dasein", False),
        ("Diebstahl", False),
        ("derartig", False),
        ("diese", False),
        ("der", False),
        ("die", False),
        ("das", False),
        ("  der  ", False),
        ("DIE\t", False),
        ("ein Koffer", False),
        ("eine Frage", False),
        ("Eine Idee", False),
        ("", False),
        ("   \t\n ", False),
    ],
)
def test_has_leading_definite_article(word_de: str, expected: bool) -> None:
    assert has_leading_definite_article(word_de) is expected


@pytest.mark.parametrize(
    ("word_de", "article", "expected"),
    [
        ("Schulabschluss", "der", "der Schulabschluss"),
        ("koffer", "der", "der Koffer"),
        ("  koffer  ", "  DER  ", "der Koffer"),
        ("T-Shirt", "das", "das T-Shirt"),
        ("t-Shirt", "das", "das T-Shirt"),
        ("E-Mail", "die", "die E-Mail"),
        ("U-Bahn", "die", "die U-Bahn"),
        ("übung", "die", "die Übung"),
        ("öl", "das", "das Öl"),
        ("ärger", "der", "der Ärger"),
        ("Dienstag", "der", "der Dienstag"),
        ("Derivat", "das", "das Derivat"),
        ("Dasein", "das", "das Dasein"),
        ("Diebstahl", "der", "der Diebstahl"),
        ("Eltern", "die", "die Eltern"),
        ("Einheit", "die", "die Einheit"),
        ("Einkauf", "der", "der Einkauf"),
        ("a" * 251, "der", "der A" + ("a" * 250)),
        ("a" * 252, "der", None),
        ("der Zug", "der", None),
        ("der Zug", "die", None),
        ("Die Lampe", "die", None),
        ("DAS Haus", "das", None),
        ("  der\tTisch", "der", None),
        ("ein Koffer", "der", None),
        ("Eine Frage", "die", None),
        ("ein bisschen Zeit", "die", None),
        ("  EIN\tHaus  ", "das", None),
        ("Koffer", None, None),
        ("Koffer", "ein", None),
        ("Koffer", "none", None),
        ("Koffer", "der/die", None),
        ("", "der", None),
        ("   \t ", "die", None),
    ],
)
def test_format_noun_with_article(
    word_de: str,
    article: str | None,
    expected: str | None,
) -> None:
    result = format_noun_with_article(word_de, article)
    assert result == expected
    if result is not None:
        assert len(result) <= MAX_WORD_DE_LENGTH


def test_word_enrichment_llm_item_article_validation_and_prompts() -> None:
    item_with_article = WordEnrichmentLLMItem.model_validate(
        {"word_id": 1, "part_of_speech": "noun", "article": "der"},
    )
    assert item_with_article.article == "der"

    item_with_none = WordEnrichmentLLMItem.model_validate(
        {"word_id": 2, "part_of_speech": "verb", "article": None},
    )
    assert item_with_none.article is None

    item_omitted = WordEnrichmentLLMItem.model_validate(
        {"word_id": 3, "part_of_speech": "adjective"},
    )
    assert item_omitted.article is None

    for bad_article in (1, True, False, ["der"], {"value": "der"}):
        with pytest.raises(ValidationError):
            WordEnrichmentLLMItem.model_validate(
                {"word_id": 1, "part_of_speech": "noun", "article": bad_article},
            )

    with pytest.raises(ValidationError):
        WordEnrichmentLLMItem.model_validate(
            {"word_id": 1, "part_of_speech": "noun", "article": "der", "unexpected": "x"},
        )

    sample_word = Word(
        id=42,
        deck_id=1,
        word_de="Eltern",
        translation_ua="батьки",
    )
    system_prompt, user_prompt = build_enrichment_prompts([sample_word])
    assert "`article`" in system_prompt
    assert '"der"' in system_prompt
    assert '"die"' in system_prompt
    assert '"das"' in system_prompt
    assert "Eltern" in system_prompt
    assert "Lebensmittel" in system_prompt
    assert '"article": null' in system_prompt
    assert '"article": "der"' in system_prompt
    assert "`article`" in user_prompt

    # Embedded JSON example in the system prompt must strictly satisfy WordEnrichmentBatchResponse
    example_json_start = system_prompt.index('{"items":')
    parsed_example = WordEnrichmentBatchResponse.model_validate_json(
        system_prompt[example_json_start:],
    )
    assert [it.article for it in parsed_example.items] == [None, None, "der"]


async def test_enrich_noun_articles_updates_bare_nouns_and_preserves_invariants(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)

    # Bare nouns (including umlauts, interior caps, plural-only, Die-/Der-/Das- prefixes)
    w_schulabschluss = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Schulabschluss",
        translation_ua="атестат про освіту",
    )
    w_koffer = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="koffer",
        translation_ua="валіза",
    )
    w_tshirt = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="T-Shirt",
        translation_ua="футболка",
    )
    w_ubahn = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="U-Bahn",
        translation_ua="метро",
    )
    w_uebung = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="übung",
        translation_ua="вправа",
    )
    w_eltern = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Eltern",
        translation_ua="батьки",
    )
    w_dienstag = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Dienstag",
        translation_ua="вівторок",
    )
    w_derivat = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Derivat",
        translation_ua="похідна",
    )
    w_dasein = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Dasein",
        translation_ua="існування",
    )
    # Bare noun with pre-filled part_of_speech="noun" (and whitespace variant) missing other fields
    w_prefilled_noun = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Diebstahl",
        translation_ua="крадіжка",
        part_of_speech="  Noun  ",
    )
    # Existing definite articles -> MUST NEVER be overwritten even on conflicting LLM article
    w_existing_der = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="der Zug",
        translation_ua="потяг",
    )
    w_existing_die_cap = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Die Straße",
        translation_ua="вулиця",
    )
    w_existing_das_upper = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="DAS Haus",
        translation_ua="будинок",
    )
    # Indefinite articles -> MUST NEVER become "der ein Koffer" / "die eine Idee"
    w_ein = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="ein Koffer",
        translation_ua="одна валіза",
    )
    w_eine = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Eine Idee",
        translation_ua="ідея",
    )
    # Non-nouns (even when LLM falsely returns an article, or pre-filled verb with LLM "noun")
    w_prefilled_verb = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Beginnen",
        translation_ua="починати",
        part_of_speech="verb",
    )
    w_adj = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="schnell",
        translation_ua="швидкий",
    )
    w_adverb = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="heute",
        translation_ua="сьогодні",
    )
    w_phrase = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="Guten Tag",
        translation_ua="добрий день",
    )
    w_other = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="trotzdem",
        translation_ua="попри це",
    )
    # Overlong bare noun (252 chars -> "der " + 252 = 256 > 255) -> unchanged, metadata filled
    overlong_noun_text = "W" + ("a" * 251)
    w_overlong = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de=overlong_noun_text,
        translation_ua="довге слово",
    )
    await db_session.commit()

    article_plan: dict[int, tuple[str, str | None, str | None]] = {
        w_schulabschluss.id: ("noun", "der", None),
        w_koffer.id: ("noun", "  DER ", None),
        w_tshirt.id: ("noun", "das", None),
        w_ubahn.id: ("noun", "die", None),
        w_uebung.id: ("noun", "die", None),
        w_eltern.id: ("noun", "die", None),
        w_dienstag.id: ("noun", "der", None),
        w_derivat.id: ("noun", "das", None),
        w_dasein.id: ("noun", "das", None),
        w_prefilled_noun.id: ("verb", "der", "hat gestohlen"),  # existing POS="  Noun  " wins
        w_existing_der.id: ("noun", "die", None),  # conflicting -> must stay "der Zug"
        w_existing_die_cap.id: ("noun", "das", None),  # conflicting -> must stay "Die Straße"
        w_existing_das_upper.id: ("noun", "der", None),  # conflicting -> must stay "DAS Haus"
        w_ein.id: ("noun", "der", None),
        w_eine.id: ("noun", "die", None),
        w_prefilled_verb.id: ("noun", "der", "hat begonnen"),  # existing POS="verb" wins!
        w_adj.id: ("adjective", "der", None),
        w_adverb.id: ("adverb", "die", None),
        w_phrase.id: ("phrase", "der", None),
        w_other.id: ("other", "das", None),
        w_overlong.id: ("noun", "der", None),
    }

    def _handler(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=entry["word_id"],
                    part_of_speech=article_plan[entry["word_id"]][0],
                    article=article_plan[entry["word_id"]][1],
                    partizip_ii=article_plan[entry["word_id"]][2],
                    cefr_level="A2",
                    example_de=f"Das Wort **{entry['word_de']}** ist wichtig.",
                    translation_en=f"English {entry['word_id']}",
                )
                for entry in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_handler)
    result = await enrich_user_vocabulary(
        db_session,
        fake_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert result == EnrichmentResult(processed=len(article_plan), verbs_updated=1, remaining=0)
    assert len(fake_llm.calls) == 1

    for word in (
        w_schulabschluss,
        w_koffer,
        w_tshirt,
        w_ubahn,
        w_uebung,
        w_eltern,
        w_dienstag,
        w_derivat,
        w_dasein,
        w_prefilled_noun,
        w_existing_der,
        w_existing_die_cap,
        w_existing_das_upper,
        w_ein,
        w_eine,
        w_prefilled_verb,
        w_adj,
        w_adverb,
        w_phrase,
        w_other,
        w_overlong,
    ):
        await db_session.refresh(word)

    assert w_schulabschluss.word_de == "der Schulabschluss"
    assert w_schulabschluss.translation_ua == "атестат про освіту"
    assert w_koffer.word_de == "der Koffer"
    assert w_koffer.translation_ua == "валіза"
    assert w_tshirt.word_de == "das T-Shirt"
    assert w_ubahn.word_de == "die U-Bahn"
    assert w_uebung.word_de == "die Übung"
    assert w_eltern.word_de == "die Eltern"
    assert w_dienstag.word_de == "der Dienstag"
    assert w_derivat.word_de == "das Derivat"
    assert w_dasein.word_de == "das Dasein"
    assert w_prefilled_noun.word_de == "der Diebstahl"
    assert w_prefilled_noun.part_of_speech == "  Noun  "
    assert w_prefilled_noun.partizip_ii is None

    # Untouched existing articles, indefinite articles, non-nouns, overlong noun
    assert w_existing_der.word_de == "der Zug"
    assert w_existing_die_cap.word_de == "Die Straße"
    assert w_existing_das_upper.word_de == "DAS Haus"
    assert w_ein.word_de == "ein Koffer"
    assert w_eine.word_de == "Eine Idee"
    assert w_prefilled_verb.word_de == "Beginnen"
    assert w_prefilled_verb.part_of_speech == "verb"
    assert w_prefilled_verb.partizip_ii == "hat begonnen"
    assert w_adj.word_de == "schnell"
    assert w_adverb.word_de == "heute"
    assert w_phrase.word_de == "Guten Tag"
    assert w_other.word_de == "trotzdem"
    assert w_overlong.word_de == overlong_noun_text
    assert w_overlong.part_of_speech == "noun"
    assert w_overlong.cefr_level == "A2"
    assert w_overlong.translation_ua == "довге слово"

    # Idempotency: words that stayed without definite articles (ein/eine, overlong) trigger 0 calls
    def _forbid(_batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        raise AssertionError("LLM must not be called on idempotent re-run")

    forbid_llm = FakeEnrichmentLLM(handler=_forbid)
    second = await enrich_user_vocabulary(
        db_session,
        forbid_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert second == EnrichmentResult(processed=0, verbs_updated=0, remaining=0)
    assert forbid_llm.calls == []


async def test_enrich_noun_article_db_and_intrabatch_collisions_and_idempotency(
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_and_deck(db_session, USER_A_ID)

    # 1. Pre-existing fully enriched rows in DB (NOT in the enrichment batch):
    #    exact case ("der Koffer") and uppercase with spaces ("  DER TISCH  ")
    w_existing_koffer = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="der Koffer",
        translation_ua="валіза (стара)",
        translation_en="Suitcase",
        part_of_speech="noun",
        cefr_level="A2",
        example_de="Der **Koffer** ist schwer.",
    )
    w_existing_tisch = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="  DER TISCH  ",
        translation_ua="стіл (старий)",
        translation_en="Table",
        part_of_speech="noun",
        cefr_level="A1",
        example_de="Der **Tisch** ist groß.",
    )

    # 2. Bare nouns in DB that would collide with the pre-existing rows above
    w_bare_koffer = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="Koffer",
        translation_ua="валіза",
    )
    w_bare_tisch = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="Tisch",
        translation_ua="стіл",
    )

    # 3. Intra-batch collision (bare + already-articled row in the SAME batch)
    w_bare_lampe = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="Lampe",
        translation_ua="лампа",
    )
    w_articled_lampe = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="DIE LAMPE",
        translation_ua="лампа (з артиклем)",
    )

    # 4. Intra-batch rename collision: PostgreSQL TRIM(BOTH FROM word_de) trims only ' ',
    #    so "Stuhl" and "\tStuhl" coexist in the deck, yet both format to "der Stuhl"
    w_stuhl_1 = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="Stuhl",
        translation_ua="стілець",
    )
    w_stuhl_2 = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="\tStuhl",
        translation_ua="стілець 2",
    )

    # 5. Bare noun where LLM returns article=None -> stays bare, remains idempotent
    w_null_article = await _add_word(
        db_session,
        deck_id=deck_a.id,
        word_de="Brille",
        translation_ua="окуляри",
    )
    await db_session.commit()

    article_by_id: dict[int, str | None] = {
        w_bare_koffer.id: "der",
        w_bare_tisch.id: "der",
        w_bare_lampe.id: "die",
        w_articled_lampe.id: "die",
        w_stuhl_1.id: "der",
        w_stuhl_2.id: "der",
        w_null_article.id: None,
    }

    def _handler(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=entry["word_id"],
                    part_of_speech="noun",
                    article=article_by_id[entry["word_id"]],
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de=f"Hier ist **{entry['word_de'].strip()}**.",
                    grammar_note="Plural: -n" if entry["word_id"] == w_bare_koffer.id else None,
                    translation_en=f"Translation {entry['word_id']}",
                )
                for entry in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_handler)
    result = await enrich_user_vocabulary(
        db_session,
        fake_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert result == EnrichmentResult(processed=7, verbs_updated=0, remaining=0)
    assert len(fake_llm.calls) == 1

    for w in (
        w_existing_koffer,
        w_existing_tisch,
        w_bare_koffer,
        w_bare_tisch,
        w_bare_lampe,
        w_articled_lampe,
        w_stuhl_1,
        w_stuhl_2,
        w_null_article,
    ):
        await db_session.refresh(w)

    # Existing DB rows untouched
    assert w_existing_koffer.word_de == "der Koffer"
    assert w_existing_tisch.word_de == "  DER TISCH  "

    # Colliding bare words keep original word_de AND still persist ALL other metadata!
    assert w_bare_koffer.word_de == "Koffer"
    assert w_bare_koffer.translation_ua == "валіза"
    assert w_bare_koffer.part_of_speech == "noun"
    assert w_bare_koffer.cefr_level == "A1"
    assert w_bare_koffer.example_de == "Hier ist **Koffer**."
    assert w_bare_koffer.grammar_note == "Plural: -n"
    assert w_bare_koffer.translation_en == f"Translation {w_bare_koffer.id}"

    assert w_bare_tisch.word_de == "Tisch"
    assert w_bare_tisch.part_of_speech == "noun"
    assert w_bare_tisch.cefr_level == "A1"
    assert w_bare_tisch.example_de == "Hier ist **Tisch**."
    assert w_bare_tisch.translation_en == f"Translation {w_bare_tisch.id}"

    assert w_bare_lampe.word_de == "Lampe"
    assert w_bare_lampe.part_of_speech == "noun"
    assert w_bare_lampe.cefr_level == "A1"
    assert w_articled_lampe.word_de == "DIE LAMPE"
    assert w_articled_lampe.part_of_speech == "noun"

    # Intra-batch rename collision: first renames cleanly, second stays unchanged with metadata
    assert w_stuhl_1.word_de == "der Stuhl"
    assert w_stuhl_1.part_of_speech == "noun"
    assert w_stuhl_2.word_de == "\tStuhl"
    assert w_stuhl_2.part_of_speech == "noun"
    assert w_stuhl_2.cefr_level == "A1"
    assert w_stuhl_2.translation_en == f"Translation {w_stuhl_2.id}"

    # article=None word stays bare with all metadata populated
    assert w_null_article.word_de == "Brille"
    assert w_null_article.part_of_speech == "noun"
    assert w_null_article.cefr_level == "A1"
    assert w_null_article.translation_en == f"Translation {w_null_article.id}"

    # Idempotency after collision and article=None: 0 LLM calls via service and HTTP endpoint
    def _forbid(_batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        raise AssertionError("LLM must not be called again after collision or null article")

    forbid_llm = FakeEnrichmentLLM(handler=_forbid)
    second = await enrich_user_vocabulary(
        db_session,
        forbid_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert second == EnrichmentResult(processed=0, verbs_updated=0, remaining=0)
    assert forbid_llm.calls == []

    test_app = _build_test_client_app(db_session, llm_override=forbid_llm)
    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://testserver",
    ) as client:
        resp = await client.post(
            "/api/words/enrich-partizip",
            headers=build_tma_headers(USER_A_ID),
        )
    assert resp.status_code == 200
    assert resp.json() == {"processed": 0, "verbs_updated": 0, "remaining": 0}
    assert forbid_llm.calls == []


async def test_enrich_noun_article_collision_isolation_across_decks_and_users(
    db_session: AsyncSession,
) -> None:
    _, deck_a_primary = await _seed_user_and_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_and_deck(db_session, USER_B_ID)

    # Another personal deck of User A + a shared deck (owner_id IS NULL)
    deck_a_secondary = Deck(owner_id=USER_A_ID, title="B1 Extra", level="B1")
    shared_deck = Deck(owner_id=None, title="Shared A1", level="A1")
    db_session.add_all([deck_a_secondary, shared_deck])
    await db_session.flush()

    # User B and User A's secondary deck already have "der Koffer"
    w_user_b_existing = await _add_word(
        db_session,
        deck_id=deck_b.id,
        word_de="der Koffer",
        translation_ua="валіза B",
        translation_en="Suitcase",
        part_of_speech="noun",
        cefr_level="A2",
        example_de="Der **Koffer** ist neu.",
    )
    w_user_b_bare = await _add_word(
        db_session,
        deck_id=deck_b.id,
        word_de="Schlüssel",
        translation_ua="ключ B",
    )
    w_shared_bare = await _add_word(
        db_session,
        deck_id=shared_deck.id,
        word_de="Fenster",
        translation_ua="вікно",
    )
    await _add_word(
        db_session,
        deck_id=deck_a_secondary.id,
        word_de="der Koffer",
        translation_ua="валіза (друга колода)",
        translation_en="Suitcase",
        part_of_speech="noun",
        cefr_level="A2",
        example_de="Der **Koffer** steht dort.",
    )
    # User A's primary deck has bare "Koffer" -> MUST NOT be blocked by User B or secondary deck
    w_user_a_bare = await _add_word(
        db_session,
        deck_id=deck_a_primary.id,
        word_de="Koffer",
        translation_ua="валіза A",
    )
    await db_session.commit()

    def _handler(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        assert [item["word_id"] for item in batch] == [w_user_a_bare.id]
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=w_user_a_bare.id,
                    part_of_speech="noun",
                    article="der",
                    partizip_ii=None,
                    cefr_level="A2",
                    example_de="Der **Koffer** ist gepackt.",
                    translation_en="Suitcase",
                ),
                # Foreign user and shared deck words injected by LLM -> MUST be ignored
                WordEnrichmentLLMItem(
                    word_id=w_user_b_bare.id,
                    part_of_speech="noun",
                    article="der",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="Der **Schlüssel** liegt hier.",
                    translation_en="Key",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_shared_bare.id,
                    part_of_speech="noun",
                    article="das",
                    partizip_ii=None,
                    cefr_level="A1",
                    example_de="Das **Fenster** ist offen.",
                    translation_en="Window",
                ),
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_handler)
    result = await enrich_user_vocabulary(
        db_session,
        fake_llm,  # type: ignore[arg-type]
        user_id=USER_A_ID,
    )
    assert result == EnrichmentResult(processed=1, verbs_updated=0, remaining=0)

    for w in (w_user_a_bare, w_user_b_existing, w_user_b_bare, w_shared_bare):
        await db_session.refresh(w)

    assert w_user_a_bare.word_de == "der Koffer"
    assert w_user_a_bare.translation_ua == "валіза A"
    assert w_user_a_bare.part_of_speech == "noun"
    # Foreign & shared words completely untouched
    assert w_user_b_existing.word_de == "der Koffer"
    assert w_user_b_bare.word_de == "Schlüssel"
    assert w_user_b_bare.part_of_speech is None
    assert w_shared_bare.word_de == "Fenster"
    assert w_shared_bare.part_of_speech is None


async def test_e2e_import_sync_and_enrich_partizip_auto_prepend_noun_articles(
    db_session: AsyncSession,
) -> None:
    def _classify(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        mapping: dict[str, tuple[str, str | None, str | None, str, str, str]] = {
            "Schulabschluss": (
                "noun",
                "der",
                None,
                "B1",
                "Er hat seinen **Schulabschluss** bestanden.",
                "School diploma",
            ),
            "T-Shirt": (
                "noun",
                "das",
                None,
                "A1",
                "Ich trage ein blaues **T-Shirt**.",
                "T-shirt",
            ),
            "Eltern": (
                "noun",
                "die",
                None,
                "A1",
                "Meine **Eltern** wohnen in Kiew.",
                "Parents",
            ),
            "Beginnen": (
                "verb",
                None,
                "hat begonnen",
                "A1",
                "Der Kurs **beginnt** morgen.",
                "To begin",
            ),
            "der Zug": (
                "noun",
                "die",  # conflicting -> must stay "der Zug"
                None,
                "A2",
                "Der **Zug** fährt pünktlich ab.",
                "Train",
            ),
            "übung": (
                "noun",
                "die",
                None,
                "A2",
                "Diese **Übung** ist sehr nützlich.",
                "Exercise",
            ),
            "Dienstag": (
                "noun",
                "der",
                None,
                "A1",
                "Am **Dienstag** habe ich Deutschkurs.",
                "Tuesday",
            ),
        }
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech=mapping[item["word_de"]][0],
                    article=mapping[item["word_de"]][1],
                    partizip_ii=mapping[item["word_de"]][2],
                    cefr_level=mapping[item["word_de"]][3],
                    example_de=mapping[item["word_de"]][4],
                    translation_en=mapping[item["word_de"]][5],
                )
                for item in batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_classify)
    test_app = _build_test_client_app(
        db_session,
        llm_override=fake_llm,
        llm_api_key="configured-key",
    )

    # 1. E2E auto-enrichment via POST /api/words/import + POST /api/words/sync-sheets
    sheets_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
    export_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv"
    with respx.mock(assert_all_called=True) as mock_http:
        mock_http.get(export_url).mock(
            return_value=httpx.Response(
                200,
                text="word_de,translation_ua\nübung,вправа\n",
                headers={"content-type": "text/csv; charset=utf-8"},
            ),
        )
        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://testserver",
        ) as client:
            imp_resp = await client.post(
                "/api/words/import",
                headers=build_tma_headers(USER_A_ID),
                json={
                    "text": (
                        "Schulabschluss - атестат про освіту\n"
                        "T-Shirt - футболка\n"
                        "Eltern - батьки\n"
                        "Beginnen - починати\n"
                        "der Zug - потяг\n"
                    ),
                },
            )
            assert imp_resp.status_code == 200
            assert imp_resp.json() == {"imported": 5, "duplicates": 0, "skipped": 0}

            sync_resp = await client.post(
                "/api/words/sync-sheets",
                headers=build_tma_headers(USER_A_ID),
                json={"sheets_url": sheets_url},
            )
            assert sync_resp.status_code == 200
            assert sync_resp.json() == {"imported": 1, "duplicates": 0, "skipped": 0}

            # 2. Seed one bare noun directly and enrich via POST /api/words/enrich-partizip
            _, deck = await _seed_user_and_deck(db_session, USER_A_ID)
            await _add_word(
                db_session,
                deck_id=deck.id,
                word_de="Dienstag",
                translation_ua="вівторок",
            )
            await db_session.commit()

            enrich_resp = await client.post(
                "/api/words/enrich-partizip",
                headers=build_bot_headers(USER_A_ID),
            )
            assert enrich_resp.status_code == 200
            assert enrich_resp.json() == {"processed": 1, "verbs_updated": 0, "remaining": 0}

            # Verify via GET /api/words
            list_resp = await client.get("/api/words", headers=build_tma_headers(USER_A_ID))
            assert list_resp.status_code == 200
            by_word = {item["word_de"]: item for item in list_resp.json()["items"]}
            assert set(by_word.keys()) == {
                "der Schulabschluss",
                "das T-Shirt",
                "die Eltern",
                "Beginnen",
                "der Zug",
                "die Übung",
                "der Dienstag",
            }
            assert by_word["der Schulabschluss"]["translation_ua"] == "атестат про освіту"
            assert by_word["der Schulabschluss"]["part_of_speech"] == "noun"
            assert by_word["das T-Shirt"]["translation_ua"] == "футболка"
            assert by_word["die Eltern"]["translation_ua"] == "батьки"
            assert by_word["Beginnen"]["partizip_ii"] == "hat begonnen"
            assert by_word["der Zug"]["translation_ua"] == "потяг"
            assert by_word["die Übung"]["translation_ua"] == "вправа"
            assert by_word["der Dienstag"]["translation_ua"] == "вівторок"

            # Repeat POST /api/words/enrich-partizip -> idempotent 0 LLM calls
            calls_before = len(fake_llm.calls)
            repeat_resp = await client.post(
                "/api/words/enrich-partizip",
                headers=build_tma_headers(USER_A_ID),
            )
            assert repeat_resp.status_code == 200
            assert repeat_resp.json() == {"processed": 0, "verbs_updated": 0, "remaining": 0}
            assert len(fake_llm.calls) == calls_before


async def test_enrich_noun_article_with_real_llm_service_via_respx(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)
    w_noun = await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="E-Mail",
        translation_ua="електронний лист",
    )
    await db_session.commit()

    llm_payload = {
        "items": [
            {
                "word_id": w_noun.id,
                "part_of_speech": "noun",
                "article": "die",
                "partizip_ii": None,
                "cefr_level": "A1",
                "example_de": "Ich schreibe eine **E-Mail**.",
                "grammar_note": None,
                "translation_en": "Email",
            },
        ],
    }

    with respx.mock(assert_all_called=True) as mock_http:
        route = mock_http.post("https://mock-llm.local/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "chatcmpl-article-1",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": "mock-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(llm_payload, ensure_ascii=False),
                            },
                            "finish_reason": "stop",
                        },
                    ],
                },
            ),
        )
        async with httpx.AsyncClient() as http_client:
            llm_service = LLMService(
                base_url="https://mock-llm.local",
                api_key="mock-secret-key",
                model="mock-model",
                http_client=http_client,
                max_parse_retries=0,
                transport_max_attempts=1,
            )
            result = await enrich_user_vocabulary(
                db_session,
                llm_service,
                user_id=USER_A_ID,
            )
            assert route.call_count == 1

    assert result == EnrichmentResult(processed=1, verbs_updated=0, remaining=0)
    await db_session.refresh(w_noun)
    assert w_noun.word_de == "die E-Mail"
    assert w_noun.translation_ua == "електронний лист"
    assert w_noun.part_of_speech == "noun"
    assert w_noun.cefr_level == "A1"
    assert w_noun.translation_en == "Email"


# ---------------------------------------------------------------------------
# Multi-connection PostgreSQL tests: 3-phase tx/lock release & concurrency
# ---------------------------------------------------------------------------

USER_ENRICH_LOCKS_ID = 7_950_000_201
USER_ENRICH_CONC_MUT_ID = 7_950_000_202
USER_ENRICH_QUOTA_RACE_ID = 7_950_000_203
USER_ENRICH_LLM_ERR_ID = 7_950_000_204


@dataclass
class AsyncEnrichmentLLM:
    """Async LLM stub allowing DB lock probes and concurrent mutations during Phase 2."""

    handler: Callable[[list[dict[str, Any]], int], Awaitable[WordEnrichmentBatchResponse]]
    calls: list[list[dict[str, Any]]] = field(default_factory=list)
    telemetry: list[tuple[str | None, int | None]] = field(default_factory=list)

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
        del messages, system_prompt, temperature, max_tokens
        assert response_model is WordEnrichmentBatchResponse
        words_batch = _extract_prompt_words(user_prompt)
        call_index = len(self.calls)
        self.calls.append(words_batch)
        self.telemetry.append((call_type, user_id))
        return await self.handler(words_batch, call_index)


async def test_enrich_user_vocabulary_releases_tx_and_locks_during_llm_calls(
    migrated_test_db_url: str,
) -> None:
    """Prove enrich_user_vocabulary runs LLM calls with no open DB tx and no row locks."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_ENRICH_LOCKS_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, deck = await _seed_user_and_deck(
                setup_db,
                USER_ENRICH_LOCKS_ID,
                daily_llm_calls=0,
                llm_calls_reset_date=FIXED_NOW.date(),
            )
            w1 = await _add_word(
                setup_db,
                deck_id=deck.id,
                word_de="Kommen",
                translation_ua="приходити",
            )
            w2 = await _add_word(
                setup_db,
                deck_id=deck.id,
                word_de="Geben",
                translation_ua="давати",
            )
            w3 = await _add_word(
                setup_db,
                deck_id=deck.id,
                word_de="Tisch",
                translation_ua="стіл",
            )
            await setup_db.commit()
            word_ids = [w1.id, w2.id, w3.id]

        checked_batches: list[tuple[int, bool]] = []

        async with session_factory() as worker_db:

            async def _probe_during_llm(
                batch: list[dict[str, Any]],
                batch_idx: int,
            ) -> WordEnrichmentBatchResponse:
                assert worker_db.in_transaction() is False

                # Separate connection must acquire FOR UPDATE NOWAIT on users & words
                async with session_factory() as probe_db:
                    locked_uid = (
                        await probe_db.execute(
                            select(User.telegram_id)
                            .where(User.telegram_id == USER_ENRICH_LOCKS_ID)
                            .with_for_update(nowait=True),
                        )
                    ).scalar_one()
                    assert locked_uid == USER_ENRICH_LOCKS_ID

                    locked_wids = (
                        (
                            await probe_db.execute(
                                select(Word.id)
                                .where(Word.id.in_(word_ids))
                                .with_for_update(nowait=True),
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert set(locked_wids) == set(word_ids)
                    await probe_db.rollback()

                checked_batches.append((batch_idx, worker_db.in_transaction()))
                items: list[WordEnrichmentLLMItem] = []
                for entry in batch:
                    if entry["word_de"] == "Tisch":
                        items.append(
                            WordEnrichmentLLMItem(
                                word_id=entry["word_id"],
                                part_of_speech="noun",
                                article="der",
                                partizip_ii=None,
                                cefr_level="A1",
                                example_de="Der **Tisch** steht im Zimmer.",
                                translation_en="Table",
                            ),
                        )
                    else:
                        items.append(
                            WordEnrichmentLLMItem(
                                word_id=entry["word_id"],
                                part_of_speech="verb",
                                article=None,
                                partizip_ii="ist gekommen"
                                if entry["word_de"] == "Kommen"
                                else "hat gegeben",
                                cefr_level="A1",
                                example_de=f"Er wird **{entry['word_de']}**.",
                                translation_en="Verb",
                            ),
                        )
                return WordEnrichmentBatchResponse(items=items)

            result = await enrich_user_vocabulary(
                worker_db,
                AsyncEnrichmentLLM(handler=_probe_during_llm),  # type: ignore[arg-type]
                user_id=USER_ENRICH_LOCKS_ID,
                batch_size=2,
                enforce_quota=True,
                settings=Settings(_env_file=None, daily_llm_limit=10),
                now=FIXED_NOW,
            )

        assert checked_batches == [(0, False), (1, False)]
        assert result == EnrichmentResult(processed=3, verbs_updated=2, remaining=0)

        async with session_factory() as verify_db:
            user_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_ENRICH_LOCKS_ID),
                )
            ).scalar_one()
            assert user_row.daily_llm_calls == 2

            words_after = (
                (
                    await verify_db.execute(
                        select(Word).where(Word.id.in_(word_ids)).order_by(Word.id.asc()),
                    )
                )
                .scalars()
                .all()
            )
            assert [w.word_de for w in words_after] == ["Kommen", "Geben", "der Tisch"]
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_enrich_user_vocabulary_handles_concurrent_delete_and_update_during_phase_2(
    migrated_test_db_url: str,
) -> None:
    """Phase 3 reload skips concurrently deleted words and preserves fresh non-empty fields."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_ENRICH_CONC_MUT_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, deck = await _seed_user_and_deck(setup_db, USER_ENRICH_CONC_MUT_ID)
            w1 = await _add_word(setup_db, deck_id=deck.id, word_de="Lampe", translation_ua="лампа")
            w2 = await _add_word(
                setup_db,
                deck_id=deck.id,
                word_de="Fenster",
                translation_ua="вікно",
            )
            w3 = await _add_word(
                setup_db,
                deck_id=deck.id,
                word_de="Stuhl",
                translation_ua="стілець",
            )
            await setup_db.commit()
            w1_id, w2_id, w3_id = w1.id, w2.id, w3.id

        async with session_factory() as worker_db:

            async def _mutate_concurrently_during_llm(
                batch: list[dict[str, Any]],
                _batch_idx: int,
            ) -> WordEnrichmentBatchResponse:
                assert worker_db.in_transaction() is False
                # Concurrently delete w2 and update w3 on another DB connection
                async with session_factory() as concurrent_db:
                    await concurrent_db.execute(delete(Word).where(Word.id == w2_id))
                    row_w3 = (
                        await concurrent_db.execute(select(Word).where(Word.id == w3_id))
                    ).scalar_one()
                    row_w3.part_of_speech = "noun"
                    row_w3.example_de = "Manuell gesetztes Beispiel."
                    await concurrent_db.commit()

                return WordEnrichmentBatchResponse(
                    items=[
                        WordEnrichmentLLMItem(
                            word_id=entry["word_id"],
                            part_of_speech="noun",
                            article="die"
                            if entry["word_id"] == w1_id
                            else ("das" if entry["word_id"] == w2_id else "der"),
                            partizip_ii=None,
                            cefr_level="A1",
                            example_de=f"LLM Beispiel für **{entry['word_de']}**.",
                            translation_en=f"EN-{entry['word_de']}",
                        )
                        for entry in batch
                    ],
                )

            result = await enrich_user_vocabulary(
                worker_db,
                AsyncEnrichmentLLM(handler=_mutate_concurrently_during_llm),  # type: ignore[arg-type]
                user_id=USER_ENRICH_CONC_MUT_ID,
                batch_size=10,
                enforce_quota=False,
            )

        assert result == EnrichmentResult(processed=2, verbs_updated=0, remaining=0)

        async with session_factory() as verify_db:
            persisted_w1 = (
                await verify_db.execute(select(Word).where(Word.id == w1_id))
            ).scalar_one()
            persisted_w2 = (
                await verify_db.execute(select(Word).where(Word.id == w2_id))
            ).scalar_one_or_none()
            persisted_w3 = (
                await verify_db.execute(select(Word).where(Word.id == w3_id))
            ).scalar_one()

            assert persisted_w1.word_de == "die Lampe"
            assert persisted_w1.translation_en == "EN-Lampe"
            assert persisted_w2 is None
            # Fresh non-empty example_de from concurrent writer MUST be preserved
            assert persisted_w3.example_de == "Manuell gesetztes Beispiel."
            assert persisted_w3.word_de == "der Stuhl"
            assert persisted_w3.cefr_level == "A1"
            assert persisted_w3.translation_en == "EN-Stuhl"
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_enrich_user_vocabulary_phase_3_quota_race_rolls_back_only_current_batch(
    migrated_test_db_url: str,
) -> None:
    """Quota exhausted concurrently before batch 2 raises 429 in Phase 1 with 0 batch-2 calls."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_ENRICH_QUOTA_RACE_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, deck = await _seed_user_and_deck(
                setup_db,
                USER_ENRICH_QUOTA_RACE_ID,
                daily_llm_calls=0,
                llm_calls_reset_date=FIXED_NOW.date(),
            )
            words = [
                await _add_word(
                    setup_db,
                    deck_id=deck.id,
                    word_de=f"Wort{i}",
                    translation_ua=f"слово {i}",
                )
                for i in range(1, 5)
            ]
            await setup_db.commit()
            word_ids = [w.id for w in words]

        llm_calls_seen = 0
        async with session_factory() as worker_db:

            async def _race_quota_during_first_batch(
                batch: list[dict[str, Any]],
                batch_idx: int,
            ) -> WordEnrichmentBatchResponse:
                nonlocal llm_calls_seen
                llm_calls_seen += 1
                assert worker_db.in_transaction() is False
                if batch_idx == 0:
                    # Batch 1 already reserved slot 1/2 in Phase 1; racer takes slot 2/2
                    async with session_factory() as racer_db:
                        await check_and_increment_llm_quota(
                            racer_db,
                            USER_ENRICH_QUOTA_RACE_ID,
                            daily_limit=2,
                            today=FIXED_NOW,
                        )
                        await racer_db.commit()

                return WordEnrichmentBatchResponse(
                    items=[
                        WordEnrichmentLLMItem(
                            word_id=entry["word_id"],
                            part_of_speech="noun",
                            article="das",
                            partizip_ii=None,
                            cefr_level="A1",
                            example_de=f"Das **{entry['word_de']}** ist klar.",
                            translation_en=f"Word {entry['word_id']}",
                        )
                        for entry in batch
                    ],
                )

            with pytest.raises(DailyLLMLimitExceededError) as exc_info:
                await enrich_user_vocabulary(
                    worker_db,
                    AsyncEnrichmentLLM(handler=_race_quota_during_first_batch),  # type: ignore[arg-type]
                    user_id=USER_ENRICH_QUOTA_RACE_ID,
                    batch_size=2,
                    enforce_quota=True,
                    settings=Settings(_env_file=None, daily_llm_limit=2),
                    now=FIXED_NOW,
                )
            assert exc_info.value.status_code == 429

        assert llm_calls_seen == 1  # Batch 2 rejected in Phase 1 before any LLM call!

        async with session_factory() as verify_db:
            rows = (
                (
                    await verify_db.execute(
                        select(Word).where(Word.id.in_(word_ids)).order_by(Word.id.asc()),
                    )
                )
                .scalars()
                .all()
            )
            # Batch 1 committed and preserved
            assert rows[0].part_of_speech == "noun"
            assert rows[1].part_of_speech == "noun"
            # Batch 2 untouched
            assert rows[2].part_of_speech is None
            assert rows[3].part_of_speech is None

            user_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_ENRICH_QUOTA_RACE_ID),
                )
            ).scalar_one()
            assert user_row.daily_llm_calls == 2
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_enrich_user_vocabulary_phase_2_llm_error_preserves_prior_batches_and_quota(
    migrated_test_db_url: str,
) -> None:
    """LLMError in batch 2 Phase 2 leaves batch 1 committed and does not spend batch 2 quota."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_ids = (USER_ENRICH_LLM_ERR_ID,)

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await setup_db.commit()
            _, deck = await _seed_user_and_deck(
                setup_db,
                USER_ENRICH_LLM_ERR_ID,
                daily_llm_calls=0,
                llm_calls_reset_date=FIXED_NOW.date(),
            )
            words = [
                await _add_word(
                    setup_db,
                    deck_id=deck.id,
                    word_de=f"Begriff{i}",
                    translation_ua=f"поняття {i}",
                )
                for i in range(1, 5)
            ]
            await setup_db.commit()
            word_ids = [w.id for w in words]

        async with session_factory() as worker_db:

            async def _fail_on_second_batch(
                batch: list[dict[str, Any]],
                batch_idx: int,
            ) -> WordEnrichmentBatchResponse:
                assert worker_db.in_transaction() is False
                if batch_idx == 1:
                    raise LLMUnavailableError("Simulated provider outage on batch 2")
                return WordEnrichmentBatchResponse(
                    items=[
                        WordEnrichmentLLMItem(
                            word_id=entry["word_id"],
                            part_of_speech="noun",
                            article="der",
                            partizip_ii=None,
                            cefr_level="A2",
                            example_de=f"Der **{entry['word_de']}** ist wichtig.",
                            translation_en=f"Term {entry['word_id']}",
                        )
                        for entry in batch
                    ],
                )

            with pytest.raises(LLMUnavailableError):
                await enrich_user_vocabulary(
                    worker_db,
                    AsyncEnrichmentLLM(handler=_fail_on_second_batch),  # type: ignore[arg-type]
                    user_id=USER_ENRICH_LLM_ERR_ID,
                    batch_size=2,
                    enforce_quota=True,
                    settings=Settings(_env_file=None, daily_llm_limit=5),
                    now=FIXED_NOW,
                )

        async with session_factory() as verify_db:
            rows = (
                (
                    await verify_db.execute(
                        select(Word).where(Word.id.in_(word_ids)).order_by(Word.id.asc()),
                    )
                )
                .scalars()
                .all()
            )
            assert rows[0].part_of_speech == "noun"
            assert rows[1].part_of_speech == "noun"
            assert rows[2].part_of_speech is None
            assert rows[3].part_of_speech is None

            user_row = (
                await verify_db.execute(
                    select(User).where(User.telegram_id == USER_ENRICH_LLM_ERR_ID),
                )
            ).scalar_one()
            assert user_row.daily_llm_calls == 1
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id.in_(test_ids)))
            await cleanup_db.commit()
        await engine.dispose()


async def test_enrich_user_vocabulary_phase_1_quota_refund_policy_invalid_vs_infra_and_no_quota(
    migrated_test_db_url: str,
) -> None:
    """LLMInvalidResponseError keeps quota deducted; LLMConfigurationError refunds; no-quota=0."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    test_uid = 8_999_000_099

    try:
        async with session_factory() as setup_db:
            await setup_db.execute(delete(User).where(User.telegram_id == test_uid))
            await setup_db.commit()
            _, deck = await _seed_user_and_deck(
                setup_db,
                test_uid,
                daily_llm_calls=0,
                llm_calls_reset_date=FIXED_NOW.date(),
            )
            words = [
                await _add_word(
                    setup_db,
                    deck_id=deck.id,
                    word_de=f"Thema{i}",
                    translation_ua=f"тема {i}",
                )
                for i in range(1, 5)
            ]
            await setup_db.commit()
            word_ids = [w.id for w in words]

        # 1. Batch 2 fails with LLMInvalidResponseError -> batch 1 saved, quota stays 2 (kept)
        async with session_factory() as worker_db:

            async def _invalid_on_second(
                batch: list[dict[str, Any]],
                batch_idx: int,
            ) -> WordEnrichmentBatchResponse:
                assert worker_db.in_transaction() is False
                if batch_idx == 1:
                    raise LLMInvalidResponseError("Malformed batch JSON")
                return WordEnrichmentBatchResponse(
                    items=[
                        WordEnrichmentLLMItem(
                            word_id=entry["word_id"],
                            part_of_speech="noun",
                            article="das",
                            partizip_ii=None,
                            cefr_level="A2",
                            example_de=f"Das **{entry['word_de']}** ist interessant.",
                            translation_en=f"Topic {entry['word_id']}",
                        )
                        for entry in batch
                    ],
                )

            with pytest.raises(LLMInvalidResponseError):
                await enrich_user_vocabulary(
                    worker_db,
                    AsyncEnrichmentLLM(handler=_invalid_on_second),  # type: ignore[arg-type]
                    user_id=test_uid,
                    batch_size=2,
                    enforce_quota=True,
                    settings=Settings(_env_file=None, daily_llm_limit=5),
                    now=FIXED_NOW,
                )

        async with session_factory() as check_db:
            rows = (
                (
                    await check_db.execute(
                        select(Word).where(Word.id.in_(word_ids)).order_by(Word.id.asc()),
                    )
                )
                .scalars()
                .all()
            )
            assert rows[0].part_of_speech == "noun"
            assert rows[1].part_of_speech == "noun"
            assert rows[2].part_of_speech is None
            assert rows[3].part_of_speech is None

            user_row = (
                await check_db.execute(select(User).where(User.telegram_id == test_uid))
            ).scalar_one()
            assert user_row.daily_llm_calls == 2

        # 2. Retry remaining words with LLMConfigurationError -> quota refunded back to 2
        async with session_factory() as worker_db:

            async def _config_error(
                _batch: list[dict[str, Any]],
                _batch_idx: int,
            ) -> WordEnrichmentBatchResponse:
                assert worker_db.in_transaction() is False
                raise LLMConfigurationError("Missing API key")

            with pytest.raises(LLMConfigurationError):
                await enrich_user_vocabulary(
                    worker_db,
                    AsyncEnrichmentLLM(handler=_config_error),  # type: ignore[arg-type]
                    user_id=test_uid,
                    batch_size=2,
                    enforce_quota=True,
                    settings=Settings(_env_file=None, daily_llm_limit=5),
                    now=FIXED_NOW,
                )

        async with session_factory() as check_db:
            user_row = (
                await check_db.execute(select(User).where(User.telegram_id == test_uid))
            ).scalar_one()
            assert user_row.daily_llm_calls == 2  # 2 + 1 reserved - 1 refunded

        # 3. enforce_quota=False with LLMInvalidResponseError does not touch quota at all
        async with session_factory() as worker_db:

            async def _invalid_no_quota(
                _batch: list[dict[str, Any]],
                _batch_idx: int,
            ) -> WordEnrichmentBatchResponse:
                assert worker_db.in_transaction() is False
                raise LLMInvalidResponseError("Malformed JSON without quota")

            with pytest.raises(LLMInvalidResponseError):
                await enrich_user_vocabulary(
                    worker_db,
                    AsyncEnrichmentLLM(handler=_invalid_no_quota),  # type: ignore[arg-type]
                    user_id=test_uid,
                    batch_size=2,
                    enforce_quota=False,
                    settings=Settings(_env_file=None, daily_llm_limit=5),
                    now=FIXED_NOW,
                )

        async with session_factory() as check_db:
            user_row = (
                await check_db.execute(select(User).where(User.telegram_id == test_uid))
            ).scalar_one()
            assert user_row.daily_llm_calls == 2
    finally:
        async with session_factory() as cleanup_db:
            await cleanup_db.execute(delete(User).where(User.telegram_id == test_uid))
            await cleanup_db.commit()
        await engine.dispose()


async def test_vocab_enrichment_call_sites_pass_vocab_enrich_call_type_and_user_id(
    db_session: AsyncSession,
) -> None:
    """Verify /enrich-partizip, /import, and /sync-sheets pass call_type='vocab_enrich'+user_id."""
    uid = 7_500_000_901

    def _enrich_handler(
        words_batch: list[dict[str, Any]],
        _batch_idx: int,
    ) -> WordEnrichmentBatchResponse:
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=w["word_id"],
                    part_of_speech="verb",
                    article=None,
                    partizip_ii="hat gelernt",
                    cefr_level="A1",
                    example_de="Ich **lerne** Deutsch.",
                    grammar_note=None,
                    translation_en="To learn",
                )
                for w in words_batch
            ],
        )

    fake_llm = FakeEnrichmentLLM(handler=_enrich_handler)
    test_settings = Settings(
        _env_file=None,
        app_env="test",
        bot_token=TEST_BOT_TOKEN,
        internal_api_key=TEST_INTERNAL_API_KEY,
        llm_api_key="sk-vocab-telemetry-test",
        daily_llm_limit=50,
    )
    app = create_app(settings=test_settings)

    async def _override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    async def _override_get_llm() -> AsyncIterator[FakeEnrichmentLLM]:
        yield fake_llm

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_llm_service] = _override_get_llm
    app.dependency_overrides[get_utc_now] = lambda: FIXED_NOW

    headers = build_bot_headers(uid)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. /import triggers best-effort auto-enrich -> ("vocab_enrich", uid)
        import_resp = await client.post(
            "/api/words/import",
            headers=headers,
            json={"text": "lernen - вчити\n"},
        )
        assert import_resp.status_code == 200
        assert fake_llm.telemetry == [("vocab_enrich", uid)]
        fake_llm.telemetry.clear()

        # 2. /sync-sheets triggers best-effort auto-enrich -> ("vocab_enrich", uid)
        sheets_url = "https://docs.google.com/spreadsheets/d/telemetrySheet123/edit?gid=0"
        csv_export_url = (
            "https://docs.google.com/spreadsheets/d/telemetrySheet123/export?format=csv&gid=0"
        )
        with respx.mock(assert_all_called=True) as mock:
            mock.get(csv_export_url).mock(
                return_value=httpx.Response(
                    200,
                    text="word_de,translation_ua\nmachen,робити\n",
                    headers={"content-type": "text/csv; charset=utf-8"},
                ),
            )
            sync_resp = await client.post(
                "/api/words/sync-sheets",
                headers=headers,
                json={"sheets_url": sheets_url},
            )
        assert sync_resp.status_code == 200
        assert fake_llm.telemetry == [("vocab_enrich", uid)]
        fake_llm.telemetry.clear()

        # Seed one unenriched word directly and call /enrich-partizip
        deck = (await db_session.execute(select(Deck).where(Deck.owner_id == uid))).scalar_one()
        db_session.add(
            Word(deck_id=deck.id, word_de="sprechen", translation_ua="говорити", source="text"),
        )
        await db_session.commit()

        # 3. /enrich-partizip -> ("vocab_enrich", uid)
        enrich_resp = await client.post("/api/words/enrich-partizip", headers=headers)
        assert enrich_resp.status_code == 200
        assert enrich_resp.json()["processed"] == 1
        assert fake_llm.telemetry == [("vocab_enrich", uid)]


async def test_vocab_enrichment_cli_persists_llm_usage_log_row(
    migrated_test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run_cli wires build_db_usage_recorder(session_factory) and writes to llm_usage_log."""
    engine = create_async_db_engine(migrated_test_db_url, poolclass=NullPool)
    session_factory = create_session_factory(engine)
    cli_uid = 7_500_000_902
    mock_base_url = "https://mock-cli-enrich.test/v1"
    mock_endpoint = f"{mock_base_url}/chat/completions"
    mock_model = "cli-enrich-model"

    monkeypatch.setenv("DATABASE_URL", migrated_test_db_url)
    monkeypatch.setenv("LLM_BASE_URL", mock_base_url)
    monkeypatch.setenv("LLM_API_KEY", "sk-cli-enrich-test-key")
    monkeypatch.setenv("LLM_MODEL", mock_model)
    get_settings.cache_clear()
    await dispose_engine()

    try:
        async with session_factory() as db:
            await db.execute(delete(LLMUsageLog).where(LLMUsageLog.user_id == cli_uid))
            await db.execute(delete(User).where(User.telegram_id == cli_uid))
            _, deck = await _seed_user_and_deck(db, cli_uid)
            word = Word(
                deck_id=deck.id,
                word_de="lesen",
                translation_ua="читати",
                source="text",
            )
            db.add(word)
            await db.commit()
            word_id = word.id

        response_payload = WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=word_id,
                    part_of_speech="verb",
                    article=None,
                    partizip_ii="hat gelesen",
                    cefr_level="A1",
                    example_de="Ich **lese** ein Buch.",
                    grammar_note=None,
                    translation_en="To read",
                ),
            ],
        ).model_dump_json()

        with respx.mock(assert_all_called=True) as mock:
            mock.post(mock_endpoint).mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "id": "chatcmpl-cli-enrich",
                        "object": "chat.completion",
                        "created": 1_777_000_000,
                        "model": mock_model,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": response_payload},
                                "finish_reason": "stop",
                            },
                        ],
                        "usage": {
                            "prompt_tokens": 510,
                            "prompt_cache_hit_tokens": 384,
                            "completion_tokens": 95,
                            "total_tokens": 605,
                        },
                    },
                ),
            )
            result = await _run_cli(user_id=cli_uid, limit=None, batch_size=30)

        assert result == EnrichmentResult(processed=1, verbs_updated=1, remaining=0)

        async with session_factory() as db:
            logs = (
                (await db.execute(select(LLMUsageLog).where(LLMUsageLog.user_id == cli_uid)))
                .scalars()
                .all()
            )
            assert len(logs) == 1
            row = logs[0]
            assert row.user_id == cli_uid
            assert row.call_type == "vocab_enrich"
            assert row.model == mock_model
            assert row.prompt_tokens == 510
            assert row.prompt_cache_hit_tokens == 384
            assert row.completion_tokens == 95
            assert row.total_tokens == 605
            assert row.duration_ms is not None and row.duration_ms >= 0
            assert row.parse_succeeded is True
    finally:
        await dispose_engine()
        async with session_factory() as db:
            await db.execute(delete(LLMUsageLog).where(LLMUsageLog.user_id == cli_uid))
            await db.execute(delete(User).where(User.telegram_id == cli_uid))
            await db.commit()
        await engine.dispose()
        get_settings.cache_clear()
