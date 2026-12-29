import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import type {
  EnrichPartizipResponse,
  WordItem,
  WordListResponse,
} from "../api/types";
import {
  DictionaryPage,
  formatEnrichPartizipSummary,
  formatWordsCount,
  getFsrsBadge,
} from "./DictionaryPage";

function makeJsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeNoContentResponse(): Response {
  return new Response(null, { status: 204 });
}

function setDocumentVisibility(state: DocumentVisibilityState): void {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
}

const SAMPLE_WORDS: WordItem[] = [
  {
    id: 1,
    word_de: "der Zug",
    translation_ua: "потяг",
    translation_en: "train",
    part_of_speech: "noun",
    partizip_ii: null,
    cefr_level: "A1",
    example_de: "Der **Zug** kommt pünktlich an.",
    grammar_note: null,
    source: "text",
    state: 0,
    stability: 0,
    difficulty: 0,
    due_at: "2020-01-01T00:00:00Z",
    reps: 0,
    lapses: 0,
  },
  {
    id: 2,
    word_de: "die Verspätung",
    translation_ua: "затримка",
    translation_en: "delay",
    part_of_speech: "noun",
    partizip_ii: null,
    cefr_level: "A2",
    example_de: "Der Zug hat heute eine **Verspätung**.",
    grammar_note: null,
    source: "sheets",
    state: 2,
    stability: 5.5,
    difficulty: 4.2,
    due_at: "2020-01-01T00:00:00Z",
    reps: 3,
    lapses: 1,
  },
  {
    id: 3,
    word_de: "das Treffen",
    translation_ua: "зустріч",
    translation_en: null,
    part_of_speech: "noun",
    partizip_ii: null,
    cefr_level: "A2",
    example_de: null,
    grammar_note: null,
    source: "text",
    state: 2,
    stability: 30,
    difficulty: 3.1,
    due_at: "2099-01-01T00:00:00Z",
    reps: 6,
    lapses: 0,
  },
  {
    id: 4,
    word_de: "sich beeilen",
    translation_ua: "поспішати",
    translation_en: "to hurry",
    part_of_speech: "verb",
    partizip_ii: "hat sich beeilt",
    cefr_level: "B1",
    example_de: "Wir müssen uns **beeilen**.",
    grammar_note: "reflexiv (sich beeilen)",
    source: "text",
    state: 1,
    stability: 1.2,
    difficulty: 5.0,
    due_at: "2099-01-01T00:00:00Z",
    reps: 1,
    lapses: 0,
  },
];

const SAMPLE_LIST: WordListResponse = {
  items: SAMPLE_WORDS,
  total: SAMPLE_WORDS.length,
};

describe("DictionaryPage", () => {
  beforeEach(() => {
    delete window.Telegram;
    setDocumentVisibility("visible");
  });

  afterEach(() => {
    cleanup();
    setDocumentVisibility("visible");
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    delete window.Telegram;
  });

  it("classifies FSRS badges deterministically for new, due, learning, and mastered cards", () => {
    const fixedNowMs = Date.parse("2026-11-24T12:00:00Z");

    expect(getFsrsBadge(SAMPLE_WORDS[0]!, fixedNowMs)).toEqual({
      key: "new",
      label: "Нове",
    });
    expect(getFsrsBadge(SAMPLE_WORDS[1]!, fixedNowMs)).toEqual({
      key: "due",
      label: "Дозріло",
    });
    expect(getFsrsBadge(SAMPLE_WORDS[2]!, fixedNowMs)).toEqual({
      key: "mastered",
      label: "Закріплене",
    });
    expect(getFsrsBadge(SAMPLE_WORDS[3]!, fixedNowMs)).toEqual({
      key: "learning",
      label: "Вивчається",
    });

    expect(formatWordsCount(1)).toBe("1 слово");
    expect(formatWordsCount(2)).toBe("2 слова");
    expect(formatWordsCount(5)).toBe("5 слів");
    expect(formatWordsCount(11)).toBe("11 слів");
    expect(formatWordsCount(21)).toBe("21 слово");
  });

  it("renders loading state and then word items with Ukrainian FSRS badges", async () => {
    let resolveWords: ((response: Response) => void) | undefined;
    const fetchMock = vi.fn<typeof fetch>(
      () =>
        new Promise<Response>((resolve) => {
          resolveWords = resolve;
        }),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(<DictionaryPage />);

    const statusRegion = screen.getByRole("status");
    expect(statusRegion.getAttribute("aria-busy")).toBe("true");
    expect(screen.getByText("Завантажуємо словник…")).toBeTruthy();

    resolveWords?.(makeJsonResponse(SAMPLE_LIST));

    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/words");

    const list = screen.getByRole("list", { name: "Список слів у словнику" });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(4);

    expect(within(items[0]!).getByText("Нове")).toBeTruthy();
    expect(within(items[1]!).getByText("Дозріло")).toBeTruthy();
    expect(within(items[2]!).getByText("Закріплене")).toBeTruthy();
    expect(within(items[3]!).getByText("Вивчається")).toBeTruthy();

    // Partizip II shown for verbs that have it, and omitted for null entries
    expect(items[0]!.querySelector(".word-partizip")).toBeNull();
    expect(items[1]!.querySelector(".word-partizip")).toBeNull();
    expect(items[2]!.querySelector(".word-partizip")).toBeNull();
    expect(within(items[3]!).getByText("hat sich beeilt")).toBeTruthy();
  });

  it("renders API error state with retry button and recovers on retry", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse({ detail: "Server down" }, 500))
      .mockResolvedValueOnce(makeJsonResponse(SAMPLE_LIST));
    vi.stubGlobal("fetch", fetchMock);

    render(<DictionaryPage />);

    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });
    expect(screen.getByText(/Помилка сервера/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Спробувати ще раз" }));

    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("renders empty dictionary state with hint to add first words", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(makeJsonResponse({ items: [], total: 0 }));
    vi.stubGlobal("fetch", fetchMock);

    render(<DictionaryPage />);

    await waitFor(() => {
      expect(
        screen.getByRole("heading", { name: "Словник поки що порожній" }),
      ).toBeTruthy();
    });
    expect(
      screen.getByText(/Додайте перші німецькі слова через форму вище/),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Очистити пошук" })).toBeNull();
  });

  it("searches words, distinguishes empty search result from empty dictionary, and clears search", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/api/words") {
        return makeJsonResponse(SAMPLE_LIST);
      }
      if (url === "/api/words?search=Bahnhof") {
        return makeJsonResponse({ items: [], total: 0 });
      }
      if (url === "/api/words?search=%D0%BF%D0%BE%D1%82%D1%8F%D0%B3") {
        return makeJsonResponse({ items: [SAMPLE_WORDS[0]!], total: 1 });
      }
      throw new Error(`Unexpected URL: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<DictionaryPage />);

    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });

    const searchInput = screen.getByLabelText("Пошук у словнику");

    // Search by Ukrainian translation
    fireEvent.change(searchInput, { target: { value: "потяг" } });
    fireEvent.submit(searchInput.closest("form")!);

    await waitFor(() => {
      expect(screen.getByText("1 слово")).toBeTruthy();
    });
    expect(screen.getByText("der Zug")).toBeTruthy();
    expect(screen.queryByText("die Verspätung")).toBeNull();

    // Search with no matches -> empty search result state (not empty dictionary)
    fireEvent.change(searchInput, { target: { value: "Bahnhof" } });
    fireEvent.submit(searchInput.closest("form")!);

    await waitFor(() => {
      expect(
        screen.getByRole("heading", { name: "Нічого не знайдено" }),
      ).toBeTruthy();
    });
    expect(
      screen.getByText(/За запитом «Bahnhof» у словнику немає збігів/),
    ).toBeTruthy();
    expect(screen.queryByText("Словник поки що порожній")).toBeNull();

    // Clear search button restores full dictionary
    const clearButtons = screen.getAllByRole("button", {
      name: "Очистити пошук",
    });
    fireEvent.click(clearButtons[clearButtons.length - 1]!);

    await waitFor(() => {
      expect(screen.getByText("die Verspätung")).toBeTruthy();
    });
    expect((searchInput as HTMLInputElement).value).toBe("");
  });

  it("handles quick-add import with summary, validation, and double-submit guard", async () => {
    let resolveImport: ((response: Response) => void) | undefined;
    let wordsFetchCount = 0;

    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/words" && (init?.method ?? "GET") === "GET") {
        wordsFetchCount += 1;
        return makeJsonResponse(
          wordsFetchCount === 1
            ? { items: [], total: 0 }
            : { items: [SAMPLE_WORDS[0]!], total: 1 },
        );
      }
      if (url === "/api/words/import" && init?.method === "POST") {
        return new Promise<Response>((resolve) => {
          resolveImport = resolve;
        });
      }
      throw new Error(`Unexpected request: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<DictionaryPage />);

    await waitFor(() => {
      expect(screen.getByText("Словник поки що порожній")).toBeTruthy();
    });

    // Empty submit triggers client validation without POST
    fireEvent.click(screen.getByRole("button", { name: "Додати слова" }));
    expect(screen.getByRole("alert").textContent).toMatch(
      /Введіть хоча б одне слово/,
    );
    expect(
      fetchMock.mock.calls.filter(([url]) => url === "/api/words/import"),
    ).toHaveLength(0);

    const textarea = screen.getByLabelText("Слова у форматі «слово - переклад»");
    fireEvent.change(textarea, {
      target: { value: "der Zug - потяг\ninvalid line" },
    });

    const form = textarea.closest("form")!;
    // Trigger rapid double submit while first request is still pending
    fireEvent.submit(form);
    fireEvent.submit(form);

    expect(
      fetchMock.mock.calls.filter(([url]) => url === "/api/words/import"),
    ).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Додаємо…" })).toBeTruthy();

    const importCall = fetchMock.mock.calls.find(
      ([url]) => url === "/api/words/import",
    );
    expect(importCall?.[1]?.body).toBe(
      JSON.stringify({ text: "der Zug - потяг\ninvalid line" }),
    );

    resolveImport?.(
      makeJsonResponse({ imported: 1, duplicates: 0, skipped: 1 }),
    );

    await waitFor(() => {
      expect(
        screen.getByText(
          "Імпорт завершено: додано 1, дублікатів 0, пропущено 1.",
        ),
      ).toBeTruthy();
      expect(screen.getByText("der Zug")).toBeTruthy();
    });
    expect((textarea as HTMLTextAreaElement).value).toBe("");
  });

  it("handles Google Sheets sync success and 400/422/502/504 errors without corrupting local word list", async () => {
    let syncAttempt = 0;
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/words") {
        return makeJsonResponse(SAMPLE_LIST);
      }
      if (url === "/api/words/sync-sheets" && init?.method === "POST") {
        syncAttempt += 1;
        if (syncAttempt === 1) {
          return makeJsonResponse(
            { detail: "Посилання на Google Sheets не налаштоване." },
            400,
          );
        }
        if (syncAttempt === 2) {
          return makeJsonResponse({ detail: "Некоректний формат таблиці." }, 422);
        }
        if (syncAttempt === 3) {
          return makeJsonResponse({}, 502);
        }
        if (syncAttempt === 4) {
          return makeJsonResponse({}, 504);
        }
        return makeJsonResponse({ imported: 2, duplicates: 1, skipped: 0 });
      }
      throw new Error(`Unexpected request: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<DictionaryPage />);

    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });

    const syncButton = screen.getByRole("button", {
      name: "Синхронізувати Google Sheets",
    });

    // 400 error
    fireEvent.click(syncButton);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain(
        "Посилання на Google Sheets не налаштоване.",
      );
    });
    expect(screen.getByText("der Zug")).toBeTruthy();
    expect(screen.getByText("die Verspätung")).toBeTruthy();

    // 422 error
    fireEvent.click(syncButton);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain(
        "Некоректний формат таблиці.",
      );
    });
    expect(screen.getByText("der Zug")).toBeTruthy();

    // 502 error
    fireEvent.click(syncButton);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toMatch(
        /Google Sheets тимчасово недоступний/,
      );
    });
    expect(screen.getByText("der Zug")).toBeTruthy();

    // 504 error
    fireEvent.click(syncButton);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toMatch(
        /Перевищено час очікування відповіді від Google Sheets/,
      );
    });
    expect(screen.getByText("der Zug")).toBeTruthy();

    // Success
    fireEvent.click(syncButton);
    await waitFor(() => {
      expect(
        screen.getByText(
          "Синхронізацію Google Sheets завершено: додано 2, дублікатів 1, пропущено 0.",
        ),
      ).toBeTruthy();
    });
  });

  it("requires confirmation before deleting a word and handles delete success and error safely", async () => {
    let deleteCallCount = 0;
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/words") {
        return makeJsonResponse(SAMPLE_LIST);
      }
      if (url === "/api/words/2" && init?.method === "DELETE") {
        deleteCallCount += 1;
        if (deleteCallCount === 1) {
          return makeJsonResponse({ detail: "Помилка бази даних." }, 500);
        }
        return makeNoContentResponse();
      }
      throw new Error(`Unexpected request: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<DictionaryPage />);

    await waitFor(() => {
      expect(screen.getByText("die Verspätung")).toBeTruthy();
    });

    // Clicking Delete opens confirmation without sending DELETE yet
    fireEvent.click(
      screen.getByRole("button", { name: "Видалити слово «die Verspätung»" }),
    );
    expect(
      screen.getByText("Видалити «die Verspätung» зі словника?"),
    ).toBeTruthy();
    expect(deleteCallCount).toBe(0);

    // Cancel closes confirmation without deleting
    fireEvent.click(screen.getByRole("button", { name: "Скасувати" }));
    expect(
      screen.queryByText("Видалити «die Verspätung» зі словника?"),
    ).toBeNull();
    expect(deleteCallCount).toBe(0);

    // Reopen confirmation and confirm -> first attempt fails, word stays intact
    fireEvent.click(
      screen.getByRole("button", { name: "Видалити слово «die Verspätung»" }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: "Підтвердити видалення слова «die Verspätung»",
      }),
    );

    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain(
        "Помилка бази даних.",
      );
    });
    expect(screen.getByText("die Verspätung")).toBeTruthy();
    expect(screen.getByText("4 слова")).toBeTruthy();

    // Confirm again -> succeeds (204) and removes word from local list
    fireEvent.click(
      screen.getByRole("button", {
        name: "Підтвердити видалення слова «die Verspätung»",
      }),
    );

    await waitFor(() => {
      expect(screen.queryByText("die Verspätung")).toBeNull();
    });
    expect(screen.getByText("3 слова")).toBeTruthy();
    expect(
      screen.getByText("Слово «die Verspätung» видалено зі словника."),
    ).toBeTruthy();
  });

  it("formats Ukrainian Partizip II enrichment summaries for remaining > 0, remaining === 0, and nothing left", () => {
    expect(
      formatEnrichPartizipSummary({
        processed: 0,
        verbs_updated: 0,
        remaining: 0,
      }),
    ).toMatch(/вже перевірено/i);

    const withRemaining = formatEnrichPartizipSummary({
      processed: 30,
      verbs_updated: 14,
      remaining: 25,
    });
    expect(withRemaining).toContain("30");
    expect(withRemaining).toContain("14");
    expect(withRemaining).toContain("25");
    expect(withRemaining).toMatch(/ще раз/i);

    const finished = formatEnrichPartizipSummary({
      processed: 25,
      verbs_updated: 9,
      remaining: 0,
    });
    expect(finished).toContain("25");
    expect(finished).toContain("9");
    expect(finished).toContain("0");
  });

  it("runs Partizip II enrichment with double-click guard, reloads preserving appliedSearch, and shows remaining > 0 and 0 states", async () => {
    let resolveFirstEnrich!: (value: EnrichPartizipResponse) => void;
    const enrichPartizip = vi
      .fn<(limit?: number) => Promise<EnrichPartizipResponse>>()
      .mockImplementationOnce(
        () =>
          new Promise<EnrichPartizipResponse>((resolve) => {
            resolveFirstEnrich = resolve;
          }),
      )
      .mockResolvedValueOnce({ processed: 5, verbs_updated: 2, remaining: 0 })
      .mockResolvedValueOnce({ processed: 0, verbs_updated: 0, remaining: 0 });

    const loadWords = vi
      .fn()
      .mockResolvedValue(SAMPLE_LIST);

    render(
      <DictionaryPage
        loadWords={loadWords}
        enrichPartizip={enrichPartizip}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });

    // Apply search filter before enriching
    const searchInput = screen.getByLabelText("Пошук у словнику");
    fireEvent.change(searchInput, { target: { value: "beeilen" } });
    fireEvent.submit(searchInput.closest("form")!);

    await waitFor(() => {
      expect(loadWords).toHaveBeenCalledWith({ search: "beeilen" });
    });

    const enrichBtn = screen.getByRole("button", {
      name: "Заповнити Partizip II",
    }) as HTMLButtonElement;

    // Rapid double click while request is in flight -> only 1 call
    fireEvent.click(enrichBtn);
    fireEvent.click(enrichBtn);
    expect(enrichPartizip).toHaveBeenCalledTimes(1);
    expect(enrichBtn.disabled).toBe(true);
    expect(enrichBtn.textContent).toBe("Заповнюємо…");

    // Resolve with remaining > 0
    resolveFirstEnrich({ processed: 30, verbs_updated: 12, remaining: 5 });

    await waitFor(() => {
      expect(
        screen.getByText(/Перевірено слів: 30.*оновлено дієслів із Partizip II: 12.*залишилося: 5.*ще раз/i),
      ).toBeTruthy();
    });
    // Reloaded word list preserving active appliedSearch
    expect(loadWords).toHaveBeenLastCalledWith({ search: "beeilen" });
    expect(enrichBtn.disabled).toBe(false);

    // Second run -> remaining === 0 (processed > 0)
    fireEvent.click(enrichBtn);
    await waitFor(() => {
      expect(
        screen.getByText(/Перевірено слів: 5.*оновлено дієслів із Partizip II: 2.*залишилося: 0/i),
      ).toBeTruthy();
    });

    // Third run -> processed === 0 && remaining === 0
    fireEvent.click(enrichBtn);
    await waitFor(() => {
      expect(screen.getByText(/вже перевірено/i)).toBeTruthy();
    });
  });

  it("shows Ukrainian error alert on enrich 401/429/502/503/network failures without clearing word list and stays safe on unmount", async () => {
    const loadWords = vi.fn().mockResolvedValue(SAMPLE_LIST);
    let rejectPending!: (reason?: unknown) => void;
    const enrichPartizip = vi
      .fn<(limit?: number) => Promise<EnrichPartizipResponse>>()
      .mockRejectedValueOnce(
        new ApiError(
          "Помилка авторизації Telegram. Відкрийте застосунок повторно з бота.",
          { status: 401, code: "unauthorized" },
        ),
      )
      .mockRejectedValueOnce(
        new ApiError("Перевищено ліміт запитів.", {
          status: 429,
          code: "rate_limit",
          detail: "Денний ліміт AI-запитів вичерпано. Спробуйте завтра.",
        }),
      )
      .mockRejectedValueOnce(
        new ApiError("Помилка сервера.", {
          status: 502,
          code: "server",
          detail: "AI-сервіс повернув некоректну відповідь. Спробуйте ще раз.",
        }),
      )
      .mockRejectedValueOnce(
        new ApiError("Помилка сервера.", {
          status: 503,
          code: "server",
          detail: "AI-сервіс тимчасово недоступний. Спробуйте пізніше.",
        }),
      )
      .mockRejectedValueOnce(
        new ApiError(
          "Немає з'єднання із сервером. Перевірте інтернет і спробуйте ще раз.",
          { status: 0, code: "network" },
        ),
      )
      .mockImplementationOnce(
        () =>
          new Promise<EnrichPartizipResponse>((_resolve, reject) => {
            rejectPending = reject;
          }),
      );

    const { unmount } = render(
      <DictionaryPage
        loadWords={loadWords}
        enrichPartizip={enrichPartizip}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });

    const enrichBtn = screen.getByRole("button", {
      name: "Заповнити Partizip II",
    });

    // 401 error
    fireEvent.click(enrichBtn);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toMatch(/авторизації/i);
    });
    expect(screen.getByText("der Zug")).toBeTruthy();

    // 429 error
    fireEvent.click(enrichBtn);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain(
        "Денний ліміт AI-запитів вичерпано.",
      );
    });
    expect(screen.getByText("der Zug")).toBeTruthy();
    expect(screen.getByText("sich beeilen")).toBeTruthy();

    // 502 error
    fireEvent.click(enrichBtn);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain(
        "AI-сервіс повернув некоректну відповідь.",
      );
    });
    expect(screen.getByText("der Zug")).toBeTruthy();

    // 503 error
    fireEvent.click(enrichBtn);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toContain(
        "AI-сервіс тимчасово недоступний.",
      );
    });
    expect(screen.getByText("der Zug")).toBeTruthy();

    // Network error
    fireEvent.click(enrichBtn);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toMatch(/Немає з'єднання/i);
    });
    expect(screen.getByText("der Zug")).toBeTruthy();

    // Unmount while pending -> must not throw
    fireEvent.click(enrichBtn);
    unmount();
    rejectPending(new Error("aborted"));
    await Promise.resolve();
  });

  it("silently refreshes list for current appliedSearch on isActive false -> true and visibilitychange without skeleton while preserving searchInput and importText drafts", async () => {
    let resolveSilent!: (value: WordListResponse) => void;
    const newWord: WordItem = {
      ...SAMPLE_WORDS[0]!,
      id: 99,
      word_de: "der Fahrplan",
      translation_ua: "розклад",
    };

    const loadWords = vi
      .fn()
      .mockResolvedValueOnce(SAMPLE_LIST)
      .mockResolvedValueOnce({ items: [SAMPLE_WORDS[0]!], total: 1 })
      .mockImplementationOnce(
        () =>
          new Promise<WordListResponse>((resolve) => {
            resolveSilent = resolve;
          }),
      )
      .mockResolvedValueOnce({ items: [SAMPLE_WORDS[0]!, newWord], total: 2 });

    const { rerender } = render(
      <DictionaryPage isActive={true} loadWords={loadWords} />,
    );

    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });
    expect(loadWords).toHaveBeenCalledTimes(1);

    // Apply search "Zug"
    const searchInput = screen.getByLabelText(
      "Пошук у словнику",
    ) as HTMLInputElement;
    fireEvent.change(searchInput, { target: { value: "Zug" } });
    fireEvent.submit(searchInput.closest("form")!);

    await waitFor(() => {
      expect(loadWords).toHaveBeenLastCalledWith({ search: "Zug" });
    });

    // Type drafts in both quick-add textarea and search input (without submitting)
    const importTextarea = screen.getByLabelText(
      "Слова у форматі «слово - переклад»",
    ) as HTMLTextAreaElement;
    fireEvent.change(importTextarea, {
      target: { value: "das Ticket - квиток" },
    });

    // Deactivate -> reactivate: silent refresh uses appliedSearch ("Zug") with NO skeleton
    rerender(<DictionaryPage isActive={false} loadWords={loadWords} />);
    rerender(<DictionaryPage isActive={true} loadWords={loadWords} />);

    expect(loadWords).toHaveBeenCalledTimes(3);
    expect(loadWords).toHaveBeenLastCalledWith({ search: "Zug" });
    expect(screen.queryByText("Завантажуємо словник…")).toBeNull();
    expect(screen.getByText("der Zug")).toBeTruthy();
    expect(searchInput.value).toBe("Zug");
    expect(importTextarea.value).toBe("das Ticket - квиток");

    resolveSilent({ items: [SAMPLE_WORDS[0]!], total: 1 });
    await Promise.resolve();

    // visibilitychange visible -> silent refresh #4 adds new word without clearing drafts
    setDocumentVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));

    await waitFor(() => {
      expect(screen.getByText("der Fahrplan")).toBeTruthy();
    });
    expect(loadWords).toHaveBeenCalledTimes(4);
    expect(loadWords).toHaveBeenLastCalledWith({ search: "Zug" });
    expect(searchInput.value).toBe("Zug");
    expect(importTextarea.value).toBe("das Ticket - квиток");
  });

  it("keeps rendered list on transient silent error and visibly retries when initial status === 'error'", async () => {
    let resolveRecovery!: (value: WordListResponse) => void;
    const loadWords = vi
      .fn()
      .mockRejectedValueOnce(new TypeError("Offline"))
      .mockImplementationOnce(
        () =>
          new Promise<WordListResponse>((resolve) => {
            resolveRecovery = resolve;
          }),
      )
      .mockRejectedValueOnce(new TypeError("Temporary drop"));

    const { rerender } = render(
      <DictionaryPage isActive={true} loadWords={loadWords} />,
    );

    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });

    // Reactivate from status === "error" -> visible loading retry
    rerender(<DictionaryPage isActive={false} loadWords={loadWords} />);
    rerender(<DictionaryPage isActive={true} loadWords={loadWords} />);
    expect(screen.getByText("Завантажуємо словник…")).toBeTruthy();

    resolveRecovery(SAMPLE_LIST);
    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });

    // Transient error during silent refresh -> list stays intact, no error alert
    rerender(<DictionaryPage isActive={false} loadWords={loadWords} />);
    rerender(<DictionaryPage isActive={true} loadWords={loadWords} />);
    await waitFor(() => {
      expect(loadWords).toHaveBeenCalledTimes(3);
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("der Zug")).toBeTruthy();
  });

  it("skips background refresh while import, sync, enrich, delete, or loadMore is in progress", async () => {
    let resolveImport!: (value: { imported: number; duplicates: number; skipped: number }) => void;
    let resolveSync!: (value: { imported: number; duplicates: number; skipped: number }) => void;
    let resolveEnrich!: (value: EnrichPartizipResponse) => void;
    let resolveDelete!: () => void;
    let resolveLoadMore!: (value: WordListResponse) => void;

    const loadWords = vi
      .fn()
      .mockResolvedValueOnce({ items: [SAMPLE_WORDS[0]!], total: 2 })
      .mockImplementationOnce(
        () =>
          new Promise<WordListResponse>((resolve) => {
            resolveLoadMore = resolve;
          }),
      )
      .mockResolvedValue(SAMPLE_LIST);

    const importWords = vi.fn(
      () =>
        new Promise<{ imported: number; duplicates: number; skipped: number }>(
          (resolve) => {
            resolveImport = resolve;
          },
        ),
    );
    const syncSheets = vi.fn(
      () =>
        new Promise<{ imported: number; duplicates: number; skipped: number }>(
          (resolve) => {
            resolveSync = resolve;
          },
        ),
    );
    const enrichPartizip = vi.fn(
      () =>
        new Promise<EnrichPartizipResponse>((resolve) => {
          resolveEnrich = resolve;
        }),
    );
    const removeWord = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveDelete = resolve;
        }),
    );

    const { rerender } = render(
      <DictionaryPage
        isActive={true}
        loadWords={loadWords}
        importWords={importWords}
        syncSheets={syncSheets}
        enrichPartizip={enrichPartizip}
        removeWord={removeWord}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });
    expect(loadWords).toHaveBeenCalledTimes(1);

    const triggerActivationAndVisibility = () => {
      rerender(
        <DictionaryPage
          isActive={false}
          loadWords={loadWords}
          importWords={importWords}
          syncSheets={syncSheets}
          enrichPartizip={enrichPartizip}
          removeWord={removeWord}
        />,
      );
      rerender(
        <DictionaryPage
          isActive={true}
          loadWords={loadWords}
          importWords={importWords}
          syncSheets={syncSheets}
          enrichPartizip={enrichPartizip}
          removeWord={removeWord}
        />,
      );
      setDocumentVisibility("visible");
      document.dispatchEvent(new Event("visibilitychange"));
    };

    // 1. While loadMore is in progress
    fireEvent.click(screen.getByRole("button", { name: "Показати ще" }));
    expect(loadWords).toHaveBeenCalledTimes(2);
    triggerActivationAndVisibility();
    expect(loadWords).toHaveBeenCalledTimes(2);
    resolveLoadMore({ items: [SAMPLE_WORDS[1]!], total: 2 });
    await waitFor(() => {
      expect(screen.getByText("die Verspätung")).toBeTruthy();
    });

    // 2. While import is in progress
    const textarea = screen.getByLabelText("Слова у форматі «слово - переклад»");
    fireEvent.change(textarea, { target: { value: "der Test - тест" } });
    fireEvent.submit(textarea.closest("form")!);
    const countDuringImport = loadWords.mock.calls.length;
    triggerActivationAndVisibility();
    expect(loadWords).toHaveBeenCalledTimes(countDuringImport);
    resolveImport({ imported: 1, duplicates: 0, skipped: 0 });
    await waitFor(() => {
      expect(loadWords).toHaveBeenCalledTimes(countDuringImport + 1);
    });

    // 3. While syncSheets is in progress
    fireEvent.click(
      screen.getByRole("button", { name: "Синхронізувати Google Sheets" }),
    );
    const countDuringSync = loadWords.mock.calls.length;
    triggerActivationAndVisibility();
    expect(loadWords).toHaveBeenCalledTimes(countDuringSync);
    resolveSync({ imported: 0, duplicates: 1, skipped: 0 });
    await waitFor(() => {
      expect(loadWords).toHaveBeenCalledTimes(countDuringSync + 1);
    });

    // 4. While enrichPartizip is in progress
    fireEvent.click(
      screen.getByRole("button", { name: "Заповнити Partizip II" }),
    );
    const countDuringEnrich = loadWords.mock.calls.length;
    triggerActivationAndVisibility();
    expect(loadWords).toHaveBeenCalledTimes(countDuringEnrich);
    resolveEnrich({ processed: 1, verbs_updated: 0, remaining: 0 });
    await waitFor(() => {
      expect(loadWords).toHaveBeenCalledTimes(countDuringEnrich + 1);
    });

    // 5. While delete is in progress
    fireEvent.click(
      screen.getByRole("button", { name: "Видалити слово «der Zug»" }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: "Підтвердити видалення слова «der Zug»",
      }),
    );
    const countDuringDelete = loadWords.mock.calls.length;
    triggerActivationAndVisibility();
    expect(loadWords).toHaveBeenCalledTimes(countDuringDelete);
    resolveDelete();
    await waitFor(() => {
      expect(screen.queryByText("der Zug")).toBeNull();
    });
  });

  it("ignores visibilitychange when hidden or inactive, discards stale responses, and cleans up listener on unmount", async () => {
    const addSpy = vi.spyOn(document, "addEventListener");
    const removeSpy = vi.spyOn(document, "removeEventListener");

    let resolveStale!: (value: WordListResponse) => void;
    let resolveFresh!: (value: WordListResponse) => void;

    const loadWords = vi
      .fn()
      .mockResolvedValueOnce({ items: [SAMPLE_WORDS[0]!], total: 1 })
      .mockImplementationOnce(
        () =>
          new Promise<WordListResponse>((resolve) => {
            resolveStale = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<WordListResponse>((resolve) => {
            resolveFresh = resolve;
          }),
      );

    const { rerender, unmount } = render(
      <DictionaryPage isActive={true} loadWords={loadWords} />,
    );

    await waitFor(() => {
      expect(screen.getByText("der Zug")).toBeTruthy();
    });

    // hidden -> ignored
    setDocumentVisibility("hidden");
    document.dispatchEvent(new Event("visibilitychange"));
    expect(loadWords).toHaveBeenCalledTimes(1);

    // inactive + visible -> ignored
    rerender(<DictionaryPage isActive={false} loadWords={loadWords} />);
    setDocumentVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    expect(loadWords).toHaveBeenCalledTimes(1);

    // Reactivate -> starts stale request #2
    rerender(<DictionaryPage isActive={true} loadWords={loadWords} />);
    expect(loadWords).toHaveBeenCalledTimes(2);

    // visibilitychange visible -> starts fresh request #3
    document.dispatchEvent(new Event("visibilitychange"));
    expect(loadWords).toHaveBeenCalledTimes(3);

    // Fresh resolves first
    resolveFresh({ items: [SAMPLE_WORDS[2]!], total: 1 });
    await waitFor(() => {
      expect(screen.getByText("das Treffen")).toBeTruthy();
    });

    // Stale resolves later -> ignored
    resolveStale({ items: [SAMPLE_WORDS[1]!], total: 1 });
    await Promise.resolve();
    await Promise.resolve();
    expect(screen.getByText("das Treffen")).toBeTruthy();
    expect(screen.queryByText("die Verspätung")).toBeNull();

    unmount();
    const added = addSpy.mock.calls.filter(([e]) => e === "visibilitychange").length;
    const removed = removeSpy.mock.calls.filter(([e]) => e === "visibilitychange").length;
    expect(removed).toBe(added);
  });
});
