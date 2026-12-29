"""Unit and PostgreSQL integration tests for Anki flashcard API endpoints."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

import pytest
import respx
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_utc_now
from app.config import Settings
from app.core.auth import TELEGRAM_WEBAPP_HMAC_KEY
from app.core.cards_service import (
    PG_INT32_MAX,
    build_interval_previews,
    compute_interval_seconds,
    format_interval_ua,
)
from app.core.fsrs_engine import review_card
from app.db.base import get_db
from app.db.models import Attempt, Deck, ReviewLog, TrainingSession, User, UserWordFSRS, Word
from app.db.users import DEFAULT_DECK_LEVEL, DEFAULT_DECK_TITLE
from app.main import create_app
from app.schemas.cards import (
    CardCategoriesResponse,
    CardCategorySummary,
    CardReviewRequest,
)

TEST_BOT_TOKEN = "123456789:AAH_cards_test_bot_token_secret_XYZ"
TEST_INTERNAL_API_KEY = "cards-test-internal-api-key-987654"
FIXED_NOW = datetime(2026, 7, 10, 12, 0, 0, tzinfo=UTC)
FIXED_NOW_TS = int(FIXED_NOW.timestamp())
KYIV_FIXED_NOW = FIXED_NOW.astimezone(timezone(timedelta(hours=3)))

USER_A_ID = 7_300_000_001
USER_B_ID = 7_300_000_002

EXPECTED_CARD_ITEM_KEYS = frozenset(
    {
        "word_id",
        "word_de",
        "translation_ua",
        "translation_en",
        "part_of_speech",
        "partizip_ii",
        "cefr_level",
        "example_de",
        "grammar_note",
        "state",
        "stability",
        "difficulty",
        "due_at",
        "reps",
        "lapses",
        "last_review",
        "interval_previews",
    },
)

EXPECTED_NEXT_RESPONSE_KEYS = frozenset(
    {
        "card",
        "due_count",
        "new_count",
        "total_words",
        "is_practice_ahead",
    },
)

EXPECTED_REVIEW_RESPONSE_KEYS = frozenset(
    {
        "word_id",
        "rating",
        "state",
        "stability",
        "difficulty",
        "due_at",
        "reps",
        "lapses",
        "last_review",
        "next_interval_label_ua",
    },
)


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


async def _seed_user_with_deck(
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


async def _add_word_card(
    db_session: AsyncSession,
    *,
    user_id: int,
    deck_id: int,
    word_de: str,
    translation_ua: str,
    translation_en: str | None = None,
    part_of_speech: str | None = "noun",
    partizip_ii: str | None = None,
    cefr_level: str | None = None,
    example_de: str | None = None,
    grammar_note: str | None = None,
    state: int = 0,
    stability: float = 0.0,
    difficulty: float = 0.0,
    due_at: datetime = FIXED_NOW,
    reps: int = 0,
    lapses: int = 0,
    last_review: datetime | None = None,
) -> tuple[Word, UserWordFSRS]:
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

    card = UserWordFSRS(
        user_id=user_id,
        word_id=word.id,
        state=state,
        stability=stability,
        difficulty=difficulty,
        due_at=due_at,
        reps=reps,
        lapses=lapses,
        last_review=last_review,
    )
    db_session.add(card)
    await db_session.flush()
    return word, card


@pytest.fixture
async def cards_client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """ASGI AsyncClient wired to the isolated rolled-back PostgreSQL test session."""
    test_app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            database_url=None,
            bot_token=TEST_BOT_TOKEN,
            internal_api_key=TEST_INTERNAL_API_KEY,
        ),
    )

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_utc_now] = lambda: FIXED_NOW

    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client


# ---------------------------------------------------------------------------
# Offline unit tests: Ukrainian interval formatting, previews, schemas, auth
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-15, "< 1 хв"),
        (0, "< 1 хв"),
        (30, "< 1 хв"),
        (59, "< 1 хв"),
        (60, "1 хв"),
        (600, "10 хв"),
        (3_569, "59 хв"),
        (3_570, "1 год"),
        (3_600, "1 год"),
        (7_200, "2 год"),
        (84_599, "23 год"),
        (84_600, "1 дн"),
        (86_400, "1 дн"),
        (4 * 86_400, "4 дн"),
        (29 * 86_400, "29 дн"),
        (30 * 86_400, "1 міс"),
        (60 * 86_400, "2 міс"),
        (11 * 30 * 86_400, "11 міс"),
        (345 * 86_400, "1 р"),
        (365 * 86_400, "1 р"),
        (730 * 86_400, "2 р"),
    ],
)
def test_format_interval_ua_all_units_and_boundaries(seconds: int, expected: str) -> None:
    assert format_interval_ua(seconds) == expected


def test_build_interval_previews_matches_fsrs_and_does_not_mutate_card() -> None:
    reviewed_card = UserWordFSRS(
        user_id=USER_A_ID,
        word_id=42,
        state=2,
        stability=6.5,
        difficulty=5.2,
        due_at=FIXED_NOW - timedelta(hours=3),
        reps=4,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=5),
    )
    snapshot_before = (
        reviewed_card.state,
        reviewed_card.stability,
        reviewed_card.difficulty,
        reviewed_card.due_at,
        reviewed_card.reps,
        reviewed_card.lapses,
        reviewed_card.last_review,
    )

    previews = build_interval_previews(reviewed_card, now=FIXED_NOW)

    # Original card object must stay completely unchanged
    assert (
        reviewed_card.state,
        reviewed_card.stability,
        reviewed_card.difficulty,
        reviewed_card.due_at,
        reviewed_card.reps,
        reviewed_card.lapses,
        reviewed_card.last_review,
    ) == snapshot_before

    assert [item.rating for item in previews] == [1, 2, 3, 4]
    for preview in previews:
        assert preview.interval_seconds >= 0
        detached = UserWordFSRS(
            user_id=USER_A_ID,
            word_id=42,
            state=2,
            stability=6.5,
            difficulty=5.2,
            due_at=FIXED_NOW - timedelta(hours=3),
            reps=4,
            lapses=1,
            last_review=FIXED_NOW - timedelta(days=5),
        )
        expected_card = review_card(detached, preview.rating, used_hint=False, now=FIXED_NOW)
        expected_seconds = compute_interval_seconds(due_at=expected_card.due_at, now=FIXED_NOW)
        assert preview.interval_seconds == expected_seconds
        assert preview.label_ua == format_interval_ua(expected_seconds)

    # Intervals for a reviewed card should be non-decreasing across ratings 1..4
    assert previews[0].interval_seconds <= previews[1].interval_seconds
    assert previews[1].interval_seconds <= previews[2].interval_seconds
    assert previews[2].interval_seconds <= previews[3].interval_seconds


@pytest.mark.parametrize(
    "invalid_payload",
    [
        {},
        {"rating": True},
        {"rating": False},
        {"rating": 1.0},
        {"rating": 2.5},
        {"rating": "3"},
        {"rating": 0},
        {"rating": -1},
        {"rating": 5},
        {"rating": None},
        {"rating": 3, "extra": "forbidden"},
        {"rating": 2, "used_hint": False},
    ],
)
def test_card_review_request_schema_rejects_invalid_payloads(
    invalid_payload: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        CardReviewRequest.model_validate(invalid_payload)


async def test_openapi_schema_mounts_cards_routes_under_api_prefix(client: AsyncClient) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]

    assert "/api/cards/categories" in paths
    assert "get" in paths["/api/cards/categories"]
    assert "/api/cards/next" in paths
    assert "get" in paths["/api/cards/next"]
    assert "/api/cards/{word_id}/review" in paths
    assert "post" in paths["/api/cards/{word_id}/review"]

    assert "/cards/categories" not in paths
    assert "/cards/next" not in paths
    assert "/cards/{word_id}/review" not in paths

    next_params = {
        param["name"]: param for param in paths["/api/cards/next"]["get"].get("parameters", [])
    }
    assert "category" in next_params
    assert next_params["category"]["in"] == "query"
    assert next_params["category"]["required"] is False


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/cards/categories", None),
        ("GET", "/api/cards/next", None),
        ("POST", "/api/cards/1/review", {"rating": 3}),
    ],
)
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer invalid"},
        build_tma_headers(USER_A_ID, hash_override="0" * 64),
        build_tma_headers(USER_A_ID, auth_date=FIXED_NOW_TS - 86_401),
        build_bot_headers(USER_A_ID, api_key="wrong-key"),
        {"X-Internal-API-Key": TEST_INTERNAL_API_KEY},
        {"X-Telegram-User-Id": str(USER_A_ID)},
    ],
)
async def test_cards_endpoints_return_401_on_missing_or_invalid_auth(
    method: str,
    path: str,
    body: dict[str, Any] | None,
    headers: dict[str, str],
) -> None:
    test_app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            database_url=None,
            bot_token=TEST_BOT_TOKEN,
            internal_api_key=TEST_INTERNAL_API_KEY,
        ),
    )
    test_app.dependency_overrides[get_utc_now] = lambda: FIXED_NOW

    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        response = await async_client.request(method, path, headers=headers, json=body)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or missing authentication credentials"}
    assert TEST_BOT_TOKEN not in response.text
    assert TEST_INTERNAL_API_KEY not in response.text


# ---------------------------------------------------------------------------
# PostgreSQL integration tests: auto-init, priority, practice_ahead, review
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("auth_mode", ["tma", "bot"])
@pytest.mark.parametrize("practice_ahead", [False, True])
async def test_get_next_card_auto_initializes_user_and_returns_empty_state(
    cards_client: AsyncClient,
    db_session: AsyncSession,
    auth_mode: str,
    practice_ahead: bool,
) -> None:
    user_id = USER_A_ID if auth_mode == "tma" else USER_B_ID
    headers = build_tma_headers(user_id) if auth_mode == "tma" else build_bot_headers(user_id)

    response = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"practice_ahead": str(practice_ahead).lower()},
    )
    assert response.status_code == 200
    payload = response.json()
    assert set(payload.keys()) == EXPECTED_NEXT_RESPONSE_KEYS
    assert payload == {
        "card": None,
        "due_count": 0,
        "new_count": 0,
        "total_words": 0,
        "is_practice_ahead": False,
    }

    user = await db_session.get(User, user_id)
    assert user is not None
    decks = (await db_session.execute(select(Deck).where(Deck.owner_id == user_id))).scalars().all()
    assert len(decks) == 1
    assert decks[0].title == DEFAULT_DECK_TITLE
    assert decks[0].level == DEFAULT_DECK_LEVEL


async def test_get_next_card_priority_order_due_at_equals_now_and_no_db_mutation(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)

    # Upcoming card (should NOT be counted in due_count or new_count)
    w_upcoming, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Bahnhof",
        translation_ua="вокзал",
        state=2,
        stability=12.0,
        difficulty=4.5,
        due_at=FIXED_NOW + timedelta(days=3),
        reps=5,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=2),
    )

    # Two new cards where the HIGHER word_id has an EARLIER due_at -> must pick LOWER word_id
    w_new_1, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="das Buch",
        translation_ua="книга",
        state=0,
        due_at=FIXED_NOW + timedelta(hours=5),
        reps=0,
        lapses=0,
    )
    w_new_2, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Tisch",
        translation_ua="стіл",
        state=0,
        due_at=FIXED_NOW - timedelta(days=1),
        reps=0,
        lapses=0,
    )
    assert w_new_1.id < w_new_2.id

    # Due cards testing full tie-break order: lapses DESC, difficulty DESC, due_at ASC, word_id ASC
    w_due_exact_now, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Lampe",
        translation_ua="лампа",
        state=2,
        stability=3.0,
        difficulty=4.0,
        due_at=FIXED_NOW,  # boundary: due_at == now MUST be due
        reps=2,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    w_due_high_diff, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Brücke",
        translation_ua="міст",
        state=2,
        stability=4.0,
        difficulty=8.2,
        due_at=FIXED_NOW - timedelta(minutes=5),
        reps=3,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=2),
    )
    w_due_earlier_same_tie, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Straße",
        translation_ua="вулиця",
        state=2,
        stability=4.0,
        difficulty=8.2,
        due_at=FIXED_NOW - timedelta(hours=2),
        reps=3,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=2),
    )
    w_due_top_lapses, c_top = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Zug",
        translation_ua="потяг",
        part_of_speech="noun",
        state=2,
        stability=5.0,
        difficulty=6.0,
        due_at=FIXED_NOW - timedelta(minutes=1),
        reps=4,
        lapses=3,
        last_review=FIXED_NOW - timedelta(days=3),
    )
    await db_session.commit()

    # Capture integer IDs before expire_all() to avoid async lazy-load on expired ORM rows
    top_lapses_id = w_due_top_lapses.id
    earlier_tie_id = w_due_earlier_same_tie.id
    high_diff_id = w_due_high_diff.id
    exact_now_id = w_due_exact_now.id
    new_1_id = w_new_1.id
    new_2_id = w_new_2.id
    upcoming_id = w_upcoming.id

    headers = build_tma_headers(USER_A_ID)

    # 1. Top priority: highest lapses (w_due_top_lapses)
    resp = await cards_client.get("/api/cards/next", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["due_count"] == 4
    assert data["new_count"] == 2
    assert data["total_words"] == 7
    assert data["is_practice_ahead"] is False

    card_payload = data["card"]
    assert card_payload is not None
    assert set(card_payload.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert card_payload["word_id"] == top_lapses_id
    assert card_payload["word_de"] == "der Zug"
    assert card_payload["translation_ua"] == "потяг"
    assert card_payload["part_of_speech"] == "noun"
    assert card_payload["state"] == 2
    assert card_payload["reps"] == 4
    assert card_payload["lapses"] == 3
    assert datetime.fromisoformat(card_payload["due_at"]) == FIXED_NOW - timedelta(minutes=1)
    assert datetime.fromisoformat(card_payload["last_review"]) == FIXED_NOW - timedelta(days=3)
    assert datetime.fromisoformat(card_payload["due_at"]).utcoffset() == timedelta(0)
    assert datetime.fromisoformat(card_payload["last_review"]).utcoffset() == timedelta(0)

    # Verify previews exist for ratings 1..4 and match detached FSRS calculation
    previews = card_payload["interval_previews"]
    assert len(previews) == 4
    assert [p["rating"] for p in previews] == [1, 2, 3, 4]
    expected_previews = build_interval_previews(c_top, now=FIXED_NOW)
    assert previews == [p.model_dump() for p in expected_previews]

    # Verify GET /api/cards/next performed ZERO mutations on user_word_fsrs in PostgreSQL
    db_session.expire_all()
    persisted = await db_session.get(UserWordFSRS, (USER_A_ID, top_lapses_id))
    assert persisted is not None
    assert persisted.state == 2
    assert persisted.stability == pytest.approx(5.0)
    assert persisted.difficulty == pytest.approx(6.0)
    assert persisted.due_at == FIXED_NOW - timedelta(minutes=1)
    assert persisted.reps == 4
    assert persisted.lapses == 3
    assert persisted.last_review == FIXED_NOW - timedelta(days=3)

    # 2. Exclude top_lapses -> picks lapses=1, difficulty=8.2, earliest due_at
    resp_2 = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"exclude_word_id": top_lapses_id},
    )
    assert resp_2.status_code == 200
    assert resp_2.json()["card"]["word_id"] == earlier_tie_id
    assert resp_2.json()["due_count"] == 4  # Counts remain unaffected by exclude_word_id

    # 3. Push top 3 due cards into future -> only due_at == now remains due!
    for wid in (top_lapses_id, earlier_tie_id, high_diff_id):
        row = await db_session.get(UserWordFSRS, (USER_A_ID, wid))
        assert row is not None
        row.due_at = FIXED_NOW + timedelta(days=5)
    await db_session.commit()

    resp_exact = await cards_client.get("/api/cards/next", headers=headers)
    assert resp_exact.status_code == 200
    assert resp_exact.json()["due_count"] == 1
    assert resp_exact.json()["new_count"] == 2
    assert resp_exact.json()["card"]["word_id"] == exact_now_id

    # Exclude the sole due card when new cards exist -> moves to New card (not upcoming)
    resp_excl_due = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"exclude_word_id": exact_now_id},
    )
    assert resp_excl_due.status_code == 200
    assert resp_excl_due.json()["is_practice_ahead"] is False
    assert resp_excl_due.json()["card"]["word_id"] in {new_1_id, new_2_id}

    # 4. Push w_due_exact_now into future -> picks one of the New cards (shuffled via random())
    exact_row = await db_session.get(UserWordFSRS, (USER_A_ID, exact_now_id))
    assert exact_row is not None
    exact_row.due_at = FIXED_NOW + timedelta(days=2)
    await db_session.commit()

    resp_new = await cards_client.get("/api/cards/next", headers=headers)
    assert resp_new.status_code == 200
    assert resp_new.json()["due_count"] == 0
    assert resp_new.json()["new_count"] == 2
    assert resp_new.json()["total_words"] == 7
    assert resp_new.json()["is_practice_ahead"] is False
    first_new_id = resp_new.json()["card"]["word_id"]
    assert first_new_id in {new_1_id, new_2_id}
    assert resp_new.json()["card"]["last_review"] is None

    # Excluding first_new_id deterministically selects the other new card
    other_new_id = new_2_id if first_new_id == new_1_id else new_1_id
    resp_new_other = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"exclude_word_id": first_new_id},
    )
    assert resp_new_other.status_code == 200
    assert resp_new_other.json()["is_practice_ahead"] is False
    assert resp_new_other.json()["card"]["word_id"] == other_new_id

    # Even with practice_ahead=true, having new cards returns them with is_practice_ahead=false
    resp_new_pa = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"practice_ahead": "true"},
    )
    assert resp_new_pa.status_code == 200
    assert resp_new_pa.json()["is_practice_ahead"] is False
    assert resp_new_pa.json()["card"]["word_id"] in {new_1_id, new_2_id}

    assert upcoming_id > 0


async def test_practice_ahead_and_exclude_word_id_multi_single_and_int32_guard(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)

    # Two upcoming cards (no due, no new)
    w_soon, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Apfel",
        translation_ua="яблуко",
        state=2,
        stability=5.0,
        difficulty=4.0,
        due_at=FIXED_NOW + timedelta(hours=6),
        reps=2,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    w_later, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Birne",
        translation_ua="груша",
        state=2,
        stability=10.0,
        difficulty=3.5,
        due_at=FIXED_NOW + timedelta(days=2),
        reps=3,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    await db_session.commit()

    headers = build_bot_headers(USER_A_ID)

    # 1. practice_ahead=false -> card is null, counts accurate
    resp_default = await cards_client.get("/api/cards/next", headers=headers)
    assert resp_default.status_code == 200
    assert resp_default.json() == {
        "card": None,
        "due_count": 0,
        "new_count": 0,
        "total_words": 2,
        "is_practice_ahead": False,
    }

    # 2. practice_ahead=true -> nearest upcoming card (w_soon) with is_practice_ahead=true
    resp_pa = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"practice_ahead": "true"},
    )
    assert resp_pa.status_code == 200
    assert resp_pa.json()["is_practice_ahead"] is True
    assert resp_pa.json()["card"]["word_id"] == w_soon.id

    # 3. practice_ahead=true + exclude_word_id=w_soon -> rotates to w_later (no loop!)
    resp_rot = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"practice_ahead": "true", "exclude_word_id": w_soon.id},
    )
    assert resp_rot.status_code == 200
    assert resp_rot.json()["is_practice_ahead"] is True
    assert resp_rot.json()["card"]["word_id"] == w_later.id

    # 4. Out-of-range int32 exclude_word_id values MUST NOT 500
    for bad_exclude in (0, -10, PG_INT32_MAX + 1, 9_999_999_999_999):
        resp_oob = await cards_client.get(
            "/api/cards/next",
            headers=headers,
            params={"practice_ahead": "true", "exclude_word_id": bad_exclude},
        )
        assert resp_oob.status_code == 200
        assert resp_oob.json()["is_practice_ahead"] is True
        assert resp_oob.json()["card"]["word_id"] == w_soon.id

    # 5. Single-word fallback: delete w_later -> exclude_word_id=w_soon falls back to w_soon
    await db_session.delete(w_later)
    await db_session.commit()

    resp_single = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"practice_ahead": "true", "exclude_word_id": w_soon.id},
    )
    assert resp_single.status_code == 200
    assert resp_single.json()["total_words"] == 1
    assert resp_single.json()["is_practice_ahead"] is True
    assert resp_single.json()["card"]["word_id"] == w_soon.id


async def test_review_card_updates_fsrs_lapses_and_matches_preview_label(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)
    w_new_again, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Übung",
        translation_ua="вправа",
        state=0,
        reps=0,
        lapses=0,
        due_at=FIXED_NOW,
    )
    w_new_easy, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="das Fenster",
        translation_ua="вікно",
        state=0,
        reps=0,
        lapses=0,
        due_at=FIXED_NOW,
    )
    await db_session.commit()
    again_word_id = w_new_again.id
    easy_word_id = w_new_easy.id

    headers = build_tma_headers(USER_A_ID)

    # Fetch previews for w_new_again deterministically by excluding w_new_easy
    next_resp = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"exclude_word_id": easy_word_id},
    )
    assert next_resp.status_code == 200
    card = next_resp.json()["card"]
    assert card["word_id"] == again_word_id
    preview_again = next(p for p in card["interval_previews"] if p["rating"] == 1)

    # 1. Rating 1 (Again) on a brand-new card: reps -> 1, lapses MUST stay 0
    rev_1 = await cards_client.post(
        f"/api/cards/{again_word_id}/review",
        headers=headers,
        json={"rating": 1},
    )
    assert rev_1.status_code == 200
    body_1 = rev_1.json()
    assert set(body_1.keys()) == EXPECTED_REVIEW_RESPONSE_KEYS
    assert body_1["word_id"] == again_word_id
    assert body_1["rating"] == 1
    assert body_1["reps"] == 1
    assert body_1["lapses"] == 0
    assert body_1["state"] in {1, 2, 3}
    assert body_1["stability"] > 0.0
    assert body_1["difficulty"] > 0.0
    assert datetime.fromisoformat(body_1["last_review"]) == FIXED_NOW
    assert datetime.fromisoformat(body_1["due_at"]).utcoffset() == timedelta(0)
    assert datetime.fromisoformat(body_1["last_review"]).utcoffset() == timedelta(0)
    assert body_1["next_interval_label_ua"] == preview_again["label_ua"]

    # Confirm persisted in PostgreSQL
    db_session.expire_all()
    persisted_1 = await db_session.get(UserWordFSRS, (USER_A_ID, again_word_id))
    assert persisted_1 is not None
    assert persisted_1.reps == 1
    assert persisted_1.lapses == 0
    assert persisted_1.last_review == FIXED_NOW

    # 2. Rating 1 (Again) on ALREADY-REVIEWED card: reps -> 2, lapses -> 1
    rev_2 = await cards_client.post(
        f"/api/cards/{again_word_id}/review",
        headers=headers,
        json={"rating": 1},
    )
    assert rev_2.status_code == 200
    body_2 = rev_2.json()
    assert body_2["reps"] == 2
    assert body_2["lapses"] == 1

    # 3. Rating 4 (Easy) is NOT capped (proves used_hint=False)
    rev_easy = await cards_client.post(
        f"/api/cards/{easy_word_id}/review",
        headers=headers,
        json={"rating": 4},
    )
    assert rev_easy.status_code == 200
    body_easy = rev_easy.json()
    assert body_easy["rating"] == 4
    assert body_easy["reps"] == 1
    assert body_easy["lapses"] == 0
    assert datetime.fromisoformat(body_easy["due_at"]) > FIXED_NOW + timedelta(days=1)


@pytest.mark.parametrize(
    "invalid_body",
    [
        {},
        {"rating": True},
        {"rating": False},
        {"rating": 1.0},
        {"rating": 2.5},
        {"rating": "3"},
        {"rating": 0},
        {"rating": -2},
        {"rating": 5},
        {"rating": None},
        {"rating": 3, "extra_field": 1},
    ],
)
async def test_review_card_returns_422_on_invalid_body(
    cards_client: AsyncClient,
    invalid_body: dict[str, Any],
) -> None:
    resp = await cards_client.post(
        "/api/cards/1/review",
        headers=build_tma_headers(USER_A_ID),
        json=invalid_body,
    )
    assert resp.status_code == 422


async def test_strict_user_id_isolation_and_int32_404_guard(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_with_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_with_deck(db_session, USER_B_ID)

    w_a, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="der Hund",
        translation_ua="собака",
        state=0,
        due_at=FIXED_NOW,
    )
    w_b, _ = await _add_word_card(
        db_session,
        user_id=USER_B_ID,
        deck_id=deck_b.id,
        word_de="die Katze",
        translation_ua="кішка",
        state=2,
        stability=7.0,
        difficulty=5.0,
        due_at=FIXED_NOW - timedelta(hours=1),
        reps=3,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=4),
    )
    await db_session.commit()
    word_a_id = w_a.id
    word_b_id = w_b.id

    headers_a = build_tma_headers(USER_A_ID)
    headers_b = build_bot_headers(USER_B_ID)

    # User A sees ONLY User A's word & counts (not User B's due word)
    next_a = await cards_client.get("/api/cards/next", headers=headers_a)
    assert next_a.status_code == 200
    assert next_a.json()["total_words"] == 1
    assert next_a.json()["due_count"] == 0
    assert next_a.json()["new_count"] == 1
    assert next_a.json()["card"]["word_id"] == word_a_id

    # User B sees ONLY User B's word & counts
    next_b = await cards_client.get("/api/cards/next", headers=headers_b)
    assert next_b.status_code == 200
    assert next_b.json()["total_words"] == 1
    assert next_b.json()["due_count"] == 1
    assert next_b.json()["new_count"] == 0
    assert next_b.json()["card"]["word_id"] == word_b_id

    # User A CANNOT review User B's word -> 404, User B's FSRS row untouched
    foreign_resp = await cards_client.post(
        f"/api/cards/{word_b_id}/review",
        headers=headers_a,
        json={"rating": 1},
    )
    assert foreign_resp.status_code == 404
    assert foreign_resp.json()["detail"]

    db_session.expire_all()
    card_b = await db_session.get(UserWordFSRS, (USER_B_ID, word_b_id))
    assert card_b is not None
    assert card_b.reps == 3
    assert card_b.lapses == 1
    assert card_b.stability == pytest.approx(7.0)

    # Missing & out-of-int32 word_id values -> 404 (NEVER 500)
    for invalid_word_id in (0, -1, 999_999_999, PG_INT32_MAX + 1, 9_999_999_999_999):
        resp_404 = await cards_client.post(
            f"/api/cards/{invalid_word_id}/review",
            headers=headers_a,
            json={"rating": 3},
        )
        assert resp_404.status_code == 404


async def test_cards_endpoints_never_call_llm_never_touch_quota_sessions_or_attempts(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    initial_reset_date = date(2026, 7, 1)
    _, deck = await _seed_user_with_deck(
        db_session,
        USER_A_ID,
        daily_llm_calls=17,
        llm_calls_reset_date=initial_reset_date,
    )
    word, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Zeit",
        translation_ua="час",
        state=0,
        due_at=FIXED_NOW,
    )
    await db_session.commit()

    headers = build_tma_headers(USER_A_ID)

    # Assert ZERO outgoing network calls (no LLM or external HTTP)
    with respx.mock(assert_all_called=False) as http_mock:
        resp_next = await cards_client.get("/api/cards/next", headers=headers)
        resp_review = await cards_client.post(
            f"/api/cards/{word.id}/review",
            headers=headers,
            json={"rating": 3},
        )
        assert len(http_mock.calls) == 0

    assert resp_next.status_code == 200
    assert resp_review.status_code == 200

    db_session.expire_all()
    user = await db_session.get(User, USER_A_ID)
    assert user is not None
    assert user.daily_llm_calls == 17
    assert user.llm_calls_reset_date == initial_reset_date

    sessions_count = int(
        (
            await db_session.execute(
                select(func.count(TrainingSession.id)).where(TrainingSession.user_id == USER_A_ID),
            )
        ).scalar_one(),
    )
    attempts_count = int(
        (
            await db_session.execute(
                select(func.count(Attempt.id)).where(Attempt.user_id == USER_A_ID),
            )
        ).scalar_one(),
    )
    assert sessions_count == 0
    assert attempts_count == 0


async def test_cards_endpoints_normalize_non_utc_get_utc_now_to_utc_timestamps(
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)
    word, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Morgen",
        translation_ua="ранок",
        state=0,
        due_at=KYIV_FIXED_NOW,
    )
    await db_session.commit()

    test_app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            database_url=None,
            bot_token=TEST_BOT_TOKEN,
            internal_api_key=TEST_INTERNAL_API_KEY,
        ),
    )

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_utc_now] = lambda: KYIV_FIXED_NOW

    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        headers = build_bot_headers(USER_A_ID)
        next_resp = await async_client.get("/api/cards/next", headers=headers)
        assert next_resp.status_code == 200
        due_dt = datetime.fromisoformat(next_resp.json()["card"]["due_at"])
        assert due_dt.tzinfo is not None
        assert due_dt.utcoffset() == timedelta(0)
        assert due_dt == FIXED_NOW

        rev_resp = await async_client.post(
            f"/api/cards/{word.id}/review",
            headers=headers,
            json={"rating": 3},
        )
        assert rev_resp.status_code == 200
        rev_due = datetime.fromisoformat(rev_resp.json()["due_at"])
        rev_last = datetime.fromisoformat(rev_resp.json()["last_review"])
        assert rev_due.tzinfo is not None and rev_due.utcoffset() == timedelta(0)
        assert rev_last.tzinfo is not None and rev_last.utcoffset() == timedelta(0)
        assert rev_last == FIXED_NOW


async def test_exclude_word_id_falls_back_for_single_due_card_and_tiebreaks_by_word_id(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)

    # One due card and one upcoming card
    w_due, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Schlüssel",
        translation_ua="ключ",
        state=2,
        stability=4.0,
        difficulty=5.0,
        due_at=FIXED_NOW - timedelta(minutes=10),
        reps=2,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=2),
    )
    w_up_1, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Tür",
        translation_ua="двері",
        state=2,
        stability=8.0,
        difficulty=4.0,
        due_at=FIXED_NOW + timedelta(days=1),
        reps=3,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=2),
    )
    w_up_2, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Wand",
        translation_ua="стіна",
        state=2,
        stability=8.0,
        difficulty=4.0,
        due_at=FIXED_NOW + timedelta(days=1),  # identical due_at -> tie-break word_id ASC
        reps=3,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=2),
    )
    await db_session.commit()
    due_id, up_1_id, up_2_id = w_due.id, w_up_1.id, w_up_2.id
    assert up_1_id < up_2_id

    headers = build_tma_headers(USER_A_ID)

    # Excluding the sole due card MUST fall back to that due card (even if practice_ahead=true)
    resp_fallback = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"practice_ahead": "true", "exclude_word_id": due_id},
    )
    assert resp_fallback.status_code == 200
    assert resp_fallback.json()["is_practice_ahead"] is False
    assert resp_fallback.json()["card"]["word_id"] == due_id

    # Push due card into far future -> tie-break between w_up_1 and w_up_2 picks smaller word_id
    due_row = await db_session.get(UserWordFSRS, (USER_A_ID, due_id))
    assert due_row is not None
    due_row.due_at = FIXED_NOW + timedelta(days=10)
    await db_session.commit()

    resp_tie = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"practice_ahead": "true"},
    )
    assert resp_tie.status_code == 200
    assert resp_tie.json()["is_practice_ahead"] is True
    assert resp_tie.json()["card"]["word_id"] == up_1_id


async def test_get_next_card_returns_partizip_ii_alongside_part_of_speech(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)
    w_verb, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="geben",
        translation_ua="давати",
        part_of_speech="verb",
        partizip_ii="hat gegeben",
        state=0,
        reps=0,
    )
    w_noun, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Zug",
        translation_ua="потяг",
        part_of_speech="noun",
        partizip_ii=None,
        state=0,
        reps=0,
    )
    await db_session.commit()
    assert w_verb.id < w_noun.id

    headers = build_tma_headers(USER_A_ID)

    # Fetch verb card deterministically by excluding noun -> returns partizip_ii="hat gegeben"
    resp_verb = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"exclude_word_id": w_noun.id},
    )
    assert resp_verb.status_code == 200
    verb_card = resp_verb.json()["card"]
    assert set(verb_card.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert verb_card["word_de"] == "geben"
    assert verb_card["translation_ua"] == "давати"
    assert verb_card["part_of_speech"] == "verb"
    assert verb_card["partizip_ii"] == "hat gegeben"
    assert verb_card["grammar_note"] is None

    # Excluding verb returns the noun -> partizip_ii is None
    resp_noun = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"exclude_word_id": w_verb.id},
    )
    assert resp_noun.status_code == 200
    noun_card = resp_noun.json()["card"]
    assert set(noun_card.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert noun_card["word_de"] == "der Zug"
    assert noun_card["part_of_speech"] == "noun"
    assert noun_card["partizip_ii"] is None
    assert noun_card["cefr_level"] is None
    assert noun_card["example_de"] is None
    assert noun_card["grammar_note"] is None


async def test_get_next_card_returns_cefr_level_and_example_de_preserving_bold_markers(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_with_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_with_deck(db_session, USER_B_ID)

    example_text = "Ich habe dir das **Buch** über die große Straße gegeben."
    w_enriched, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="das Buch",
        translation_ua="книга",
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level="A2",
        example_de=example_text,
        state=0,
        reps=0,
    )
    w_plain, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="die Lampe",
        translation_ua="лампа",
        part_of_speech="noun",
        partizip_ii=None,
        cefr_level=None,
        example_de=None,
        state=0,
        reps=0,
    )
    await _add_word_card(
        db_session,
        user_id=USER_B_ID,
        deck_id=deck_b.id,
        word_de="der Schlüssel",
        translation_ua="ключ",
        part_of_speech="noun",
        cefr_level="B2",
        example_de="Wo ist mein **Schlüssel**?",
        state=0,
        reps=0,
    )
    await db_session.commit()
    assert w_enriched.id < w_plain.id

    # TMA auth returns populated cefr_level & example_de verbatim (with **...** and umlauts/ß)
    resp_enriched = await cards_client.get(
        "/api/cards/next",
        headers=build_tma_headers(USER_A_ID),
        params={"exclude_word_id": w_plain.id},
    )
    assert resp_enriched.status_code == 200
    card_1 = resp_enriched.json()["card"]
    assert set(card_1.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert card_1["word_id"] == w_enriched.id
    assert card_1["cefr_level"] == "A2"
    assert card_1["example_de"] == example_text
    assert card_1["grammar_note"] is None

    # Bot auth returns null cefr_level & example_de when absent
    resp_plain = await cards_client.get(
        "/api/cards/next",
        headers=build_bot_headers(USER_A_ID),
        params={"exclude_word_id": w_enriched.id},
    )
    assert resp_plain.status_code == 200
    card_2 = resp_plain.json()["card"]
    assert set(card_2.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert card_2["word_id"] == w_plain.id
    assert card_2["cefr_level"] is None
    assert card_2["example_de"] is None
    assert card_2["grammar_note"] is None

    # User B sees only their own card metadata
    resp_b = await cards_client.get(
        "/api/cards/next",
        headers=build_tma_headers(USER_B_ID),
    )
    assert resp_b.status_code == 200
    card_b = resp_b.json()["card"]
    assert card_b["word_de"] == "der Schlüssel"
    assert card_b["cefr_level"] == "B2"
    assert card_b["example_de"] == "Wo ist mein **Schlüssel**?"


# ---------------------------------------------------------------------------
# Issue #29: Card category summaries & category filtering tests
# ---------------------------------------------------------------------------


def test_card_category_schemas_validate_valid_and_reject_invalid_values() -> None:
    summary = CardCategorySummary(
        category="noun",
        label_ua="Іменники",
        total_words=0,
        due_count=0,
        new_count=0,
    )
    response = CardCategoriesResponse(categories=[summary], total_words=0)
    assert response.total_words == 0
    assert response.categories[0].category == "noun"

    for invalid_summary in (
        {
            "category": "phrase",
            "label_ua": "Фрази",
            "total_words": 0,
            "due_count": 0,
            "new_count": 0,
        },
        {
            "category": "NOUN",
            "label_ua": "Іменники",
            "total_words": 0,
            "due_count": 0,
            "new_count": 0,
        },
        {
            "category": "adverb",
            "label_ua": "Інше",
            "total_words": 0,
            "due_count": 0,
            "new_count": 0,
        },
        {
            "category": "noun",
            "label_ua": "Іменники",
            "total_words": -1,
            "due_count": 0,
            "new_count": 0,
        },
        {
            "category": "noun",
            "label_ua": "Іменники",
            "total_words": 0,
            "due_count": -1,
            "new_count": 0,
        },
        {
            "category": "noun",
            "label_ua": "Іменники",
            "total_words": 0,
            "due_count": 0,
            "new_count": -1,
        },
    ):
        with pytest.raises(ValidationError):
            CardCategorySummary.model_validate(invalid_summary)

    with pytest.raises(ValidationError):
        CardCategoriesResponse.model_validate({"categories": [], "total_words": -1})


@pytest.mark.parametrize("auth_mode", ["tma", "bot"])
async def test_get_card_categories_auto_initializes_user_and_returns_four_zero_categories(
    cards_client: AsyncClient,
    db_session: AsyncSession,
    auth_mode: str,
) -> None:
    user_id = USER_A_ID if auth_mode == "tma" else USER_B_ID
    headers = build_tma_headers(user_id) if auth_mode == "tma" else build_bot_headers(user_id)

    resp = await cards_client.get("/api/cards/categories", headers=headers)
    assert resp.status_code == 200
    assert resp.json() == {
        "categories": [
            {
                "category": "noun",
                "label_ua": "Іменники",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
            {
                "category": "verb",
                "label_ua": "Дієслова",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
            {
                "category": "adjective",
                "label_ua": "Прикметники",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
            {
                "category": "other",
                "label_ua": "Інше",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
        ],
        "total_words": 0,
    }

    user = await db_session.get(User, user_id)
    assert user is not None
    decks = (await db_session.execute(select(Deck).where(Deck.owner_id == user_id))).scalars().all()
    assert len(decks) == 1
    assert decks[0].title == DEFAULT_DECK_TITLE
    assert decks[0].level == DEFAULT_DECK_LEVEL


async def test_get_card_categories_normalization_fsrs_counts_phrase_exclusion_and_single_query(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)

    # Noun bucket (3 total: 1 due at exact now boundary, 1 new with due_at <= now, 1 upcoming)
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Tisch",
        translation_ua="стіл",
        part_of_speech=" Noun ",
        state=2,
        stability=4.0,
        difficulty=5.0,
        due_at=FIXED_NOW,  # exact boundary due_at == now -> due_count
        reps=2,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="das Buch",
        translation_ua="книга",
        part_of_speech="NOUN",
        state=0,
        due_at=FIXED_NOW - timedelta(hours=3),  # new with due_at <= now -> new_count ONLY
        reps=0,
        lapses=0,
    )
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Stadt",
        translation_ua="місто",
        part_of_speech="\tnoun\r\n",
        state=2,
        stability=10.0,
        difficulty=4.0,
        due_at=FIXED_NOW + timedelta(days=2),
        reps=3,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )

    # Verb bucket (2 total: 1 due, 1 new via state == 0 even with reps == 1)
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="gehen",
        translation_ua="йти",
        part_of_speech="VERB",
        partizip_ii="ist gegangen",
        state=2,
        stability=5.0,
        difficulty=5.0,
        due_at=FIXED_NOW - timedelta(minutes=15),
        reps=4,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=2),
    )
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="machen",
        translation_ua="робити",
        part_of_speech="  verb  ",
        state=0,
        due_at=FIXED_NOW - timedelta(minutes=5),  # state == 0 -> new_count ONLY
        reps=1,
        lapses=0,
    )

    # Adjective bucket (2 total: 0 due, 1 new via reps == 0 even with state == 2, 1 upcoming)
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="schön",
        translation_ua="гарний",
        part_of_speech="\tAdjective\n",
        state=2,
        stability=6.0,
        difficulty=4.0,
        due_at=FIXED_NOW + timedelta(days=1),
        reps=2,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="schnell",
        translation_ua="швидкий",
        part_of_speech=" adjective ",
        state=2,
        due_at=FIXED_NOW - timedelta(minutes=1),  # reps == 0 -> new_count ONLY
        reps=0,
        lapses=0,
    )

    # Other bucket (7 total: 3 due, 2 new, 2 upcoming)
    other_cases: list[tuple[str, str | None, int, int, datetime]] = [
        ("oft", None, 2, 2, FIXED_NOW - timedelta(hours=1)),  # NULL -> due
        ("hier", "", 0, 0, FIXED_NOW),  # empty -> new
        ("dort", "   ", 2, 3, FIXED_NOW + timedelta(days=3)),  # spaces -> upcoming
        ("immer", "\t\r\n", 1, 1, FIXED_NOW),  # tabs/newlines -> due at boundary
        ("gern", " Adverb ", 0, 0, FIXED_NOW - timedelta(hours=2)),  # adverb -> new
        ("weil", "other", 2, 2, FIXED_NOW + timedelta(days=4)),  # explicit other -> upcoming
        ("trotzdem", "Manual_Custom_POS", 2, 2, FIXED_NOW - timedelta(hours=2)),  # custom -> due
    ]
    for word_de, pos, state, reps, due_at in other_cases:
        await _add_word_card(
            db_session,
            user_id=USER_A_ID,
            deck_id=deck.id,
            word_de=word_de,
            translation_ua=f"переклад-{word_de}",
            part_of_speech=pos,
            state=state,
            stability=4.0 if reps > 0 else 0.0,
            difficulty=5.0 if reps > 0 else 0.0,
            due_at=due_at,
            reps=reps,
            lapses=0,
            last_review=FIXED_NOW - timedelta(days=1) if reps > 0 else None,
        )

    # Excluded phrase words (3 total: due, new, upcoming) -> MUST NOT appear in any of the 4 buckets
    for word_de, pos, state, reps, due_at in [
        ("auf jeden Fall", "phrase", 2, 3, FIXED_NOW - timedelta(days=1)),
        ("zum Beispiel", "  Phrase  ", 0, 0, FIXED_NOW),
        ("es geht", "\tPHRASE\r\n", 2, 2, FIXED_NOW + timedelta(hours=1)),
    ]:
        await _add_word_card(
            db_session,
            user_id=USER_A_ID,
            deck_id=deck.id,
            word_de=word_de,
            translation_ua=f"фраза-{word_de}",
            part_of_speech=pos,
            state=state,
            stability=4.0 if reps > 0 else 0.0,
            difficulty=5.0 if reps > 0 else 0.0,
            due_at=due_at,
            reps=reps,
            lapses=5 if reps > 0 else 0,
            last_review=FIXED_NOW - timedelta(days=1) if reps > 0 else None,
        )
    await db_session.commit()

    # Count SQL SELECT queries executed against user_word_fsrs/words (must be 1, no N+1)
    executed_statements: list[str] = []

    def _capture_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        executed_statements.append(statement)

    sync_engine = db_session.get_bind().engine
    event.listen(sync_engine, "before_cursor_execute", _capture_sql)
    try:
        resp = await cards_client.get(
            "/api/cards/categories",
            headers=build_tma_headers(USER_A_ID),
        )
    finally:
        event.remove(sync_engine, "before_cursor_execute", _capture_sql)

    assert resp.status_code == 200
    assert resp.json() == {
        "categories": [
            {
                "category": "noun",
                "label_ua": "Іменники",
                "total_words": 3,
                "due_count": 1,
                "new_count": 1,
            },
            {
                "category": "verb",
                "label_ua": "Дієслова",
                "total_words": 2,
                "due_count": 1,
                "new_count": 1,
            },
            {
                "category": "adjective",
                "label_ua": "Прикметники",
                "total_words": 2,
                "due_count": 0,
                "new_count": 1,
            },
            {
                "category": "other",
                "label_ua": "Інше",
                "total_words": 7,
                "due_count": 3,
                "new_count": 2,
            },
        ],
        "total_words": 17,
    }
    fsrs_selects = [s for s in executed_statements if "user_word_fsrs" in s.lower()]
    assert len(fsrs_selects) == 1


async def test_phrase_only_dictionary_categories_zero_buckets_total_and_next_compatibility(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)
    w_phrase_due, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="auf jeden Fall",
        translation_ua="у будь-якому разі",
        part_of_speech="phrase",
        state=2,
        stability=5.0,
        difficulty=5.0,
        due_at=FIXED_NOW - timedelta(hours=1),
        reps=2,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="zum Beispiel",
        translation_ua="наприклад",
        part_of_speech="  PHRASE\n",
        state=0,
        due_at=FIXED_NOW,
        reps=0,
        lapses=0,
    )
    await db_session.commit()
    phrase_due_id = w_phrase_due.id

    headers = build_tma_headers(USER_A_ID)

    # Categories: all 4 buckets are zero, top-level total_words == 2
    cat_resp = await cards_client.get("/api/cards/categories", headers=headers)
    assert cat_resp.status_code == 200
    assert cat_resp.json() == {
        "categories": [
            {
                "category": "noun",
                "label_ua": "Іменники",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
            {
                "category": "verb",
                "label_ua": "Дієслова",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
            {
                "category": "adjective",
                "label_ua": "Прикметники",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
            {
                "category": "other",
                "label_ua": "Інше",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
        ],
        "total_words": 2,
    }

    # Filtered GET /api/cards/next for every category returns empty state (both practice modes)
    for category in ("noun", "verb", "adjective", "other"):
        for practice_ahead in ("false", "true"):
            resp = await cards_client.get(
                "/api/cards/next",
                headers=headers,
                params={"category": category, "practice_ahead": practice_ahead},
            )
            assert resp.status_code == 200
            assert resp.json() == {
                "card": None,
                "due_count": 0,
                "new_count": 0,
                "total_words": 0,
                "is_practice_ahead": False,
            }

    # Backward compatibility: GET /api/cards/next WITHOUT category includes phrases
    unfiltered = await cards_client.get("/api/cards/next", headers=headers)
    assert unfiltered.status_code == 200
    unfiltered_data = unfiltered.json()
    assert unfiltered_data["total_words"] == 2
    assert unfiltered_data["due_count"] == 1
    assert unfiltered_data["new_count"] == 1
    assert unfiltered_data["is_practice_ahead"] is False
    assert unfiltered_data["card"]["word_id"] == phrase_due_id


async def test_get_next_card_filtered_by_category_priorities_practice_ahead_and_exclude(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)

    # Noun: 2 due (different lapses), 1 new, 1 upcoming
    w_noun_due_top, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Zug",
        translation_ua="потяг",
        part_of_speech=" Noun ",
        state=2,
        stability=4.0,
        difficulty=6.0,
        due_at=FIXED_NOW - timedelta(minutes=5),
        reps=3,
        lapses=3,
        last_review=FIXED_NOW - timedelta(days=2),
    )
    w_noun_due_second, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="die Brücke",
        translation_ua="міст",
        part_of_speech="NOUN",
        state=2,
        stability=4.0,
        difficulty=8.0,
        due_at=FIXED_NOW - timedelta(hours=2),
        reps=2,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=2),
    )
    w_noun_new, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="das Haus",
        translation_ua="будинок",
        part_of_speech="noun",
        state=0,
        due_at=FIXED_NOW,
        reps=0,
        lapses=0,
    )
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Baum",
        translation_ua="дерево",
        part_of_speech="noun",
        state=2,
        stability=9.0,
        difficulty=4.0,
        due_at=FIXED_NOW + timedelta(days=5),
        reps=3,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )

    # Adjective: ONLY 2 upcoming cards (due=0, new=0, total=2)
    w_adj_soon, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="klein",
        translation_ua="маленький",
        part_of_speech="\tAdjective\n",
        state=2,
        stability=6.0,
        difficulty=4.0,
        due_at=FIXED_NOW + timedelta(hours=4),
        reps=2,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    w_adj_later, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="groß",
        translation_ua="великий",
        part_of_speech="ADJECTIVE",
        state=2,
        stability=8.0,
        difficulty=3.5,
        due_at=FIXED_NOW + timedelta(days=3),
        reps=3,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )

    # Other: 1 due (NULL), 1 new (" Adverb "), 1 upcoming ("   ")
    w_other_due, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="immer",
        translation_ua="завжди",
        part_of_speech=None,
        state=2,
        stability=4.0,
        difficulty=5.0,
        due_at=FIXED_NOW - timedelta(minutes=20),
        reps=2,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    w_other_new, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="oft",
        translation_ua="часто",
        part_of_speech=" Adverb ",
        state=0,
        due_at=FIXED_NOW,
        reps=0,
        lapses=0,
    )
    w_other_upcoming, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="manchmal",
        translation_ua="іноді",
        part_of_speech="   ",
        state=2,
        stability=10.0,
        difficulty=4.0,
        due_at=FIXED_NOW + timedelta(days=2),
        reps=3,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )

    # Phrase: highest lapses due card + nearest upcoming card -> MUST NEVER leak into filtered calls
    w_phrase_due, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="wie geht es",
        translation_ua="як справи",
        part_of_speech="  Phrase  ",
        state=2,
        stability=3.0,
        difficulty=9.0,
        due_at=FIXED_NOW - timedelta(days=2),
        reps=5,
        lapses=10,
        last_review=FIXED_NOW - timedelta(days=3),
    )
    await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="alles klar",
        translation_ua="все зрозуміло",
        part_of_speech="phrase",
        state=2,
        stability=7.0,
        difficulty=4.0,
        due_at=FIXED_NOW + timedelta(minutes=1),
        reps=2,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    await db_session.commit()

    noun_due_top_id = w_noun_due_top.id
    noun_due_second_id = w_noun_due_second.id
    noun_new_id = w_noun_new.id
    adj_soon_id = w_adj_soon.id
    adj_later_id = w_adj_later.id
    other_due_id = w_other_due.id
    other_new_id = w_other_new.id
    phrase_due_id = w_phrase_due.id

    headers = build_tma_headers(USER_A_ID)

    # 1. Unfiltered (category=None): backward compatible, includes phrase (picks lapses=10 phrase)
    resp_all = await cards_client.get("/api/cards/next", headers=headers)
    assert resp_all.status_code == 200
    assert resp_all.json()["total_words"] == 11
    assert resp_all.json()["due_count"] == 4
    assert resp_all.json()["new_count"] == 2
    assert resp_all.json()["card"]["word_id"] == phrase_due_id

    # 2. category=noun: counts and priority strictly scoped to nouns
    resp_noun = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"category": "noun"},
    )
    assert resp_noun.status_code == 200
    assert resp_noun.json()["total_words"] == 4
    assert resp_noun.json()["due_count"] == 2
    assert resp_noun.json()["new_count"] == 1
    assert resp_noun.json()["is_practice_ahead"] is False
    assert resp_noun.json()["card"]["word_id"] == noun_due_top_id

    # exclude_word_id within noun rotates to second due noun
    resp_noun_excl = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"category": "noun", "exclude_word_id": noun_due_top_id},
    )
    assert resp_noun_excl.status_code == 200
    assert resp_noun_excl.json()["card"]["word_id"] == noun_due_second_id

    # Out-of-range int32 exclude_word_id with category MUST NOT 500
    for bad_exclude in (0, -7, PG_INT32_MAX + 1, 9_999_999_999_999):
        resp_oob = await cards_client.get(
            "/api/cards/next",
            headers=headers,
            params={"category": "noun", "exclude_word_id": bad_exclude},
        )
        assert resp_oob.status_code == 200
        assert resp_oob.json()["card"]["word_id"] == noun_due_top_id

    # 3. category=verb (0 words): empty response for both practice_ahead=false and true
    for pa in ("false", "true"):
        resp_verb = await cards_client.get(
            "/api/cards/next",
            headers=headers,
            params={"category": "verb", "practice_ahead": pa},
        )
        assert resp_verb.status_code == 200
        assert resp_verb.json() == {
            "card": None,
            "due_count": 0,
            "new_count": 0,
            "total_words": 0,
            "is_practice_ahead": False,
        }

    # 4. category=adjective (all upcoming): practice_ahead=false -> card=None, true -> nearest adj
    resp_adj_default = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"category": "adjective"},
    )
    assert resp_adj_default.status_code == 200
    assert resp_adj_default.json() == {
        "card": None,
        "due_count": 0,
        "new_count": 0,
        "total_words": 2,
        "is_practice_ahead": False,
    }

    resp_adj_pa = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"category": "adjective", "practice_ahead": "true"},
    )
    assert resp_adj_pa.status_code == 200
    assert resp_adj_pa.json()["is_practice_ahead"] is True
    assert resp_adj_pa.json()["total_words"] == 2
    assert resp_adj_pa.json()["card"]["word_id"] == adj_soon_id

    # exclude_word_id in practice_ahead rotates to second adjective
    resp_adj_rot = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={
            "category": "adjective",
            "practice_ahead": "true",
            "exclude_word_id": adj_soon_id,
        },
    )
    assert resp_adj_rot.status_code == 200
    assert resp_adj_rot.json()["is_practice_ahead"] is True
    assert resp_adj_rot.json()["card"]["word_id"] == adj_later_id

    # Single-candidate fallback in practice_ahead (delete adj_later -> falls back to adj_soon)
    await db_session.delete(w_adj_later)
    await db_session.commit()
    resp_adj_single = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={
            "category": "adjective",
            "practice_ahead": "true",
            "exclude_word_id": adj_soon_id,
        },
    )
    assert resp_adj_single.status_code == 200
    assert resp_adj_single.json()["is_practice_ahead"] is True
    assert resp_adj_single.json()["total_words"] == 1
    assert resp_adj_single.json()["card"]["word_id"] == adj_soon_id

    # 5. category=other: excludes phrases, picks NULL due card, rotates to Adverb new card
    resp_other = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"category": "other"},
    )
    assert resp_other.status_code == 200
    assert resp_other.json()["total_words"] == 3
    assert resp_other.json()["due_count"] == 1
    assert resp_other.json()["new_count"] == 1
    assert resp_other.json()["card"]["word_id"] == other_due_id

    resp_other_excl = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"category": "other", "exclude_word_id": other_due_id},
    )
    assert resp_other_excl.status_code == 200
    assert resp_other_excl.json()["card"]["word_id"] == other_new_id

    # Single-candidate fallback in due/new within category=other (no leak from noun/phrase)
    await db_session.delete(w_other_new)
    await db_session.delete(w_other_upcoming)
    await db_session.commit()

    resp_other_fallback = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={
            "category": "other",
            "practice_ahead": "true",
            "exclude_word_id": other_due_id,
        },
    )
    assert resp_other_fallback.status_code == 200
    assert resp_other_fallback.json()["total_words"] == 1
    assert resp_other_fallback.json()["due_count"] == 1
    assert resp_other_fallback.json()["is_practice_ahead"] is False
    assert resp_other_fallback.json()["card"]["word_id"] == other_due_id

    # Single-new-card fallback in category=noun when due cards pushed to future
    for wid in (noun_due_top_id, noun_due_second_id):
        row = await db_session.get(UserWordFSRS, (USER_A_ID, wid))
        assert row is not None
        row.due_at = FIXED_NOW + timedelta(days=4)
    await db_session.commit()

    resp_noun_new_fallback = await cards_client.get(
        "/api/cards/next",
        headers=headers,
        params={"category": "noun", "exclude_word_id": noun_new_id},
    )
    assert resp_noun_new_fallback.status_code == 200
    assert resp_noun_new_fallback.json()["due_count"] == 0
    assert resp_noun_new_fallback.json()["new_count"] == 1
    assert resp_noun_new_fallback.json()["is_practice_ahead"] is False
    assert resp_noun_new_fallback.json()["card"]["word_id"] == noun_new_id


@pytest.mark.parametrize(
    "invalid_category",
    ["phrase", "adverb", "all", "NOUN", "", "unknown", "Verb", " noun "],
)
async def test_get_next_card_rejects_invalid_category_with_422(
    cards_client: AsyncClient,
    invalid_category: str,
) -> None:
    resp = await cards_client.get(
        "/api/cards/next",
        headers=build_tma_headers(USER_A_ID),
        params={"category": invalid_category},
    )
    assert resp.status_code == 422


async def test_categories_and_filtered_next_strict_user_id_isolation(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_with_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_with_deck(db_session, USER_B_ID)

    w_a_noun, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="der Hund",
        translation_ua="собака",
        part_of_speech="noun",
        state=0,
        due_at=FIXED_NOW,
        reps=0,
    )
    w_b_verb, _ = await _add_word_card(
        db_session,
        user_id=USER_B_ID,
        deck_id=deck_b.id,
        word_de="laufen",
        translation_ua="бігти",
        part_of_speech="verb",
        state=2,
        stability=5.0,
        difficulty=5.0,
        due_at=FIXED_NOW - timedelta(hours=1),
        reps=2,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    await _add_word_card(
        db_session,
        user_id=USER_B_ID,
        deck_id=deck_b.id,
        word_de="sehen",
        translation_ua="бачити",
        part_of_speech="verb",
        state=0,
        due_at=FIXED_NOW,
        reps=0,
    )
    await _add_word_card(
        db_session,
        user_id=USER_B_ID,
        deck_id=deck_b.id,
        word_de="guten Tag",
        translation_ua="добрий день",
        part_of_speech="phrase",
        state=0,
        due_at=FIXED_NOW,
        reps=0,
    )
    await db_session.commit()
    word_a_id = w_a_noun.id
    word_b_id = w_b_verb.id

    headers_a = build_tma_headers(USER_A_ID)
    headers_b = build_bot_headers(USER_B_ID)

    # User A categories see only User A's noun
    cat_a = await cards_client.get("/api/cards/categories", headers=headers_a)
    assert cat_a.status_code == 200
    assert cat_a.json() == {
        "categories": [
            {
                "category": "noun",
                "label_ua": "Іменники",
                "total_words": 1,
                "due_count": 0,
                "new_count": 1,
            },
            {
                "category": "verb",
                "label_ua": "Дієслова",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
            {
                "category": "adjective",
                "label_ua": "Прикметники",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
            {
                "category": "other",
                "label_ua": "Інше",
                "total_words": 0,
                "due_count": 0,
                "new_count": 0,
            },
        ],
        "total_words": 1,
    }

    # User A filtered verb sees 0 cards (never User B's verbs)
    next_a_verb = await cards_client.get(
        "/api/cards/next",
        headers=headers_a,
        params={"category": "verb", "practice_ahead": "true"},
    )
    assert next_a_verb.status_code == 200
    assert next_a_verb.json()["card"] is None
    assert next_a_verb.json()["total_words"] == 0

    next_a_noun = await cards_client.get(
        "/api/cards/next",
        headers=headers_a,
        params={"category": "noun"},
    )
    assert next_a_noun.status_code == 200
    assert next_a_noun.json()["card"]["word_id"] == word_a_id

    # User B categories see only User B's verbs + phrase total
    cat_b = await cards_client.get("/api/cards/categories", headers=headers_b)
    assert cat_b.status_code == 200
    assert cat_b.json()["total_words"] == 3
    by_cat_b = {item["category"]: item for item in cat_b.json()["categories"]}
    assert by_cat_b["noun"]["total_words"] == 0
    assert by_cat_b["verb"] == {
        "category": "verb",
        "label_ua": "Дієслова",
        "total_words": 2,
        "due_count": 1,
        "new_count": 1,
    }

    next_b_noun = await cards_client.get(
        "/api/cards/next",
        headers=headers_b,
        params={"category": "noun", "practice_ahead": "true"},
    )
    assert next_b_noun.status_code == 200
    assert next_b_noun.json()["card"] is None
    assert next_b_noun.json()["total_words"] == 0

    next_b_verb = await cards_client.get(
        "/api/cards/next",
        headers=headers_b,
        params={"category": "verb"},
    )
    assert next_b_verb.status_code == 200
    assert next_b_verb.json()["card"]["word_id"] == word_b_id


async def test_categories_and_filtered_next_normalize_non_utc_now_and_are_read_only(
    db_session: AsyncSession,
) -> None:
    initial_reset_date = date(2026, 7, 1)
    _, deck = await _seed_user_with_deck(
        db_session,
        USER_A_ID,
        daily_llm_calls=11,
        llm_calls_reset_date=initial_reset_date,
    )
    w_noun_boundary, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Morgen",
        translation_ua="ранок",
        part_of_speech="noun",
        state=2,
        stability=5.0,
        difficulty=4.5,
        due_at=FIXED_NOW,  # exact UTC instant matching KYIV_FIXED_NOW (UTC+3)
        reps=2,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=1),
    )
    w_verb_future, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="sprechen",
        translation_ua="говорити",
        part_of_speech="verb",
        state=2,
        stability=6.0,
        difficulty=5.0,
        due_at=FIXED_NOW + timedelta(seconds=1),  # 1s after KYIV_FIXED_NOW -> upcoming
        reps=3,
        lapses=1,
        last_review=FIXED_NOW - timedelta(days=2),
    )
    await db_session.commit()
    noun_id = w_noun_boundary.id
    verb_id = w_verb_future.id

    test_app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            database_url=None,
            bot_token=TEST_BOT_TOKEN,
            internal_api_key=TEST_INTERNAL_API_KEY,
        ),
    )

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    test_app.dependency_overrides[get_db] = override_get_db
    test_app.dependency_overrides[get_utc_now] = lambda: KYIV_FIXED_NOW

    transport = ASGITransport(app=test_app)
    headers = build_bot_headers(USER_A_ID)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        with respx.mock(assert_all_called=False) as http_mock:
            cat_resp = await async_client.get("/api/cards/categories", headers=headers)
            next_noun = await async_client.get(
                "/api/cards/next",
                headers=headers,
                params={"category": "noun"},
            )
            next_verb = await async_client.get(
                "/api/cards/next",
                headers=headers,
                params={"category": "verb"},
            )
            assert len(http_mock.calls) == 0

    assert cat_resp.status_code == 200
    by_cat = {item["category"]: item for item in cat_resp.json()["categories"]}
    assert by_cat["noun"] == {
        "category": "noun",
        "label_ua": "Іменники",
        "total_words": 1,
        "due_count": 1,
        "new_count": 0,
    }
    assert by_cat["verb"] == {
        "category": "verb",
        "label_ua": "Дієслова",
        "total_words": 1,
        "due_count": 0,
        "new_count": 0,
    }
    assert cat_resp.json()["total_words"] == 2

    assert next_noun.status_code == 200
    assert next_noun.json()["card"]["word_id"] == noun_id
    due_dt = datetime.fromisoformat(next_noun.json()["card"]["due_at"])
    assert due_dt.utcoffset() == timedelta(0)
    assert due_dt == FIXED_NOW

    assert next_verb.status_code == 200
    assert next_verb.json()["card"] is None
    assert next_verb.json()["due_count"] == 0
    assert next_verb.json()["total_words"] == 1

    # Verify zero mutations on user_word_fsrs, quota, sessions, and attempts
    db_session.expire_all()
    noun_fsrs = await db_session.get(UserWordFSRS, (USER_A_ID, noun_id))
    verb_fsrs = await db_session.get(UserWordFSRS, (USER_A_ID, verb_id))
    assert noun_fsrs is not None
    assert noun_fsrs.reps == 2
    assert noun_fsrs.lapses == 0
    assert noun_fsrs.due_at == FIXED_NOW
    assert verb_fsrs is not None
    assert verb_fsrs.reps == 3
    assert verb_fsrs.lapses == 1
    assert verb_fsrs.due_at == FIXED_NOW + timedelta(seconds=1)

    user = await db_session.get(User, USER_A_ID)
    assert user is not None
    assert user.daily_llm_calls == 11
    assert user.llm_calls_reset_date == initial_reset_date

    sessions_count = int(
        (
            await db_session.execute(
                select(func.count(TrainingSession.id)).where(TrainingSession.user_id == USER_A_ID),
            )
        ).scalar_one(),
    )
    attempts_count = int(
        (
            await db_session.execute(
                select(func.count(Attempt.id)).where(Attempt.user_id == USER_A_ID),
            )
        ).scalar_one(),
    )
    assert sessions_count == 0
    assert attempts_count == 0


# ---------------------------------------------------------------------------
# Issue #35: New/tied-due card shuffling & grammar_note exposure tests
# ---------------------------------------------------------------------------


async def test_get_next_card_shuffles_new_cards_globally_and_within_category_with_exclude(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)

    # Seed 12 sequential new nouns in der/die/das blocks plus 2 new verbs
    noun_words = [
        ("der Apfel", "яблуко"),
        ("der Tisch", "стіл"),
        ("der Zug", "потяг"),
        ("der Schlüssel", "ключ"),
        ("die Lampe", "лампа"),
        ("die Straße", "вулиця"),
        ("die Brücke", "міст"),
        ("die Stadt", "місто"),
        ("das Buch", "книга"),
        ("das Fenster", "вікно"),
        ("das Haus", "будинок"),
        ("das Treffen", "зустріч"),
    ]
    noun_ids: set[int] = set()
    for word_de, translation_ua in noun_words:
        word, _ = await _add_word_card(
            db_session,
            user_id=USER_A_ID,
            deck_id=deck.id,
            word_de=word_de,
            translation_ua=translation_ua,
            part_of_speech="noun",
            state=0,
            reps=0,
            due_at=FIXED_NOW,
        )
        noun_ids.add(word.id)

    verb_ids: set[int] = set()
    for word_de, translation_ua in (("gehen", "йти"), ("lesen", "читати")):
        word, _ = await _add_word_card(
            db_session,
            user_id=USER_A_ID,
            deck_id=deck.id,
            word_de=word_de,
            translation_ua=translation_ua,
            part_of_speech="verb",
            state=0,
            reps=0,
            due_at=FIXED_NOW,
        )
        verb_ids.add(word.id)
    await db_session.commit()

    all_ids = noun_ids | verb_ids
    headers = build_tma_headers(USER_A_ID)

    # 1. Unfiltered pool of 14 new cards: repeated calls do NOT stick to min(word_id)
    seen_unfiltered: set[int] = set()
    for _ in range(15):
        resp = await cards_client.get("/api/cards/next", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["due_count"] == 0
        assert body["new_count"] == 14
        assert body["total_words"] == 14
        assert body["is_practice_ahead"] is False
        wid = body["card"]["word_id"]
        assert wid in all_ids
        seen_unfiltered.add(wid)
    assert len(seen_unfiltered) > 1

    # 2. Category="noun" pool of 12 new nouns: shuffles strictly within nouns
    seen_nouns: set[int] = set()
    for _ in range(15):
        resp = await cards_client.get(
            "/api/cards/next",
            headers=headers,
            params={"category": "noun"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["due_count"] == 0
        assert body["new_count"] == 12
        assert body["total_words"] == 12
        assert body["is_practice_ahead"] is False
        wid = body["card"]["word_id"]
        assert wid in noun_ids
        assert wid not in verb_ids
        seen_nouns.add(wid)
    assert len(seen_nouns) > 1

    # 3. exclude_word_id prevents consecutive repeats (both unfiltered and category="noun")
    for params_base in ({}, {"category": "noun"}):
        allowed = noun_ids if params_base.get("category") == "noun" else all_ids
        prev_id: int | None = None
        for _ in range(10):
            req_params = dict(params_base)
            if prev_id is not None:
                req_params["exclude_word_id"] = prev_id
            resp = await cards_client.get("/api/cards/next", headers=headers, params=req_params)
            assert resp.status_code == 200
            wid = resp.json()["card"]["word_id"]
            assert wid in allowed
            if prev_id is not None:
                assert wid != prev_id
            prev_id = wid


async def test_get_next_card_due_priority_preserved_and_equal_ties_shuffled(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck = await _seed_user_with_deck(db_session, USER_A_ID)

    shared_due_at = FIXED_NOW - timedelta(hours=1)
    # 1 due card with strictly higher lapses -> MUST always win priority
    w_top, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck.id,
        word_de="der Vorrang",
        translation_ua="пріоритет",
        part_of_speech="noun",
        state=2,
        stability=4.0,
        difficulty=5.0,
        due_at=FIXED_NOW - timedelta(minutes=5),
        reps=5,
        lapses=3,
        last_review=FIXED_NOW - timedelta(days=2),
    )

    # 8 due cards with identical (lapses=1, difficulty=6.0, due_at=shared_due_at)
    tied_ids: set[int] = set()
    for idx in range(8):
        word, _ = await _add_word_card(
            db_session,
            user_id=USER_A_ID,
            deck_id=deck.id,
            word_de=f"das Wort{idx}",
            translation_ua=f"слово {idx}",
            part_of_speech="noun",
            state=2,
            stability=4.0,
            difficulty=6.0,
            due_at=shared_due_at,
            reps=3,
            lapses=1,
            last_review=FIXED_NOW - timedelta(days=2),
        )
        tied_ids.add(word.id)
    await db_session.commit()
    top_id = w_top.id

    headers = build_tma_headers(USER_A_ID)

    # 1. Higher lapses card is ALWAYS returned first across repeated calls
    for _ in range(10):
        resp = await cards_client.get("/api/cards/next", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["due_count"] == 9
        assert resp.json()["card"]["word_id"] == top_id

    # 2. Excluding top_id exposes the 8 tied due cards -> shuffled via func.random()
    seen_tied: set[int] = set()
    for _ in range(15):
        resp = await cards_client.get(
            "/api/cards/next",
            headers=headers,
            params={"exclude_word_id": top_id},
        )
        assert resp.status_code == 200
        wid = resp.json()["card"]["word_id"]
        assert wid in tied_ids
        seen_tied.add(wid)
    assert len(seen_tied) > 1

    # 3. Push top_id into future -> exclude_word_id prevents consecutive repeats among ties
    top_card = await db_session.get(UserWordFSRS, (USER_A_ID, top_id))
    assert top_card is not None
    top_card.due_at = FIXED_NOW + timedelta(days=5)
    await db_session.commit()

    prev_id: int | None = None
    for _ in range(10):
        params = {"exclude_word_id": prev_id} if prev_id is not None else {}
        resp = await cards_client.get("/api/cards/next", headers=headers, params=params)
        assert resp.status_code == 200
        wid = resp.json()["card"]["word_id"]
        assert wid in tied_ids
        if prev_id is not None:
            assert wid != prev_id
        prev_id = wid


async def test_get_next_card_returns_grammar_note_with_category_fallback_and_user_isolation(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_with_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_with_deck(db_session, USER_B_ID)

    note_a = "Dativ (jdm. gratulieren zu + Dat.) — über Maße & Grüße"
    note_b = "sich interessieren für + Akk."

    w_a_verb, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="gratulieren",
        translation_ua="вітати",
        part_of_speech="verb",
        partizip_ii="hat gratuliert",
        cefr_level="A2",
        example_de="Ich **gratuliere** dir zum Geburtstag.",
        grammar_note=note_a,
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    w_a_noun, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="der Tisch",
        translation_ua="стіл",
        part_of_speech="noun",
        grammar_note=None,
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    w_b_verb, _ = await _add_word_card(
        db_session,
        user_id=USER_B_ID,
        deck_id=deck_b.id,
        word_de="sich interessieren",
        translation_ua="цікавитися",
        part_of_speech="verb",
        grammar_note=note_b,
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    await db_session.commit()

    headers_a = build_tma_headers(USER_A_ID)
    headers_b = build_bot_headers(USER_B_ID)

    # User A verb returns exact grammar_note verbatim
    resp_verb = await cards_client.get(
        "/api/cards/next",
        headers=headers_a,
        params={"category": "verb"},
    )
    assert resp_verb.status_code == 200
    verb_card = resp_verb.json()["card"]
    assert set(verb_card.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert verb_card["word_id"] == w_a_verb.id
    assert verb_card["grammar_note"] == note_a

    # Single-card fallback within category="verb" returns same card, is_practice_ahead=False
    resp_verb_fallback = await cards_client.get(
        "/api/cards/next",
        headers=headers_a,
        params={
            "category": "verb",
            "practice_ahead": "true",
            "exclude_word_id": w_a_verb.id,
        },
    )
    assert resp_verb_fallback.status_code == 200
    assert resp_verb_fallback.json()["is_practice_ahead"] is False
    assert resp_verb_fallback.json()["card"]["word_id"] == w_a_verb.id
    assert resp_verb_fallback.json()["card"]["grammar_note"] == note_a

    # User A noun returns grammar_note=None
    resp_noun = await cards_client.get(
        "/api/cards/next",
        headers=headers_a,
        params={"category": "noun"},
    )
    assert resp_noun.status_code == 200
    noun_card = resp_noun.json()["card"]
    assert set(noun_card.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert noun_card["word_id"] == w_a_noun.id
    assert noun_card["grammar_note"] is None

    # User B sees only User B's card & grammar_note
    resp_b = await cards_client.get("/api/cards/next", headers=headers_b)
    assert resp_b.status_code == 200
    card_b = resp_b.json()["card"]
    assert set(card_b.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert card_b["word_id"] == w_b_verb.id
    assert card_b["grammar_note"] == note_b


async def test_get_next_card_returns_translation_en_with_null_and_user_isolation(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_with_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_with_deck(db_session, USER_B_ID)

    w_a_noun, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="das Abitur",
        translation_ua="атестат про середню освіту",
        translation_en="High school / secondary diploma",
        part_of_speech="noun",
        cefr_level="B1",
        example_de="Sie hat ihr **Abitur** bestanden.",
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    w_a_verb, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="feiern",
        translation_ua="святкувати",
        translation_en=None,
        part_of_speech="verb",
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    w_b_noun, _ = await _add_word_card(
        db_session,
        user_id=USER_B_ID,
        deck_id=deck_b.id,
        word_de="die Spätschicht",
        translation_ua="пізня зміна",
        translation_en="Late shift",
        part_of_speech="noun",
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    await db_session.commit()

    headers_a = build_tma_headers(USER_A_ID)
    headers_b = build_bot_headers(USER_B_ID)

    # User A noun returns exact translation_en verbatim
    resp_noun = await cards_client.get(
        "/api/cards/next",
        headers=headers_a,
        params={"category": "noun"},
    )
    assert resp_noun.status_code == 200
    noun_card = resp_noun.json()["card"]
    assert set(noun_card.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert noun_card["word_id"] == w_a_noun.id
    assert noun_card["translation_en"] == "High school / secondary diploma"

    # User A verb returns translation_en=None
    resp_verb = await cards_client.get(
        "/api/cards/next",
        headers=headers_a,
        params={"category": "verb"},
    )
    assert resp_verb.status_code == 200
    verb_card = resp_verb.json()["card"]
    assert set(verb_card.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert verb_card["word_id"] == w_a_verb.id
    assert verb_card["translation_en"] is None

    # User B sees only User B's card & translation_en
    resp_b = await cards_client.get("/api/cards/next", headers=headers_b)
    assert resp_b.status_code == 200
    card_b = resp_b.json()["card"]
    assert set(card_b.keys()) == EXPECTED_CARD_ITEM_KEYS
    assert card_b["word_id"] == w_b_noun.id
    assert card_b["translation_en"] == "Late shift"

    # Invalid/missing auth still returns 401
    resp_unauth = await cards_client.get("/api/cards/next")
    assert resp_unauth.status_code == 401


async def test_card_review_writes_review_log_with_source_cards_and_state_transitions(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_with_deck(db_session, USER_A_ID)
    w_a, card_a = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="die Brücke",
        translation_ua="міст",
        part_of_speech="noun",
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    await db_session.commit()

    headers_a = build_tma_headers(USER_A_ID)

    # 1. Review new card with Easy (4) -> state_before=0, state_after=2 (Review), source="cards"
    resp_1 = await cards_client.post(
        f"/api/cards/{w_a.id}/review",
        json={"rating": 4},
        headers=headers_a,
    )
    assert resp_1.status_code == 200
    body_1 = resp_1.json()
    assert body_1["rating"] == 4
    assert body_1["state"] == 2

    # 2. Second review on the same card with Again (1) -> state_before=2, state_after=3 (Relearning)
    resp_2 = await cards_client.post(
        f"/api/cards/{w_a.id}/review",
        json={"rating": 1},
        headers=headers_a,
    )
    assert resp_2.status_code == 200
    body_2 = resp_2.json()
    assert body_2["rating"] == 1
    assert body_2["state"] == 3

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
    assert len(logs) == 2

    assert logs[0].word_id == w_a.id
    assert logs[0].rating == 4
    assert logs[0].source == "cards"
    assert logs[0].state_before == 0
    assert logs[0].state_after == 2
    assert logs[0].reviewed_at == FIXED_NOW

    assert logs[1].word_id == w_a.id
    assert logs[1].rating == 1
    assert logs[1].source == "cards"
    assert logs[1].state_before == 2
    assert logs[1].state_after == 3
    assert logs[1].reviewed_at == FIXED_NOW


async def test_readonly_card_endpoints_previews_and_invalid_review_ids_never_write_review_log(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_with_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_with_deck(db_session, USER_B_ID)

    w_a_upcoming, card_a_upcoming = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="der Hafen",
        translation_ua="порт",
        part_of_speech="noun",
        state=2,
        stability=10.0,
        difficulty=5.0,
        reps=3,
        lapses=0,
        last_review=FIXED_NOW - timedelta(days=2),
        due_at=FIXED_NOW + timedelta(days=8),
    )
    w_b, _ = await _add_word_card(
        db_session,
        user_id=USER_B_ID,
        deck_id=deck_b.id,
        word_de="das Schiff",
        translation_ua="корабель",
        part_of_speech="noun",
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    await db_session.commit()

    headers_a = build_tma_headers(USER_A_ID)

    # Read-only build_interval_previews
    previews = build_interval_previews(card_a_upcoming, now=FIXED_NOW)
    assert len(previews) == 4

    # Read-only GET /api/cards/categories and /api/cards/next (with practice_ahead & category)
    resp_cats = await cards_client.get("/api/cards/categories", headers=headers_a)
    assert resp_cats.status_code == 200

    resp_next_empty = await cards_client.get("/api/cards/next", headers=headers_a)
    assert resp_next_empty.status_code == 200
    assert resp_next_empty.json()["card"] is None

    resp_practice_ahead = await cards_client.get(
        "/api/cards/next",
        headers=headers_a,
        params={"practice_ahead": "true", "category": "noun"},
    )
    assert resp_practice_ahead.status_code == 200
    assert resp_practice_ahead.json()["card"]["word_id"] == w_a_upcoming.id
    assert resp_practice_ahead.json()["is_practice_ahead"] is True

    # Foreign word_id, non-existent word_id, and out-of-int32 word_id must NOT write review_log
    for bad_word_id in (w_b.id, 999_999_991, 2_147_483_648, 0):
        resp_err = await cards_client.post(
            f"/api/cards/{bad_word_id}/review",
            json={"rating": 3},
            headers=headers_a,
        )
        assert resp_err.status_code in (404, 422)

    all_logs = (await db_session.execute(select(ReviewLog))).scalars().all()
    assert all_logs == []


def test_card_review_request_duration_ms_schema_validation() -> None:
    assert CardReviewRequest(rating=3).duration_ms is None
    assert CardReviewRequest(rating=3, duration_ms=None).duration_ms is None
    assert CardReviewRequest(rating=3, duration_ms=0).duration_ms == 0
    assert CardReviewRequest(rating=3, duration_ms=1_500).duration_ms == 1_500
    assert CardReviewRequest(rating=3, duration_ms=3_600_000).duration_ms == 3_600_000

    for bad_duration in (-1, 3_600_001, True, False, 12.5, 10.0, "1000"):
        with pytest.raises(ValidationError):
            CardReviewRequest.model_validate({"rating": 3, "duration_ms": bad_duration})

    with pytest.raises(ValidationError):
        CardReviewRequest.model_validate({"rating": 3, "duration_ms": 500, "extra": 1})


async def test_card_review_persists_duration_ms_boundaries_validation_auth_and_isolation(
    cards_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    _, deck_a = await _seed_user_with_deck(db_session, USER_A_ID)
    _, deck_b = await _seed_user_with_deck(db_session, USER_B_ID)

    w_a, _ = await _add_word_card(
        db_session,
        user_id=USER_A_ID,
        deck_id=deck_a.id,
        word_de="die Dauer",
        translation_ua="тривалість",
        part_of_speech="noun",
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    w_b, _ = await _add_word_card(
        db_session,
        user_id=USER_B_ID,
        deck_id=deck_b.id,
        word_de="die Minute",
        translation_ua="хвилина",
        part_of_speech="noun",
        state=0,
        reps=0,
        due_at=FIXED_NOW,
    )
    await db_session.commit()

    headers_a_tma = build_tma_headers(USER_A_ID)
    headers_a_bot = build_bot_headers(USER_A_ID)

    # 1. Invalid duration_ms payloads return HTTP 422 and create zero ReviewLog rows
    invalid_payloads: list[dict[str, Any]] = [
        {"rating": 3, "duration_ms": -1},
        {"rating": 3, "duration_ms": 3_600_001},
        {"rating": 3, "duration_ms": True},
        {"rating": 3, "duration_ms": False},
        {"rating": 3, "duration_ms": 12.5},
        {"rating": 3, "duration_ms": 10.0},
        {"rating": 3, "duration_ms": "1000"},
        {"rating": 3, "duration_ms": 500, "unexpected": "x"},
    ]
    for payload in invalid_payloads:
        resp_422 = await cards_client.post(
            f"/api/cards/{w_a.id}/review",
            json=payload,
            headers=headers_a_tma,
        )
        assert resp_422.status_code == 422, (
            f"Expected 422 for {payload!r}, got {resp_422.status_code}"
        )

    # 2. Missing auth -> 401; foreign word_id with valid duration_ms -> 404; zero ReviewLog rows
    resp_401 = await cards_client.post(
        f"/api/cards/{w_a.id}/review",
        json={"rating": 3, "duration_ms": 1200},
    )
    assert resp_401.status_code == 401

    resp_404_foreign = await cards_client.post(
        f"/api/cards/{w_b.id}/review",
        json={"rating": 3, "duration_ms": 1200},
        headers=headers_a_tma,
    )
    assert resp_404_foreign.status_code == 404

    assert (await db_session.execute(select(ReviewLog))).scalars().all() == []

    # 3. Valid requests across omitted, null, 0, mid, and 3_600_000 (both TMA & Bot auth)
    valid_cases: list[tuple[dict[str, Any], dict[str, str], int | None]] = [
        ({"rating": 3}, headers_a_tma, None),
        ({"rating": 3, "duration_ms": None}, headers_a_bot, None),
        ({"rating": 4, "duration_ms": 0}, headers_a_tma, 0),
        ({"rating": 2, "duration_ms": 2_450}, headers_a_bot, 2_450),
        ({"rating": 3, "duration_ms": 3_600_000}, headers_a_tma, 3_600_000),
    ]
    for payload, headers, _ in valid_cases:
        resp_ok = await cards_client.post(
            f"/api/cards/{w_a.id}/review",
            json=payload,
            headers=headers,
        )
        assert resp_ok.status_code == 200
        assert set(resp_ok.json().keys()) == EXPECTED_REVIEW_RESPONSE_KEYS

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
    assert [(log.source, log.attempt_id, log.duration_ms) for log in logs] == [
        ("cards", None, expected_dur) for _, _, expected_dur in valid_cases
    ]
    # User B remains completely untouched
    logs_b = (
        (await db_session.execute(select(ReviewLog).where(ReviewLog.user_id == USER_B_ID)))
        .scalars()
        .all()
    )
    assert logs_b == []
