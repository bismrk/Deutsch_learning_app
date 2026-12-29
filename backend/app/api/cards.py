"""FastAPI endpoints for Anki flashcard review with non-mutating FSRS interval previews."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id, get_utc_now
from app.core.cards_service import (
    CardNotFoundError,
    get_card_categories,
    get_next_card,
    review_user_card,
)
from app.db.base import get_db
from app.db.users import ensure_user_initialized
from app.schemas.cards import (
    CardCategoriesResponse,
    CardCategory,
    CardReviewRequest,
    CardReviewResponse,
    NextCardResponse,
)

router = APIRouter(prefix="/cards", tags=["cards"])


@router.get("/categories", response_model=CardCategoriesResponse)
async def fetch_card_categories(
    user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[AsyncSession, Depends(get_db)],
    now: Annotated[datetime, Depends(get_utc_now)],
) -> CardCategoriesResponse:
    """Return per-category Anki flashcard queue counts for the 4 part-of-speech buckets."""
    _, changed = await ensure_user_initialized(db, user_id)
    if changed:
        await db.commit()

    return await get_card_categories(db, user_id, now=now)


@router.get("/next", response_model=NextCardResponse)
async def fetch_next_card(
    user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[AsyncSession, Depends(get_db)],
    now: Annotated[datetime, Depends(get_utc_now)],
    category: Annotated[CardCategory | None, Query()] = None,
    practice_ahead: Annotated[bool, Query()] = False,
    exclude_word_id: Annotated[int | None, Query()] = None,
) -> NextCardResponse:
    """Return the next due/new (or practice-ahead) Anki flashcard with FSRS interval previews."""
    _, changed = await ensure_user_initialized(db, user_id)
    if changed:
        await db.commit()

    return await get_next_card(
        db,
        user_id,
        now=now,
        category=category,
        practice_ahead=practice_ahead,
        exclude_word_id=exclude_word_id,
    )


@router.post("/{word_id}/review", response_model=CardReviewResponse)
async def submit_card_review(
    word_id: Annotated[int, Path()],
    payload: CardReviewRequest,
    user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[AsyncSession, Depends(get_db)],
    now: Annotated[datetime, Depends(get_utc_now)],
) -> CardReviewResponse:
    """Submit an FSRS self-rating (1–4) for a flashcard owned by the current user."""
    try:
        return await review_user_card(
            db,
            user_id,
            word_id,
            payload.rating,
            now=now,
            duration_ms=payload.duration_ms,
        )
    except CardNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Картку не знайдено.",
        ) from exc


__all__ = ["router"]
