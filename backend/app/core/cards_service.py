"""Service logic for Anki flashcard selection, FSRS interval previews, and reviews."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.fsrs_engine import (
    CARD_STATE_NEW,
    WordRatingInput,
    apply_word_ratings,
    review_card,
)
from app.db.models import UserWordFSRS, Word
from app.schemas.cards import (
    CardCategoriesResponse,
    CardCategory,
    CardCategorySummary,
    CardIntervalPreview,
    CardItem,
    CardRating,
    CardReviewResponse,
    NextCardResponse,
)

PG_INT32_MAX = 2_147_483_647
CARD_RATINGS: tuple[CardRating, ...] = (1, 2, 3, 4)
POS_WHITESPACE_CHARS = " \t\r\n"
CARD_CATEGORY_SPECS: tuple[tuple[CardCategory, str], ...] = (
    ("noun", "Іменники"),
    ("verb", "Дієслова"),
    ("adjective", "Прикметники"),
    ("other", "Інше"),
)

SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 3_600
SECONDS_PER_DAY = 86_400
SECONDS_PER_MONTH = 30 * SECONDS_PER_DAY
SECONDS_PER_YEAR = 365 * SECONDS_PER_DAY


class CardNotFoundError(LookupError):
    """Raised when a requested flashcard does not exist or is not owned by the current user."""


def _ensure_utc(value: datetime, *, field_name: str = "datetime") -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def is_valid_pg_int32_id(value: int) -> bool:
    """Return ``True`` if ``value`` fits inside PostgreSQL positive 32-bit integer primary keys."""
    return not isinstance(value, bool) and 1 <= value <= PG_INT32_MAX


def compute_interval_seconds(*, due_at: datetime, now: datetime) -> int:
    """Return the non-negative integer number of seconds from ``now`` until ``due_at``."""
    due_utc = _ensure_utc(due_at, field_name="due_at")
    now_utc = _ensure_utc(now, field_name="now")
    delta_seconds = (due_utc - now_utc).total_seconds()
    return max(0, round(delta_seconds))


def format_interval_ua(interval_seconds: int | float) -> str:
    """Format a non-negative review interval in seconds as a concise Ukrainian label."""
    total_seconds = max(0, round(interval_seconds))
    if total_seconds < SECONDS_PER_MINUTE:
        return "< 1 хв"

    if total_seconds < SECONDS_PER_HOUR:
        minutes = (total_seconds + SECONDS_PER_MINUTE // 2) // SECONDS_PER_MINUTE
        if minutes < 60:
            return f"{minutes} хв"
        return "1 год"

    if total_seconds < SECONDS_PER_DAY:
        hours = (total_seconds + SECONDS_PER_HOUR // 2) // SECONDS_PER_HOUR
        if hours < 24:
            return f"{hours} год"
        return "1 дн"

    if total_seconds < SECONDS_PER_MONTH:
        days = (total_seconds + SECONDS_PER_DAY // 2) // SECONDS_PER_DAY
        if days < 30:
            return f"{days} дн"
        return "1 міс"

    if total_seconds < SECONDS_PER_YEAR:
        months = (total_seconds + SECONDS_PER_MONTH // 2) // SECONDS_PER_MONTH
        if months < 12:
            return f"{months} міс"
        return "1 р"

    years = max(1, (total_seconds + SECONDS_PER_YEAR // 2) // SECONDS_PER_YEAR)
    return f"{years} р"


def _clone_detached_card(card: UserWordFSRS) -> UserWordFSRS:
    """Create a transient, session-detached copy of a ``UserWordFSRS`` row for dry-run previews."""
    return UserWordFSRS(
        user_id=card.user_id,
        word_id=card.word_id,
        state=card.state,
        stability=card.stability,
        difficulty=card.difficulty,
        due_at=_ensure_utc(card.due_at, field_name="due_at") if card.due_at is not None else None,
        reps=card.reps,
        lapses=card.lapses,
        last_review=(
            _ensure_utc(card.last_review, field_name="last_review")
            if card.last_review is not None
            else None
        ),
    )


def build_interval_previews(
    card: UserWordFSRS,
    *,
    now: datetime,
) -> list[CardIntervalPreview]:
    """Compute FSRS next-interval previews for ratings ``1..4`` without mutating ``card``."""
    now_utc = _ensure_utc(now, field_name="now")
    previews: list[CardIntervalPreview] = []
    for rating in CARD_RATINGS:
        detached_copy = _clone_detached_card(card)
        projected = review_card(
            detached_copy,
            rating,
            used_hint=False,
            now=now_utc,
        )
        interval_seconds = compute_interval_seconds(due_at=projected.due_at, now=now_utc)
        previews.append(
            CardIntervalPreview(
                rating=rating,
                interval_seconds=interval_seconds,
                label_ua=format_interval_ua(interval_seconds),
            ),
        )
    return previews


def _new_card_filter() -> Any:
    return or_(UserWordFSRS.reps == 0, UserWordFSRS.state == CARD_STATE_NEW)


def _due_card_filter(now_utc: datetime) -> Any:
    return and_(
        UserWordFSRS.reps > 0,
        UserWordFSRS.state != CARD_STATE_NEW,
        UserWordFSRS.due_at <= now_utc,
    )


def _upcoming_card_filter(now_utc: datetime) -> Any:
    return and_(
        UserWordFSRS.reps > 0,
        UserWordFSRS.state != CARD_STATE_NEW,
        UserWordFSRS.due_at > now_utc,
    )


def _normalized_part_of_speech() -> Any:
    return func.coalesce(
        func.lower(func.btrim(Word.part_of_speech, POS_WHITESPACE_CHARS)),
        "",
    )


def _category_case_expr() -> Any:
    normalized_pos = _normalized_part_of_speech()
    return case(
        (normalized_pos == "noun", "noun"),
        (normalized_pos == "verb", "verb"),
        (normalized_pos == "adjective", "adjective"),
        (normalized_pos == "phrase", None),
        else_="other",
    )


def _category_filter(category: CardCategory) -> Any:
    normalized_pos = _normalized_part_of_speech()
    if category == "noun":
        return normalized_pos == "noun"
    if category == "verb":
        return normalized_pos == "verb"
    if category == "adjective":
        return normalized_pos == "adjective"
    if category == "other":
        return normalized_pos.notin_(("noun", "verb", "adjective", "phrase"))
    raise ValueError(f"Unsupported card category: {category}")


async def _fetch_due_card(
    db: AsyncSession,
    user_id: int,
    now_utc: datetime,
    *,
    category: CardCategory | None = None,
    exclude_word_id: int | None,
) -> tuple[UserWordFSRS, Word] | None:
    filters: list[Any] = [UserWordFSRS.user_id == user_id, _due_card_filter(now_utc)]
    if category is not None:
        filters.append(_category_filter(category))
    if exclude_word_id is not None:
        filters.append(UserWordFSRS.word_id != exclude_word_id)

    stmt = (
        select(UserWordFSRS, Word)
        .join(Word, Word.id == UserWordFSRS.word_id)
        .where(*filters)
        .order_by(
            UserWordFSRS.lapses.desc(),
            UserWordFSRS.difficulty.desc(),
            UserWordFSRS.due_at.asc(),
            func.random(),
        )
        .limit(1)
    )
    row = (await db.execute(stmt)).first()
    return (row[0], row[1]) if row is not None else None


async def _fetch_new_card(
    db: AsyncSession,
    user_id: int,
    *,
    category: CardCategory | None = None,
    exclude_word_id: int | None,
) -> tuple[UserWordFSRS, Word] | None:
    filters: list[Any] = [UserWordFSRS.user_id == user_id, _new_card_filter()]
    if category is not None:
        filters.append(_category_filter(category))
    if exclude_word_id is not None:
        filters.append(UserWordFSRS.word_id != exclude_word_id)

    stmt = (
        select(UserWordFSRS, Word)
        .join(Word, Word.id == UserWordFSRS.word_id)
        .where(*filters)
        .order_by(func.random())
        .limit(1)
    )
    row = (await db.execute(stmt)).first()
    return (row[0], row[1]) if row is not None else None


async def _fetch_upcoming_card(
    db: AsyncSession,
    user_id: int,
    now_utc: datetime,
    *,
    category: CardCategory | None = None,
    exclude_word_id: int | None,
) -> tuple[UserWordFSRS, Word] | None:
    filters: list[Any] = [UserWordFSRS.user_id == user_id, _upcoming_card_filter(now_utc)]
    if category is not None:
        filters.append(_category_filter(category))
    if exclude_word_id is not None:
        filters.append(UserWordFSRS.word_id != exclude_word_id)

    stmt = (
        select(UserWordFSRS, Word)
        .join(Word, Word.id == UserWordFSRS.word_id)
        .where(*filters)
        .order_by(UserWordFSRS.due_at.asc(), UserWordFSRS.word_id.asc())
        .limit(1)
    )
    row = (await db.execute(stmt)).first()
    return (row[0], row[1]) if row is not None else None


def _build_card_item(card: UserWordFSRS, word: Word, *, now_utc: datetime) -> CardItem:
    return CardItem(
        word_id=word.id,
        word_de=word.word_de,
        translation_ua=word.translation_ua,
        translation_en=word.translation_en,
        part_of_speech=word.part_of_speech,
        partizip_ii=word.partizip_ii,
        cefr_level=word.cefr_level,
        example_de=word.example_de,
        grammar_note=word.grammar_note,
        state=card.state,
        stability=card.stability,
        difficulty=card.difficulty,
        due_at=_ensure_utc(card.due_at, field_name="due_at") if card.due_at is not None else None,
        reps=card.reps,
        lapses=card.lapses,
        last_review=(
            _ensure_utc(card.last_review, field_name="last_review")
            if card.last_review is not None
            else None
        ),
        interval_previews=build_interval_previews(card, now=now_utc),
    )


async def get_card_categories(
    db: AsyncSession,
    user_id: int,
    *,
    now: datetime,
) -> CardCategoriesResponse:
    """Return SQL-aggregated queue counts for the 4 part-of-speech flashcard categories."""
    now_utc = _ensure_utc(now, field_name="now")

    categorized_cards = (
        select(
            _category_case_expr().label("category"),
            UserWordFSRS.word_id.label("word_id"),
            case((_due_card_filter(now_utc), 1), else_=0).label("is_due"),
            case((_new_card_filter(), 1), else_=0).label("is_new"),
        )
        .join(Word, Word.id == UserWordFSRS.word_id)
        .where(UserWordFSRS.user_id == user_id)
        .subquery()
    )

    stmt = select(
        categorized_cards.c.category,
        func.count(categorized_cards.c.word_id).label("total_words"),
        func.coalesce(func.sum(categorized_cards.c.is_due), 0).label("due_count"),
        func.coalesce(func.sum(categorized_cards.c.is_new), 0).label("new_count"),
    ).group_by(categorized_cards.c.category)

    rows = (await db.execute(stmt)).all()

    counts_by_category: dict[str, tuple[int, int, int]] = {}
    overall_total_words = 0
    for row in rows:
        row_total = int(row.total_words)
        overall_total_words += row_total
        if row.category is not None:
            counts_by_category[str(row.category)] = (
                row_total,
                int(row.due_count),
                int(row.new_count),
            )

    categories: list[CardCategorySummary] = []
    for category_key, label_ua in CARD_CATEGORY_SPECS:
        cat_total, cat_due, cat_new = counts_by_category.get(category_key, (0, 0, 0))
        categories.append(
            CardCategorySummary(
                category=category_key,
                label_ua=label_ua,
                total_words=cat_total,
                due_count=cat_due,
                new_count=cat_new,
            ),
        )

    return CardCategoriesResponse(
        categories=categories,
        total_words=overall_total_words,
    )


async def get_next_card(
    db: AsyncSession,
    user_id: int,
    *,
    now: datetime,
    category: CardCategory | None = None,
    practice_ahead: bool = False,
    exclude_word_id: int | None = None,
) -> NextCardResponse:
    """Return the next Anki flashcard, user counts, and non-mutating FSRS interval previews."""
    now_utc = _ensure_utc(now, field_name="now")

    counts_filters: list[Any] = [UserWordFSRS.user_id == user_id]
    if category is not None:
        counts_filters.append(_category_filter(category))

    counts_stmt = (
        select(
            func.count(UserWordFSRS.word_id).label("total_words"),
            func.coalesce(func.sum(case((_due_card_filter(now_utc), 1), else_=0)), 0).label(
                "due_count",
            ),
            func.coalesce(func.sum(case((_new_card_filter(), 1), else_=0)), 0).label("new_count"),
        )
        .join(Word, Word.id == UserWordFSRS.word_id)
        .where(*counts_filters)
    )
    counts_row = (await db.execute(counts_stmt)).one()
    total_words = int(counts_row.total_words)
    due_count = int(counts_row.due_count)
    new_count = int(counts_row.new_count)

    if total_words == 0:
        return NextCardResponse(
            card=None,
            due_count=0,
            new_count=0,
            total_words=0,
            is_practice_ahead=False,
        )

    effective_exclude_id = (
        exclude_word_id
        if exclude_word_id is not None and is_valid_pg_int32_id(exclude_word_id)
        else None
    )

    selected: tuple[UserWordFSRS, Word] | None = None
    is_practice_ahead = False

    if due_count > 0 or new_count > 0:
        if due_count > 0:
            selected = await _fetch_due_card(
                db,
                user_id,
                now_utc,
                category=category,
                exclude_word_id=effective_exclude_id,
            )
        if selected is None and new_count > 0:
            selected = await _fetch_new_card(
                db,
                user_id,
                category=category,
                exclude_word_id=effective_exclude_id,
            )
        if selected is None and effective_exclude_id is not None:
            if due_count > 0:
                selected = await _fetch_due_card(
                    db,
                    user_id,
                    now_utc,
                    category=category,
                    exclude_word_id=None,
                )
            if selected is None and new_count > 0:
                selected = await _fetch_new_card(
                    db,
                    user_id,
                    category=category,
                    exclude_word_id=None,
                )
    elif practice_ahead:
        selected = await _fetch_upcoming_card(
            db,
            user_id,
            now_utc,
            category=category,
            exclude_word_id=effective_exclude_id,
        )
        if selected is None and effective_exclude_id is not None:
            selected = await _fetch_upcoming_card(
                db,
                user_id,
                now_utc,
                category=category,
                exclude_word_id=None,
            )
        is_practice_ahead = selected is not None

    if selected is None:
        return NextCardResponse(
            card=None,
            due_count=due_count,
            new_count=new_count,
            total_words=total_words,
            is_practice_ahead=False,
        )

    card_row, word_row = selected
    return NextCardResponse(
        card=_build_card_item(card_row, word_row, now_utc=now_utc),
        due_count=due_count,
        new_count=new_count,
        total_words=total_words,
        is_practice_ahead=is_practice_ahead,
    )


async def review_user_card(
    db: AsyncSession,
    user_id: int,
    word_id: int,
    rating: int,
    *,
    now: datetime,
    duration_ms: int | None = None,
) -> CardReviewResponse:
    """Apply an FSRS review rating (1–4) to a card owned by ``user_id`` and commit."""
    now_utc = _ensure_utc(now, field_name="now")
    if not is_valid_pg_int32_id(word_id):
        raise CardNotFoundError(f"Card word_id={word_id} is outside int32 range")

    results = await apply_word_ratings(
        db,
        user_id,
        [WordRatingInput(word_id=word_id, rating=rating)],
        used_hint=False,
        source="cards",
        duration_ms=duration_ms,
        now=now_utc,
    )
    if not results:
        raise CardNotFoundError(f"Card word_id={word_id} not found for user_id={user_id}")

    await db.commit()

    result = results[0]
    due_utc = _ensure_utc(result.due_at, field_name="due_at")
    last_review_utc = _ensure_utc(result.last_review, field_name="last_review")
    interval_seconds = compute_interval_seconds(due_at=due_utc, now=now_utc)

    return CardReviewResponse(
        word_id=result.word_id,
        rating=cast(CardRating, result.effective_rating),
        state=result.state,
        stability=result.stability,
        difficulty=result.difficulty,
        due_at=due_utc,
        reps=result.reps,
        lapses=result.lapses,
        last_review=last_review_utc,
        next_interval_label_ua=format_interval_ua(interval_seconds),
    )


__all__ = [
    "CARD_CATEGORY_SPECS",
    "CARD_RATINGS",
    "PG_INT32_MAX",
    "CardNotFoundError",
    "build_interval_previews",
    "compute_interval_seconds",
    "format_interval_ua",
    "get_card_categories",
    "get_next_card",
    "is_valid_pg_int32_id",
    "review_user_card",
]
