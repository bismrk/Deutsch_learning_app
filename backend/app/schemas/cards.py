"""Pydantic v2 request and response schemas for Anki flashcard review endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.schemas.exercises import MAX_FSRS_RATING, MIN_FSRS_RATING

CardRating = Literal[1, 2, 3, 4]
CardCategory = Literal["noun", "verb", "adjective", "other"]


class CardCategorySummary(BaseModel):
    """Queue summary counts for a single part-of-speech flashcard category."""

    category: CardCategory
    label_ua: str
    total_words: int = Field(ge=0)
    due_count: int = Field(ge=0)
    new_count: int = Field(ge=0)


class CardCategoriesResponse(BaseModel):
    """Response payload for ``GET /api/cards/categories``."""

    categories: list[CardCategorySummary]
    total_words: int = Field(ge=0)


class CardIntervalPreview(BaseModel):
    """Projected next-review interval for a single FSRS rating button (1–4)."""

    rating: CardRating
    interval_seconds: int = Field(ge=0)
    label_ua: str


class CardItem(BaseModel):
    """Anki flashcard payload combining vocabulary data, FSRS state, and interval previews."""

    word_id: int
    word_de: str
    translation_ua: str
    translation_en: str | None = None
    part_of_speech: str | None
    partizip_ii: str | None = None
    cefr_level: str | None = None
    example_de: str | None = None
    grammar_note: str | None = None
    state: int
    stability: float
    difficulty: float
    due_at: datetime | None
    reps: int
    lapses: int
    last_review: datetime | None
    interval_previews: list[CardIntervalPreview]


class NextCardResponse(BaseModel):
    """Response payload for ``GET /api/cards/next``."""

    card: CardItem | None
    due_count: int
    new_count: int
    total_words: int
    is_practice_ahead: bool


class CardReviewRequest(BaseModel):
    """Request payload for ``POST /api/cards/{word_id}/review``."""

    model_config = ConfigDict(extra="forbid")

    rating: StrictInt = Field(ge=MIN_FSRS_RATING, le=MAX_FSRS_RATING)
    duration_ms: StrictInt | None = Field(default=None, ge=0, le=3_600_000)


class CardReviewResponse(BaseModel):
    """Response payload for ``POST /api/cards/{word_id}/review``."""

    word_id: int
    rating: CardRating
    state: int
    stability: float
    difficulty: float
    due_at: datetime
    reps: int
    lapses: int
    last_review: datetime
    next_interval_label_ua: str


__all__ = [
    "CardCategoriesResponse",
    "CardCategory",
    "CardCategorySummary",
    "CardIntervalPreview",
    "CardItem",
    "CardRating",
    "CardReviewRequest",
    "CardReviewResponse",
    "NextCardResponse",
]
