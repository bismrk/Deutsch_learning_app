"""Batch LLM vocabulary enrichment service for part_of_speech and German Partizip II."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.llm_service import LLMError, LLMService
from app.core.rate_limit import DailyLLMLimitExceededError, check_and_increment_llm_quota
from app.db.base import dispose_engine, get_session_factory
from app.db.models import Deck, Word

logger = logging.getLogger(__name__)

DEFAULT_ENRICH_BATCH_SIZE = 30
AUTO_ENRICH_MAX_WORDS = 30

ALLOWED_PARTS_OF_SPEECH = frozenset(
    {
        "verb",
        "noun",
        "adjective",
        "adverb",
        "phrase",
        "other",
    },
)

_PARTIZIP_II_RE = re.compile(r"^(hat|ist)\s+(.+)$", re.IGNORECASE)
_HAS_LETTER_RE = re.compile(r"[A-Za-zÄÖÜäöüß]")

_ENRICHMENT_SYSTEM_PROMPT = (
    "Ти — лінгвістичний асистент для українського тренажера німецької мови.\n"
    "Твоє завдання — для кожного переданого слова зі словника визначити частину мови "
    "(`part_of_speech`) та, лише для дієслів, форму Perfekt (`partizip_ii`).\n\n"
    "Обов'язкові правила:\n"
    "1. Поле `part_of_speech` має бути одним із 6 значень у нижньому регістрі: "
    "`verb`, `noun`, `adjective`, `adverb`, `phrase`, `other`.\n"
    "2. У списках користувачів німецькі дієслова часто написані з великої літери "
    "(наприклад, `Beginnen`, `Kommen`, `Geben`). Визначай частину мови за граматикою "
    "німецької мови та українським перекладом, а не лише за регістром першої літери.\n"
    "3. Поле `partizip_ii` заповнюй ЛИШЕ для `part_of_speech == \"verb\"` строго у німецькому "
    "форматі Perfekt: `hat <Partizip II>` або `ist <Partizip II>` "
    "(наприклад: `hat gegeben`, `ist gekommen`, `hat begonnen`, `ist aufgestanden`, "
    "`hat sich gefreut`).\n"
    "4. Для всіх недієслів (`noun`, `adjective`, `adverb`, `phrase`, `other`) завжди "
    "повертай `\"partizip_ii\": null`.\n"
    "5. Не змінюй `word_id` і повертай записи лише для переданих слів.\n"
    "6. Повертай виключно валідний JSON об'єкт формату:\n"
    '{"items": [{"word_id": 1, "part_of_speech": "verb", "partizip_ii": "hat begonnen"}, '
    '{"word_id": 2, "part_of_speech": "verb", "partizip_ii": "ist gekommen"}, '
    '{"word_id": 3, "part_of_speech": "noun", "partizip_ii": null}]}'
)


class WordEnrichmentLLMItem(BaseModel):
    """Single vocabulary classification item returned by the LLM."""

    model_config = ConfigDict(extra="forbid")

    word_id: StrictInt = Field(gt=0)
    part_of_speech: StrictStr = Field(min_length=1)
    partizip_ii: StrictStr | None = None

    @field_validator("part_of_speech", mode="after")
    @classmethod
    def _strip_part_of_speech(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("part_of_speech must not be empty.")
        return cleaned


class WordEnrichmentBatchResponse(BaseModel):
    """Strict structured JSON payload returned by the LLM for one enrichment batch."""

    model_config = ConfigDict(extra="forbid")

    items: list[WordEnrichmentLLMItem]


@dataclass(frozen=True, slots=True)
class EnrichmentResult:
    """Summary of a vocabulary enrichment run."""

    processed: int
    verbs_updated: int
    remaining: int


def normalize_part_of_speech(raw_value: str | None) -> str | None:
    """Normalize LLM ``part_of_speech`` into the allowed lowercase taxonomy."""
    if raw_value is None:
        return None
    cleaned = raw_value.strip().lower()
    if not cleaned:
        return None
    if cleaned in ALLOWED_PARTS_OF_SPEECH:
        return cleaned
    return "other"


def sanitize_partizip_ii(
    raw_value: str | None,
    *,
    part_of_speech: str | None,
) -> str | None:
    """Validate and normalize German Perfekt ``partizip_ii`` (``hat ...`` / ``ist ...``).

    Forces ``None`` whenever ``part_of_speech != "verb"``, the value is blank, or it does not
    start with ``hat``/``ist`` followed by a valid participle form containing letters.
    """
    if part_of_speech != "verb" or raw_value is None:
        return None
    collapsed = " ".join(raw_value.split())
    if not collapsed:
        return None
    match = _PARTIZIP_II_RE.fullmatch(collapsed)
    if match is None:
        return None
    auxiliary = match.group(1).lower()
    form = match.group(2).strip()
    if not form or not _HAS_LETTER_RE.search(form):
        return None
    return f"{auxiliary} {form}"


def build_enrichment_prompts(words: Sequence[Word]) -> tuple[str, str]:
    """Build deterministic ``(system_prompt, user_prompt)`` for a batch of ``Word`` rows."""
    payload = [
        {
            "word_id": word.id,
            "word_de": word.word_de,
            "translation_ua": word.translation_ua,
            "part_of_speech": word.part_of_speech,
        }
        for word in words
    ]
    user_prompt = (
        "Класифікуй наведені слова та заповни `partizip_ii` лише для дієслів.\n"
        f"{json.dumps({'words': payload}, ensure_ascii=False)}"
    )
    return _ENRICHMENT_SYSTEM_PROMPT, user_prompt


def _needs_enrichment_filter() -> Any:
    """SQL predicate matching words lacking POS or verbs lacking Partizip II."""
    return or_(
        Word.part_of_speech.is_(None),
        and_(
            func.lower(func.trim(Word.part_of_speech)) == "verb",
            Word.partizip_ii.is_(None),
        ),
    )


async def count_words_needing_enrichment(db: AsyncSession, *, user_id: int) -> int:
    """Count words in personal decks of ``user_id`` that still require enrichment."""
    stmt = (
        select(func.count(Word.id))
        .join(Deck, Word.deck_id == Deck.id)
        .where(
            Deck.owner_id == user_id,
            _needs_enrichment_filter(),
        )
    )
    return int((await db.execute(stmt)).scalar_one())


async def select_word_ids_for_enrichment(
    db: AsyncSession,
    *,
    user_id: int,
    limit: int | None = None,
    word_ids: Sequence[int] | None = None,
) -> list[int]:
    """Select deterministic ``Word.id`` values needing enrichment within ``user_id``'s own decks."""
    if word_ids is not None and not word_ids:
        return []

    filters: list[Any] = [
        Deck.owner_id == user_id,
        _needs_enrichment_filter(),
    ]
    if word_ids is not None:
        filters.append(Word.id.in_(list(word_ids)))

    stmt = (
        select(Word.id)
        .join(Deck, Word.deck_id == Deck.id)
        .where(*filters)
        .order_by(Word.id.asc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)

    return list((await db.execute(stmt)).scalars().all())


async def _load_user_words_by_ids(
    db: AsyncSession,
    *,
    user_id: int,
    word_ids: Sequence[int],
) -> list[Word]:
    if not word_ids:
        return []
    stmt = (
        select(Word)
        .join(Deck, Word.deck_id == Deck.id)
        .where(
            Deck.owner_id == user_id,
            Word.id.in_(list(word_ids)),
        )
        .order_by(Word.id.asc())
    )
    return list((await db.execute(stmt)).scalars().all())


def _apply_batch_enrichment(
    batch_words: Sequence[Word],
    response: WordEnrichmentBatchResponse,
) -> tuple[int, int]:
    """Sanitize LLM batch output and mutate only ``part_of_speech`` and ``partizip_ii``."""
    batch_by_id = {word.id: word for word in batch_words}
    seen_ids: set[int] = set()
    processed = 0
    verbs_updated = 0

    for item in response.items:
        if item.word_id not in batch_by_id or item.word_id in seen_ids:
            continue
        seen_ids.add(item.word_id)

        normalized_pos = normalize_part_of_speech(item.part_of_speech)
        if normalized_pos is None:
            continue
        sanitized_partizip = sanitize_partizip_ii(
            item.partizip_ii,
            part_of_speech=normalized_pos,
        )

        word = batch_by_id[item.word_id]
        word.part_of_speech = normalized_pos
        word.partizip_ii = sanitized_partizip
        processed += 1
        if normalized_pos == "verb" and sanitized_partizip is not None:
            verbs_updated += 1

    return processed, verbs_updated


async def enrich_user_vocabulary(
    db: AsyncSession,
    llm_service: LLMService,
    *,
    user_id: int,
    limit: int | None = None,
    batch_size: int = DEFAULT_ENRICH_BATCH_SIZE,
    word_ids: Sequence[int] | None = None,
    enforce_quota: bool = False,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> EnrichmentResult:
    """Enrich uncategorized words and verbs lacking ``partizip_ii`` in per-batch commits.

    Strict invariants:
    - Operates exclusively on decks owned by ``user_id`` (``Deck.owner_id == user_id``).
    - Makes zero LLM calls when no candidate words need enrichment.
    - Commits after each successful batch so partial progress survives mid-run LLM/quota errors.
    - Never alters ``word_de`` or ``translation_ua`` and ignores foreign/unknown ``word_id``s.
    """
    if isinstance(batch_size, bool) or batch_size < 1:
        raise ValueError("batch_size must be a positive integer.")
    if limit is not None and (isinstance(limit, bool) or limit < 1):
        raise ValueError("limit must be a positive integer or None.")

    candidate_ids = await select_word_ids_for_enrichment(
        db,
        user_id=user_id,
        limit=limit,
        word_ids=word_ids,
    )
    if not candidate_ids:
        remaining = (
            0
            if word_ids is None
            else await count_words_needing_enrichment(db, user_id=user_id)
        )
        return EnrichmentResult(processed=0, verbs_updated=0, remaining=remaining)

    total_processed = 0
    total_verbs_updated = 0

    for start in range(0, len(candidate_ids), batch_size):
        chunk_ids = candidate_ids[start : start + batch_size]
        batch_words = await _load_user_words_by_ids(
            db,
            user_id=user_id,
            word_ids=chunk_ids,
        )
        if not batch_words:
            continue

        try:
            if enforce_quota:
                await check_and_increment_llm_quota(
                    db,
                    user_id,
                    settings=settings,
                    today=now,
                )

            system_prompt, user_prompt = build_enrichment_prompts(batch_words)
            batch_response = await llm_service.generate_structured(
                response_model=WordEnrichmentBatchResponse,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=0.0,
            )

            batch_processed, batch_verbs = _apply_batch_enrichment(batch_words, batch_response)
            await db.commit()
            total_processed += batch_processed
            total_verbs_updated += batch_verbs
        except (DailyLLMLimitExceededError, LLMError, Exception):
            await db.rollback()
            raise

    remaining = await count_words_needing_enrichment(db, user_id=user_id)
    return EnrichmentResult(
        processed=total_processed,
        verbs_updated=total_verbs_updated,
        remaining=remaining,
    )


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.core.vocab_enrichment",
        description="Batch LLM backfill of part_of_speech and Partizip II for a user's vocabulary.",
    )
    parser.add_argument(
        "--user-id",
        type=int,
        required=True,
        help="Telegram user ID whose personal decks will be enriched.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional maximum number of words to process (default: all eligible words).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_ENRICH_BATCH_SIZE,
        help=f"Words per LLM batch call (default: {DEFAULT_ENRICH_BATCH_SIZE}).",
    )
    return parser


async def _run_cli(
    *,
    user_id: int,
    limit: int | None,
    batch_size: int,
) -> EnrichmentResult:
    settings = get_settings()
    session_factory = get_session_factory()
    try:
        async with LLMService(settings=settings) as llm_service, session_factory() as db:
            return await enrich_user_vocabulary(
                db,
                llm_service,
                user_id=user_id,
                limit=limit,
                batch_size=batch_size,
                enforce_quota=False,
                settings=settings,
            )
    finally:
        await dispose_engine()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for offline/operator vocabulary backfill without HTTP timeout."""
    parser = _build_cli_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.user_id <= 0:
        parser.error("--user-id must be a positive integer.")
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive integer.")
    if args.batch_size <= 0:
        parser.error("--batch-size must be a positive integer.")

    result = asyncio.run(
        _run_cli(
            user_id=args.user_id,
            limit=args.limit,
            batch_size=args.batch_size,
        ),
    )
    print(
        json.dumps(
            {
                "user_id": args.user_id,
                "processed": result.processed,
                "verbs_updated": result.verbs_updated,
                "remaining": result.remaining,
            },
            ensure_ascii=False,
        ),
    )
    return 0


__all__ = [
    "ALLOWED_PARTS_OF_SPEECH",
    "AUTO_ENRICH_MAX_WORDS",
    "DEFAULT_ENRICH_BATCH_SIZE",
    "EnrichmentResult",
    "WordEnrichmentBatchResponse",
    "WordEnrichmentLLMItem",
    "build_enrichment_prompts",
    "count_words_needing_enrichment",
    "enrich_user_vocabulary",
    "main",
    "normalize_part_of_speech",
    "sanitize_partizip_ii",
    "select_word_ids_for_enrichment",
]


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
