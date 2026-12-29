import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ChartData, ChartOptions } from "chart.js";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const capturedRadarProps = vi.hoisted(() => ({
  calls: [] as Array<{
    data: ChartData<"radar">;
    options: ChartOptions<"radar">;
  }>,
}));

vi.mock("react-chartjs-2", () => ({
  Radar: (props: {
    data: ChartData<"radar">;
    options: ChartOptions<"radar">;
  }) => {
    capturedRadarProps.calls.push({
      data: props.data,
      options: props.options,
    });
    return <canvas data-testid="radar-canvas" />;
  },
}));

import App from "./App";
import type { NextCardResponse, WordListResponse } from "./api/types";

const SAMPLE_RADAR_STATS = {
  axes: [
    { axis: "vocab", label_ua: "Словник", score: 60, status: "active" },
    { axis: "grammar", label_ua: "Граматика", score: 45, status: "active" },
    { axis: "consistency", label_ua: "Стабільність", score: 80, status: "active" },
    { axis: "writing", label_ua: "Шрайбен", score: 0, status: "coming_soon" },
    { axis: "listening", label_ua: "Хьорен", score: 0, status: "coming_soon" },
  ],
  weak_topics: [],
};

const SAMPLE_WORDS_LIST: WordListResponse = {
  items: [
    {
      id: 10,
      word_de: "der Bahnhof",
      translation_ua: "вокзал",
      translation_en: "train station",
      part_of_speech: "noun",
      partizip_ii: null,
      cefr_level: "A1",
      example_de: "Der **Bahnhof** ist gleich um die Ecke.",
      grammar_note: null,
      source: "text",
      state: 0,
      stability: 0,
      difficulty: 0,
      due_at: "2026-11-24T10:00:00Z",
      reps: 0,
      lapses: 0,
    },
  ],
  total: 1,
};

const SAMPLE_PROFILE = {
  telegram_id: 77,
  level: "A1",
  exercises_per_set: 5,
  theme: "light",
  sheets_url: null,
  reminder_hour: 19,
  timezone: "Europe/Kyiv",
  daily_llm_calls: 0,
  created_at: "2026-11-24T10:00:00Z",
};

const SAMPLE_CARD_CATEGORIES = {
  categories: [
    {
      category: "noun",
      label_ua: "Іменники",
      total_words: 1,
      due_count: 1,
      new_count: 1,
    },
    {
      category: "verb",
      label_ua: "Дієслова",
      total_words: 0,
      due_count: 0,
      new_count: 0,
    },
    {
      category: "adjective",
      label_ua: "Прикметники",
      total_words: 0,
      due_count: 0,
      new_count: 0,
    },
    {
      category: "other",
      label_ua: "Інше",
      total_words: 0,
      due_count: 0,
      new_count: 0,
    },
  ],
  total_words: 1,
};

const EMPTY_CARD_CATEGORIES = {
  categories: [
    {
      category: "noun",
      label_ua: "Іменники",
      total_words: 0,
      due_count: 0,
      new_count: 0,
    },
    {
      category: "verb",
      label_ua: "Дієслова",
      total_words: 0,
      due_count: 0,
      new_count: 0,
    },
    {
      category: "adjective",
      label_ua: "Прикметники",
      total_words: 0,
      due_count: 0,
      new_count: 0,
    },
    {
      category: "other",
      label_ua: "Інше",
      total_words: 0,
      due_count: 0,
      new_count: 0,
    },
  ],
  total_words: 0,
};

const SAMPLE_NEXT_CARD: NextCardResponse = {
  card: {
    word_id: 10,
    word_de: "der Bahnhof",
    translation_ua: "вокзал",
    translation_en: "train station",
    part_of_speech: "noun",
    partizip_ii: null,
    cefr_level: "A1",
    example_de: "Der **Bahnhof** ist gleich um die Ecke.",
    grammar_note: null,
    state: 0,
    stability: 0,
    difficulty: 0,
    due_at: "2026-11-24T10:00:00Z",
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
  total_words: 1,
  is_practice_ahead: false,
};

function makeJsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("App", () => {
  beforeEach(() => {
    capturedRadarProps.calls.length = 0;
    window.localStorage.clear();
    delete window.Telegram;
    delete document.documentElement.dataset.theme;
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    window.localStorage.clear();
    delete window.Telegram;
    delete document.documentElement.dataset.theme;
  });

  it("switches across all 4 tabs (Статистика, Картки, Словник, Налаштування) in order and sets aria-current='page'", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/api/stats/radar") {
        return makeJsonResponse(SAMPLE_RADAR_STATS);
      }
      if (url === "/api/cards/categories") {
        return makeJsonResponse(SAMPLE_CARD_CATEGORIES);
      }
      if (url === "/api/cards/next?category=noun") {
        return makeJsonResponse(SAMPLE_NEXT_CARD);
      }
      if (url === "/api/words") {
        return makeJsonResponse(SAMPLE_WORDS_LIST);
      }
      if (url === "/api/users/me") {
        return makeJsonResponse(SAMPLE_PROFILE);
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    expect(
      screen.getByRole("heading", { name: "Тренажер німецької" }),
    ).toBeTruthy();

    const nav = screen.getByRole("navigation", { name: "Основна навігація" });
    const navButtons = within(nav).getAllByRole("button");
    expect(navButtons.map((btn) => btn.textContent)).toEqual([
      "Статистика",
      "Картки",
      "Словник",
      "Налаштування",
    ]);

    const statsTab = within(nav).getByRole("button", { name: "Статистика" });
    const cardsTab = within(nav).getByRole("button", { name: "Картки" });
    const dictionaryTab = within(nav).getByRole("button", { name: "Словник" });
    const settingsTab = within(nav).getByRole("button", {
      name: "Налаштування",
    });

    // Starts on Статистика
    expect(statsTab.getAttribute("aria-current")).toBe("page");
    expect(cardsTab.getAttribute("aria-current")).toBeNull();
    expect(dictionaryTab.getAttribute("aria-current")).toBeNull();
    expect(settingsTab.getAttribute("aria-current")).toBeNull();

    await waitFor(() => {
      expect(screen.getByTestId("radar-canvas")).toBeTruthy();
    });

    // Switch to Картки
    fireEvent.click(cardsTab);
    expect(statsTab.getAttribute("aria-current")).toBeNull();
    expect(cardsTab.getAttribute("aria-current")).toBe("page");
    expect(dictionaryTab.getAttribute("aria-current")).toBeNull();
    expect(settingsTab.getAttribute("aria-current")).toBeNull();
    expect(
      screen.getByRole("heading", { level: 1, name: "Тренування слів" }),
    ).toBeTruthy();

    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });
    expect(
      screen.getByTestId("radar-canvas").closest(".tab-panel")?.hasAttribute("hidden"),
    ).toBe(true);
    expect(
      screen.getByText("Оберіть частину мови").closest(".tab-panel")?.hasAttribute("hidden"),
    ).toBe(false);

    // Select a category and load the card
    fireEvent.click(screen.getByRole("button", { name: /Іменники/ }));
    await waitFor(() => {
      expect(screen.getByText("вокзал")).toBeTruthy();
    });
    expect(screen.getByRole("button", { name: "← Категорії" })).toBeTruthy();

    // Switch to Словник
    fireEvent.click(dictionaryTab);
    expect(statsTab.getAttribute("aria-current")).toBeNull();
    expect(cardsTab.getAttribute("aria-current")).toBeNull();
    expect(dictionaryTab.getAttribute("aria-current")).toBe("page");
    expect(settingsTab.getAttribute("aria-current")).toBeNull();
    expect(
      screen.getByRole("heading", { level: 1, name: "Тренажер німецької" }),
    ).toBeTruthy();

    await waitFor(() => {
      expect(screen.getByText("der Bahnhof")).toBeTruthy();
    });

    // Switch to Налаштування
    fireEvent.click(settingsTab);
    expect(statsTab.getAttribute("aria-current")).toBeNull();
    expect(cardsTab.getAttribute("aria-current")).toBeNull();
    expect(dictionaryTab.getAttribute("aria-current")).toBeNull();
    expect(settingsTab.getAttribute("aria-current")).toBe("page");
    expect(
      screen.getByRole("heading", { level: 1, name: "Тренажер німецької" }),
    ).toBeTruthy();

    await waitFor(() => {
      expect(
        screen.getByRole("heading", { name: "Параметри навчання та нагадувань" }),
      ).toBeTruthy();
    });
    expect(
      screen.getByText("der Bahnhof").closest(".tab-panel")?.hasAttribute("hidden"),
    ).toBe(true);

    // Switch back to Статистика
    fireEvent.click(statsTab);
    expect(statsTab.getAttribute("aria-current")).toBe("page");
    expect(
      screen.getByRole("heading", { level: 1, name: "Тренажер німецької" }),
    ).toBeTruthy();

    await waitFor(() => {
      expect(
        screen.getByTestId("radar-canvas").closest(".tab-panel")?.hasAttribute("hidden"),
      ).toBe(false);
    });
  });

  it("lazy-mounts only 'stats' initially and does not fetch unvisited tabs on startup", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/api/stats/radar") {
        return makeJsonResponse(SAMPLE_RADAR_STATS);
      }
      throw new Error(`Unexpected eager fetch URL: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    const { container } = render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId("radar-canvas")).toBeTruthy();
    });

    const panels = container.querySelectorAll(".tab-panel");
    expect(panels).toHaveLength(1);
    expect(panels[0]?.getAttribute("data-tab")).toBe("stats");
    expect(panels[0]?.hasAttribute("hidden")).toBe(false);

    const fetchedUrls = fetchMock.mock.calls.map(([url]) => String(url));
    expect(fetchedUrls).toEqual(["/api/stats/radar"]);
  });

  it("preserves CardsPage state (selected category, draft answer, and open card back) across cards -> stats -> cards without refetching", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/api/stats/radar") {
        return makeJsonResponse(SAMPLE_RADAR_STATS);
      }
      if (url === "/api/cards/categories") {
        return makeJsonResponse(SAMPLE_CARD_CATEGORIES);
      }
      if (url === "/api/cards/next?category=noun") {
        return makeJsonResponse(SAMPLE_NEXT_CARD);
      }
      if (url === "/api/words") {
        return makeJsonResponse(SAMPLE_WORDS_LIST);
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId("radar-canvas")).toBeTruthy();
    });

    const nav = screen.getByRole("navigation", { name: "Основна навігація" });
    const statsTab = within(nav).getByRole("button", { name: "Статистика" });
    const cardsTab = within(nav).getByRole("button", { name: "Картки" });
    const dictionaryTab = within(nav).getByRole("button", { name: "Словник" });

    // Open Cards, pick Noun category, type a draft answer
    fireEvent.click(cardsTab);
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Іменники/ })).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: /Іменники/ }));

    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });
    const input = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;
    fireEvent.change(input, { target: { value: "der Bahn" } });
    expect(input.value).toBe("der Bahn");

    // Switch away to Stats and Dictionary, then return to Cards
    fireEvent.click(statsTab);
    expect(input.closest(".tab-panel")?.hasAttribute("hidden")).toBe(true);

    fireEvent.click(dictionaryTab);
    await waitFor(() => {
      expect(screen.getByText("der Bahnhof")).toBeTruthy();
    });

    fireEvent.click(cardsTab);
    expect(input.closest(".tab-panel")?.hasAttribute("hidden")).toBe(false);
    expect(
      (screen.getByLabelText("Введіть слово німецькою") as HTMLInputElement)
        .value,
    ).toBe("der Bahn");

    // Reveal the card back, switch to Stats and back to Cards -> back remains open
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));
    expect(screen.getByTestId("flashcard-back")).toBeTruthy();

    fireEvent.click(statsTab);
    expect(
      screen.getByTestId("flashcard-back").closest(".tab-panel")?.hasAttribute("hidden"),
    ).toBe(true);

    fireEvent.click(cardsTab);
    expect(
      screen.getByTestId("flashcard-back").closest(".tab-panel")?.hasAttribute("hidden"),
    ).toBe(false);

    // Categories and next card were each fetched only once (no remount)
    const categoryCalls = fetchMock.mock.calls.filter(
      ([url]) => String(url) === "/api/cards/categories",
    );
    const nextCardCalls = fetchMock.mock.calls.filter(
      ([url]) => String(url) === "/api/cards/next?category=noun",
    );
    expect(categoryCalls).toHaveLength(1);
    expect(nextCardCalls).toHaveLength(1);
  });

  it("navigates from empty Cards state directly to Dictionary tab", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/api/stats/radar") {
        return makeJsonResponse(SAMPLE_RADAR_STATS);
      }
      if (url === "/api/cards/categories") {
        return makeJsonResponse(EMPTY_CARD_CATEGORIES);
      }
      if (url === "/api/words") {
        return makeJsonResponse({ items: [], total: 0 });
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    const nav = screen.getByRole("navigation", { name: "Основна навігація" });
    fireEvent.click(within(nav).getByRole("button", { name: "Картки" }));

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Перейти до словника" }),
      ).toBeTruthy();
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Перейти до словника" }),
    );

    const dictionaryTab = within(nav).getByRole("button", { name: "Словник" });
    expect(dictionaryTab.getAttribute("aria-current")).toBe("page");
    await waitFor(() => {
      expect(screen.getByText("Швидке додавання слів")).toBeTruthy();
    });
  });

  it("syncs theme from Settings tab via PATCH /api/users/settings and updates RadarChart palette", async () => {
    window.Telegram = {
      WebApp: {
        initData: "user=%7B%22id%22%3A77%7D&auth_date=1700000000&hash=abc",
        colorScheme: "light",
        ready: vi.fn(),
        expand: vi.fn(),
        setHeaderColor: vi.fn(),
        setBackgroundColor: vi.fn(),
        onEvent: vi.fn(),
        offEvent: vi.fn(),
      },
    };

    let savedTheme = "light";
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/users/me") {
        return makeJsonResponse({ ...SAMPLE_PROFILE, theme: savedTheme });
      }
      if (url === "/api/stats/radar") {
        return makeJsonResponse(SAMPLE_RADAR_STATS);
      }
      if (url === "/api/users/settings" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { theme?: string };
        if (body.theme) {
          savedTheme = body.theme;
        }
        return makeJsonResponse({ ...SAMPLE_PROFILE, theme: savedTheme });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId("radar-canvas")).toBeTruthy();
    });
    expect(capturedRadarProps.calls.at(-1)?.data.datasets[0]?.borderColor).toBe(
      "#2563EB",
    );

    const nav = screen.getByRole("navigation", { name: "Основна навігація" });
    fireEvent.click(within(nav).getByRole("button", { name: "Налаштування" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Темна" })).toBeTruthy();
    });

    fireEvent.click(screen.getByRole("button", { name: "Темна" }));

    await waitFor(() => {
      expect(screen.getByText("Тему оформлення збережено.")).toBeTruthy();
    });
    expect(document.documentElement.dataset.theme).toBe("dark");

    const patchCall = fetchMock.mock.calls.find(
      ([url, init]) => url === "/api/users/settings" && init?.method === "PATCH",
    );
    expect(patchCall?.[1]?.body).toBe(JSON.stringify({ theme: "dark" }));

    // Return to Stats -> RadarChart renders with dark theme palette
    fireEvent.click(within(nav).getByRole("button", { name: "Статистика" }));

    await waitFor(() => {
      expect(screen.getByTestId("radar-canvas")).toBeTruthy();
    });
    expect(capturedRadarProps.calls.at(-1)?.data.datasets[0]?.borderColor).toBe(
      "#3B82F6",
    );
  });

  it("handles backend failures gracefully across tabs without crashing", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockRejectedValue(new TypeError("Network down"));
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });

    const nav = screen.getByRole("navigation", { name: "Основна навігація" });
    fireEvent.click(within(nav).getByRole("button", { name: "Картки" }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });

    fireEvent.click(within(nav).getByRole("button", { name: "Словник" }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });

    fireEvent.click(within(nav).getByRole("button", { name: "Налаштування" }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });
  });

  it("silently refreshes StatsPage scores across stats -> cards -> stats without loading skeleton", async () => {
    let statsCallCount = 0;
    const UPDATED_RADAR_STATS = {
      ...SAMPLE_RADAR_STATS,
      axes: SAMPLE_RADAR_STATS.axes.map((axis) =>
        axis.axis === "vocab" ? { ...axis, score: 85 } : axis,
      ),
    };

    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/api/stats/radar") {
        statsCallCount += 1;
        return makeJsonResponse(
          statsCallCount === 1 ? SAMPLE_RADAR_STATS : UPDATED_RADAR_STATS,
        );
      }
      if (url === "/api/cards/categories") {
        return makeJsonResponse(SAMPLE_CARD_CATEGORIES);
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("60")).toBeTruthy();
    });
    expect(statsCallCount).toBe(1);

    const nav = screen.getByRole("navigation", { name: "Основна навігація" });
    fireEvent.click(within(nav).getByRole("button", { name: "Картки" }));
    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });

    // Return to Stats -> silent refresh updates score 60 -> 85 without showing skeleton
    fireEvent.click(within(nav).getByRole("button", { name: "Статистика" }));
    expect(screen.queryByText("Завантажуємо вашу статистику…")).toBeNull();
    expect(screen.getByTestId("radar-canvas")).toBeTruthy();

    await waitFor(() => {
      expect(screen.getByText("85")).toBeTruthy();
    });
    expect(statsCallCount).toBe(2);
  });

  it("silently refreshes CardsPage categories across cards (picker) -> dictionary (import) -> cards", async () => {
    let wordsImported = false;
    let categoriesCallCount = 0;

    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/stats/radar") {
        return makeJsonResponse(SAMPLE_RADAR_STATS);
      }
      if (url === "/api/cards/categories") {
        categoriesCallCount += 1;
        return makeJsonResponse(
          wordsImported ? SAMPLE_CARD_CATEGORIES : EMPTY_CARD_CATEGORIES,
        );
      }
      if (url === "/api/words" && (init?.method ?? "GET") === "GET") {
        return makeJsonResponse(
          wordsImported ? SAMPLE_WORDS_LIST : { items: [], total: 0 },
        );
      }
      if (url === "/api/words/import" && init?.method === "POST") {
        wordsImported = true;
        return makeJsonResponse({ imported: 1, duplicates: 0, skipped: 0 });
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByTestId("radar-canvas")).toBeTruthy();
    });

    const nav = screen.getByRole("navigation", { name: "Основна навігація" });
    const cardsTab = within(nav).getByRole("button", { name: "Картки" });

    // Open Cards -> initially empty dictionary state
    fireEvent.click(cardsTab);
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Перейти до словника" }),
      ).toBeTruthy();
    });
    expect(categoriesCallCount).toBe(1);

    // Go to Dictionary and import a word
    fireEvent.click(
      screen.getByRole("button", { name: "Перейти до словника" }),
    );
    await waitFor(() => {
      expect(screen.getByText("Швидке додавання слів")).toBeTruthy();
    });

    const textarea = screen.getByLabelText("Слова у форматі «слово - переклад»");
    fireEvent.change(textarea, { target: { value: "der Bahnhof - вокзал" } });
    fireEvent.submit(textarea.closest("form")!);

    await waitFor(() => {
      expect(screen.getByText("der Bahnhof")).toBeTruthy();
    });

    // Return to Cards -> silently refreshes categories without skeleton and unlocks Noun category
    fireEvent.click(cardsTab);
    expect(screen.queryByText(/Завантажуємо категорії/i)).toBeNull();

    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });
    const nounButton = screen.getByRole("button", {
      name: /Іменники/,
    }) as HTMLButtonElement;
    expect(nounButton.disabled).toBe(false);
    expect(within(nounButton).getByText("Усього: 1")).toBeTruthy();
    expect(categoriesCallCount).toBe(2);
  });
});
