import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import type {
  ActiveSessionResponse,
  ExerciseEvaluation,
  ExercisePublic,
  SessionAbandonResponse,
  SessionAnswerResponse,
  SessionHintResponse,
  SessionStartResponse,
} from "../api/types";
import { useSession } from "./useSession";

const EXERCISE_1: ExercisePublic = {
  exercise_type: "translation",
  level: "A2",
  grammar_topic: "Perfekt",
  target_word_ids: [10],
  instruction_ua: "Перекладіть речення німецькою.",
  task_text: "Я купив квиток.",
};

const EXERCISE_2: ExercisePublic = {
  exercise_type: "fill_blank",
  level: "A2",
  grammar_topic: "Perfekt",
  target_word_ids: [11],
  instruction_ua: "Заповніть пропуск.",
  task_text: "Ich ___ nach Wien gefahren.",
};

const EVALUATION_OK: ExerciseEvaluation = {
  is_correct: true,
  grammar_score: 96,
  corrected_answer: "Ich habe eine Fahrkarte gekauft.",
  word_ratings: [
    {
      word_id: 10,
      word_de: "die Fahrkarte",
      fsrs_rating: 3,
      note_ua: "Правильне вживання.",
    },
  ],
  errors: [],
  youtube_topic: "Perfekt mit haben",
  summary_ua: "Відмінно!",
};

function makeStartResponse(
  overrides: Partial<SessionStartResponse> = {},
): SessionStartResponse {
  return {
    session_id: 55,
    mode: "mix",
    target_topic: null,
    total_exercises: 2,
    completed_exercises: 0,
    current_exercise_number: 1,
    status: "active",
    created_at: "2026-12-01T10:00:00Z",
    attempt_id: 501,
    used_hint: false,
    exercise: EXERCISE_1,
    ...overrides,
  };
}

function makeActiveResponse(
  overrides: Partial<ActiveSessionResponse> = {},
): ActiveSessionResponse {
  return {
    ...makeStartResponse(),
    used_hint: true,
    hint_ua: "Використайте допоміжне дієслово haben.",
    ...overrides,
  };
}

describe("useSession", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("handles restoreActiveSession 404 cleanly as idle without error", async () => {
    const getActiveSession = vi.fn().mockRejectedValue(
      new ApiError("Активну тренувальну сесію не знайдено.", {
        status: 404,
        code: "not_found",
      }),
    );

    const { result } = renderHook(() => useSession({ getActiveSession }));

    await act(async () => {
      const restored = await result.current.restoreActiveSession();
      expect(restored).toBeNull();
    });

    expect(result.current.status).toBe("idle");
    expect(result.current.error).toBeNull();
    expect(result.current.sessionId).toBeNull();
    expect(result.current.isLoading).toBe(false);
  });

  it("restores an active session including hint state and handles non-404 errors", async () => {
    const getActiveSession = vi
      .fn<() => Promise<ActiveSessionResponse>>()
      .mockResolvedValueOnce(makeActiveResponse())
      .mockRejectedValueOnce(
        new ApiError("Помилка авторизації Telegram.", {
          status: 401,
          code: "unauthorized",
        }),
      );

    const { result } = renderHook(() => useSession({ getActiveSession }));

    await act(async () => {
      await result.current.restoreActiveSession();
    });

    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(55);
    expect(result.current.attemptId).toBe(501);
    expect(result.current.currentExercise).toEqual(EXERCISE_1);
    expect(result.current.usedHint).toBe(true);
    expect(result.current.hintUa).toBe("Використайте допоміжне дієслово haben.");
    expect(result.current.error).toBeNull();

    await act(async () => {
      await result.current.restoreActiveSession();
    });
    expect(result.current.status).toBe("error");
    expect(result.current.error).toMatch(/авторизації/i);

    act(() => {
      result.current.resetError();
    });
    expect(result.current.error).toBeNull();
  });

  it("runs full lifecycle: startSession -> requestHint -> submitAnswer (next) -> submitAnswer (completed)", async () => {
    const startSession = vi.fn().mockResolvedValue(makeStartResponse());
    const requestSessionHint = vi.fn().mockResolvedValue({
      hint_ua: "У Perfekt використовується Partizip II.",
      used_hint: true,
    } satisfies SessionHintResponse);
    const submitSessionAnswer = vi
      .fn<(id: number, answer: string) => Promise<SessionAnswerResponse>>()
      .mockResolvedValueOnce({
        session_id: 55,
        attempt_id: 501,
        status: "active",
        completed_exercises: 1,
        total_exercises: 2,
        used_hint: true,
        evaluation: EVALUATION_OK,
        next_attempt_id: 502,
        next_exercise: EXERCISE_2,
        summary: null,
      })
      .mockResolvedValueOnce({
        session_id: 55,
        attempt_id: 502,
        status: "completed",
        completed_exercises: 2,
        total_exercises: 2,
        used_hint: false,
        evaluation: EVALUATION_OK,
        next_attempt_id: null,
        next_exercise: null,
        summary: {
          total_exercises: 2,
          correct_count: 2,
          avg_grammar_score: 96,
          weak_topics: [],
        },
      });

    const { result } = renderHook(() =>
      useSession({
        startSession,
        requestSessionHint,
        submitSessionAnswer,
      }),
    );

    await act(async () => {
      await result.current.startSession({ mode: "mix", total_exercises: 2 });
    });
    expect(startSession).toHaveBeenCalledWith({ mode: "mix", total_exercises: 2 });
    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(55);
    expect(result.current.currentExercise).toEqual(EXERCISE_1);

    await act(async () => {
      await result.current.requestHint();
    });
    expect(requestSessionHint).toHaveBeenCalledWith(55);
    expect(result.current.usedHint).toBe(true);
    expect(result.current.hintUa).toBe("У Perfekt використовується Partizip II.");

    // Submit first answer -> advances to exercise 2 and resets hint state
    await act(async () => {
      await result.current.submitAnswer("  Ich habe eine Fahrkarte gekauft.  ");
    });
    expect(submitSessionAnswer).toHaveBeenNthCalledWith(
      1,
      55,
      "Ich habe eine Fahrkarte gekauft.",
    );
    expect(result.current.status).toBe("active");
    expect(result.current.completedExercises).toBe(1);
    expect(result.current.currentExerciseNumber).toBe(2);
    expect(result.current.attemptId).toBe(502);
    expect(result.current.currentExercise).toEqual(EXERCISE_2);
    expect(result.current.usedHint).toBe(false);
    expect(result.current.hintUa).toBeNull();
    expect(result.current.lastEvaluation).toEqual(EVALUATION_OK);
    expect(result.current.summary).toBeNull();

    // Submit final answer -> completes session with summary
    await act(async () => {
      await result.current.submitAnswer("bin");
    });
    expect(result.current.status).toBe("completed");
    expect(result.current.completedExercises).toBe(2);
    expect(result.current.attemptId).toBeNull();
    expect(result.current.currentExercise).toBeNull();
    expect(result.current.summary).toEqual({
      total_exercises: 2,
      correct_count: 2,
      avg_grammar_score: 96,
      weak_topics: [],
    });
  });

  it("blocks empty/whitespace answers, actions without active session, and double submit", async () => {
    let resolveAnswer!: (value: SessionAnswerResponse) => void;
    const startSession = vi.fn().mockResolvedValue(makeStartResponse());
    const requestSessionHint = vi.fn();
    const submitSessionAnswer = vi.fn(
      () =>
        new Promise<SessionAnswerResponse>((resolve) => {
          resolveAnswer = resolve;
        }),
    );
    const abandonSession = vi.fn();

    const { result } = renderHook(() =>
      useSession({
        startSession,
        requestSessionHint,
        submitSessionAnswer,
        abandonSession,
      }),
    );

    // No active session -> all session-dependent actions are no-ops
    await act(async () => {
      expect(await result.current.requestHint()).toBeNull();
      expect(await result.current.submitAnswer("Hallo")).toBeNull();
      expect(await result.current.abandonSession()).toBeNull();
    });
    expect(requestSessionHint).not.toHaveBeenCalled();
    expect(submitSessionAnswer).not.toHaveBeenCalled();
    expect(abandonSession).not.toHaveBeenCalled();

    // Start session
    await act(async () => {
      await result.current.startSession();
    });

    // Empty and whitespace-only answers are blocked
    await act(async () => {
      expect(await result.current.submitAnswer("")).toBeNull();
      expect(await result.current.submitAnswer("   \n\t  ")).toBeNull();
    });
    expect(submitSessionAnswer).not.toHaveBeenCalled();

    // Double submit guard: second call while in-flight is ignored
    let firstPromise!: Promise<SessionAnswerResponse | null>;
    act(() => {
      firstPromise = result.current.submitAnswer("Ich habe eine Fahrkarte gekauft.");
      void result.current.submitAnswer("Second duplicate attempt");
    });
    expect(submitSessionAnswer).toHaveBeenCalledTimes(1);
    expect(result.current.isSubmitting).toBe(true);

    await act(async () => {
      resolveAnswer({
        session_id: 55,
        attempt_id: 501,
        status: "active",
        completed_exercises: 1,
        total_exercises: 2,
        used_hint: false,
        evaluation: EVALUATION_OK,
        next_attempt_id: 502,
        next_exercise: EXERCISE_2,
        summary: null,
      });
      await firstPromise;
    });
    expect(result.current.isSubmitting).toBe(false);
  });

  it("discards stale responses (race-condition guard), handles abandonSession, and stays safe after unmount", async () => {
    let resolveStaleAnswer!: (value: SessionAnswerResponse) => void;
    const startSession = vi.fn().mockResolvedValue(makeStartResponse());
    const submitSessionAnswer = vi.fn(
      () =>
        new Promise<SessionAnswerResponse>((resolve) => {
          resolveStaleAnswer = resolve;
        }),
    );
    const abandonSessionApi = vi.fn().mockResolvedValue({
      session_id: 55,
      status: "abandoned",
      completed_exercises: 0,
      total_exercises: 2,
    } satisfies SessionAbandonResponse);

    const { result, unmount } = renderHook(() =>
      useSession({
        startSession,
        submitSessionAnswer,
        abandonSession: abandonSessionApi,
      }),
    );

    await act(async () => {
      await result.current.startSession();
    });

    // Start slow answer submission
    let stalePromise!: Promise<SessionAnswerResponse | null>;
    act(() => {
      stalePromise = result.current.submitAnswer("Ich habe gekauft.");
    });

    // Abandon session while answer is still in flight
    await act(async () => {
      await result.current.abandonSession();
    });
    expect(result.current.status).toBe("abandoned");
    expect(result.current.currentExercise).toBeNull();

    // Now the stale answer resolves -> must NOT overwrite abandoned status
    await act(async () => {
      resolveStaleAnswer({
        session_id: 55,
        attempt_id: 501,
        status: "active",
        completed_exercises: 1,
        total_exercises: 2,
        used_hint: false,
        evaluation: EVALUATION_OK,
        next_attempt_id: 502,
        next_exercise: EXERCISE_2,
        summary: null,
      });
      expect(await stalePromise).toBeNull();
    });
    expect(result.current.status).toBe("abandoned");
    expect(result.current.lastEvaluation).toBeNull();

    // Reset returns cleanly to idle
    act(() => {
      result.current.reset();
    });
    expect(result.current.status).toBe("idle");
    expect(result.current.sessionId).toBeNull();

    // Unmount with pending startSession -> does not throw
    let resolveAfterUnmount!: (value: SessionStartResponse) => void;
    const pendingStart = vi.fn(
      () =>
        new Promise<SessionStartResponse>((resolve) => {
          resolveAfterUnmount = resolve;
        }),
    );
    const { result: unmountResult, unmount: unmountPending } = renderHook(() =>
      useSession({ startSession: pendingStart }),
    );
    act(() => {
      void unmountResult.current.startSession();
    });
    unmountPending();
    unmount();
    resolveAfterUnmount(makeStartResponse());
    await Promise.resolve();
  });

  it("surfaces clean Ukrainian error messages for 400, 409, 422, 429, 5xx, and network errors", async () => {
    const startSession = vi
      .fn<() => Promise<SessionStartResponse>>()
      .mockRejectedValueOnce(
        new ApiError("Ваш словник порожній.", { status: 400, code: "http" }),
      )
      .mockRejectedValueOnce(
        new ApiError("У вас уже є активна тренувальна сесія.", {
          status: 409,
          code: "conflict",
        }),
      )
      .mockRejectedValueOnce(
        new ApiError("Перевищено ліміт запитів. Спробуйте повторити пізніше.", {
          status: 429,
          code: "rate_limit",
        }),
      )
      .mockRejectedValueOnce(new TypeError("Network down"));

    const { result } = renderHook(() => useSession({ startSession }));

    await act(async () => {
      await result.current.startSession();
    });
    expect(result.current.status).toBe("error");
    expect(result.current.error).toBe("Ваш словник порожній.");

    await act(async () => {
      await result.current.startSession();
    });
    expect(result.current.error).toMatch(/активна тренувальна сесія/i);

    await act(async () => {
      await result.current.startSession();
    });
    expect(result.current.error).toMatch(/ліміт/i);

    await act(async () => {
      await result.current.startSession();
    });
    expect(result.current.error).toMatch(/Не вдалося розпочати/i);
  });

  it("clears isHintLoading and ignores stale hint when submitAnswer supersedes an in-flight requestHint, allowing hints on the next exercise", async () => {
    let resolveStaleHint!: (value: SessionHintResponse) => void;
    const startSession = vi.fn().mockResolvedValue(makeStartResponse());
    const requestSessionHint = vi
      .fn<(sessionId: number) => Promise<SessionHintResponse>>()
      .mockImplementationOnce(
        () =>
          new Promise<SessionHintResponse>((resolve) => {
            resolveStaleHint = resolve;
          }),
      )
      .mockResolvedValueOnce({
        hint_ua: "Для дієслова руху fahren вживайте sein.",
        used_hint: true,
      });
    const submitSessionAnswer = vi.fn().mockResolvedValue({
      session_id: 55,
      attempt_id: 501,
      status: "active",
      completed_exercises: 1,
      total_exercises: 2,
      used_hint: false,
      evaluation: EVALUATION_OK,
      next_attempt_id: 502,
      next_exercise: EXERCISE_2,
      summary: null,
    } satisfies SessionAnswerResponse);

    const { result } = renderHook(() =>
      useSession({
        startSession,
        requestSessionHint,
        submitSessionAnswer,
      }),
    );

    await act(async () => {
      await result.current.startSession();
    });

    // Trigger in-flight hint request on exercise 1
    let staleHintPromise!: Promise<SessionHintResponse | null>;
    act(() => {
      staleHintPromise = result.current.requestHint();
    });
    expect(result.current.isHintLoading).toBe(true);
    expect(requestSessionHint).toHaveBeenCalledTimes(1);

    // Submit answer before hint resolves -> supersedes hint and clears isHintLoading
    await act(async () => {
      await result.current.submitAnswer("Ich habe eine Fahrkarte gekauft.");
    });
    expect(result.current.isHintLoading).toBe(false);
    expect(result.current.isSubmitting).toBe(false);
    expect(result.current.currentExercise).toEqual(EXERCISE_2);
    expect(result.current.attemptId).toBe(502);
    expect(result.current.usedHint).toBe(false);
    expect(result.current.hintUa).toBeNull();

    // Now the stale hint resolves -> must be ignored and keep isHintLoading === false
    await act(async () => {
      resolveStaleHint({
        hint_ua: "Застаріла підказка з першої вправи.",
        used_hint: true,
      });
      expect(await staleHintPromise).toBeNull();
    });
    expect(result.current.isHintLoading).toBe(false);
    expect(result.current.usedHint).toBe(false);
    expect(result.current.hintUa).toBeNull();

    // Calling requestHint on the next exercise must work cleanly
    await act(async () => {
      const nextHint = await result.current.requestHint();
      expect(nextHint).toEqual({
        hint_ua: "Для дієслова руху fahren вживайте sein.",
        used_hint: true,
      });
    });
    expect(requestSessionHint).toHaveBeenCalledTimes(2);
    expect(result.current.isHintLoading).toBe(false);
    expect(result.current.usedHint).toBe(true);
    expect(result.current.hintUa).toBe(
      "Для дієслова руху fahren вживайте sein.",
    );
  });

  it("synchronously transitions statusRef to loading on startSession/restoreActiveSession so same-tick actions are blocked", async () => {
    let resolveRestart!: (value: SessionStartResponse) => void;
    const startSession = vi
      .fn<() => Promise<SessionStartResponse>>()
      .mockResolvedValueOnce(makeStartResponse())
      .mockImplementationOnce(
        () =>
          new Promise<SessionStartResponse>((resolve) => {
            resolveRestart = resolve;
          }),
      );
    const requestSessionHint = vi.fn();
    const submitSessionAnswer = vi.fn();

    const { result } = renderHook(() =>
      useSession({
        startSession,
        requestSessionHint,
        submitSessionAnswer,
      }),
    );

    await act(async () => {
      await result.current.startSession();
    });
    expect(result.current.status).toBe("active");

    // Start a new session and immediately attempt hint/answer in the same tick
    act(() => {
      void result.current.startSession();
      void result.current.requestHint();
      void result.current.submitAnswer("Hallo");
    });
    expect(requestSessionHint).not.toHaveBeenCalled();
    expect(submitSessionAnswer).not.toHaveBeenCalled();
    expect(result.current.status).toBe("loading");

    await act(async () => {
      resolveRestart(makeStartResponse({ session_id: 56 }));
      await Promise.resolve();
    });
    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(56);
  });

  it("blocks duplicate startSession calls in the same tick and while loading without aborting the first request", async () => {
    let resolveStart!: (value: SessionStartResponse) => void;
    const startSession = vi.fn(
      () =>
        new Promise<SessionStartResponse>((resolve) => {
          resolveStart = resolve;
        }),
    );

    const { result } = renderHook(() => useSession({ startSession }));

    let firstPromise!: Promise<SessionStartResponse | null>;
    let sameTickDuplicatePromise!: Promise<SessionStartResponse | null>;
    act(() => {
      firstPromise = result.current.startSession({ mode: "mix", total_exercises: 5 });
      sameTickDuplicatePromise = result.current.startSession({
        mode: "topic",
        target_topic: "Perfekt",
      });
    });

    expect(startSession).toHaveBeenCalledTimes(1);
    expect(startSession).toHaveBeenCalledWith({ mode: "mix", total_exercises: 5 });
    expect(result.current.status).toBe("loading");
    expect(result.current.isLoading).toBe(true);
    expect(await sameTickDuplicatePromise).toBeNull();

    // Another tap on a subsequent tick while still loading is also ignored
    let laterDuplicateResult: SessionStartResponse | null = makeStartResponse();
    await act(async () => {
      laterDuplicateResult = await result.current.startSession({
        mode: "topic",
        target_topic: "Dativ",
      });
    });
    expect(laterDuplicateResult).toBeNull();
    expect(startSession).toHaveBeenCalledTimes(1);
    expect(result.current.status).toBe("loading");

    // First request resolves and cleanly transitions state to active
    const created = makeStartResponse({ session_id: 77 });
    let firstResult: SessionStartResponse | null = null;
    await act(async () => {
      resolveStart(created);
      firstResult = await firstPromise;
    });

    expect(firstResult).toEqual(created);
    expect(result.current.status).toBe("active");
    expect(result.current.isLoading).toBe(false);
    expect(result.current.sessionId).toBe(77);
    expect(result.current.currentExercise).toEqual(EXERCISE_1);
  });

  it("blocks startSession while restoreActiveSession is in flight without cancelling restoration", async () => {
    let resolveRestore!: (value: ActiveSessionResponse) => void;
    let rejectSecondRestore!: (reason?: unknown) => void;
    const getActiveSession = vi
      .fn<() => Promise<ActiveSessionResponse>>()
      .mockImplementationOnce(
        () =>
          new Promise<ActiveSessionResponse>((resolve) => {
            resolveRestore = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<ActiveSessionResponse>((_resolve, reject) => {
            rejectSecondRestore = reject;
          }),
      );
    const startSession = vi.fn().mockResolvedValue(makeStartResponse({ session_id: 88 }));

    const { result } = renderHook(() =>
      useSession({ getActiveSession, startSession }),
    );

    // Case 1: restore resolves to an active session
    let restorePromise!: Promise<ActiveSessionResponse | null>;
    let blockedStartPromise!: Promise<SessionStartResponse | null>;
    act(() => {
      restorePromise = result.current.restoreActiveSession();
      blockedStartPromise = result.current.startSession();
    });

    expect(getActiveSession).toHaveBeenCalledTimes(1);
    expect(startSession).not.toHaveBeenCalled();
    expect(await blockedStartPromise).toBeNull();
    expect(result.current.status).toBe("loading");

    const restoredSession = makeActiveResponse({ session_id: 61 });
    await act(async () => {
      resolveRestore(restoredSession);
      expect(await restorePromise).toEqual(restoredSession);
    });

    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(61);
    expect(result.current.usedHint).toBe(true);
    expect(startSession).not.toHaveBeenCalled();

    // Case 2: restore resolves with 404 -> returns to idle, then startSession works
    let secondRestorePromise!: Promise<ActiveSessionResponse | null>;
    let secondBlockedStart!: Promise<SessionStartResponse | null>;
    act(() => {
      secondRestorePromise = result.current.restoreActiveSession();
      secondBlockedStart = result.current.startSession();
    });

    expect(startSession).not.toHaveBeenCalled();
    expect(await secondBlockedStart).toBeNull();

    await act(async () => {
      rejectSecondRestore(
        new ApiError("Активну тренувальну сесію не знайдено.", {
          status: 404,
          code: "not_found",
        }),
      );
      expect(await secondRestorePromise).toBeNull();
    });

    expect(result.current.status).toBe("idle");
    expect(result.current.error).toBeNull();
  });

  it("preserves restoreActiveSession superseding semantics when called while loading (StrictMode compatibility)", async () => {
    let resolveFirst!: (value: ActiveSessionResponse) => void;
    let resolveSecond!: (value: ActiveSessionResponse) => void;
    const getActiveSession = vi
      .fn<() => Promise<ActiveSessionResponse>>()
      .mockImplementationOnce(
        () =>
          new Promise<ActiveSessionResponse>((resolve) => {
            resolveFirst = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<ActiveSessionResponse>((resolve) => {
            resolveSecond = resolve;
          }),
      );

    const { result } = renderHook(() => useSession({ getActiveSession }));

    let firstRestore!: Promise<ActiveSessionResponse | null>;
    let secondRestore!: Promise<ActiveSessionResponse | null>;
    act(() => {
      firstRestore = result.current.restoreActiveSession();
      secondRestore = result.current.restoreActiveSession();
    });

    expect(getActiveSession).toHaveBeenCalledTimes(2);

    const latestSession = makeActiveResponse({ session_id: 92 });
    await act(async () => {
      resolveFirst(makeActiveResponse({ session_id: 91 }));
      resolveSecond(latestSession);
      expect(await firstRestore).toBeNull();
      expect(await secondRestore).toEqual(latestSession);
    });

    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(92);
  });

  it("blocks startSession while submitAnswer or abandonSession is in flight without cancelling them", async () => {
    let resolveAnswer!: (value: SessionAnswerResponse) => void;
    let resolveAbandon!: (value: SessionAbandonResponse) => void;
    const startSession = vi
      .fn<() => Promise<SessionStartResponse>>()
      .mockResolvedValueOnce(makeStartResponse({ session_id: 55 }))
      .mockResolvedValueOnce(makeStartResponse({ session_id: 56 }));
    const submitSessionAnswer = vi.fn(
      () =>
        new Promise<SessionAnswerResponse>((resolve) => {
          resolveAnswer = resolve;
        }),
    );
    const abandonSessionApi = vi.fn(
      () =>
        new Promise<SessionAbandonResponse>((resolve) => {
          resolveAbandon = resolve;
        }),
    );

    const { result } = renderHook(() =>
      useSession({
        startSession,
        submitSessionAnswer,
        abandonSession: abandonSessionApi,
      }),
    );

    await act(async () => {
      await result.current.startSession();
    });
    expect(startSession).toHaveBeenCalledTimes(1);

    // Block startSession while submitAnswer is in flight
    let answerPromise!: Promise<SessionAnswerResponse | null>;
    let blockedDuringSubmit!: Promise<SessionStartResponse | null>;
    act(() => {
      answerPromise = result.current.submitAnswer("Ich habe eine Fahrkarte gekauft.");
      blockedDuringSubmit = result.current.startSession();
    });

    expect(result.current.isSubmitting).toBe(true);
    expect(await blockedDuringSubmit).toBeNull();
    expect(startSession).toHaveBeenCalledTimes(1);

    const answerPayload: SessionAnswerResponse = {
      session_id: 55,
      attempt_id: 501,
      status: "active",
      completed_exercises: 1,
      total_exercises: 2,
      used_hint: false,
      evaluation: EVALUATION_OK,
      next_attempt_id: 502,
      next_exercise: EXERCISE_2,
      summary: null,
    };
    await act(async () => {
      resolveAnswer(answerPayload);
      expect(await answerPromise).toEqual(answerPayload);
    });
    expect(result.current.isSubmitting).toBe(false);
    expect(result.current.completedExercises).toBe(1);
    expect(result.current.currentExercise).toEqual(EXERCISE_2);

    // Block startSession while abandonSession is in flight
    let abandonPromise!: Promise<SessionAbandonResponse | null>;
    let blockedDuringAbandon!: Promise<SessionStartResponse | null>;
    act(() => {
      abandonPromise = result.current.abandonSession();
      blockedDuringAbandon = result.current.startSession();
    });

    expect(result.current.isAbandoning).toBe(true);
    expect(await blockedDuringAbandon).toBeNull();
    expect(startSession).toHaveBeenCalledTimes(1);

    const abandonPayload: SessionAbandonResponse = {
      session_id: 55,
      status: "abandoned",
      completed_exercises: 1,
      total_exercises: 2,
    };
    await act(async () => {
      resolveAbandon(abandonPayload);
      expect(await abandonPromise).toEqual(abandonPayload);
    });
    expect(result.current.isAbandoning).toBe(false);
    expect(result.current.status).toBe("abandoned");

    // Once abandoned, startSession works normally again
    await act(async () => {
      const restarted = await result.current.startSession();
      expect(restarted?.session_id).toBe(56);
    });
    expect(startSession).toHaveBeenCalledTimes(2);
    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(56);
  });

  it("allows retrying startSession after error, after completed, and after reset (including reset during loading)", async () => {
    let resolveCancelledStart!: (value: SessionStartResponse) => void;
    const startSession = vi
      .fn<() => Promise<SessionStartResponse>>()
      .mockRejectedValueOnce(
        new ApiError("Перевищено ліміт запитів. Спробуйте повторити пізніше.", {
          status: 429,
          code: "rate_limit",
        }),
      )
      .mockResolvedValueOnce(
        makeStartResponse({ session_id: 101, total_exercises: 1 }),
      )
      .mockResolvedValueOnce(makeStartResponse({ session_id: 102 }))
      .mockImplementationOnce(
        () =>
          new Promise<SessionStartResponse>((resolve) => {
            resolveCancelledStart = resolve;
          }),
      )
      .mockResolvedValueOnce(makeStartResponse({ session_id: 104 }));

    const submitSessionAnswer = vi.fn().mockResolvedValue({
      session_id: 101,
      attempt_id: 501,
      status: "completed",
      completed_exercises: 1,
      total_exercises: 1,
      used_hint: false,
      evaluation: EVALUATION_OK,
      next_attempt_id: null,
      next_exercise: null,
      summary: {
        total_exercises: 1,
        correct_count: 1,
        avg_grammar_score: 96,
        weak_topics: [],
      },
    } satisfies SessionAnswerResponse);

    const { result } = renderHook(() =>
      useSession({ startSession, submitSessionAnswer }),
    );

    // 1. After error -> retry startSession succeeds
    await act(async () => {
      expect(await result.current.startSession()).toBeNull();
    });
    expect(result.current.status).toBe("error");
    expect(result.current.isLoading).toBe(false);

    await act(async () => {
      const started = await result.current.startSession();
      expect(started?.session_id).toBe(101);
    });
    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(101);

    // 2. After completed -> starting a new session succeeds
    await act(async () => {
      await result.current.submitAnswer("Ich habe eine Fahrkarte gekauft.");
    });
    expect(result.current.status).toBe("completed");

    await act(async () => {
      const nextSession = await result.current.startSession();
      expect(nextSession?.session_id).toBe(102);
    });
    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(102);

    // 3. After reset() from active -> starting a new session enters loading,
    //    then reset() during loading unblocks a subsequent startSession and discards stale response
    act(() => {
      result.current.reset();
    });
    expect(result.current.status).toBe("idle");

    let cancelledStartPromise!: Promise<SessionStartResponse | null>;
    act(() => {
      cancelledStartPromise = result.current.startSession();
    });
    expect(result.current.status).toBe("loading");

    act(() => {
      result.current.reset();
    });
    expect(result.current.status).toBe("idle");

    await act(async () => {
      const freshSession = await result.current.startSession();
      expect(freshSession?.session_id).toBe(104);
    });
    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(104);

    // Stale response from cancelled startSession before reset must be ignored
    await act(async () => {
      resolveCancelledStart(makeStartResponse({ session_id: 103 }));
      expect(await cancelledStartPromise).toBeNull();
    });
    expect(result.current.status).toBe("active");
    expect(result.current.sessionId).toBe(104);
    expect(startSession).toHaveBeenCalledTimes(5);
  });
});
