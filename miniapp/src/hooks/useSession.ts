import { useCallback, useEffect, useRef, useState } from "react";

import { apiClient, ApiError } from "../api/client";
import type {
  ActiveSessionResponse,
  ExerciseEvaluation,
  ExercisePublic,
  SessionAbandonResponse,
  SessionAnswerResponse,
  SessionHintResponse,
  SessionMode,
  SessionStartRequest,
  SessionStartResponse,
  SessionSummary,
} from "../api/types";

export type UseSessionStatus =
  | "idle"
  | "loading"
  | "active"
  | "completed"
  | "abandoned"
  | "error";

export interface UseSessionOptions {
  startSession?: (payload?: SessionStartRequest) => Promise<SessionStartResponse>;
  getActiveSession?: () => Promise<ActiveSessionResponse>;
  requestSessionHint?: (sessionId: number) => Promise<SessionHintResponse>;
  submitSessionAnswer?: (
    sessionId: number,
    userAnswer: string,
    attemptId?: number,
  ) => Promise<SessionAnswerResponse>;
  abandonSession?: (sessionId: number) => Promise<SessionAbandonResponse>;
}

export interface UseSessionState {
  status: UseSessionStatus;
  sessionId: number | null;
  mode: SessionMode | null;
  targetTopic: string | null;
  totalExercises: number;
  completedExercises: number;
  currentExerciseNumber: number;
  attemptId: number | null;
  currentExercise: ExercisePublic | null;
  usedHint: boolean;
  hintUa: string | null;
  lastEvaluation: ExerciseEvaluation | null;
  summary: SessionSummary | null;
  isLoading: boolean;
  isHintLoading: boolean;
  isSubmitting: boolean;
  isAbandoning: boolean;
  error: string | null;
}

export interface UseSessionResult extends UseSessionState {
  restoreActiveSession: () => Promise<ActiveSessionResponse | null>;
  startSession: (
    payload?: SessionStartRequest,
  ) => Promise<SessionStartResponse | null>;
  requestHint: () => Promise<SessionHintResponse | null>;
  submitAnswer: (userAnswer: string) => Promise<SessionAnswerResponse | null>;
  abandonSession: () => Promise<SessionAbandonResponse | null>;
  resetError: () => void;
  reset: () => void;
}

const INITIAL_STATE: UseSessionState = {
  status: "idle",
  sessionId: null,
  mode: null,
  targetTopic: null,
  totalExercises: 0,
  completedExercises: 0,
  currentExerciseNumber: 0,
  attemptId: null,
  currentExercise: null,
  usedHint: false,
  hintUa: null,
  lastEvaluation: null,
  summary: null,
  isLoading: false,
  isHintLoading: false,
  isSubmitting: false,
  isAbandoning: false,
  error: null,
};

function toUkrainianErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    return error.message;
  }
  return fallback;
}

export function useSession(options: UseSessionOptions = {}): UseSessionResult {
  const {
    startSession: startSessionApi,
    getActiveSession: getActiveSessionApi,
    requestSessionHint: requestSessionHintApi,
    submitSessionAnswer: submitSessionAnswerApi,
    abandonSession: abandonSessionApi,
  } = options;

  const [state, setState] = useState<UseSessionState>(INITIAL_STATE);

  const isMountedRef = useRef(true);
  const requestIdRef = useRef(0);
  const sessionIdRef = useRef<number | null>(null);
  const attemptIdRef = useRef<number | null>(null);
  const statusRef = useRef<UseSessionStatus>("idle");
  const isHintLoadingRef = useRef(false);
  const isSubmittingRef = useRef(false);
  const isAbandoningRef = useRef(false);

  const commitState = useCallback(
    (updater: UseSessionState | ((prev: UseSessionState) => UseSessionState)) => {
      setState((prev) => {
        const next =
          typeof updater === "function" ? updater(prev) : updater;
        sessionIdRef.current = next.sessionId;
        attemptIdRef.current = next.attemptId;
        statusRef.current = next.status;
        return next;
      });
    },
    [],
  );

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      requestIdRef.current += 1;
    };
  }, []);

  const restoreActiveSession =
    useCallback(async (): Promise<ActiveSessionResponse | null> => {
      const currentRequestId = ++requestIdRef.current;
      statusRef.current = "loading";
      isHintLoadingRef.current = false;
      isSubmittingRef.current = false;
      isAbandoningRef.current = false;

      commitState((prev) => ({
        ...prev,
        status: "loading",
        isLoading: true,
        isHintLoading: false,
        isSubmitting: false,
        isAbandoning: false,
        error: null,
      }));

      try {
        const fetcher =
          getActiveSessionApi ?? (() => apiClient.getActiveSession());
        const data = await fetcher();

        if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
          return null;
        }

        const nextState: UseSessionState = {
          status: data.status,
          sessionId: data.session_id,
          mode: data.mode,
          targetTopic: data.target_topic,
          totalExercises: data.total_exercises,
          completedExercises: data.completed_exercises,
          currentExerciseNumber: data.current_exercise_number,
          attemptId: data.attempt_id,
          currentExercise: data.exercise,
          usedHint: data.used_hint,
          hintUa: data.hint_ua ?? null,
          lastEvaluation: null,
          summary: null,
          isLoading: false,
          isHintLoading: false,
          isSubmitting: false,
          isAbandoning: false,
          error: null,
        };
        sessionIdRef.current = nextState.sessionId;
        attemptIdRef.current = nextState.attemptId;
        statusRef.current = nextState.status;
        commitState(nextState);
        return data;
      } catch (error: unknown) {
        if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
          return null;
        }

        if (error instanceof ApiError && error.status === 404) {
          sessionIdRef.current = INITIAL_STATE.sessionId;
          attemptIdRef.current = INITIAL_STATE.attemptId;
          statusRef.current = INITIAL_STATE.status;
          commitState(INITIAL_STATE);
          return null;
        }

        const message = toUkrainianErrorMessage(
          error,
          "Не вдалося завантажити активну тренувальну сесію. Перевірте з'єднання і спробуйте ще раз.",
        );
        sessionIdRef.current = INITIAL_STATE.sessionId;
        attemptIdRef.current = INITIAL_STATE.attemptId;
        statusRef.current = "error";
        commitState({
          ...INITIAL_STATE,
          status: "error",
          error: message,
        });
        return null;
      }
    }, [commitState, getActiveSessionApi]);

  const startSession = useCallback(
    async (
      payload?: SessionStartRequest,
    ): Promise<SessionStartResponse | null> => {
      if (
        statusRef.current === "loading" ||
        isSubmittingRef.current ||
        isAbandoningRef.current
      ) {
        return null;
      }

      const currentRequestId = ++requestIdRef.current;
      statusRef.current = "loading";
      isHintLoadingRef.current = false;
      isSubmittingRef.current = false;
      isAbandoningRef.current = false;

      commitState((prev) => ({
        ...prev,
        status: "loading",
        isLoading: true,
        isHintLoading: false,
        isSubmitting: false,
        isAbandoning: false,
        error: null,
      }));

      try {
        const starter =
          startSessionApi ??
          ((req?: SessionStartRequest) => apiClient.startSession(req));
        const data = await starter(payload);

        if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
          return null;
        }

        const nextState: UseSessionState = {
          status: data.status,
          sessionId: data.session_id,
          mode: data.mode,
          targetTopic: data.target_topic,
          totalExercises: data.total_exercises,
          completedExercises: data.completed_exercises,
          currentExerciseNumber: data.current_exercise_number,
          attemptId: data.attempt_id,
          currentExercise: data.exercise,
          usedHint: data.used_hint,
          hintUa: null,
          lastEvaluation: null,
          summary: null,
          isLoading: false,
          isHintLoading: false,
          isSubmitting: false,
          isAbandoning: false,
          error: null,
        };
        sessionIdRef.current = nextState.sessionId;
        attemptIdRef.current = nextState.attemptId;
        statusRef.current = nextState.status;
        commitState(nextState);
        return data;
      } catch (error: unknown) {
        if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
          return null;
        }

        const message = toUkrainianErrorMessage(
          error,
          "Не вдалося розпочати тренувальну сесію. Перевірте з'єднання і спробуйте ще раз.",
        );
        statusRef.current = "error";
        commitState((prev) => ({
          ...prev,
          status: "error",
          isLoading: false,
          error: message,
        }));
        return null;
      }
    },
    [commitState, startSessionApi],
  );

  const requestHint = useCallback(async (): Promise<SessionHintResponse | null> => {
    const activeSessionId = sessionIdRef.current;
    if (
      activeSessionId === null ||
      statusRef.current !== "active" ||
      isHintLoadingRef.current ||
      isSubmittingRef.current ||
      isAbandoningRef.current
    ) {
      return null;
    }

    const currentRequestId = ++requestIdRef.current;
    isHintLoadingRef.current = true;
    commitState((prev) => ({
      ...prev,
      isHintLoading: true,
      error: null,
    }));

    try {
      const requester =
        requestSessionHintApi ??
        ((id: number) => apiClient.requestSessionHint(id));
      const data = await requester(activeSessionId);

      if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
        return null;
      }

      commitState((prev) => ({
        ...prev,
        usedHint: data.used_hint,
        hintUa: data.hint_ua,
        isHintLoading: false,
        error: null,
      }));
      return data;
    } catch (error: unknown) {
      if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
        return null;
      }

      const message = toUkrainianErrorMessage(
        error,
        "Не вдалося отримати підказку. Спробуйте ще раз.",
      );
      commitState((prev) => ({
        ...prev,
        isHintLoading: false,
        error: message,
      }));
      return null;
    } finally {
      if (requestIdRef.current === currentRequestId) {
        isHintLoadingRef.current = false;
      }
    }
  }, [commitState, requestSessionHintApi]);

  const submitAnswer = useCallback(
    async (userAnswer: string): Promise<SessionAnswerResponse | null> => {
      const activeSessionId = sessionIdRef.current;
      const activeAttemptId = attemptIdRef.current;
      const trimmedAnswer = userAnswer.trim();
      if (
        activeSessionId === null ||
        statusRef.current !== "active" ||
        trimmedAnswer.length === 0 ||
        isSubmittingRef.current ||
        isAbandoningRef.current
      ) {
        return null;
      }

      const currentRequestId = ++requestIdRef.current;
      isHintLoadingRef.current = false;
      isSubmittingRef.current = true;
      commitState((prev) => ({
        ...prev,
        isHintLoading: false,
        isSubmitting: true,
        error: null,
      }));

      try {
        const submitter =
          submitSessionAnswerApi ??
          ((id: number, answerText: string, attemptId?: number) =>
            apiClient.submitSessionAnswer(id, answerText, attemptId));
        const data = await submitter(
          activeSessionId,
          trimmedAnswer,
          activeAttemptId ?? undefined,
        );

        if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
          return null;
        }

        const isCompleted =
          data.status === "completed" || data.next_exercise === null;
        const nextAttemptId = isCompleted ? null : data.next_attempt_id;

        attemptIdRef.current = nextAttemptId;
        statusRef.current = data.status;
        commitState((prev) => ({
          ...prev,
          status: data.status,
          completedExercises: data.completed_exercises,
          totalExercises: data.total_exercises,
          currentExerciseNumber: isCompleted
            ? data.completed_exercises
            : data.completed_exercises + 1,
          attemptId: nextAttemptId,
          currentExercise: isCompleted ? null : data.next_exercise,
          usedHint: false,
          hintUa: null,
          lastEvaluation: data.evaluation,
          summary: data.summary,
          isHintLoading: false,
          isSubmitting: false,
          error: null,
        }));
        return data;
      } catch (error: unknown) {
        if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
          return null;
        }

        if (error instanceof ApiError && error.status === 409) {
          isSubmittingRef.current = false;
          await restoreActiveSession();
          return null;
        }

        const message = toUkrainianErrorMessage(
          error,
          "Не вдалося перевірити відповідь. Спробуйте ще раз.",
        );
        commitState((prev) => ({
          ...prev,
          isHintLoading: false,
          isSubmitting: false,
          error: message,
        }));
        return null;
      } finally {
        if (requestIdRef.current === currentRequestId) {
          isSubmittingRef.current = false;
        }
      }
    },
    [commitState, restoreActiveSession, submitSessionAnswerApi],
  );

  const abandonSession =
    useCallback(async (): Promise<SessionAbandonResponse | null> => {
      const activeSessionId = sessionIdRef.current;
      if (activeSessionId === null || isAbandoningRef.current) {
        return null;
      }

      const currentRequestId = ++requestIdRef.current;
      isHintLoadingRef.current = false;
      isSubmittingRef.current = false;
      isAbandoningRef.current = true;

      commitState((prev) => ({
        ...prev,
        isLoading: false,
        isAbandoning: true,
        isHintLoading: false,
        isSubmitting: false,
        error: null,
      }));

      try {
        const abandoner =
          abandonSessionApi ?? ((id: number) => apiClient.abandonSession(id));
        const data = await abandoner(activeSessionId);

        if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
          return null;
        }

        attemptIdRef.current = null;
        statusRef.current = "abandoned";
        commitState((prev) => ({
          ...prev,
          status: "abandoned",
          completedExercises: data.completed_exercises,
          totalExercises: data.total_exercises,
          attemptId: null,
          currentExercise: null,
          usedHint: false,
          hintUa: null,
          isAbandoning: false,
          isHintLoading: false,
          isSubmitting: false,
          error: null,
        }));
        return data;
      } catch (error: unknown) {
        if (!isMountedRef.current || requestIdRef.current !== currentRequestId) {
          return null;
        }

        const message = toUkrainianErrorMessage(
          error,
          "Не вдалося скасувати тренувальну сесію. Спробуйте ще раз.",
        );
        commitState((prev) => ({
          ...prev,
          isAbandoning: false,
          error: message,
        }));
        return null;
      } finally {
        if (requestIdRef.current === currentRequestId) {
          isAbandoningRef.current = false;
        }
      }
    }, [abandonSessionApi, commitState]);

  const resetError = useCallback(() => {
    commitState((prev) => (prev.error === null ? prev : { ...prev, error: null }));
  }, [commitState]);

  const reset = useCallback(() => {
    requestIdRef.current += 1;
    isHintLoadingRef.current = false;
    isSubmittingRef.current = false;
    isAbandoningRef.current = false;
    sessionIdRef.current = INITIAL_STATE.sessionId;
    attemptIdRef.current = INITIAL_STATE.attemptId;
    statusRef.current = INITIAL_STATE.status;
    commitState(INITIAL_STATE);
  }, [commitState]);

  return {
    ...state,
    restoreActiveSession,
    startSession,
    requestHint,
    submitAnswer,
    abandonSession,
    resetError,
    reset,
  };
}
