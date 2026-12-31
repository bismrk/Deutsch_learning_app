"""FastAPI endpoints for training sessions, hints with anti-cheat, answer checking, and abandon."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request, status
from pydantic import ValidationError
from sqlalchemy import delete, exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    _resolve_active_settings,
    get_current_user_id,
    get_llm_service,
    get_session_prefetcher,
    get_utc_now,
)
from app.config import Settings, get_settings
from app.core.fsrs_engine import SelectedWord, apply_word_ratings
from app.core.llm_service import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMError,
    LLMInvalidResponseError,
    LLMRequestError,
    LLMService,
    LLMUnavailableError,
)
from app.core.rate_limit import (
    DailyLLMLimitExceededError,
    check_and_increment_llm_quota,
    ensure_llm_quota_available,
    refund_llm_quota,
)
from app.core.session_prefetch import SessionPrefetcher
from app.core.sessions_service import (
    apply_hint_anticheat_to_evaluation,
    build_session_summary,
    choose_grammar_topic,
    choose_next_exercise_type,
    collect_used_word_ids,
    evaluate_attempt_answer,
    generate_exercise_for_session,
    load_attempt_target_words,
    select_words_for_exercise,
)
from app.db.base import get_db
from app.db.models import Attempt, TrainingSession, User
from app.db.users import ensure_user_initialized
from app.schemas.exercises import ExerciseEvaluation, ExerciseType, GeneratedExercise
from app.schemas.sessions import (
    ActiveSessionResponse,
    SessionAbandonResponse,
    SessionAnswerRequest,
    SessionAnswerResponse,
    SessionHintResponse,
    SessionMode,
    SessionStartRequest,
    SessionStartResponse,
)
from app.schemas.users import UserLevel

router = APIRouter(prefix="/sessions", tags=["sessions"])
logger = logging.getLogger(__name__)

_PG_INT32_MAX = 2_147_483_647
STALE_GENERATING_TTL_MINUTES = 2


def _validate_session_id_or_404(session_id: int) -> None:
    if session_id < 1 or session_id > _PG_INT32_MAX:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Тренувальну сесію не знайдено.",
        )


def _raise_http_for_llm_error(exc: LLMError) -> NoReturn:
    if isinstance(exc, LLMUnavailableError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI-сервіс тимчасово недоступний. Спробуйте ще раз трохи пізніше.",
        ) from exc
    if isinstance(exc, LLMConfigurationError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI-сервіс тимчасово не налаштований.",
        ) from exc
    if isinstance(exc, LLMInvalidResponseError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="AI-сервіс повернув некоректну відповідь. Спробуйте ще раз.",
        ) from exc
    if isinstance(exc, (LLMAuthenticationError, LLMRequestError)):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Помилка звернення до AI-сервісу. Спробуйте ще раз.",
        ) from exc
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Помилка звернення до AI-сервісу. Спробуйте ще раз.",
    ) from exc


async def _load_user_session(
    db: AsyncSession,
    *,
    session_id: int,
    user_id: int,
    for_update: bool = False,
) -> TrainingSession:
    _validate_session_id_or_404(session_id)
    stmt = (
        select(TrainingSession)
        .where(TrainingSession.id == session_id, TrainingSession.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    if for_update:
        stmt = stmt.with_for_update()
    training_session = (await db.execute(stmt)).scalar_one_or_none()
    if training_session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Тренувальну сесію не знайдено.",
        )
    return training_session


async def _load_session_attempts(
    db: AsyncSession,
    *,
    session_id: int,
    user_id: int,
    for_update: bool = False,
) -> list[Attempt]:
    stmt = (
        select(Attempt)
        .where(Attempt.session_id == session_id, Attempt.user_id == user_id)
        .order_by(Attempt.id.asc())
        .execution_options(populate_existing=True)
    )
    if for_update:
        stmt = stmt.with_for_update()
    return list((await db.execute(stmt)).scalars().all())


def _find_current_unfinished_attempt(attempts: Sequence[Attempt]) -> Attempt | None:
    for attempt in attempts:
        if attempt.user_answer is None:
            return attempt
    return None


def _find_next_unfinished_attempt(
    attempts: Sequence[Attempt],
    *,
    after_attempt_id: int,
) -> Attempt | None:
    for attempt in attempts:
        if attempt.id > after_attempt_id and attempt.user_answer is None:
            return attempt
    return None


def _build_idempotent_answer_response(
    *,
    training_session: TrainingSession,
    attempts: Sequence[Attempt],
    attempt: Attempt,
) -> SessionAnswerResponse:
    """Reconstruct ``SessionAnswerResponse`` for an already evaluated attempt."""
    if attempt.evaluation_payload is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Результат перевірки цієї вправи недоступний для повторного відтворення.",
        )

    try:
        evaluation = ExerciseEvaluation.model_validate(attempt.evaluation_payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Збережений результат перевірки вправи пошкоджений або несумісний.",
        ) from exc

    completed_attempts = [item for item in attempts if item.user_answer is not None]
    completed_up_to_count = sum(1 for item in completed_attempts if item.id <= attempt.id)
    next_attempt = next((item for item in attempts if item.id > attempt.id), None)

    is_final_completed_attempt = training_session.status == "completed" and (
        next_attempt is None
        or (
            bool(completed_attempts)
            and attempt.id == completed_attempts[-1].id
            and completed_up_to_count >= training_session.total_exercises
        )
    )
    if is_final_completed_attempt:
        return SessionAnswerResponse(
            session_id=training_session.id,
            attempt_id=attempt.id,
            status="completed",
            completed_exercises=len(completed_attempts),
            total_exercises=training_session.total_exercises,
            used_hint=bool(attempt.used_hint),
            evaluation=evaluation,
            next_attempt_id=None,
            next_exercise=None,
            summary=build_session_summary(completed_attempts),
        )

    if next_attempt is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Стан тренувальної сесії неузгоджений. Оновіть поточну вправу.",
        )

    next_exercise_model = GeneratedExercise.model_validate(next_attempt.question_payload)
    return SessionAnswerResponse(
        session_id=training_session.id,
        attempt_id=attempt.id,
        status="active",
        completed_exercises=completed_up_to_count,
        total_exercises=training_session.total_exercises,
        used_hint=bool(attempt.used_hint),
        evaluation=evaluation,
        next_attempt_id=next_attempt.id,
        next_exercise=next_exercise_model.to_public(),
        summary=None,
    )


def _resolve_prefetch_llm_service(
    request: Request,
    llm_service: LLMService,
) -> LLMService | None:
    """Reuse an overridden LLM mock in tests; return None in production for task-scoped client."""
    if get_llm_service in request.app.dependency_overrides:
        return llm_service
    return None


async def _cleanup_generating_session(
    db: AsyncSession,
    *,
    session_id: int,
    user_id: int,
    refund_quota: bool,
    now: datetime,
) -> None:
    """Delete a failed ``generating`` placeholder session and optionally refund 1 quota call."""
    try:
        if db.in_transaction():
            await db.rollback()
        await db.execute(
            delete(TrainingSession).where(
                TrainingSession.id == session_id,
                TrainingSession.user_id == user_id,
                TrainingSession.status == "generating",
            ),
        )
        if refund_quota:
            await refund_llm_quota(db, user_id, count=1, today=now)
        await db.commit()
    except Exception:
        if db.in_transaction():
            await db.rollback()
        logger.warning(
            "Failed to clean up generating session %s for user %s",
            session_id,
            user_id,
            exc_info=True,
        )


async def _refund_answer_quota(
    db: AsyncSession,
    *,
    user_id: int,
    now: datetime,
    session_id: int,
) -> None:
    """Refund 1 reserved LLM quota call after an infrastructure/transport error in ``/answer``."""
    try:
        if db.in_transaction():
            await db.rollback()
        await refund_llm_quota(db, user_id, count=1, today=now)
        await db.commit()
    except Exception:
        if db.in_transaction():
            await db.rollback()
        logger.warning(
            "Failed to refund LLM quota for session %s user %s",
            session_id,
            user_id,
            exc_info=True,
        )


@router.post(
    "/start",
    status_code=status.HTTP_201_CREATED,
    response_model=SessionStartResponse,
)
async def start_session(
    request: Request,
    user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[AsyncSession, Depends(get_db)],
    llm_service: Annotated[LLMService, Depends(get_llm_service)],
    prefetcher: Annotated[SessionPrefetcher, Depends(get_session_prefetcher)],
    settings: Annotated[Settings, Depends(get_settings)],
    now: Annotated[datetime, Depends(get_utc_now)],
    payload: Annotated[SessionStartRequest | None, Body()] = None,
) -> SessionStartResponse:
    """Start a new training session by generating exercise #1 and prefetching #2 in background."""
    resolved_payload = payload if payload is not None else SessionStartRequest()
    resolved_settings = _resolve_active_settings(request, settings)

    # Phase 1: short atomic tx — cleanup stale generating, DB single-flight, & reserve 1 quota.
    user, _ = await ensure_user_initialized(db, user_id, for_update=False)

    stale_cutoff = now - timedelta(minutes=STALE_GENERATING_TTL_MINUTES)
    has_attempts = exists(select(Attempt.id).where(Attempt.session_id == TrainingSession.id))
    await db.execute(
        delete(TrainingSession).where(
            TrainingSession.user_id == user_id,
            TrainingSession.status == "generating",
            TrainingSession.created_at < stale_cutoff,
            ~has_attempts,
        ),
    )

    existing_session = (
        await db.execute(
            select(TrainingSession.id, TrainingSession.status)
            .where(
                TrainingSession.user_id == user_id,
                TrainingSession.status.in_(("active", "generating")),
            )
            .limit(1),
        )
    ).one_or_none()
    if existing_session is not None:
        await db.rollback()
        detail = (
            "Тренувальна сесія вже створюється. Зачекайте кілька секунд."
            if existing_session.status == "generating"
            else (
                "У вас уже є активна тренувальна сесія. "
                "Завершіть або скасуйте її перед початком нової."
            )
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail,
        )

    user_level: UserLevel = user.level  # type: ignore[assignment]
    total_exercises = (
        resolved_payload.total_exercises
        if resolved_payload.total_exercises is not None
        else user.exercises_per_set
    )
    first_words = await select_words_for_exercise(
        db,
        user_id,
        now=now,
    )
    if not first_words:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ваш словник порожній. Додайте хоча б одне слово перед початком тренування.",
        )

    first_exercise_type = choose_next_exercise_type([])
    first_grammar_topic = choose_grammar_topic(
        level=user_level,
        mode=resolved_payload.mode,
        target_topic=resolved_payload.target_topic,
        previous_topics=[],
    )

    training_session = TrainingSession(
        user_id=user_id,
        mode=resolved_payload.mode,
        target_topic=resolved_payload.target_topic,
        total_exercises=total_exercises,
        status="generating",
        created_at=now,
    )
    db.add(training_session)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "У вас уже є активна тренувальна сесія або вона саме створюється. "
                "Зачекайте кілька секунд чи завершіть поточну."
            ),
        ) from exc

    try:
        await check_and_increment_llm_quota(
            db,
            user_id,
            count=1,
            settings=resolved_settings,
            today=now,
        )
    except DailyLLMLimitExceededError:
        await db.rollback()
        raise

    generating_session_id = training_session.id
    await db.commit()

    # Phase 2: external 1-exercise LLM call strictly outside any open DB transaction.
    try:
        first_exercise, first_word_ids = await generate_exercise_for_session(
            llm_service,
            exercise_type=first_exercise_type,
            level=user_level,
            grammar_topic=first_grammar_topic,
            selected_words=first_words,
            user_id=user_id,
        )
    except LLMError as exc:
        await _cleanup_generating_session(
            db,
            session_id=generating_session_id,
            user_id=user_id,
            refund_quota=not isinstance(exc, LLMInvalidResponseError),
            now=now,
        )
        _raise_http_for_llm_error(exc)
    except Exception:
        await _cleanup_generating_session(
            db,
            session_id=generating_session_id,
            user_id=user_id,
            refund_quota=True,
            now=now,
        )
        raise

    # Phase 3: short write transaction — verify generating session, insert Attempt #1, flip active.
    try:
        locked_session_stmt = (
            select(TrainingSession)
            .where(
                TrainingSession.id == generating_session_id,
                TrainingSession.user_id == user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        locked_session = (await db.execute(locked_session_stmt)).scalar_one_or_none()
        if locked_session is None or locked_session.status != "generating":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Стан тренувальної сесії змінився під час створення. Спробуйте ще раз.",
            )

        first_attempt = Attempt(
            session_id=locked_session.id,
            user_id=user_id,
            word_ids=first_word_ids,
            exercise_type=first_exercise.exercise_type,
            level=first_exercise.level,
            grammar_topic=first_exercise.grammar_topic,
            question_payload=first_exercise.model_dump(),
            user_answer=None,
            used_hint=False,
            is_correct=None,
            grammar_score=None,
            fsrs_ratings=None,
            evaluation_payload=None,
            youtube_topic=None,
            created_at=now,
        )
        db.add(first_attempt)
        locked_session.status = "active"
        await db.flush()
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise

    if locked_session.total_exercises > 1:
        prefetcher.schedule(
            session_id=locked_session.id,
            user_id=user_id,
            llm_service=_resolve_prefetch_llm_service(request, llm_service),
            settings=resolved_settings,
            now=now,
        )

    return SessionStartResponse(
        session_id=locked_session.id,
        mode=locked_session.mode,  # type: ignore[arg-type]
        target_topic=locked_session.target_topic,
        total_exercises=locked_session.total_exercises,
        completed_exercises=0,
        current_exercise_number=1,
        status=locked_session.status,  # type: ignore[arg-type]
        created_at=locked_session.created_at,
        attempt_id=first_attempt.id,
        used_hint=False,
        exercise=first_exercise.to_public(),
    )


@router.get(
    "/active",
    response_model=ActiveSessionResponse,
    response_model_exclude_unset=True,
)
async def get_active_session(
    user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ActiveSessionResponse:
    """Return the authenticated user's currently active training session and unfinished exercise."""
    stmt = (
        select(TrainingSession)
        .where(TrainingSession.user_id == user_id, TrainingSession.status == "active")
        .order_by(TrainingSession.id.desc())
        .limit(1)
    )
    training_session = (await db.execute(stmt)).scalar_one_or_none()
    if training_session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Активну тренувальну сесію не знайдено.",
        )

    attempts = await _load_session_attempts(
        db,
        session_id=training_session.id,
        user_id=user_id,
    )
    current_attempt = _find_current_unfinished_attempt(attempts)
    if current_attempt is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Активну тренувальну сесію не знайдено.",
        )

    completed_count = sum(1 for attempt in attempts if attempt.user_answer is not None)
    generated_exercise = GeneratedExercise.model_validate(current_attempt.question_payload)

    response_kwargs: dict[str, Any] = {
        "session_id": training_session.id,
        "mode": training_session.mode,
        "target_topic": training_session.target_topic,
        "total_exercises": training_session.total_exercises,
        "completed_exercises": completed_count,
        "current_exercise_number": completed_count + 1,
        "status": training_session.status,
        "created_at": training_session.created_at,
        "attempt_id": current_attempt.id,
        "used_hint": current_attempt.used_hint,
        "exercise": generated_exercise.to_public(),
    }
    if current_attempt.used_hint:
        response_kwargs["hint_ua"] = generated_exercise.hint_ua

    return ActiveSessionResponse(**response_kwargs)


@router.post("/{id}/hint", response_model=SessionHintResponse)
async def request_session_hint(
    session_id: Annotated[int, Path(alias="id")],
    user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SessionHintResponse:
    """Reveal the hint for the current unfinished exercise and record ``used_hint=True``."""
    training_session = await _load_user_session(
        db,
        session_id=session_id,
        user_id=user_id,
        for_update=True,
    )
    if training_session.status != "active":
        session_status = training_session.status
        await db.rollback()
        detail = (
            "Тренувальна сесія ще створюється. Зачекайте кілька секунд."
            if session_status == "generating"
            else "Підказка недоступна для завершеної або скасованої сесії."
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail,
        )

    attempts = await _load_session_attempts(
        db,
        session_id=training_session.id,
        user_id=user_id,
        for_update=True,
    )
    current_attempt = _find_current_unfinished_attempt(attempts)
    if current_attempt is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="У сесії відсутня поточна незавершена вправа.",
        )

    generated_exercise = GeneratedExercise.model_validate(current_attempt.question_payload)
    if not current_attempt.used_hint:
        current_attempt.used_hint = True
        await db.commit()

    return SessionHintResponse(hint_ua=generated_exercise.hint_ua, used_hint=True)


@router.post("/{id}/answer", response_model=SessionAnswerResponse)
async def submit_session_answer(
    session_id: Annotated[int, Path(alias="id")],
    payload: SessionAnswerRequest,
    request: Request,
    user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[AsyncSession, Depends(get_db)],
    llm_service: Annotated[LLMService, Depends(get_llm_service)],
    prefetcher: Annotated[SessionPrefetcher, Depends(get_session_prefetcher)],
    settings: Annotated[Settings, Depends(get_settings)],
    now: Annotated[datetime, Depends(get_utc_now)],
) -> SessionAnswerResponse:
    """Evaluate the user's answer, update FSRS cards with hint anti-cheat, and advance the set."""
    resolved_settings = _resolve_active_settings(request, settings)

    # Phase 1: short snapshot + idempotent replay check + atomic 1-call quota reservation.
    training_session = await _load_user_session(
        db,
        session_id=session_id,
        user_id=user_id,
        for_update=False,
    )
    if training_session.status not in ("active", "completed"):
        session_status = training_session.status
        await db.rollback()
        detail = (
            "Тренувальна сесія ще створюється. Зачекайте кілька секунд."
            if session_status == "generating"
            else "Неможливо надіслати відповідь для скасованої сесії."
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=detail,
        )

    attempts = await _load_session_attempts(
        db,
        session_id=training_session.id,
        user_id=user_id,
        for_update=False,
    )
    current_attempt = _find_current_unfinished_attempt(attempts)

    if payload.attempt_id is not None:
        target_attempt = next(
            (attempt for attempt in attempts if attempt.id == payload.attempt_id),
            None,
        )
        if target_attempt is None:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Зазначену вправу не знайдено в межах цієї тренувальної сесії.",
            )
        if target_attempt.user_answer is not None:
            if (
                target_attempt.user_answer == payload.user_answer
                and target_attempt.evaluation_payload is not None
            ):
                try:
                    replay_response = _build_idempotent_answer_response(
                        training_session=training_session,
                        attempts=attempts,
                        attempt=target_attempt,
                    )
                except HTTPException:
                    await db.rollback()
                    raise
                await db.rollback()
                return replay_response
            detail = (
                "На цю вправу вже надіслано іншу відповідь."
                if target_attempt.user_answer != payload.user_answer
                else "Результат перевірки цієї вправи недоступний для повторного відтворення."
            )
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=detail,
            )
        if training_session.status != "active":
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Неможливо надіслати відповідь для завершеної сесії.",
            )
        if current_attempt is None or target_attempt.id != current_attempt.id:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Зазначена вправа ще не є поточною активною вправою сесії.",
            )
    elif training_session.status == "completed":
        completed_attempts = [attempt for attempt in attempts if attempt.user_answer is not None]
        last_answered = completed_attempts[-1] if completed_attempts else None
        if (
            last_answered is not None
            and last_answered.user_answer == payload.user_answer
            and last_answered.evaluation_payload is not None
        ):
            try:
                replay_response = _build_idempotent_answer_response(
                    training_session=training_session,
                    attempts=attempts,
                    attempt=last_answered,
                )
            except HTTPException:
                await db.rollback()
                raise
            await db.rollback()
            return replay_response
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Неможливо надіслати відповідь для завершеної сесії.",
        )
    elif current_attempt is None:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="У сесії відсутня поточна незавершена вправа.",
        )

    assert current_attempt is not None

    expected_attempt_id = current_attempt.id
    expected_attempt_word_ids = list(current_attempt.word_ids)
    initial_used_hint = bool(current_attempt.used_hint)
    completed_before = [attempt for attempt in attempts if attempt.user_answer is not None]
    completed_before_count = len(completed_before)
    completed_after_count = completed_before_count + 1
    total_exercises = training_session.total_exercises
    is_last_exercise = completed_after_count >= total_exercises
    session_mode: SessionMode = training_session.mode  # type: ignore[assignment]
    session_target_topic = training_session.target_topic

    prefetched_next_attempt = (
        None
        if is_last_exercise
        else _find_next_unfinished_attempt(attempts, after_attempt_id=expected_attempt_id)
    )
    has_prefetched_next = prefetched_next_attempt is not None
    prefetch_in_flight = (
        (not is_last_exercise) and (not has_prefetched_next) and prefetcher.is_running(session_id)
    )
    needs_immediate_fallback = (
        (not is_last_exercise) and (not has_prefetched_next) and (not prefetch_in_flight)
    )

    current_exercise = GeneratedExercise.model_validate(current_attempt.question_payload)
    target_words = await load_attempt_target_words(
        db,
        user_id=user_id,
        word_ids=expected_attempt_word_ids,
    )

    user_level: UserLevel | None = None
    next_words: list[SelectedWord] = []
    next_exercise_type: ExerciseType | None = None
    next_grammar_topic: str | None = None
    if needs_immediate_fallback:
        user = (
            await db.execute(
                select(User)
                .where(User.telegram_id == user_id)
                .execution_options(populate_existing=True),
            )
        ).scalar_one()
        user_level = user.level  # type: ignore[assignment]

        all_seen_attempts = [*completed_before, current_attempt]
        used_word_ids = collect_used_word_ids(all_seen_attempts)
        next_words = await select_words_for_exercise(
            db,
            user_id,
            exclude_word_ids=used_word_ids,
            now=now,
        )
        next_exercise_type = choose_next_exercise_type(
            [attempt.exercise_type for attempt in all_seen_attempts],
        )
        next_grammar_topic = choose_grammar_topic(
            level=user_level,
            mode=session_mode,
            target_topic=session_target_topic,
            previous_topics=[attempt.grammar_topic for attempt in all_seen_attempts],
        )

    try:
        if needs_immediate_fallback:
            await ensure_llm_quota_available(
                db,
                user_id,
                required_calls=2,
                settings=resolved_settings,
                today=now,
            )
        await check_and_increment_llm_quota(
            db,
            user_id,
            count=1,
            settings=resolved_settings,
            today=now,
        )
    except DailyLLMLimitExceededError:
        await db.rollback()
        raise

    await db.commit()

    # Phase 2: external LLM call(s) strictly outside any open DB transaction.
    try:
        effective_evaluation, raw_rating_inputs = await evaluate_attempt_answer(
            llm_service,
            exercise=current_exercise,
            user_answer=payload.user_answer,
            target_words=target_words,
            attempt_word_ids=expected_attempt_word_ids,
            used_hint=initial_used_hint,
            user_id=user_id,
        )
    except LLMError as exc:
        if not isinstance(exc, LLMInvalidResponseError):
            await _refund_answer_quota(
                db,
                user_id=user_id,
                now=now,
                session_id=session_id,
            )
        _raise_http_for_llm_error(exc)
    except Exception:
        await _refund_answer_quota(
            db,
            user_id=user_id,
            now=now,
            session_id=session_id,
        )
        raise

    next_generated: GeneratedExercise | None = None
    next_word_ids: list[int] = []
    if not is_last_exercise and not has_prefetched_next:
        if prefetch_in_flight or prefetcher.is_running(session_id):
            await prefetcher.wait_for(
                session_id,
                timeout=resolved_settings.llm_timeout_seconds,
            )

        refreshed_attempts = await _load_session_attempts(
            db,
            session_id=session_id,
            user_id=user_id,
            for_update=False,
        )
        refreshed_target = next(
            (item for item in refreshed_attempts if item.id == expected_attempt_id),
            None,
        )
        prefetched_after_wait = _find_next_unfinished_attempt(
            refreshed_attempts,
            after_attempt_id=expected_attempt_id,
        )
        if prefetched_after_wait is not None or (
            refreshed_target is not None and refreshed_target.user_answer is not None
        ):
            await db.rollback()
        else:
            if user_level is None or next_exercise_type is None or next_grammar_topic is None:
                user = (
                    await db.execute(
                        select(User)
                        .where(User.telegram_id == user_id)
                        .execution_options(populate_existing=True),
                    )
                ).scalar_one()
                user_level = user.level  # type: ignore[assignment]

                seen_attempts = [
                    item
                    for item in refreshed_attempts
                    if item.user_answer is not None or item.id == expected_attempt_id
                ]
                used_word_ids = collect_used_word_ids(seen_attempts)
                next_words = await select_words_for_exercise(
                    db,
                    user_id,
                    exclude_word_ids=used_word_ids,
                    now=now,
                )
                next_exercise_type = choose_next_exercise_type(
                    [item.exercise_type for item in seen_attempts],
                )
                next_grammar_topic = choose_grammar_topic(
                    level=user_level,
                    mode=session_mode,
                    target_topic=session_target_topic,
                    previous_topics=[item.grammar_topic for item in seen_attempts],
                )

            try:
                await check_and_increment_llm_quota(
                    db,
                    user_id,
                    count=1,
                    settings=resolved_settings,
                    today=now,
                )
            except DailyLLMLimitExceededError:
                await db.rollback()
                raise

            await db.commit()

            try:
                next_generated, next_word_ids = await generate_exercise_for_session(
                    llm_service,
                    exercise_type=next_exercise_type,
                    level=user_level,
                    grammar_topic=next_grammar_topic,
                    selected_words=next_words,
                    user_id=user_id,
                )
            except LLMError as exc:
                if not isinstance(exc, LLMInvalidResponseError):
                    await _refund_answer_quota(
                        db,
                        user_id=user_id,
                        now=now,
                        session_id=session_id,
                    )
                _raise_http_for_llm_error(exc)
            except Exception:
                await _refund_answer_quota(
                    db,
                    user_id=user_id,
                    now=now,
                    session_id=session_id,
                )
                raise

    # Phase 3: short write transaction with FOR UPDATE, optimistic re-check, & hint anti-cheat.
    try:
        locked_session = await _load_user_session(
            db,
            session_id=session_id,
            user_id=user_id,
            for_update=True,
        )
        if locked_session.status not in ("active", "completed"):
            detail = (
                "Тренувальна сесія ще створюється. Зачекайте кілька секунд."
                if locked_session.status == "generating"
                else "Неможливо надіслати відповідь для скасованої сесії."
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=detail,
            )

        locked_attempts = await _load_session_attempts(
            db,
            session_id=locked_session.id,
            user_id=user_id,
            for_update=True,
        )
        locked_target_attempt = next(
            (attempt for attempt in locked_attempts if attempt.id == expected_attempt_id),
            None,
        )
        if locked_target_attempt is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Поточну вправу вже оброблено або стан сесії змінився.",
            )

        if locked_target_attempt.user_answer is not None:
            if (
                locked_target_attempt.user_answer == payload.user_answer
                and locked_target_attempt.evaluation_payload is not None
            ):
                replay_response = _build_idempotent_answer_response(
                    training_session=locked_session,
                    attempts=locked_attempts,
                    attempt=locked_target_attempt,
                )
                await db.rollback()
                return replay_response
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Поточну вправу вже оброблено або стан сесії змінився.",
            )

        if locked_session.status != "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Неможливо надіслати відповідь для завершеної сесії.",
            )

        locked_current_attempt = _find_current_unfinished_attempt(locked_attempts)
        locked_completed_before = [
            attempt for attempt in locked_attempts if attempt.user_answer is not None
        ]
        if (
            locked_current_attempt is None
            or locked_current_attempt.id != expected_attempt_id
            or locked_current_attempt.user_answer is not None
            or len(locked_completed_before) != completed_before_count
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Поточну вправу вже оброблено або стан сесії змінився.",
            )

        locked_next_attempt: Attempt | None = None
        used_fallback_generation = False
        if not is_last_exercise:
            locked_next_attempt = _find_next_unfinished_attempt(
                locked_attempts,
                after_attempt_id=locked_current_attempt.id,
            )
            if locked_next_attempt is None:
                if next_generated is None:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Стан тренувальної сесії змінився. Оновіть поточну вправу.",
                    )
                used_fallback_generation = True

        effective_used_hint = bool(locked_current_attempt.used_hint)
        effective_evaluation = apply_hint_anticheat_to_evaluation(
            effective_evaluation,
            used_hint=effective_used_hint,
        )

        if raw_rating_inputs:
            await apply_word_ratings(
                db,
                user_id,
                raw_rating_inputs,
                used_hint=effective_used_hint,
                source="session",
                attempt_id=locked_current_attempt.id,
                now=now,
            )

        locked_current_attempt.user_answer = payload.user_answer
        locked_current_attempt.is_correct = effective_evaluation.is_correct
        locked_current_attempt.grammar_score = effective_evaluation.grammar_score
        locked_current_attempt.fsrs_ratings = [
            item.model_dump() for item in effective_evaluation.word_ratings
        ]
        locked_current_attempt.evaluation_payload = effective_evaluation.model_dump()
        locked_current_attempt.youtube_topic = effective_evaluation.youtube_topic
        await db.flush()

        all_completed = [*locked_completed_before, locked_current_attempt]

        if is_last_exercise:
            locked_session.status = "completed"
            summary = build_session_summary(all_completed)
            await db.commit()
            return SessionAnswerResponse(
                session_id=locked_session.id,
                attempt_id=locked_current_attempt.id,
                status="completed",
                completed_exercises=len(all_completed),
                total_exercises=locked_session.total_exercises,
                used_hint=effective_used_hint,
                evaluation=effective_evaluation,
                next_attempt_id=None,
                next_exercise=None,
                summary=summary,
            )

        if used_fallback_generation:
            assert next_generated is not None
            next_attempt = Attempt(
                session_id=locked_session.id,
                user_id=user_id,
                word_ids=next_word_ids,
                exercise_type=next_generated.exercise_type,
                level=next_generated.level,
                grammar_topic=next_generated.grammar_topic,
                question_payload=next_generated.model_dump(),
                user_answer=None,
                used_hint=False,
                is_correct=None,
                grammar_score=None,
                fsrs_ratings=None,
                youtube_topic=None,
                created_at=now,
            )
            db.add(next_attempt)
            await db.flush()
            next_attempt_id = next_attempt.id
            next_exercise_public = next_generated.to_public()
        else:
            assert locked_next_attempt is not None
            next_exercise_model = GeneratedExercise.model_validate(
                locked_next_attempt.question_payload,
            )
            next_attempt_id = locked_next_attempt.id
            next_exercise_public = next_exercise_model.to_public()

        await db.commit()
    except DailyLLMLimitExceededError:
        await db.rollback()
        raise
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise

    if completed_after_count + 1 < locked_session.total_exercises:
        prefetcher.schedule(
            session_id=locked_session.id,
            user_id=user_id,
            llm_service=_resolve_prefetch_llm_service(request, llm_service),
            settings=resolved_settings,
            now=now,
        )

    return SessionAnswerResponse(
        session_id=locked_session.id,
        attempt_id=locked_current_attempt.id,
        status="active",
        completed_exercises=completed_after_count,
        total_exercises=locked_session.total_exercises,
        used_hint=effective_used_hint,
        evaluation=effective_evaluation,
        next_attempt_id=next_attempt_id,
        next_exercise=next_exercise_public,
        summary=None,
    )


@router.post("/{id}/abandon", response_model=SessionAbandonResponse)
async def abandon_session(
    session_id: Annotated[int, Path(alias="id")],
    user_id: Annotated[int, Depends(get_current_user_id)],
    db: Annotated[AsyncSession, Depends(get_db)],
    prefetcher: Annotated[SessionPrefetcher, Depends(get_session_prefetcher)],
) -> SessionAbandonResponse:
    """Abandon an active training session (idempotent on already abandoned, 409 on completed)."""
    training_session = await _load_user_session(
        db,
        session_id=session_id,
        user_id=user_id,
        for_update=True,
    )
    if training_session.status == "generating":
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Неможливо скасувати сесію, доки вона ще створюється.",
        )
    if training_session.status == "completed":
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Неможливо скасувати вже завершену сесію.",
        )

    attempts = await _load_session_attempts(
        db,
        session_id=training_session.id,
        user_id=user_id,
    )
    completed_count = sum(1 for attempt in attempts if attempt.user_answer is not None)

    if training_session.status == "active":
        training_session.status = "abandoned"
        await db.commit()

    prefetcher.cancel(training_session.id)

    return SessionAbandonResponse(
        session_id=training_session.id,
        status="abandoned",
        completed_exercises=completed_count,
        total_exercises=training_session.total_exercises,
    )


__all__ = [
    "STALE_GENERATING_TTL_MINUTES",
    "get_llm_service",
    "get_session_prefetcher",
    "router",
]
