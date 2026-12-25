"""Unit and PostgreSQL integration tests for LLM vocabulary enrichment and Partizip II."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_llm_service, get_utc_now
from app.api.sessions import get_llm_service as sessions_get_llm_service
from app.config import Settings
from app.core.auth import TELEGRAM_WEBAPP_HMAC_KEY
from app.core.llm_service import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMInvalidResponseError,
    LLMRequestError,
    LLMService,
    LLMUnavailableError,
)
from app.core.vocab_enrichment import (
    AUTO_ENRICH_MAX_WORDS,
    DEFAULT_ENRICH_BATCH_SIZE,
    EnrichmentResult,
    WordEnrichmentBatchResponse,
    WordEnrichmentLLMItem,
    build_enrichment_prompts,
    count_words_needing_enrichment,
    enrich_user_vocabulary,
    normalize_part_of_speech,
    sanitize_partizip_ii,
)
from app.core.vocab_enrichment import main as cli_main
from app.db.base import get_db
from app.db.models import Deck, User, UserWordFSRS, Word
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
        del messages, system_prompt, temperature, max_tokens
        assert response_model is WordEnrichmentBatchResponse
        words_batch = _extract_prompt_words(user_prompt)
        call_index = len(self.calls)
        self.calls.append(words_batch)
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
    part_of_speech: str | None = None,
    partizip_ii: str | None = None,
) -> Word:
    word = Word(
        deck_id=deck_id,
        word_de=word_de,
        translation_ua=translation_ua,
        part_of_speech=part_of_speech,
        partizip_ii=partizip_ii,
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


def test_enrichment_pydantic_schemas_are_strict() -> None:
    valid = WordEnrichmentBatchResponse.model_validate(
        {
            "items": [
                {"word_id": 1, "part_of_speech": "verb", "partizip_ii": "hat gegeben"},
                {"word_id": 2, "part_of_speech": "noun", "partizip_ii": None},
            ],
        },
    )
    assert len(valid.items) == 2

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


def test_build_enrichment_prompts_instructs_ukrainian_perfekt_and_capitalized_verbs() -> None:
    words = [
        Word(id=10, deck_id=1, word_de="Beginnen", translation_ua="починати", part_of_speech=None),
        Word(id=11, deck_id=1, word_de="der Zug", translation_ua="потяг", part_of_speech=None),
    ]
    system_prompt, user_prompt = build_enrichment_prompts(words)

    assert "Beginnen" in system_prompt
    assert "hat <Partizip II>" in system_prompt
    assert "ist <Partizip II>" in system_prompt
    for pos in ("verb", "noun", "adjective", "adverb", "phrase", "other"):
        assert pos in system_prompt

    parsed_words = _extract_prompt_words(user_prompt)
    assert parsed_words == [
        {
            "word_id": 10,
            "word_de": "Beginnen",
            "translation_ua": "починати",
            "part_of_speech": None,
        },
        {
            "word_id": 11,
            "word_de": "der Zug",
            "translation_ua": "потяг",
            "part_of_speech": None,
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
            {"word_id": w_beginnen.id, "part_of_speech": "VERB", "partizip_ii": "hat begonnen"},
            {"word_id": w_kommen.id, "part_of_speech": "verb", "partizip_ii": "ist gekommen"},
            {"word_id": w_zug.id, "part_of_speech": "Noun", "partizip_ii": "hat Zug"},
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

    assert w_kommen.word_de == "Kommen"
    assert w_kommen.part_of_speech == "verb"
    assert w_kommen.partizip_ii == "ist gekommen"

    assert w_zug.word_de == "der Zug"
    assert w_zug.part_of_speech == "noun"
    assert w_zug.partizip_ii is None


async def test_enrich_service_idempotent_zero_calls_when_nothing_to_enrich(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_and_deck(db_session, USER_A_ID)
    # Already-classified non-verb (partizip_ii is NULL) + already-enriched verb
    await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="der Tisch",
        translation_ua="стіл",
        part_of_speech="noun",
        partizip_ii=None,
    )
    await _add_word(
        db_session,
        deck_id=deck.id,
        word_de="geben",
        translation_ua="давати",
        part_of_speech="verb",
        partizip_ii="hat gegeben",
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
            "Beginnen": ("verb", "hat begonnen"),
            "Kommen": ("verb", "ist gekommen"),
            "der Zug": ("noun", None),
            "schnell": ("adjective", None),
        }
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech=mapping[item["word_de"]][0],
                    partizip_ii=mapping[item["word_de"]][1],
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

        # Verify GET /api/words reflects updated partizip_ii and untouched word_de/translation_ua
        list_resp = await client.get("/api/words", headers=build_tma_headers(USER_A_ID))
        assert list_resp.status_code == 200
        by_word = {item["word_de"]: item for item in list_resp.json()["items"]}
        assert by_word["Beginnen"]["part_of_speech"] == "verb"
        assert by_word["Beginnen"]["partizip_ii"] == "hat begonnen"
        assert by_word["Kommen"]["part_of_speech"] == "verb"
        assert by_word["Kommen"]["partizip_ii"] == "ist gekommen"
        assert by_word["der Zug"]["part_of_speech"] == "noun"
        assert by_word["der Zug"]["partizip_ii"] is None
        assert by_word["schnell"]["part_of_speech"] == "adjective"
        assert by_word["schnell"]["partizip_ii"] is None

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
                ),
                WordEnrichmentLLMItem(
                    word_id=w_a_bad_fmt.id,
                    part_of_speech="verb",
                    partizip_ii="gelesen",  # invalid: missing hat/ist -> must sanitize to None
                ),
                # Foreign / shared / nonexistent word_ids injected by LLM MUST be ignored
                WordEnrichmentLLMItem(
                    word_id=w_b.id,
                    part_of_speech="verb",
                    partizip_ii="ist gegangen",
                ),
                WordEnrichmentLLMItem(
                    word_id=w_shared.id,
                    part_of_speech="verb",
                    partizip_ii="hat gemacht",
                ),
                WordEnrichmentLLMItem(
                    word_id=999_999_999,
                    part_of_speech="verb",
                    partizip_ii="hat erfunden",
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
    assert w_shared.part_of_speech is None
    assert w_shared.partizip_ii is None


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
        await db_session.execute(
            select(Word).join(Deck, Word.deck_id == Deck.id).where(Deck.owner_id == USER_A_ID),
        )
    ).scalars().all()
    assert {w.word_de for w in words} == {"geben", "kommen", "fahren"}
    fsrs_cards = (
        await db_session.execute(
            select(UserWordFSRS).where(UserWordFSRS.user_id == USER_A_ID),
        )
    ).scalars().all()
    assert len(fsrs_cards) == 3


async def test_sync_sheets_auto_enriches_new_words_and_skips_already_complete_4col_rows(
    db_session: AsyncSession,
) -> None:
    def _classify(batch: list[dict[str, Any]], _idx: int) -> WordEnrichmentBatchResponse:
        return WordEnrichmentBatchResponse(
            items=[
                WordEnrichmentLLMItem(
                    word_id=item["word_id"],
                    part_of_speech="verb",
                    partizip_ii="hat gelesen",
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

            # Only "lesen" needed enrichment — "geben" and "der Zug" were NOT sent to LLM!
            assert len(fake_llm.calls) == 1
            assert [w["word_de"] for w in fake_llm.calls[0]] == ["lesen"]

            list_resp = await client.get("/api/words", headers=build_tma_headers(USER_A_ID))
            by_word = {item["word_de"]: item for item in list_resp.json()["items"]}
            assert by_word["geben"]["partizip_ii"] == "hat gegeben"
            assert by_word["der Zug"]["part_of_speech"] == "noun"
            assert by_word["der Zug"]["partizip_ii"] is None
            assert by_word["lesen"]["part_of_speech"] == "verb"
            assert by_word["lesen"]["partizip_ii"] == "hat gelesen"
