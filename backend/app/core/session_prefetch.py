"""Managed background lookahead prefetching for training session exercises."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.llm_service import LLMError, LLMInvalidResponseError, LLMService
from app.core.rate_limit import (
    DailyLLMLimitExceededError,
    check_and_increment_llm_quota,
    refund_llm_quota,
)
from app.core.sessions_service import (
    choose_grammar_topic,
    choose_next_exercise_type,
    collect_used_word_ids,
    generate_exercise_for_session,
    select_words_for_exercise,
)
from app.db.base import get_session_factory
from app.db.llm_usage import build_db_usage_recorder
from app.db.models import Attempt, TrainingSession, User
from app.schemas.sessions import SessionMode
from app.schemas.users import UserLevel

logger = logging.getLogger(__name__)

SessionFactory = (
    async_sessionmaker[AsyncSession] | Callable[[], AbstractAsyncContextManager[AsyncSession]]
)


def _should_open_task_scoped_llm(llm_service: LLMService | None) -> bool:
    """Return True when the prefetch task must open its own task-scoped ``LLMService``.

    In production, FastAPI closes the request-scoped ``LLMService`` HTTP client as soon
    as the HTTP response returns, so background prefetch tasks must open a fresh
    ``async with LLMService(settings=settings)``. In tests, injected mocks (or an
    ``LLMService`` bound to an externally owned test ``http_client``) are reused directly.
    """
    if llm_service is None:
        return True
    return type(llm_service) is LLMService and bool(
        getattr(llm_service, "_owns_http_client", True),
    )


async def _refund_prefetch_quota(
    db: AsyncSession,
    *,
    user_id: int,
    now: datetime,
    session_id: int,
) -> None:
    """Refund 1 reserved LLM quota call after a prefetch infrastructure/cancellation failure."""
    try:
        if db.in_transaction():
            await db.rollback()
        await refund_llm_quota(db, user_id, count=1, today=now)
        await db.commit()
    except Exception:
        if db.in_transaction():
            await db.rollback()
        logger.warning(
            "Failed to refund LLM quota for prefetch session %s",
            session_id,
            exc_info=True,
        )


class SessionPrefetcher:
    """Single-flight background lookahead prefetcher (lookahead = 1) for active sessions.

    Tracks at most one in-flight ``asyncio.Task`` per ``session_id``, automatically cleans
    up finished tasks via ``add_done_callback``, executes strictly with the 3-phase
    lock-free DB pattern (no DB transaction or row locks held during LLM I/O), and drains
    cleanly on FastAPI lifespan shutdown.
    """

    def __init__(self, session_factory: SessionFactory | None = None) -> None:
        self._session_factory: SessionFactory | None = session_factory
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._cancelling: set[asyncio.Task[None]] = set()

    def _resolve_session_factory(self) -> SessionFactory:
        if self._session_factory is not None:
            return self._session_factory
        return get_session_factory()

    def _on_task_done(self, session_id: int, task: asyncio.Task[None]) -> None:
        if self._tasks.get(session_id) is task:
            self._tasks.pop(session_id, None)
        self._cancelling.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.warning(
                    "Session prefetch task for session %s terminated with error: %r",
                    session_id,
                    exc,
                )

    def is_running(self, session_id: int) -> bool:
        """Return True if an unfinished prefetch task is currently active for ``session_id``."""
        task = self._tasks.get(session_id)
        return task is not None and not task.done()

    def schedule(
        self,
        *,
        session_id: int,
        user_id: int,
        llm_service: LLMService | None = None,
        settings: Settings,
        now: datetime,
    ) -> asyncio.Task[None]:
        """Schedule a single-flight background prefetch of 1 next exercise for ``session_id``.

        If an unfinished prefetch task already exists for ``session_id``, returns that
        existing task without spawning a duplicate.
        """
        existing = self._tasks.get(session_id)
        if existing is not None and not existing.done():
            return existing

        task = asyncio.create_task(
            self._prefetch_next_exercise(
                session_id=session_id,
                user_id=user_id,
                llm_service=llm_service,
                settings=settings,
                now=now,
            ),
            name=f"session-prefetch-{session_id}",
        )
        self._tasks[session_id] = task
        task.add_done_callback(
            lambda done_task, sid=session_id: self._on_task_done(sid, done_task),
        )
        return task

    async def wait_for(
        self,
        session_id: int,
        *,
        timeout: float | None = None,
    ) -> bool:
        """Await an active prefetch task for ``session_id`` up to ``timeout`` seconds.

        Safely absorbs ``TimeoutError``, task cancellation, and unexpected task errors
        without crashing the caller. Returns True when the task ran to completion within
        ``timeout`` without cancellation or error, and False otherwise.
        """
        task = self._tasks.get(session_id)
        if task is None:
            return False

        if task.done():
            if task.cancelled():
                return False
            return task.exception() is None

        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except TimeoutError:
            return False
        except asyncio.CancelledError:
            if task.cancelled():
                return False
            raise
        except Exception:
            logger.warning(
                "Error while waiting for prefetch task of session %s",
                session_id,
                exc_info=True,
            )
            return False

        return (not task.cancelled()) and (task.exception() is None)

    def cancel(self, session_id: int) -> bool:
        """Cancel any active prefetch task for ``session_id`` and return True if cancelled."""
        task = self._tasks.pop(session_id, None)
        if task is None or task.done():
            return False
        self._cancelling.add(task)
        task.cancel()
        return True

    async def shutdown(self, timeout: float = 5.0) -> None:
        """Cancel all active prefetch tasks and await their clean completion."""
        tasks = list({*self._tasks.values(), *self._cancelling})
        self._tasks.clear()

        pending: list[asyncio.Task[None]] = []
        for task in tasks:
            if not task.done():
                if task not in self._cancelling:
                    self._cancelling.add(task)
                    task.cancel()
                pending.append(task)

        if not pending:
            self._cancelling.clear()
            return

        done, still_pending = await asyncio.wait(pending, timeout=timeout)
        for task in done:
            self._cancelling.discard(task)
            if not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    logger.warning(
                        "Prefetch task raised an error during shutdown: %r",
                        exc,
                    )
        if still_pending:
            logger.warning(
                "SessionPrefetcher shutdown timed out with %d task(s) still pending",
                len(still_pending),
            )

    async def _prefetch_next_exercise(
        self,
        *,
        session_id: int,
        user_id: int,
        llm_service: LLMService | None,
        settings: Settings,
        now: datetime,
    ) -> None:
        factory = self._resolve_session_factory()
        try:
            async with factory() as db:
                # Phase 1: short snapshot + atomic 1-call quota reservation + commit before LLM.
                session_stmt = (
                    select(TrainingSession)
                    .where(
                        TrainingSession.id == session_id,
                        TrainingSession.user_id == user_id,
                    )
                    .execution_options(populate_existing=True)
                )
                training_session = (await db.execute(session_stmt)).scalar_one_or_none()
                if training_session is None or training_session.status != "active":
                    await db.rollback()
                    return

                attempts_stmt = (
                    select(Attempt)
                    .where(
                        Attempt.session_id == session_id,
                        Attempt.user_id == user_id,
                    )
                    .order_by(Attempt.id.asc())
                    .execution_options(populate_existing=True)
                )
                attempts = list((await db.execute(attempts_stmt)).scalars().all())
                unfinished_count = sum(1 for item in attempts if item.user_answer is None)
                if len(attempts) >= training_session.total_exercises or unfinished_count >= 2:
                    await db.rollback()
                    return

                expected_attempts_count = len(attempts)
                session_mode: SessionMode = training_session.mode  # type: ignore[assignment]
                session_target_topic = training_session.target_topic

                user = (
                    await db.execute(
                        select(User)
                        .where(User.telegram_id == user_id)
                        .execution_options(populate_existing=True),
                    )
                ).scalar_one_or_none()
                if user is None:
                    await db.rollback()
                    return
                user_level: UserLevel = user.level  # type: ignore[assignment]

                used_word_ids = collect_used_word_ids(attempts)
                selected_words = await select_words_for_exercise(
                    db,
                    user_id,
                    exclude_word_ids=used_word_ids,
                    now=now,
                )
                if not selected_words:
                    await db.rollback()
                    return

                exercise_type = choose_next_exercise_type(
                    [item.exercise_type for item in attempts],
                )
                grammar_topic = choose_grammar_topic(
                    level=user_level,
                    mode=session_mode,
                    target_topic=session_target_topic,
                    previous_topics=[item.grammar_topic for item in attempts],
                )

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
                    logger.info(
                        "Prefetch skipped for session %s: daily LLM quota exhausted",
                        session_id,
                    )
                    return

                await db.commit()

                # Phase 2: external 1-exercise LLM call strictly outside any DB transaction.
                try:
                    if _should_open_task_scoped_llm(llm_service):
                        async with LLMService(
                            settings=settings,
                            usage_recorder=build_db_usage_recorder(factory),
                        ) as task_llm:
                            generated, word_ids = await generate_exercise_for_session(
                                task_llm,
                                exercise_type=exercise_type,
                                level=user_level,
                                grammar_topic=grammar_topic,
                                selected_words=selected_words,
                                user_id=user_id,
                            )
                    else:
                        assert llm_service is not None
                        generated, word_ids = await generate_exercise_for_session(
                            llm_service,
                            exercise_type=exercise_type,
                            level=user_level,
                            grammar_topic=grammar_topic,
                            selected_words=selected_words,
                            user_id=user_id,
                        )
                except asyncio.CancelledError:
                    logger.debug("Prefetch LLM call cancelled for session %s", session_id)
                    await _refund_prefetch_quota(
                        db,
                        user_id=user_id,
                        now=now,
                        session_id=session_id,
                    )
                    raise
                except LLMInvalidResponseError as exc:
                    logger.warning(
                        "Prefetch LLM call returned invalid response for session %s: %s",
                        session_id,
                        exc,
                    )
                    return
                except LLMError as exc:
                    logger.warning(
                        "Prefetch LLM call failed for session %s: %s",
                        session_id,
                        exc,
                    )
                    await _refund_prefetch_quota(
                        db,
                        user_id=user_id,
                        now=now,
                        session_id=session_id,
                    )
                    return
                except Exception:
                    logger.warning(
                        "Unexpected error during prefetch LLM call for session %s",
                        session_id,
                        exc_info=True,
                    )
                    await _refund_prefetch_quota(
                        db,
                        user_id=user_id,
                        now=now,
                        session_id=session_id,
                    )
                    return

                # Phase 3: short write transaction with FOR UPDATE deduplication.
                try:
                    locked_session_stmt = (
                        select(TrainingSession)
                        .where(
                            TrainingSession.id == session_id,
                            TrainingSession.user_id == user_id,
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    locked_session = (await db.execute(locked_session_stmt)).scalar_one_or_none()
                    if locked_session is None or locked_session.status != "active":
                        await db.rollback()
                        return

                    locked_attempts_stmt = (
                        select(Attempt)
                        .where(
                            Attempt.session_id == session_id,
                            Attempt.user_id == user_id,
                        )
                        .order_by(Attempt.id.asc())
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    locked_attempts = list(
                        (await db.execute(locked_attempts_stmt)).scalars().all(),
                    )
                    if (
                        len(locked_attempts) >= locked_session.total_exercises
                        or len(locked_attempts) != expected_attempts_count
                    ):
                        await db.rollback()
                        return

                    prefetched_attempt = Attempt(
                        session_id=locked_session.id,
                        user_id=user_id,
                        word_ids=word_ids,
                        exercise_type=generated.exercise_type,
                        level=generated.level,
                        grammar_topic=generated.grammar_topic,
                        question_payload=generated.model_dump(),
                        user_answer=None,
                        used_hint=False,
                        is_correct=None,
                        grammar_score=None,
                        fsrs_ratings=None,
                        youtube_topic=None,
                        created_at=now,
                    )
                    db.add(prefetched_attempt)
                    await db.commit()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if db.in_transaction():
                        await db.rollback()
                    logger.warning(
                        "Unexpected error during prefetch commit for session %s",
                        session_id,
                        exc_info=True,
                    )
                    return
        except asyncio.CancelledError:
            logger.debug("Prefetch task cancelled for session %s", session_id)
            raise
        except Exception:
            logger.warning(
                "Unexpected error in prefetch task for session %s",
                session_id,
                exc_info=True,
            )
            return


__all__ = [
    "SessionFactory",
    "SessionPrefetcher",
]
