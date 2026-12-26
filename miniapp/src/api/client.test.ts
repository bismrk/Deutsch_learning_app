import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, createApiClient, getCardCategories } from "./client";
import type { NextCardResponse, WordListResponse } from "./types";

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
});
