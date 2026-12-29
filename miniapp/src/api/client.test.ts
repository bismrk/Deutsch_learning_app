import { afterEach, describe, expect, it, vi } from "vitest";

import {
  abandonSession,
  ApiError,
  createApiClient,
  getActiveSession,
  getCardCategories,
  requestSessionHint,
  reviewCard,
  startSession,
  submitSessionAnswer,
} from "./client";
import type {
  ActiveSessionResponse,
  NextCardResponse,
  SessionAbandonResponse,
  SessionAnswerResponse,
  SessionHintResponse,
  SessionStartResponse,
  WordListResponse,
} from "./types";

function makeJsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("api/client", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    delete window.Telegram;
  });

  it("attaches Authorization: tma <initData> when initData is non-empty", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      makeJsonResponse({
        telegram_id: 1001,
        level: "A2",
        exercises_per_set: 5,
        theme: "dark",
        sheets_url: null,
        reminder_hour: 19,
        timezone: "Europe/Kyiv",
        daily_llm_calls: 0,
        created_at: "2026-11-24T10:00:00Z",
      }),
    );

    const client = createApiClient({
      getInitData: () => "user=%7B%22id%22%3A1001%7D&auth_date=1700000000&hash=sig",
      fetchImpl: fetchMock,
    });

    const profile = await client.getMe();

    expect(profile.telegram_id).toBe(1001);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/api/users/me");
    expect(init?.method).toBe("GET");
    const headers = new Headers(init?.headers);
    expect(headers.get("Authorization")).toBe(
      "tma user=%7B%22id%22%3A1001%7D&auth_date=1700000000&hash=sig",
    );
  });

  it("omits Authorization header when initData is missing, undefined, or whitespace", async () => {
    for (const emptyValue of [undefined, null, "", "   "]) {
      const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
        makeJsonResponse({ items: [], total: 0 }),
      );
      const client = createApiClient({
        getInitData: () => emptyValue,
        fetchImpl: fetchMock,
      });

      await client.getWords();

      const [, init] = fetchMock.mock.calls[0]!;
      const headers = new Headers(init?.headers);
      expect(headers.has("Authorization")).toBe(false);
    }
  });

  it("handles 204 No Content on deleteWord without calling response.json()", async () => {
    const jsonSpy = vi.fn(() => {
      throw new Error("response.json() must not be called for 204");
    });
    const mockResponse = {
      ok: true,
      status: 204,
      headers: new Headers(),
      json: jsonSpy,
    } as unknown as Response;

    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(mockResponse);
    const client = createApiClient({
      getInitData: () => "valid_init_data",
      fetchImpl: fetchMock,
    });

    await expect(client.deleteWord(42)).resolves.toBeUndefined();
    expect(jsonSpy).not.toHaveBeenCalled();

    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/api/words/42");
    expect(init?.method).toBe("DELETE");
  });

  it("builds query parameters and payloads for typed API methods", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        makeJsonResponse({
          telegram_id: 1,
          level: "B1",
          exercises_per_set: 7,
          theme: "light",
          sheets_url: null,
          reminder_hour: 19,
          timezone: "Europe/Kyiv",
          daily_llm_calls: 2,
          created_at: "2026-11-24T10:00:00Z",
        }),
      )
      .mockResolvedValueOnce(makeJsonResponse({ axes: [], weak_topics: [] }))
      .mockResolvedValueOnce(makeJsonResponse({ items: [], total: 0 }))
      .mockResolvedValueOnce(
        makeJsonResponse({ imported: 2, duplicates: 0, skipped: 0 }),
      )
      .mockResolvedValueOnce(
        makeJsonResponse({ imported: 3, duplicates: 1, skipped: 0 }),
      );

    const client = createApiClient({
      getInitData: () => "tok",
      fetchImpl: fetchMock,
    });

    await client.updateSettings({ theme: "light", level: "B1" });
    await client.getRadarStats();
    await client.getWords({ search: "der Zug", limit: 20, offset: 40 });
    await client.importWordsText("der Zug - потяг");
    await client.syncSheets("https://docs.google.com/spreadsheets/d/123/edit");

    expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/users/settings");
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("PATCH");
    expect(fetchMock.mock.calls[0]?.[1]?.body).toBe(
      JSON.stringify({ theme: "light", level: "B1" }),
    );

    expect(fetchMock.mock.calls[1]?.[0]).toBe("/api/stats/radar");
    expect(fetchMock.mock.calls[2]?.[0]).toBe(
      "/api/words?search=der+Zug&limit=20&offset=40",
    );

    expect(fetchMock.mock.calls[3]?.[0]).toBe("/api/words/import");
    expect(fetchMock.mock.calls[3]?.[1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[3]?.[1]?.body).toBe(
      JSON.stringify({ text: "der Zug - потяг" }),
    );

    expect(fetchMock.mock.calls[4]?.[0]).toBe("/api/words/sync-sheets");
    expect(fetchMock.mock.calls[4]?.[1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[4]?.[1]?.body).toBe(
      JSON.stringify({
        sheets_url: "https://docs.google.com/spreadsheets/d/123/edit",
      }),
    );
  });

  it("sends getNextCard query params and reviewCard payload with Authorization header", async () => {
    const sampleNext: NextCardResponse = {
      card: {
        word_id: 77,
        word_de: "der Zug",
        translation_ua: "потяг",
        translation_en: "train",
        part_of_speech: "noun",
        partizip_ii: null,
        cefr_level: "A1",
        example_de: "Der **Zug** fährt um 8 Uhr ab.",
        grammar_note: null,
        state: 0,
        stability: 0,
        difficulty: 0,
        due_at: "2026-11-29T10:00:00Z",
        reps: 0,
        lapses: 0,
        last_review: null,
        interval_previews: [
          { rating: 1, interval_seconds: 60, label_ua: "1 хв" },
          { rating: 2, interval_seconds: 300, label_ua: "5 хв" },
          { rating: 3, interval_seconds: 600, label_ua: "10 хв" },
          { rating: 4, interval_seconds: 345600, label_ua: "4 дн" },
        ],
      },
      due_count: 1,
      new_count: 2,
      total_words: 3,
      is_practice_ahead: false,
    };
    const sampleReview = {
      word_id: 77,
      rating: 3,
      state: 1,
      stability: 2.1,
      difficulty: 5.0,
      due_at: "2026-11-29T10:10:00Z",
      reps: 1,
      lapses: 0,
      last_review: "2026-11-29T10:00:00Z",
      next_interval_label_ua: "10 хв",
    };

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse(sampleNext))
      .mockResolvedValueOnce(makeJsonResponse(sampleNext))
      .mockResolvedValueOnce(makeJsonResponse({ ...sampleNext, is_practice_ahead: true }))
      .mockResolvedValueOnce(makeJsonResponse({ ...sampleNext, is_practice_ahead: true }))
      .mockResolvedValueOnce(makeJsonResponse({ ...sampleNext, is_practice_ahead: true }))
      .mockResolvedValueOnce(makeJsonResponse(sampleReview));

    const client = createApiClient({
      getInitData: () => "card_init_data",
      fetchImpl: fetchMock,
    });

    await client.getNextCard();
    await client.getNextCard({ category: "verb" });
    await client.getNextCard({ practiceAhead: true });
    await client.getNextCard({ practiceAhead: true, excludeWordId: 77 });
    await client.getNextCard({
      category: "noun",
      practiceAhead: true,
      excludeWordId: 77,
    });
    const review = await client.reviewCard(77, 3);

    expect(review.next_interval_label_ua).toBe("10 хв");

    expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/cards/next");
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe("GET");
    expect(
      new Headers(fetchMock.mock.calls[0]?.[1]?.headers).get("Authorization"),
    ).toBe("tma card_init_data");

    expect(fetchMock.mock.calls[1]?.[0]).toBe("/api/cards/next?category=verb");
    expect(fetchMock.mock.calls[2]?.[0]).toBe(
      "/api/cards/next?practice_ahead=true",
    );
    expect(fetchMock.mock.calls[3]?.[0]).toBe(
      "/api/cards/next?practice_ahead=true&exclude_word_id=77",
    );
    expect(fetchMock.mock.calls[4]?.[0]).toBe(
      "/api/cards/next?category=noun&practice_ahead=true&exclude_word_id=77",
    );

    expect(fetchMock.mock.calls[5]?.[0]).toBe("/api/cards/77/review");
    expect(fetchMock.mock.calls[5]?.[1]?.method).toBe("POST");
    expect(fetchMock.mock.calls[5]?.[1]?.body).toBe(
      JSON.stringify({ rating: 3 }),
    );
    expect(
      new Headers(fetchMock.mock.calls[5]?.[1]?.headers).get("Authorization"),
    ).toBe("tma card_init_data");
  });

  it("fetches GET /api/cards/categories with optional Authorization header and named export", async () => {
    const sampleCategories = {
      categories: [
        {
          category: "noun" as const,
          label_ua: "Іменники",
          total_words: 10,
          due_count: 3,
          new_count: 2,
        },
        {
          category: "verb" as const,
          label_ua: "Дієслова",
          total_words: 5,
          due_count: 1,
          new_count: 4,
        },
        {
          category: "adjective" as const,
          label_ua: "Прикметники",
          total_words: 0,
          due_count: 0,
          new_count: 0,
        },
        {
          category: "other" as const,
          label_ua: "Інше",
          total_words: 2,
          due_count: 0,
          new_count: 1,
        },
      ],
      total_words: 17,
    };

    const fetchWithAuth = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse(sampleCategories));
    const authClient = createApiClient({
      getInitData: () => "cat_init_data",
      fetchImpl: fetchWithAuth,
    });

    const result = await authClient.getCardCategories();
    expect(result).toEqual(sampleCategories);
    expect(fetchWithAuth.mock.calls[0]?.[0]).toBe("/api/cards/categories");
    expect(fetchWithAuth.mock.calls[0]?.[1]?.method).toBe("GET");
    expect(
      new Headers(fetchWithAuth.mock.calls[0]?.[1]?.headers).get("Authorization"),
    ).toBe("tma cat_init_data");

    const fetchWithoutAuth = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse(sampleCategories));
    const anonClient = createApiClient({
      getInitData: () => "   ",
      fetchImpl: fetchWithoutAuth,
    });

    await anonClient.getCardCategories();
    expect(
      new Headers(fetchWithoutAuth.mock.calls[0]?.[1]?.headers).has(
        "Authorization",
      ),
    ).toBe(false);

    // Named export delegates to default apiClient
    const globalFetch = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse(sampleCategories));
    vi.stubGlobal("fetch", globalFetch);
    const viaExport = await getCardCategories();
    expect(viaExport).toEqual(sampleCategories);
    expect(globalFetch.mock.calls[0]?.[0]).toBe("/api/cards/categories");
    vi.unstubAllGlobals();
  });

  it("maps 401, 422, 429, 5xx, and network errors from getCardCategories to typed ApiError", async () => {
    const httpCases: Array<{
      status: number;
      detail: string;
      code: ApiError["code"];
    }> = [
      { status: 401, detail: "Invalid initData", code: "unauthorized" },
      { status: 422, detail: "Некоректний запит", code: "validation" },
      { status: 429, detail: "Rate limit", code: "rate_limit" },
      { status: 500, detail: "Internal error", code: "server" },
      { status: 503, detail: "Unavailable", code: "server" },
    ];

    for (const testCase of httpCases) {
      const fetchMock = vi
        .fn<typeof fetch>()
        .mockResolvedValue(
          makeJsonResponse({ detail: testCase.detail }, testCase.status),
        );
      const client = createApiClient({
        getInitData: () => "tok",
        fetchImpl: fetchMock,
      });

      await expect(client.getCardCategories()).rejects.toSatisfy(
        (error: unknown) => {
          expect(error).toBeInstanceOf(ApiError);
          const apiError = error as ApiError;
          expect(apiError.status).toBe(testCase.status);
          expect(apiError.code).toBe(testCase.code);
          expect(apiError.detail).toBe(testCase.detail);
          return true;
        },
      );
    }

    const networkFetch = vi
      .fn<typeof fetch>()
      .mockRejectedValue(new TypeError("Offline"));
    const networkClient = createApiClient({
      getInitData: () => "tok",
      fetchImpl: networkFetch,
    });

    await expect(networkClient.getCardCategories()).rejects.toSatisfy(
      (error: unknown) => {
        expect(error).toBeInstanceOf(ApiError);
        const apiError = error as ApiError;
        expect(apiError.status).toBe(0);
        expect(apiError.code).toBe("network");
        return true;
      },
    );
  });

  it("throws typed ApiError with Ukrainian messages for 401, 422, 429, 500, and network failures", async () => {
    const cases: Array<{
      status: number;
      body?: unknown;
      expectedCode: ApiError["code"];
      messagePattern: RegExp;
    }> = [
      {
        status: 401,
        body: { detail: "Invalid credentials" },
        expectedCode: "unauthorized",
        messagePattern: /авторизації/i,
      },
      {
        status: 422,
        body: { detail: "Некоректний часовий пояс." },
        expectedCode: "validation",
        messagePattern: /Некоректний часовий пояс/,
      },
      {
        status: 422,
        body: { detail: [{ loc: ["body", "level"], msg: "Input error" }] },
        expectedCode: "validation",
        messagePattern: /Некоректні дані запиту/,
      },
      {
        status: 429,
        body: { detail: "Rate limit" },
        expectedCode: "rate_limit",
        messagePattern: /ліміт/i,
      },
      {
        status: 500,
        body: { detail: "Internal error" },
        expectedCode: "server",
        messagePattern: /Помилка сервера/i,
      },
      {
        status: 503,
        body: { detail: "Service unavailable" },
        expectedCode: "server",
        messagePattern: /Помилка сервера/i,
      },
    ];

    for (const testCase of cases) {
      const fetchMock = vi
        .fn<typeof fetch>()
        .mockResolvedValue(makeJsonResponse(testCase.body, testCase.status));
      const client = createApiClient({
        getInitData: () => "valid",
        fetchImpl: fetchMock,
      });

      await expect(client.getMe()).rejects.toSatisfy((error: unknown) => {
        expect(error).toBeInstanceOf(ApiError);
        const apiError = error as ApiError;
        expect(apiError.status).toBe(testCase.status);
        expect(apiError.code).toBe(testCase.expectedCode);
        expect(apiError.message).toMatch(testCase.messagePattern);
        return true;
      });
    }

    const networkFetch = vi
      .fn<typeof fetch>()
      .mockRejectedValue(new TypeError("Failed to fetch"));
    const networkClient = createApiClient({
      getInitData: () => "valid",
      fetchImpl: networkFetch,
    });

    await expect(networkClient.getMe()).rejects.toSatisfy((error: unknown) => {
      expect(error).toBeInstanceOf(ApiError);
      const apiError = error as ApiError;
      expect(apiError.status).toBe(0);
      expect(apiError.code).toBe("network");
      expect(apiError.message).toMatch(/з'єднання/i);
      return true;
    });
  });

  it("calls POST /api/words/enrich-partizip with optional limit, Authorization header, and no body", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        makeJsonResponse({ processed: 30, verbs_updated: 12, remaining: 45 }),
      )
      .mockResolvedValueOnce(
        makeJsonResponse({ processed: 45, verbs_updated: 18, remaining: 0 }),
      );

    const client = createApiClient({
      getInitData: () => "enrich_init_data",
      fetchImpl: fetchMock,
    });

    const first = await client.enrichPartizip();
    const second = await client.enrichPartizip(100);

    expect(first).toEqual({ processed: 30, verbs_updated: 12, remaining: 45 });
    expect(second).toEqual({ processed: 45, verbs_updated: 18, remaining: 0 });

    const [firstUrl, firstInit] = fetchMock.mock.calls[0]!;
    expect(firstUrl).toBe("/api/words/enrich-partizip");
    expect(firstInit?.method).toBe("POST");
    expect(firstInit?.body).toBeUndefined();
    const firstHeaders = new Headers(firstInit?.headers);
    expect(firstHeaders.get("Authorization")).toBe("tma enrich_init_data");
    expect(firstHeaders.has("Content-Type")).toBe(false);

    const [secondUrl, secondInit] = fetchMock.mock.calls[1]!;
    expect(secondUrl).toBe("/api/words/enrich-partizip?limit=100");
    expect(secondInit?.method).toBe("POST");
    expect(secondInit?.body).toBeUndefined();
    expect(new Headers(secondInit?.headers).get("Authorization")).toBe(
      "tma enrich_init_data",
    );
  });

  it("maps 401, 429, 502, 503, and network errors from enrichPartizip to typed ApiError", async () => {
    const httpCases: Array<{
      status: number;
      detail: string;
      code: ApiError["code"];
    }> = [
      { status: 401, detail: "Invalid initData", code: "unauthorized" },
      { status: 429, detail: "Денний ліміт AI-запитів вичерпано.", code: "rate_limit" },
      { status: 502, detail: "AI-сервіс повернув некоректну відповідь.", code: "server" },
      { status: 503, detail: "AI-сервіс тимчасово недоступний.", code: "server" },
    ];

    for (const testCase of httpCases) {
      const fetchMock = vi
        .fn<typeof fetch>()
        .mockResolvedValue(
          makeJsonResponse({ detail: testCase.detail }, testCase.status),
        );
      const client = createApiClient({
        getInitData: () => "tok",
        fetchImpl: fetchMock,
      });

      await expect(client.enrichPartizip()).rejects.toSatisfy((error: unknown) => {
        expect(error).toBeInstanceOf(ApiError);
        const apiError = error as ApiError;
        expect(apiError.status).toBe(testCase.status);
        expect(apiError.code).toBe(testCase.code);
        expect(apiError.detail).toBe(testCase.detail);
        return true;
      });
    }

    const networkFetch = vi
      .fn<typeof fetch>()
      .mockRejectedValue(new TypeError("Offline"));
    const networkClient = createApiClient({
      getInitData: () => "tok",
      fetchImpl: networkFetch,
    });

    await expect(networkClient.enrichPartizip()).rejects.toSatisfy(
      (error: unknown) => {
        expect(error).toBeInstanceOf(ApiError);
        const apiError = error as ApiError;
        expect(apiError.status).toBe(0);
        expect(apiError.code).toBe("network");
        return true;
      },
    );
  });

  it("preserves grammar_note (non-empty string and null) in getNextCard and getWords responses", async () => {
    const verbNextResponse: NextCardResponse = {
      card: {
        word_id: 88,
        word_de: "sich freuen",
        translation_ua: "радіти",
        translation_en: "to be happy",
        part_of_speech: "verb",
        partizip_ii: "hat sich gefreut",
        cefr_level: "A2",
        example_de: "Ich **freue** mich auf das Wochenende.",
        grammar_note: "reflexiv (sich freuen) + auf + Akkusativ / über + Akkusativ",
        state: 0,
        stability: 0,
        difficulty: 0,
        due_at: "2026-11-29T10:00:00Z",
        reps: 0,
        lapses: 0,
        last_review: null,
        interval_previews: [
          { rating: 1, interval_seconds: 60, label_ua: "1 хв" },
          { rating: 2, interval_seconds: 300, label_ua: "5 хв" },
          { rating: 3, interval_seconds: 600, label_ua: "10 хв" },
          { rating: 4, interval_seconds: 345600, label_ua: "4 дн" },
        ],
      },
      due_count: 1,
      new_count: 1,
      total_words: 2,
      is_practice_ahead: false,
    };

    const wordsResponse: WordListResponse = {
      items: [
        {
          id: 88,
          word_de: "sich freuen",
          translation_ua: "радіти",
          translation_en: "to be happy",
          part_of_speech: "verb",
          partizip_ii: "hat sich gefreut",
          cefr_level: "A2",
          example_de: "Ich **freue** mich auf das Wochenende.",
          grammar_note: "reflexiv (sich freuen) + auf + Akkusativ",
          source: "text",
          state: 0,
          stability: 0,
          difficulty: 0,
          due_at: "2026-11-29T10:00:00Z",
          reps: 0,
          lapses: 0,
        },
        {
          id: 89,
          word_de: "der Zug",
          translation_ua: "потяг",
          translation_en: null,
          part_of_speech: "noun",
          partizip_ii: null,
          cefr_level: "A1",
          example_de: null,
          grammar_note: null,
          source: "text",
          state: 0,
          stability: 0,
          difficulty: 0,
          due_at: null,
          reps: 0,
          lapses: 0,
        },
      ],
      total: 2,
    };

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse(verbNextResponse))
      .mockResolvedValueOnce(makeJsonResponse(wordsResponse));

    const client = createApiClient({
      getInitData: () => "grammar_init_data",
      fetchImpl: fetchMock,
    });

    const nextCard = await client.getNextCard({ category: "verb" });
    expect(nextCard.card?.grammar_note).toBe(
      "reflexiv (sich freuen) + auf + Akkusativ / über + Akkusativ",
    );

    const words = await client.getWords();
    expect(words.items[0]?.grammar_note).toBe(
      "reflexiv (sich freuen) + auf + Akkusativ",
    );
    expect(words.items[1]?.grammar_note).toBeNull();
  });

  it("preserves translation_en (non-empty string and null) in getNextCard and getWords responses", async () => {
    const withEnglishNext: NextCardResponse = {
      card: {
        word_id: 91,
        word_de: "die Spätschicht",
        translation_ua: "Вечірня зміна",
        translation_en: "Late shift",
        part_of_speech: "noun",
        partizip_ii: null,
        cefr_level: "B1",
        example_de: null,
        grammar_note: null,
        state: 0,
        stability: 0,
        difficulty: 0,
        due_at: "2026-11-29T10:00:00Z",
        reps: 0,
        lapses: 0,
        last_review: null,
        interval_previews: [
          { rating: 1, interval_seconds: 60, label_ua: "1 хв" },
          { rating: 2, interval_seconds: 300, label_ua: "5 хв" },
          { rating: 3, interval_seconds: 600, label_ua: "10 хв" },
          { rating: 4, interval_seconds: 345600, label_ua: "4 дн" },
        ],
      },
      due_count: 1,
      new_count: 1,
      total_words: 2,
      is_practice_ahead: false,
    };

    const withoutEnglishNext: NextCardResponse = {
      ...withEnglishNext,
      card: {
        ...withEnglishNext.card!,
        word_id: 92,
        word_de: "der Zug",
        translation_ua: "потяг",
        translation_en: null,
      },
    };

    const wordsResponse: WordListResponse = {
      items: [
        {
          id: 91,
          word_de: "die Spätschicht",
          translation_ua: "Вечірня зміна",
          translation_en: "Late shift",
          part_of_speech: "noun",
          partizip_ii: null,
          cefr_level: "B1",
          example_de: null,
          grammar_note: null,
          source: "sheets",
          state: 0,
          stability: 0,
          difficulty: 0,
          due_at: "2026-11-29T10:00:00Z",
          reps: 0,
          lapses: 0,
        },
        {
          id: 92,
          word_de: "der Zug",
          translation_ua: "потяг",
          translation_en: null,
          part_of_speech: "noun",
          partizip_ii: null,
          cefr_level: "A1",
          example_de: null,
          grammar_note: null,
          source: "text",
          state: 0,
          stability: 0,
          difficulty: 0,
          due_at: null,
          reps: 0,
          lapses: 0,
        },
      ],
      total: 2,
    };

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse(withEnglishNext))
      .mockResolvedValueOnce(makeJsonResponse(withoutEnglishNext))
      .mockResolvedValueOnce(makeJsonResponse(wordsResponse));

    const client = createApiClient({
      getInitData: () => "en_init_data",
      fetchImpl: fetchMock,
    });

    const firstCard = await client.getNextCard({ category: "noun" });
    expect(firstCard.card?.translation_en).toBe("Late shift");

    const secondCard = await client.getNextCard({ category: "noun" });
    expect(secondCard.card?.translation_en).toBeNull();

    const words = await client.getWords();
    expect(words.items[0]?.translation_en).toBe("Late shift");
    expect(words.items[1]?.translation_en).toBeNull();
  });

  it("calls all 5 session endpoints with proper paths, payloads, Authorization, and Content-Type handling", async () => {
    const sampleExercise = {
      exercise_type: "translation" as const,
      level: "A2" as const,
      grammar_topic: "Perfekt",
      target_word_ids: [10],
      instruction_ua: "Перекладіть речення німецькою.",
      task_text: "Я поїхав потягом.",
    };
    const startResponse: SessionStartResponse = {
      session_id: 42,
      mode: "topic",
      target_topic: "Perfekt",
      total_exercises: 5,
      completed_exercises: 0,
      current_exercise_number: 1,
      status: "active",
      created_at: "2026-12-01T10:00:00Z",
      attempt_id: 100,
      used_hint: false,
      exercise: sampleExercise,
    };
    const activeResponse: ActiveSessionResponse = {
      ...startResponse,
      used_hint: true,
      hint_ua: "Використайте допоміжне дієслово sein.",
    };
    const hintResponse: SessionHintResponse = {
      hint_ua: "Використайте допоміжне дієслово sein.",
      used_hint: true,
    };
    const answerResponse: SessionAnswerResponse = {
      session_id: 42,
      attempt_id: 100,
      status: "active",
      completed_exercises: 1,
      total_exercises: 5,
      used_hint: true,
      evaluation: {
        is_correct: true,
        grammar_score: 95,
        corrected_answer: "Ich bin mit dem Zug gefahren.",
        word_ratings: [
          {
            word_id: 10,
            word_de: "der Zug",
            fsrs_rating: 2,
            note_ua: "Використано підказку.",
          },
        ],
        errors: [],
        youtube_topic: "Perfekt mit sein und haben",
        summary_ua: "Чудова робота!",
      },
      next_attempt_id: 101,
      next_exercise: {
        ...sampleExercise,
        exercise_type: "fill_blank",
        task_text: "Ich ___ nach Berlin gefahren.",
      },
      summary: null,
    };
    const abandonResponse: SessionAbandonResponse = {
      session_id: 42,
      status: "abandoned",
      completed_exercises: 1,
      total_exercises: 5,
    };

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse(startResponse, 201))
      .mockResolvedValueOnce(makeJsonResponse(startResponse, 201))
      .mockResolvedValueOnce(makeJsonResponse(activeResponse))
      .mockResolvedValueOnce(makeJsonResponse(hintResponse))
      .mockResolvedValueOnce(makeJsonResponse(answerResponse))
      .mockResolvedValueOnce(makeJsonResponse(abandonResponse));

    const client = createApiClient({
      getInitData: () => "session_init_data",
      fetchImpl: fetchMock,
    });

    await client.startSession();
    await client.startSession({
      mode: "topic",
      target_topic: "Perfekt",
      total_exercises: 5,
    });
    const active = await client.getActiveSession();
    const hint = await client.requestSessionHint(42);
    const answer = await client.submitSessionAnswer(
      42,
      "Ich bin mit dem Zug gefahren.",
    );
    const abandoned = await client.abandonSession(42);

    expect(active.hint_ua).toBe("Використайте допоміжне дієслово sein.");
    expect(hint.used_hint).toBe(true);
    expect(answer.evaluation.grammar_score).toBe(95);
    expect(abandoned.status).toBe("abandoned");

    // 1. startSession() without payload -> no Content-Type, no body
    const [startEmptyUrl, startEmptyInit] = fetchMock.mock.calls[0]!;
    expect(startEmptyUrl).toBe("/api/sessions/start");
    expect(startEmptyInit?.method).toBe("POST");
    expect(startEmptyInit?.body).toBeUndefined();
    const startEmptyHeaders = new Headers(startEmptyInit?.headers);
    expect(startEmptyHeaders.get("Authorization")).toBe("tma session_init_data");
    expect(startEmptyHeaders.has("Content-Type")).toBe(false);

    // 2. startSession(payload) -> JSON body + Content-Type
    const [startUrl, startInit] = fetchMock.mock.calls[1]!;
    expect(startUrl).toBe("/api/sessions/start");
    expect(startInit?.method).toBe("POST");
    expect(startInit?.body).toBe(
      JSON.stringify({
        mode: "topic",
        target_topic: "Perfekt",
        total_exercises: 5,
      }),
    );
    expect(new Headers(startInit?.headers).get("Content-Type")).toBe(
      "application/json",
    );

    // 3. getActiveSession() -> GET, no Content-Type
    const [activeUrl, activeInit] = fetchMock.mock.calls[2]!;
    expect(activeUrl).toBe("/api/sessions/active");
    expect(activeInit?.method).toBe("GET");
    expect(new Headers(activeInit?.headers).has("Content-Type")).toBe(false);
    expect(new Headers(activeInit?.headers).get("Authorization")).toBe(
      "tma session_init_data",
    );

    // 4. requestSessionHint(42) -> POST /sessions/42/hint, no body/Content-Type
    const [hintUrl, hintInit] = fetchMock.mock.calls[3]!;
    expect(hintUrl).toBe("/api/sessions/42/hint");
    expect(hintInit?.method).toBe("POST");
    expect(hintInit?.body).toBeUndefined();
    expect(new Headers(hintInit?.headers).has("Content-Type")).toBe(false);

    // 5. submitSessionAnswer(42, text) -> POST /sessions/42/answer with { user_answer } (no attempt_id key)
    const [answerUrl, answerInit] = fetchMock.mock.calls[4]!;
    expect(answerUrl).toBe("/api/sessions/42/answer");
    expect(answerInit?.method).toBe("POST");
    expect(answerInit?.body).toBe(
      JSON.stringify({ user_answer: "Ich bin mit dem Zug gefahren." }),
    );
    expect(
      Object.prototype.hasOwnProperty.call(
        JSON.parse(String(answerInit?.body)),
        "attempt_id",
      ),
    ).toBe(false);
    expect(new Headers(answerInit?.headers).get("Content-Type")).toBe(
      "application/json",
    );

    // 6. abandonSession(42) -> POST /sessions/42/abandon, no body/Content-Type
    const [abandonUrl, abandonInit] = fetchMock.mock.calls[5]!;
    expect(abandonUrl).toBe("/api/sessions/42/abandon");
    expect(abandonInit?.method).toBe("POST");
    expect(abandonInit?.body).toBeUndefined();
    expect(new Headers(abandonInit?.headers).has("Content-Type")).toBe(false);
  });

  it("includes attempt_id in submitSessionAnswer body when provided and omits it when undefined (client and named export)", async () => {
    const sampleAnswerResponse: SessionAnswerResponse = {
      session_id: 42,
      attempt_id: 100,
      status: "completed",
      completed_exercises: 1,
      total_exercises: 1,
      used_hint: false,
      evaluation: {
        is_correct: true,
        grammar_score: 100,
        corrected_answer: "Ich bin mit dem Zug gefahren.",
        word_ratings: [],
        errors: [],
        youtube_topic: "Perfekt",
        summary_ua: "Відмінно!",
      },
      next_attempt_id: null,
      next_exercise: null,
      summary: {
        total_exercises: 1,
        correct_count: 1,
        avg_grammar_score: 100,
        weak_topics: [],
      },
    };

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse(sampleAnswerResponse))
      .mockResolvedValueOnce(makeJsonResponse(sampleAnswerResponse))
      .mockResolvedValueOnce(makeJsonResponse(sampleAnswerResponse));

    const client = createApiClient({
      getInitData: () => "attempt_init_data",
      fetchImpl: fetchMock,
    });

    await client.submitSessionAnswer(42, "Ich bin mit dem Zug gefahren.", 100);
    await client.submitSessionAnswer(42, "Ich bin mit dem Zug gefahren.");
    await client.submitSessionAnswer(
      42,
      "Ich bin mit dem Zug gefahren.",
      undefined,
    );

    // 1. With attemptId -> includes both user_answer and attempt_id
    const [withIdUrl, withIdInit] = fetchMock.mock.calls[0]!;
    expect(withIdUrl).toBe("/api/sessions/42/answer");
    expect(withIdInit?.method).toBe("POST");
    expect(new Headers(withIdInit?.headers).get("Content-Type")).toBe(
      "application/json",
    );
    expect(new Headers(withIdInit?.headers).get("Authorization")).toBe(
      "tma attempt_init_data",
    );
    expect(withIdInit?.body).toBe(
      JSON.stringify({
        user_answer: "Ich bin mit dem Zug gefahren.",
        attempt_id: 100,
      }),
    );

    // 2. Without attemptId (2 args) -> omits attempt_id key completely
    const [, withoutIdInit] = fetchMock.mock.calls[1]!;
    expect(new Headers(withoutIdInit?.headers).get("Content-Type")).toBe(
      "application/json",
    );
    const parsedWithoutId = JSON.parse(String(withoutIdInit?.body)) as Record<
      string,
      unknown
    >;
    expect(parsedWithoutId).toEqual({
      user_answer: "Ich bin mit dem Zug gefahren.",
    });
    expect("attempt_id" in parsedWithoutId).toBe(false);

    // 3. Explicit undefined -> omits attempt_id key completely
    const [, explicitUndefInit] = fetchMock.mock.calls[2]!;
    const parsedExplicitUndef = JSON.parse(
      String(explicitUndefInit?.body),
    ) as Record<string, unknown>;
    expect(parsedExplicitUndef).toEqual({
      user_answer: "Ich bin mit dem Zug gefahren.",
    });
    expect("attempt_id" in parsedExplicitUndef).toBe(false);

    // 4. Named export forwards attemptId when provided and omits when undefined
    const globalFetch = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse(sampleAnswerResponse))
      .mockResolvedValueOnce(makeJsonResponse(sampleAnswerResponse));
    vi.stubGlobal("fetch", globalFetch);
    try {
      await submitSessionAnswer(42, "Hallo.", 255);
      await submitSessionAnswer(42, "Hallo.");

      expect(globalFetch.mock.calls[0]?.[0]).toBe("/api/sessions/42/answer");
      expect(
        new Headers(globalFetch.mock.calls[0]?.[1]?.headers).get(
          "Content-Type",
        ),
      ).toBe("application/json");
      expect(globalFetch.mock.calls[0]?.[1]?.body).toBe(
        JSON.stringify({ user_answer: "Hallo.", attempt_id: 255 }),
      );

      const namedWithoutId = JSON.parse(
        String(globalFetch.mock.calls[1]?.[1]?.body),
      ) as Record<string, unknown>;
      expect(namedWithoutId).toEqual({ user_answer: "Hallo." });
      expect("attempt_id" in namedWithoutId).toBe(false);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("omits Authorization header for session methods when initData is empty and exposes working named exports", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        makeJsonResponse({
          session_id: 7,
          mode: "mix",
          target_topic: null,
          total_exercises: 3,
          completed_exercises: 0,
          current_exercise_number: 1,
          status: "active",
          created_at: "2026-12-01T10:00:00Z",
          attempt_id: 1,
          used_hint: false,
          exercise: {
            exercise_type: "translation",
            level: "A1",
            grammar_topic: "Präsens",
            target_word_ids: [1],
            instruction_ua: "Перекладіть.",
            task_text: "Привіт.",
          },
        }),
      )
      .mockResolvedValueOnce(
        makeJsonResponse({
          session_id: 7,
          mode: "mix",
          target_topic: null,
          total_exercises: 3,
          completed_exercises: 0,
          current_exercise_number: 1,
          status: "active",
          created_at: "2026-12-01T10:00:00Z",
          attempt_id: 1,
          used_hint: false,
          exercise: {
            exercise_type: "translation",
            level: "A1",
            grammar_topic: "Präsens",
            target_word_ids: [1],
            instruction_ua: "Перекладіть.",
            task_text: "Привіт.",
          },
        }),
      )
      .mockResolvedValueOnce(
        makeJsonResponse({ hint_ua: "Підказка", used_hint: true }),
      )
      .mockResolvedValueOnce(
        makeJsonResponse({
          session_id: 7,
          attempt_id: 1,
          status: "completed",
          completed_exercises: 1,
          total_exercises: 1,
          used_hint: true,
          evaluation: {
            is_correct: true,
            grammar_score: 100,
            corrected_answer: "Hallo.",
            word_ratings: [],
            errors: [],
            youtube_topic: "",
            summary_ua: "Супер!",
          },
          next_attempt_id: null,
          next_exercise: null,
          summary: {
            total_exercises: 1,
            correct_count: 1,
            avg_grammar_score: 100,
            weak_topics: [],
          },
        }),
      )
      .mockResolvedValueOnce(
        makeJsonResponse({
          session_id: 7,
          status: "abandoned",
          completed_exercises: 0,
          total_exercises: 3,
        }),
      );

    vi.stubGlobal("fetch", fetchMock);
    try {
      await startSession({ mode: "mix" });
      await getActiveSession();
      await requestSessionHint(7);
      await submitSessionAnswer(7, "Hallo.");
      await abandonSession(7);

      expect(fetchMock).toHaveBeenCalledTimes(5);
      for (const [, init] of fetchMock.mock.calls) {
        expect(new Headers(init?.headers).has("Authorization")).toBe(false);
      }
      expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/sessions/start");
      expect(fetchMock.mock.calls[1]?.[0]).toBe("/api/sessions/active");
      expect(fetchMock.mock.calls[2]?.[0]).toBe("/api/sessions/7/hint");
      expect(fetchMock.mock.calls[3]?.[0]).toBe("/api/sessions/7/answer");
      expect(fetchMock.mock.calls[4]?.[0]).toBe("/api/sessions/7/abandon");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("maps 400, 401, 404, 409, 422, 429, 5xx, and network errors on session endpoints to typed ApiError with Ukrainian messages", async () => {
    const cases: Array<{
      status: number;
      body?: unknown;
      expectedCode: ApiError["code"];
      messagePattern: RegExp;
    }> = [
      {
        status: 400,
        body: { detail: "Ваш словник порожній." },
        expectedCode: "http",
        messagePattern: /словник порожній/i,
      },
      {
        status: 400,
        body: {},
        expectedCode: "http",
        messagePattern: /Некоректний запит/i,
      },
      {
        status: 401,
        body: { detail: "Invalid initData" },
        expectedCode: "unauthorized",
        messagePattern: /авторизації/i,
      },
      {
        status: 404,
        body: { detail: "Активну тренувальну сесію не знайдено." },
        expectedCode: "not_found",
        messagePattern: /не знайдено/i,
      },
      {
        status: 404,
        body: {},
        expectedCode: "not_found",
        messagePattern: /не знайдено/i,
      },
      {
        status: 409,
        body: { detail: "У вас уже є активна тренувальна сесія." },
        expectedCode: "conflict",
        messagePattern: /активна тренувальна сесія/i,
      },
      {
        status: 409,
        body: {},
        expectedCode: "conflict",
        messagePattern: /Конфлікт стану/i,
      },
      {
        status: 422,
        body: { detail: "target_topic is required" },
        expectedCode: "validation",
        messagePattern: /target_topic/i,
      },
      {
        status: 429,
        body: { detail: "Daily limit exceeded" },
        expectedCode: "rate_limit",
        messagePattern: /ліміт/i,
      },
      {
        status: 502,
        body: { detail: "Bad gateway" },
        expectedCode: "server",
        messagePattern: /Помилка сервера/i,
      },
      {
        status: 503,
        body: { detail: "Unavailable" },
        expectedCode: "server",
        messagePattern: /Помилка сервера/i,
      },
    ];

    for (const testCase of cases) {
      const fetchMock = vi
        .fn<typeof fetch>()
        .mockResolvedValue(makeJsonResponse(testCase.body, testCase.status));
      const client = createApiClient({
        getInitData: () => "tok",
        fetchImpl: fetchMock,
      });

      await expect(client.startSession()).rejects.toSatisfy(
        (error: unknown) => {
          expect(error).toBeInstanceOf(ApiError);
          const apiError = error as ApiError;
          expect(apiError.status).toBe(testCase.status);
          expect(apiError.code).toBe(testCase.expectedCode);
          expect(apiError.message).toMatch(testCase.messagePattern);
          return true;
        },
      );
    }

    const networkFetch = vi
      .fn<typeof fetch>()
      .mockRejectedValue(new TypeError("Offline"));
    const networkClient = createApiClient({
      getInitData: () => "tok",
      fetchImpl: networkFetch,
    });

    await expect(networkClient.submitSessionAnswer(1, "Hallo")).rejects.toSatisfy(
      (error: unknown) => {
        expect(error).toBeInstanceOf(ApiError);
        const apiError = error as ApiError;
        expect(apiError.status).toBe(0);
        expect(apiError.code).toBe("network");
        expect(apiError.message).toMatch(/з'єднання/i);
        return true;
      },
    );
  });

  it("serializes, rounds, clamps, and omits duration_ms in reviewCard (client method and named export)", async () => {
    const sampleReview = {
      word_id: 77,
      rating: 3 as const,
      state: 1,
      stability: 2.1,
      difficulty: 5.0,
      due_at: "2026-12-01T10:10:00Z",
      reps: 1,
      lapses: 0,
      last_review: "2026-12-01T10:00:00Z",
      next_interval_label_ua: "10 хв",
    };

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockImplementation(async () => makeJsonResponse(sampleReview));

    const client = createApiClient({
      getInitData: () => "review_init_data",
      fetchImpl: fetchMock,
    });

    // 1. Omitted (2 args) -> no duration_ms key
    await client.reviewCard(77, 3);
    // 2. Explicit undefined -> no duration_ms key
    await client.reviewCard(77, 3, undefined);
    // 3. Zero -> duration_ms: 0
    await client.reviewCard(77, 2, 0);
    // 4. Valid integer -> preserved
    await client.reviewCard(77, 4, 4250);
    // 5. Float rounding (up and down) -> StrictInt-safe integers
    await client.reviewCard(77, 3, 1234.6);
    await client.reviewCard(77, 3, 1234.4);
    // 6. Negative numbers -> clamped to 0 (including -0.2 -> +0)
    await client.reviewCard(77, 1, -500);
    await client.reviewCard(77, 1, -0.2);
    // 7. Upper bound and > 3_600_000 -> clamped to 3_600_000
    await client.reviewCard(77, 3, 3_600_000);
    await client.reviewCard(77, 3, 5_000_000);
    // 8. Non-finite values -> key omitted completely
    await client.reviewCard(77, 3, Number.NaN);
    await client.reviewCard(77, 3, Number.POSITIVE_INFINITY);
    await client.reviewCard(77, 3, Number.NEGATIVE_INFINITY);

    const parsedBodies = fetchMock.mock.calls.map(([, init]) => {
      const headers = new Headers(init?.headers);
      expect(headers.get("Authorization")).toBe("tma review_init_data");
      expect(headers.get("Content-Type")).toBe("application/json");
      return JSON.parse(String(init?.body)) as Record<string, unknown>;
    });

    expect(parsedBodies[0]).toEqual({ rating: 3 });
    expect("duration_ms" in parsedBodies[0]!).toBe(false);

    expect(parsedBodies[1]).toEqual({ rating: 3 });
    expect("duration_ms" in parsedBodies[1]!).toBe(false);

    expect(parsedBodies[2]).toEqual({ rating: 2, duration_ms: 0 });
    expect(parsedBodies[3]).toEqual({ rating: 4, duration_ms: 4250 });
    expect(parsedBodies[4]).toEqual({ rating: 3, duration_ms: 1235 });
    expect(parsedBodies[5]).toEqual({ rating: 3, duration_ms: 1234 });
    expect(parsedBodies[6]).toEqual({ rating: 1, duration_ms: 0 });
    expect(parsedBodies[7]).toEqual({ rating: 1, duration_ms: 0 });
    expect(parsedBodies[8]).toEqual({ rating: 3, duration_ms: 3_600_000 });
    expect(parsedBodies[9]).toEqual({ rating: 3, duration_ms: 3_600_000 });

    for (const nonFiniteBody of [
      parsedBodies[10],
      parsedBodies[11],
      parsedBodies[12],
    ]) {
      expect(nonFiniteBody).toEqual({ rating: 3 });
      expect("duration_ms" in nonFiniteBody!).toBe(false);
    }

    // Named export reviewCard forwards optional durationMs with identical sanitization
    const globalFetch = vi
      .fn<typeof fetch>()
      .mockImplementation(async () => makeJsonResponse(sampleReview));
    vi.stubGlobal("fetch", globalFetch);
    window.Telegram = {
      WebApp: {
        initData: "named_export_init",
      },
    };
    try {
      await reviewCard(77, 3);
      await reviewCard(77, 3, 2500.7);
      await reviewCard(77, 2, -10);
      await reviewCard(77, 4, 9_999_999);
      await reviewCard(77, 1, Number.NaN);
      await reviewCard(77, 1, Number.POSITIVE_INFINITY);

      expect(globalFetch).toHaveBeenCalledTimes(6);
      for (const [url, init] of globalFetch.mock.calls) {
        expect(url).toBe("/api/cards/77/review");
        expect(init?.method).toBe("POST");
        expect(new Headers(init?.headers).get("Authorization")).toBe(
          "tma named_export_init",
        );
      }

      const namedBodies = globalFetch.mock.calls.map(
        ([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>,
      );
      expect(namedBodies[0]).toEqual({ rating: 3 });
      expect("duration_ms" in namedBodies[0]!).toBe(false);
      expect(namedBodies[1]).toEqual({ rating: 3, duration_ms: 2501 });
      expect(namedBodies[2]).toEqual({ rating: 2, duration_ms: 0 });
      expect(namedBodies[3]).toEqual({ rating: 4, duration_ms: 3_600_000 });
      expect(namedBodies[4]).toEqual({ rating: 1 });
      expect("duration_ms" in namedBodies[4]!).toBe(false);
      expect(namedBodies[5]).toEqual({ rating: 1 });
      expect("duration_ms" in namedBodies[5]!).toBe(false);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("maps 401, 404, 422, 5xx, and network errors from reviewCard to typed ApiError", async () => {
    const cases: Array<{
      status: number;
      detail: string;
      code: ApiError["code"];
    }> = [
      { status: 401, detail: "Invalid initData", code: "unauthorized" },
      { status: 404, detail: "Слово не знайдено.", code: "not_found" },
      { status: 422, detail: "Некоректний рейтинг.", code: "validation" },
      { status: 500, detail: "Internal error", code: "server" },
      { status: 503, detail: "Unavailable", code: "server" },
    ];

    for (const testCase of cases) {
      const fetchMock = vi
        .fn<typeof fetch>()
        .mockResolvedValue(
          makeJsonResponse({ detail: testCase.detail }, testCase.status),
        );
      const client = createApiClient({
        getInitData: () => "tok",
        fetchImpl: fetchMock,
      });

      await expect(client.reviewCard(77, 3, 1500)).rejects.toSatisfy(
        (error: unknown) => {
          expect(error).toBeInstanceOf(ApiError);
          const apiError = error as ApiError;
          expect(apiError.status).toBe(testCase.status);
          expect(apiError.code).toBe(testCase.code);
          expect(apiError.detail).toBe(testCase.detail);
          return true;
        },
      );
    }

    const networkFetch = vi
      .fn<typeof fetch>()
      .mockRejectedValue(new TypeError("Offline"));
    const networkClient = createApiClient({
      getInitData: () => "tok",
      fetchImpl: networkFetch,
    });

    await expect(networkClient.reviewCard(77, 3, 1500)).rejects.toSatisfy(
      (error: unknown) => {
        expect(error).toBeInstanceOf(ApiError);
        const apiError = error as ApiError;
        expect(apiError.status).toBe(0);
        expect(apiError.code).toBe("network");
        return true;
      },
    );
  });
});
