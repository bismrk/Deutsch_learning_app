import { getTelegramInitData } from "../telegram";
import type {
  ActiveSessionResponse,
  CardCategoriesResponse,
  CardRating,
  CardReviewRequest,
  CardReviewResponse,
  EnrichPartizipResponse,
  GetNextCardParams,
  GetWordsParams,
  NextCardResponse,
  RadarStatsResponse,
  SessionAbandonResponse,
  SessionAnswerRequest,
  SessionAnswerResponse,
  SessionHintResponse,
  SessionStartRequest,
  SessionStartResponse,
  SheetsSyncRequest,
  UserProfile,
  UserSettingsUpdate,
  WordImportResponse,
  WordListResponse,
} from "./types";

export type ApiErrorCode =
  | "unauthorized"
  | "validation"
  | "not_found"
  | "conflict"
  | "rate_limit"
  | "server"
  | "network"
  | "http";

export class ApiError extends Error {
  readonly status: number;
  readonly code: ApiErrorCode;
  readonly detail?: string;

  constructor(
    message: string,
    options: { status: number; code: ApiErrorCode; detail?: string },
  ) {
    super(message);
    this.name = "ApiError";
    this.status = options.status;
    this.code = options.code;
    this.detail = options.detail;
  }
}

export interface ApiClientOptions {
  baseUrl?: string;
  getInitData?: () => string | null | undefined;
  fetchImpl?: typeof fetch;
}

export interface ApiClient {
  getMe: () => Promise<UserProfile>;
  updateSettings: (payload: UserSettingsUpdate) => Promise<UserProfile>;
  getRadarStats: () => Promise<RadarStatsResponse>;
  getWords: (params?: GetWordsParams) => Promise<WordListResponse>;
  importWordsText: (text: string) => Promise<WordImportResponse>;
  syncSheets: (sheetsUrl?: string) => Promise<WordImportResponse>;
  enrichPartizip: (limit?: number) => Promise<EnrichPartizipResponse>;
  deleteWord: (wordId: number) => Promise<void>;
  getCardCategories: () => Promise<CardCategoriesResponse>;
  getNextCard: (params?: GetNextCardParams) => Promise<NextCardResponse>;
  reviewCard: (
    wordId: number,
    rating: CardRating,
    durationMs?: number,
  ) => Promise<CardReviewResponse>;
  startSession: (
    payload?: SessionStartRequest,
  ) => Promise<SessionStartResponse>;
  getActiveSession: () => Promise<ActiveSessionResponse>;
  requestSessionHint: (sessionId: number) => Promise<SessionHintResponse>;
  submitSessionAnswer: (
    sessionId: number,
    userAnswer: string,
    attemptId?: number,
  ) => Promise<SessionAnswerResponse>;
  abandonSession: (sessionId: number) => Promise<SessionAbandonResponse>;
}

const MAX_CARD_REVIEW_DURATION_MS = 3_600_000;

function normalizeDurationMs(durationMs?: number): number | undefined {
  if (typeof durationMs !== "number" || !Number.isFinite(durationMs)) {
    return undefined;
  }
  return Math.min(
    MAX_CARD_REVIEW_DURATION_MS,
    Math.max(0, Math.round(durationMs)),
  );
}

function normalizeInitData(raw: string | null | undefined): string | null {
  if (typeof raw !== "string") {
    return null;
  }
  const trimmed = raw.trim();
  return trimmed.length > 0 ? trimmed : null;
}

async function extractErrorDetail(response: Response): Promise<string | undefined> {
  try {
    const contentType = response.headers.get("content-type") ?? "";
    if (!contentType.includes("application/json")) {
      return undefined;
    }
    const payload: unknown = await response.json();
    if (
      payload &&
      typeof payload === "object" &&
      "detail" in payload &&
      typeof (payload as { detail: unknown }).detail === "string"
    ) {
      const detail = (payload as { detail: string }).detail.trim();
      return detail.length > 0 ? detail : undefined;
    }
    return undefined;
  } catch {
    return undefined;
  }
}

function mapHttpError(status: number, detail?: string): ApiError {
  if (status === 400) {
    return new ApiError(
      detail ?? "Некоректний запит. Перевірте введені дані.",
      { status, code: "http", detail },
    );
  }
  if (status === 401) {
    return new ApiError(
      "Помилка авторизації Telegram. Відкрийте застосунок повторно з бота.",
      { status, code: "unauthorized", detail },
    );
  }
  if (status === 404) {
    return new ApiError(detail ?? "Запитуваний ресурс не знайдено.", {
      status,
      code: "not_found",
      detail,
    });
  }
  if (status === 409) {
    return new ApiError(
      detail ?? "Конфлікт стану. Оновіть дані та спробуйте ще раз.",
      { status, code: "conflict", detail },
    );
  }
  if (status === 422) {
    return new ApiError(
      detail ?? "Некоректні дані запиту. Перевірте введені значення.",
      { status, code: "validation", detail },
    );
  }
  if (status === 429) {
    return new ApiError(
      "Перевищено ліміт запитів. Спробуйте повторити пізніше.",
      { status, code: "rate_limit", detail },
    );
  }
  if (status >= 500) {
    return new ApiError(
      "Помилка сервера. Спробуйте ще раз трохи згодом.",
      { status, code: "server", detail },
    );
  }
  return new ApiError(detail ?? "Не вдалося виконати запит.", {
    status,
    code: "http",
    detail,
  });
}

export function createApiClient(options: ApiClientOptions = {}): ApiClient {
  const baseUrl = (options.baseUrl ?? "/api").replace(/\/+$/, "");
  const getInitData = options.getInitData ?? getTelegramInitData;

  async function request<T>(
    path: string,
    init: { method?: string; body?: unknown } = {},
  ): Promise<T> {
    const fetchFn = options.fetchImpl ?? globalThis.fetch;
    const headers = new Headers();
    headers.set("Accept", "application/json");

    const initData = normalizeInitData(getInitData());
    if (initData !== null) {
      headers.set("Authorization", `tma ${initData}`);
    }

    let serializedBody: string | undefined;
    if (init.body !== undefined) {
      headers.set("Content-Type", "application/json");
      serializedBody = JSON.stringify(init.body);
    }

    let response: Response;
    try {
      response = await fetchFn(`${baseUrl}${path}`, {
        method: init.method ?? "GET",
        headers,
        body: serializedBody,
      });
    } catch {
      throw new ApiError(
        "Немає з'єднання із сервером. Перевірте інтернет і спробуйте ще раз.",
        { status: 0, code: "network" },
      );
    }

    if (!response.ok) {
      const detail = await extractErrorDetail(response);
      throw mapHttpError(response.status, detail);
    }

    if (response.status === 204) {
      return undefined as T;
    }

    try {
      return (await response.json()) as T;
    } catch {
      throw new ApiError("Отримано некоректну відповідь від сервера.", {
        status: response.status,
        code: "server",
      });
    }
  }

  return {
    getMe: () => request<UserProfile>("/users/me"),

    updateSettings: (payload: UserSettingsUpdate) =>
      request<UserProfile>("/users/settings", {
        method: "PATCH",
        body: payload,
      }),

    getRadarStats: () => request<RadarStatsResponse>("/stats/radar"),

    getWords: (params?: GetWordsParams) => {
      const query = new URLSearchParams();
      if (params?.search !== undefined && params.search.trim().length > 0) {
        query.set("search", params.search.trim());
      }
      if (params?.limit !== undefined) {
        query.set("limit", String(params.limit));
      }
      if (params?.offset !== undefined) {
        query.set("offset", String(params.offset));
      }
      const suffix = query.toString();
      return request<WordListResponse>(suffix ? `/words?${suffix}` : "/words");
    },

    importWordsText: (text: string) =>
      request<WordImportResponse>("/words/import", {
        method: "POST",
        body: { text },
      }),

    syncSheets: (sheetsUrl?: string) => {
      const body: SheetsSyncRequest | undefined =
        sheetsUrl !== undefined ? { sheets_url: sheetsUrl } : undefined;
      return request<WordImportResponse>("/words/sync-sheets", {
        method: "POST",
        body,
      });
    },

    enrichPartizip: (limit?: number) => {
      const query = new URLSearchParams();
      if (limit !== undefined) {
        query.set("limit", String(limit));
      }
      const suffix = query.toString();
      return request<EnrichPartizipResponse>(
        suffix ? `/words/enrich-partizip?${suffix}` : "/words/enrich-partizip",
        {
          method: "POST",
        },
      );
    },

    deleteWord: (wordId: number) =>
      request<void>(`/words/${encodeURIComponent(String(wordId))}`, {
        method: "DELETE",
      }),

    getCardCategories: () =>
      request<CardCategoriesResponse>("/cards/categories"),

    getNextCard: (params?: GetNextCardParams) => {
      const query = new URLSearchParams();
      if (params?.category !== undefined) {
        query.set("category", params.category);
      }
      if (params?.practiceAhead === true) {
        query.set("practice_ahead", "true");
      }
      if (params?.excludeWordId !== undefined) {
        query.set("exclude_word_id", String(params.excludeWordId));
      }
      const suffix = query.toString();
      return request<NextCardResponse>(
        suffix ? `/cards/next?${suffix}` : "/cards/next",
      );
    },

    reviewCard: (wordId: number, rating: CardRating, durationMs?: number) => {
      const normalizedDurationMs = normalizeDurationMs(durationMs);
      const body: CardReviewRequest =
        normalizedDurationMs !== undefined
          ? { rating, duration_ms: normalizedDurationMs }
          : { rating };
      return request<CardReviewResponse>(
        `/cards/${encodeURIComponent(String(wordId))}/review`,
        {
          method: "POST",
          body,
        },
      );
    },

    startSession: (payload?: SessionStartRequest) =>
      request<SessionStartResponse>("/sessions/start", {
        method: "POST",
        ...(payload !== undefined ? { body: payload } : {}),
      }),

    getActiveSession: () => request<ActiveSessionResponse>("/sessions/active"),

    requestSessionHint: (sessionId: number) =>
      request<SessionHintResponse>(
        `/sessions/${encodeURIComponent(String(sessionId))}/hint`,
        {
          method: "POST",
        },
      ),

    submitSessionAnswer: (
      sessionId: number,
      userAnswer: string,
      attemptId?: number,
    ) => {
      const body: SessionAnswerRequest =
        attemptId !== undefined
          ? { user_answer: userAnswer, attempt_id: attemptId }
          : { user_answer: userAnswer };
      return request<SessionAnswerResponse>(
        `/sessions/${encodeURIComponent(String(sessionId))}/answer`,
        {
          method: "POST",
          body,
        },
      );
    },

    abandonSession: (sessionId: number) =>
      request<SessionAbandonResponse>(
        `/sessions/${encodeURIComponent(String(sessionId))}/abandon`,
        {
          method: "POST",
        },
      ),
  };
}

export const apiClient = createApiClient();

export const getMe = () => apiClient.getMe();
export const updateSettings = (payload: UserSettingsUpdate) =>
  apiClient.updateSettings(payload);
export const getRadarStats = () => apiClient.getRadarStats();
export const getWords = (params?: GetWordsParams) => apiClient.getWords(params);
export const importWordsText = (text: string) => apiClient.importWordsText(text);
export const syncSheets = (sheetsUrl?: string) => apiClient.syncSheets(sheetsUrl);
export const enrichPartizip = (limit?: number) => apiClient.enrichPartizip(limit);
export const deleteWord = (wordId: number) => apiClient.deleteWord(wordId);
export const getCardCategories = () => apiClient.getCardCategories();
export const getNextCard = (params?: GetNextCardParams) =>
  apiClient.getNextCard(params);
export const reviewCard = (
  wordId: number,
  rating: CardRating,
  durationMs?: number,
) => apiClient.reviewCard(wordId, rating, durationMs);
export const startSession = (payload?: SessionStartRequest) =>
  apiClient.startSession(payload);
export const getActiveSession = () => apiClient.getActiveSession();
export const requestSessionHint = (sessionId: number) =>
  apiClient.requestSessionHint(sessionId);
export const submitSessionAnswer = (
  sessionId: number,
  userAnswer: string,
  attemptId?: number,
) => apiClient.submitSessionAnswer(sessionId, userAnswer, attemptId);
export const abandonSession = (sessionId: number) =>
  apiClient.abandonSession(sessionId);
