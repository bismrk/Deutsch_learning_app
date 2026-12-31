"""Independent short-lived DB session recorder for LLM usage telemetry."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.llm_service import (
    ALLOWED_LLM_CALL_TYPES,
    DEFAULT_LLM_CALL_TYPE,
    MAX_USAGE_MODEL_NAME_LENGTH,
    LLMUsageRecord,
    LLMUsageRecorder,
)
from app.db.base import get_session_factory
from app.db.models import LLMUsageLog

logger = logging.getLogger(__name__)

UsageSessionFactory = (
    async_sessionmaker[AsyncSession] | Callable[[], AbstractAsyncContextManager[AsyncSession]]
)


def _sanitize_non_negative_int(value: int | None) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return int(value)


async def record_llm_usage(
    record: LLMUsageRecord,
    *,
    session_factory: UsageSessionFactory | None = None,
) -> None:
    """Persist one ``LLMUsageRecord`` into ``llm_usage_log`` via an independent short session.

    Always opens a dedicated short-lived ``AsyncSession`` outside any caller transaction
    (preserving the lock-free 3-phase DB invariant). Configuration, connectivity, or
    foreign-key errors (such as unset ``DATABASE_URL`` or unknown ``user_id``) are safely
    logged and absorbed so telemetry never fails the primary LLM call.
    """
    try:
        resolved_factory = session_factory if session_factory is not None else get_session_factory()
    except Exception as exc:
        logger.warning(
            "Skipping llm_usage_log persistence (session factory unavailable): %s",
            type(exc).__name__,
        )
        return

    call_type = (
        record.call_type if record.call_type in ALLOWED_LLM_CALL_TYPES else DEFAULT_LLM_CALL_TYPE
    )
    raw_model = record.model.strip() if isinstance(record.model, str) else ""
    model_name = (raw_model or "unknown")[:MAX_USAGE_MODEL_NAME_LENGTH]
    user_id = (
        record.user_id
        if isinstance(record.user_id, int) and not isinstance(record.user_id, bool)
        else None
    )

    try:
        async with resolved_factory() as session:
            try:
                log_entry = LLMUsageLog(
                    user_id=user_id,
                    call_type=call_type,
                    model=model_name,
                    prompt_tokens=_sanitize_non_negative_int(record.prompt_tokens),
                    prompt_cache_hit_tokens=_sanitize_non_negative_int(
                        record.prompt_cache_hit_tokens,
                    ),
                    completion_tokens=_sanitize_non_negative_int(record.completion_tokens),
                    total_tokens=_sanitize_non_negative_int(record.total_tokens),
                    duration_ms=_sanitize_non_negative_int(record.duration_ms),
                    parse_succeeded=bool(record.parse_succeeded),
                )
                session.add(log_entry)
                await session.commit()
            except Exception:
                if session.in_transaction():
                    await session.rollback()
                raise
    except Exception as exc:
        logger.warning(
            "Failed to persist llm_usage_log row for call_type=%s user_id=%s model=%s: %s",
            call_type,
            user_id,
            model_name,
            type(exc).__name__,
        )


def build_db_usage_recorder(
    session_factory: UsageSessionFactory | None = None,
) -> LLMUsageRecorder:
    """Create an async ``LLMUsageRecorder`` callback bound to ``session_factory`` (or default)."""

    async def _recorder(record: LLMUsageRecord) -> None:
        await record_llm_usage(record, session_factory=session_factory)

    return _recorder


__all__ = [
    "UsageSessionFactory",
    "build_db_usage_recorder",
    "record_llm_usage",
]
