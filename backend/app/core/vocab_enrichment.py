"""Batch LLM vocabulary enrichment for POS, articles, Partizip II, CEFR, examples, and EN."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.llm_service import LLMError, LLMInvalidResponseError, LLMService
from app.core.rate_limit import (
    DailyLLMLimitExceededError,
    check_and_increment_llm_quota,
    refund_llm_quota,
)
from app.core.sheets_sync import normalize_word_key
from app.db.base import dispose_engine, get_session_factory
from app.db.llm_usage import build_db_usage_recorder
from app.db.models import Deck, Word

logger = logging.getLogger(__name__)

DEFAULT_ENRICH_BATCH_SIZE = 30
AUTO_ENRICH_MAX_WORDS = 30
MAX_EXAMPLE_DE_LENGTH = 500
MAX_GRAMMAR_NOTE_LENGTH = 200
MAX_TRANSLATION_EN_LENGTH = 255
MAX_WORD_DE_LENGTH = 255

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
ALLOWED_NOUN_ARTICLES = frozenset({"der", "die", "das"})
ALLOWED_CEFR_LEVELS = frozenset({"A1", "A2", "B1", "B2", "C1", "C2"})

_WHITESPACE_CHARS = " \t\r\n"
_PARTIZIP_II_RE = re.compile(r"^(hat|ist)\s+(.+)$", re.IGNORECASE)
_LEADING_DEFINITE_ARTICLE_RE = re.compile(r"^(?:der|die|das)\s+\S", re.IGNORECASE)
_LEADING_INDEFINITE_ARTICLE_RE = re.compile(r"^eine?\s+\S", re.IGNORECASE)
_HAS_LETTER_RE = re.compile(r"[A-Za-zÄÖÜäöüß]")
_HAS_LATIN_LETTER_RE = re.compile(r"[A-Za-z]")
_PLACEHOLDER_VALUES = frozenset({"none", "null", "n/a", "na"})

_ENRICHMENT_SYSTEM_PROMPT = (
    "Ти — лінгвістичний асистент для українського тренажера німецької мови.\n"
    "Твоє завдання — за один пакетний запит для кожного переданого слова зі словника "
    "визначити та повернути 7 полів метаданих: частину мови (`part_of_speech`), означений "
    "артикль для іменників (`article`), форму Perfekt (`partizip_ii` лише для дієслів), "
    "рівень складності CEFR (`cefr_level`), природне речення-приклад німецькою мовою "
    "(`example_de`), опційну стислу примітку щодо граматичних нюансів (`grammar_note`) та "
    "стислий природний англійський переклад (`translation_en`).\n\n"
    "Обов'язкові правила:\n"
    "1. Поле `part_of_speech` має бути одним із 6 значень у нижньому регістрі: "
    "`verb`, `noun`, `adjective`, `adverb`, `phrase`, `other`.\n"
    "2. У списках користувачів німецькі дієслова часто написані з великої літери "
    "(наприклад, `Beginnen`, `Kommen`, `Geben`). Визначай частину мови за граматикою "
    "німецької мови та українським перекладом, а не лише за регістром першої літери.\n"
    '3. Поле `article` заповнюй ЛИШЕ для `part_of_speech == "noun"` строго одним зі значень '
    'у нижньому регістрі: `"der"`, `"die"` або `"das"` (для іменників, що вживаються лише у '
    'множині, наприклад `Eltern`, `Lebensmittel`, повертай `"die"`). Для всіх неіменників '
    '(`verb`, `adjective`, `adverb`, `phrase`, `other`) завжди повертай `"article": null`.\n'
    '4. Поле `partizip_ii` заповнюй ЛИШЕ для `part_of_speech == "verb"` строго у німецькому '
    "форматі Perfekt: `hat <Partizip II>` або `ist <Partizip II>` "
    "(наприклад: `hat gegeben`, `ist gekommen`, `hat begonnen`, `ist aufgestanden`, "
    "`hat sich gefreut`).\n"
    "5. Для всіх недієслів (`noun`, `adjective`, `adverb`, `phrase`, `other`) завжди "
    'повертай `"partizip_ii": null`.\n'
    "6. Поле `cefr_level` має бути рівно одним зі значень: `A1`, `A2`, `B1`, `B2`, `C1`, `C2`.\n"
    "7. Поле `example_de` — рівно одне природне речення німецькою мовою, у якому цільове "
    "слово (у потрібній граматичній формі) виділено подвійними зірочками `**...**`. "
    "Складність лексики та граматики речення має відповідати рівню слова `cefr_level`:\n"
    "   - `A1` → дуже просте A1-речення;\n"
    "   - `A2` → просте речення рівня A2;\n"
    "   - `B1` → природне речення рівня A2–B1;\n"
    "   - `B2` → природне речення рівня B1–B2;\n"
    "   - `C1` або `C2` → природне речення рівня B2–C1.\n"
    "8. Поле `grammar_note` — опційний стислий німецький граматичний нюанс (до 200 символів) "
    "насамперед для дієслів з особливим керуванням, сталими прийменниками чи зворотністю "
    "(наприклад: `Dativ (jdm. gratulieren zu + Dat.)`, `sich + Akk. (sich bewegen)`, "
    "`sich interessieren für + Akk.`, `auf + Akk. (auf jdn./etw. warten)`, "
    "`Dativ (jdm. helfen)`). Якщо особливого граматичного нюансу немає (зокрема для звичайних "
    "іменників, прикметників і регулярних дієслів зі звичайним Akkusativ), повертай "
    '`"grammar_note": null` (не використовуй заглушки на кшталт `"none"`, `"n/a"` чи `"-"`).\n'
    "9. Поле `translation_en` — стислий природний англійський переклад (до 255 символів) для "
    "кожного німецького слова, узгоджений із `word_de` та `translation_ua` (наприклад: "
    '`"Late shift"`, `"To celebrate"`, `"School diploma"`, `"High school / secondary diploma"`). '
    'Не використовуй заглушки на кшталт `"none"`, `"null"`, `"n/a"` чи `"-"`.\n'
    "10. У вхідних даних можуть бути вже заповнені поля (`part_of_speech`, `partizip_ii`, "
    "`cefr_level`, `example_de`, `grammar_note`, `translation_en`) — використовуй їх як "
    "контекст і зберігай узгодженість.\n"
    "11. Не змінюй `word_id` і повертай записи лише для переданих слів.\n"
    "12. Повертай виключно валідний JSON-об'єкт формату:\n"
    '{"items": ['
    '{"word_id": 1, "part_of_speech": "verb", "article": null, "partizip_ii": "hat gratuliert", '
    '"cefr_level": "A2", "example_de": "Ich **gratuliere** dir zum Geburtstag.", '
    '"grammar_note": "Dativ (jdm. gratulieren zu + Dat.)", '
    '"translation_en": "To congratulate"}, '
    '{"word_id": 2, "part_of_speech": "verb", "article": null, "partizip_ii": "ist gekommen", '
    '"cefr_level": "A1", "example_de": "Mein Freund ist pünktlich **gekommen**.", '
    '"grammar_note": null, "translation_en": "To come"}, '
    '{"word_id": 3, "part_of_speech": "noun", "article": "der", "partizip_ii": null, '
    '"cefr_level": "A2", "example_de": "Der **Zug** nach Berlin fährt gleich ab.", '
    '"grammar_note": null, "translation_en": "Train"}'
    "]}"
)


class WordEnrichmentLLMItem(BaseModel):
    """Single vocabulary classification and metadata enrichment item returned by the LLM."""

    model_config = ConfigDict(extra="forbid")

    word_id: StrictInt = Field(gt=0)
    part_of_speech: StrictStr = Field(min_length=1)
    article: StrictStr | None = None
    partizip_ii: StrictStr | None = None
    cefr_level: StrictStr | None = None
    example_de: StrictStr | None = None
    grammar_note: StrictStr | None = None
    translation_en: StrictStr | None = None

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


def normalize_noun_article(value: str | None) -> str | None:
    """Normalize a German definite article into ``der``/``die``/``das`` or return ``None``."""
    if value is None:
        return None
    cleaned = value.strip().lower()
    if cleaned in ALLOWED_NOUN_ARTICLES:
        return cleaned
    return None


def has_leading_definite_article(word_de: str) -> bool:
    """Return ``True`` iff ``word_de`` starts with ``der``/``die``/``das`` + whitespace + word."""
    cleaned = word_de.strip()
    if not cleaned:
        return False
    return _LEADING_DEFINITE_ARTICLE_RE.match(cleaned) is not None


def format_noun_with_article(word_de: str, article: str | None) -> str | None:
    """Safely format a bare German noun as ``<article> <Noun>`` preserving interior casing.

    Returns ``None`` if ``article`` is invalid, ``word_de`` is blank, already has a leading
    definite (``der``/``die``/``das``) or indefinite (``ein``/``eine``) article, or if the
    formatted result exceeds ``MAX_WORD_DE_LENGTH`` (255 characters).
    """
    normalized_article = normalize_noun_article(article)
    if normalized_article is None:
        return None
    cleaned_word = word_de.strip()
    if not cleaned_word:
        return None
    if has_leading_definite_article(cleaned_word):
        return None
    if _LEADING_INDEFINITE_ARTICLE_RE.match(cleaned_word) is not None:
        return None
    capitalized_noun = cleaned_word[0].upper() + cleaned_word[1:]
    formatted = f"{normalized_article} {capitalized_noun}"
    if len(formatted) > MAX_WORD_DE_LENGTH:
        return None
    return formatted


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


def normalize_cefr_level(raw_value: str | None) -> str | None:
    """Normalize a raw CEFR level string to ``A1``–``C2`` or ``None`` if invalid."""
    if raw_value is None:
        return None
    cleaned = raw_value.strip().upper()
    if cleaned in ALLOWED_CEFR_LEVELS:
        return cleaned
    return None


def sanitize_example_de(raw_value: str | None) -> str | None:
    """Collapse whitespace in a German example sentence and reject empty/non-Latin/overlong text."""
    if raw_value is None:
        return None
    collapsed = " ".join(raw_value.split())
    if not collapsed:
        return None
    if len(collapsed) > MAX_EXAMPLE_DE_LENGTH:
        return None
    if not _HAS_LETTER_RE.search(collapsed):
        return None
    return collapsed


def sanitize_grammar_note(raw_value: str | None) -> str | None:
    """Normalize a grammar note and reject empty, placeholder, non-Latin, or overlong text."""
    if raw_value is None:
        return None
    collapsed = " ".join(raw_value.split())
    if not collapsed:
        return None
    if collapsed.lower() in _PLACEHOLDER_VALUES:
        return None
    if len(collapsed) > MAX_GRAMMAR_NOTE_LENGTH:
        return None
    if not _HAS_LETTER_RE.search(collapsed):
        return None
    return collapsed


def sanitize_translation_en(raw_value: str | None) -> str | None:
    """Normalize an English translation; reject blank, placeholder, non-Latin, or overlong text."""
    if raw_value is None:
        return None
    collapsed = " ".join(raw_value.split())
    if not collapsed:
        return None
    if collapsed.lower() in _PLACEHOLDER_VALUES:
        return None
    if len(collapsed) > MAX_TRANSLATION_EN_LENGTH:
        return None
    if not _HAS_LATIN_LETTER_RE.search(collapsed):
        return None
    return collapsed


def _has_non_empty_value(value: str | None) -> bool:
    return value is not None and bool(value.strip())


def build_enrichment_prompts(words: Sequence[Word]) -> tuple[str, str]:
    """Build deterministic ``(system_prompt, user_prompt)`` for a batch of ``Word`` rows."""
    payload = [
        {
            "word_id": word.id,
            "word_de": word.word_de,
            "translation_ua": word.translation_ua,
            "translation_en": word.translation_en,
            "part_of_speech": word.part_of_speech,
            "partizip_ii": word.partizip_ii,
            "cefr_level": word.cefr_level,
            "example_de": word.example_de,
            "grammar_note": word.grammar_note,
        }
        for word in words
    ]
    user_prompt = (
        "Доповни метадані наведених слів: визнач `part_of_speech`, означений артикль "
        "`article` (`der`/`die`/`das` лише для іменників, інакше `null`), `partizip_ii` "
        "(лише для дієслів), `cefr_level` (`A1`–`C2`), `example_de` із виділенням "
        "цільового слова у `**...**`, опційне `grammar_note` (лише за наявності "
        "особливого граматичного нюансу, інакше `null`) та стислий англійський "
        "переклад `translation_en`.\n"
        f"{json.dumps({'words': payload}, ensure_ascii=False)}"
    )
    return _ENRICHMENT_SYSTEM_PROMPT, user_prompt


def _is_blank_column(column: Any) -> Any:
    return or_(
        column.is_(None),
        func.btrim(column, _WHITESPACE_CHARS) == "",
    )


def _needs_enrichment_filter() -> Any:
    """SQL predicate matching words lacking POS, CEFR, example_de, translation_en, or Partizip."""
    return or_(
        _is_blank_column(Word.part_of_speech),
        _is_blank_column(Word.cefr_level),
        _is_blank_column(Word.example_de),
        _is_blank_column(Word.translation_en),
        and_(
            func.lower(func.btrim(Word.part_of_speech, _WHITESPACE_CHARS)) == "verb",
            _is_blank_column(Word.partizip_ii),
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
        select(Word.id).join(Deck, Word.deck_id == Deck.id).where(*filters).order_by(Word.id.asc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)

    return list((await db.execute(stmt)).scalars().all())


async def _load_user_words_by_ids(
    db: AsyncSession,
    *,
    user_id: int,
    word_ids: Sequence[int],
    populate_existing: bool = False,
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
    if populate_existing:
        stmt = stmt.execution_options(populate_existing=True)
    return list((await db.execute(stmt)).scalars().all())


def _collect_article_rename_deck_ids(
    batch_words: Sequence[Word],
    response: WordEnrichmentBatchResponse,
) -> set[int]:
    """Return deck IDs that contain at least one eligible noun-article rename candidate."""
    batch_by_id = {word.id: word for word in batch_words}
    seen_ids: set[int] = set()
    deck_ids: set[int] = set()

    for item in response.items:
        if item.word_id not in batch_by_id or item.word_id in seen_ids:
            continue
        seen_ids.add(item.word_id)
        word = batch_by_id[item.word_id]
        effective_pos = (
            normalize_part_of_speech(word.part_of_speech)
            if _has_non_empty_value(word.part_of_speech)
            else normalize_part_of_speech(item.part_of_speech)
        )
        if (
            effective_pos == "noun"
            and format_noun_with_article(word.word_de, item.article) is not None
        ):
            deck_ids.add(word.deck_id)

    return deck_ids


async def _load_existing_word_keys_by_deck(
    db: AsyncSession,
    *,
    deck_ids: set[int],
) -> dict[int, dict[str, set[int]]]:
    """Load canonical normalized ``word_de`` keys mapped to owning ``Word.id``s per deck."""
    if not deck_ids:
        return {}
    stmt = select(Word.deck_id, Word.id, Word.word_de).where(Word.deck_id.in_(deck_ids))
    rows = (await db.execute(stmt)).all()
    keys_by_deck: dict[int, dict[str, set[int]]] = {}
    for deck_id, word_id, word_de in rows:
        deck_map = keys_by_deck.setdefault(deck_id, {})
        deck_map.setdefault(normalize_word_key(word_de), set()).add(word_id)
    return keys_by_deck


def _apply_batch_enrichment(
    batch_words: Sequence[Word],
    response: WordEnrichmentBatchResponse,
    *,
    existing_keys_by_deck: Mapping[int, Mapping[str, set[int]]] | None = None,
) -> tuple[int, int]:
    """Sanitize LLM batch output and fill missing metadata + safe noun articles."""
    batch_by_id = {word.id: word for word in batch_words}
    occupied_keys_by_deck: dict[int, dict[str, set[int]]] = {}
    if existing_keys_by_deck:
        for deck_id, key_map in existing_keys_by_deck.items():
            occupied_keys_by_deck[deck_id] = {
                norm_key: set(owner_ids) for norm_key, owner_ids in key_map.items()
            }
    for word in batch_words:
        deck_map = occupied_keys_by_deck.setdefault(word.deck_id, {})
        deck_map.setdefault(normalize_word_key(word.word_de), set()).add(word.id)

    seen_ids: set[int] = set()
    processed = 0
    verbs_updated = 0

    for item in response.items:
        if item.word_id not in batch_by_id or item.word_id in seen_ids:
            continue
        seen_ids.add(item.word_id)

        word = batch_by_id[item.word_id]

        if _has_non_empty_value(word.part_of_speech):
            effective_pos = normalize_part_of_speech(word.part_of_speech)
        else:
            effective_pos = normalize_part_of_speech(item.part_of_speech)
            if effective_pos is not None:
                word.part_of_speech = effective_pos

        if effective_pos == "noun":
            formatted_word_de = format_noun_with_article(word.word_de, item.article)
            if formatted_word_de is not None:
                candidate_key = normalize_word_key(formatted_word_de)
                deck_occupied = occupied_keys_by_deck.setdefault(word.deck_id, {})
                existing_owner_ids = deck_occupied.get(candidate_key)
                has_collision = bool(
                    existing_owner_ids and any(oid != word.id for oid in existing_owner_ids),
                )
                if has_collision:
                    logger.debug(
                        "Skipping noun article rename for word_id=%s in deck_id=%s due to key "
                        "collision.",
                        word.id,
                        word.deck_id,
                    )
                else:
                    word.word_de = formatted_word_de
                    deck_occupied.setdefault(candidate_key, set()).add(word.id)

        if not _has_non_empty_value(word.partizip_ii):
            sanitized_partizip = sanitize_partizip_ii(
                item.partizip_ii,
                part_of_speech=effective_pos,
            )
            if sanitized_partizip is not None:
                word.partizip_ii = sanitized_partizip
                verbs_updated += 1

        if not _has_non_empty_value(word.cefr_level):
            normalized_cefr = normalize_cefr_level(item.cefr_level)
            if normalized_cefr is not None:
                word.cefr_level = normalized_cefr

        if not _has_non_empty_value(word.example_de):
            sanitized_example = sanitize_example_de(item.example_de)
            if sanitized_example is not None:
                word.example_de = sanitized_example

        if not _has_non_empty_value(word.grammar_note):
            sanitized_grammar_note = sanitize_grammar_note(item.grammar_note)
            if sanitized_grammar_note is not None:
                word.grammar_note = sanitized_grammar_note
            elif word.grammar_note is not None:
                word.grammar_note = None

        if not _has_non_empty_value(word.translation_en):
            sanitized_translation_en = sanitize_translation_en(item.translation_en)
            if sanitized_translation_en is not None:
                word.translation_en = sanitized_translation_en
            elif word.translation_en is not None:
                word.translation_en = None

        processed += 1

    return processed, verbs_updated


async def _refund_enrichment_quota(
    db: AsyncSession,
    *,
    user_id: int,
    now: datetime | None,
) -> None:
    """Refund 1 reserved LLM quota call after a non-parse enrichment failure."""
    try:
        if db.in_transaction():
            await db.rollback()
        await refund_llm_quota(db, user_id, count=1, today=now)
        await db.commit()
    except Exception:
        if db.in_transaction():
            await db.rollback()
        logger.warning(
            "Failed to refund LLM quota for vocabulary enrichment user %s",
            user_id,
            exc_info=True,
        )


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
    """Enrich words missing POS, Partizip II (verbs), CEFR, example, or English in batches.

    Strict invariants:
    - Operates exclusively on decks owned by ``user_id`` (``Deck.owner_id == user_id``).
    - Makes zero LLM calls when no candidate words need enrichment.
    - Commits after each successful batch so partial progress survives mid-run LLM/quota errors.
    - Safely prepends ``der``/``die``/``das`` to ``word_de`` only for bare nouns when valid and
      collision-free within the same ``deck_id``; never alters ``translation_ua``, non-nouns,
      nouns with existing leading articles, or already non-empty metadata fields, and ignores
      foreign/unknown or duplicate ``word_id``s.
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
            0 if word_ids is None else await count_words_needing_enrichment(db, user_id=user_id)
        )
        return EnrichmentResult(processed=0, verbs_updated=0, remaining=remaining)

    total_processed = 0
    total_verbs_updated = 0

    for start in range(0, len(candidate_ids), batch_size):
        chunk_ids = candidate_ids[start : start + batch_size]

        # Phase 1: short batch load + prompt prep + atomic 1-call quota reservation + commit.
        batch_words = await _load_user_words_by_ids(
            db,
            user_id=user_id,
            word_ids=chunk_ids,
            populate_existing=True,
        )
        if not batch_words:
            continue

        system_prompt, user_prompt = build_enrichment_prompts(batch_words)
        if enforce_quota:
            try:
                await check_and_increment_llm_quota(
                    db,
                    user_id,
                    count=1,
                    settings=settings,
                    today=now,
                )
            except DailyLLMLimitExceededError:
                await db.rollback()
                raise

        await db.commit()

        # Phase 2: external LLM call strictly outside any open DB transaction.
        try:
            batch_response = await llm_service.generate_structured(
                response_model=WordEnrichmentBatchResponse,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=0.0,
                call_type="vocab_enrich",
                user_id=user_id,
            )
        except LLMInvalidResponseError:
            raise
        except LLMError:
            if enforce_quota:
                await _refund_enrichment_quota(db, user_id=user_id, now=now)
            raise
        except Exception:
            if enforce_quota:
                await _refund_enrichment_quota(db, user_id=user_id, now=now)
            raise

        # Phase 3: short write transaction with fresh reload and article collision checks.
        try:
            fresh_batch_words = await _load_user_words_by_ids(
                db,
                user_id=user_id,
                word_ids=chunk_ids,
                populate_existing=True,
            )
            if fresh_batch_words:
                rename_deck_ids = _collect_article_rename_deck_ids(
                    fresh_batch_words,
                    batch_response,
                )
                existing_keys_by_deck = await _load_existing_word_keys_by_deck(
                    db,
                    deck_ids=rename_deck_ids,
                )
                batch_processed, batch_verbs = _apply_batch_enrichment(
                    fresh_batch_words,
                    batch_response,
                    existing_keys_by_deck=existing_keys_by_deck,
                )
            else:
                batch_processed, batch_verbs = 0, 0

            await db.commit()
            total_processed += batch_processed
            total_verbs_updated += batch_verbs
        except Exception:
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
        description=(
            "Batch LLM backfill of part_of_speech, Partizip II, CEFR level, "
            "and German example sentences for a user's vocabulary."
        ),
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
    usage_recorder = build_db_usage_recorder(session_factory)
    try:
        async with (
            LLMService(settings=settings, usage_recorder=usage_recorder) as llm_service,
            session_factory() as db,
        ):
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
    "ALLOWED_CEFR_LEVELS",
    "ALLOWED_NOUN_ARTICLES",
    "ALLOWED_PARTS_OF_SPEECH",
    "AUTO_ENRICH_MAX_WORDS",
    "DEFAULT_ENRICH_BATCH_SIZE",
    "MAX_EXAMPLE_DE_LENGTH",
    "MAX_GRAMMAR_NOTE_LENGTH",
    "MAX_TRANSLATION_EN_LENGTH",
    "MAX_WORD_DE_LENGTH",
    "EnrichmentResult",
    "WordEnrichmentBatchResponse",
    "WordEnrichmentLLMItem",
    "build_enrichment_prompts",
    "count_words_needing_enrichment",
    "enrich_user_vocabulary",
    "format_noun_with_article",
    "has_leading_definite_article",
    "main",
    "normalize_cefr_level",
    "normalize_noun_article",
    "normalize_part_of_speech",
    "sanitize_example_de",
    "sanitize_grammar_note",
    "sanitize_partizip_ii",
    "sanitize_translation_en",
    "select_word_ids_for_enrichment",
]


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
