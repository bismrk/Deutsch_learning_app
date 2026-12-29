import {
  act,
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
  CardCategoriesResponse,
  CardCategory,
  CardCategorySummary,
  CardItem,
  CardRating,
  CardReviewResponse,
  GetNextCardParams,
  NextCardResponse,
} from "../api/types";
import {
  CardsPage,
  ENGLISH_MODE_STORAGE_KEY,
  PARTIZIP_MODE_STORAGE_KEY,
} from "./CardsPage";

function makeCategoriesResponse(
  overrides: Partial<CardCategoriesResponse> = {},
): CardCategoriesResponse {
  const categories: CardCategorySummary[] = overrides.categories ?? [
    {
      category: "noun",
      label_ua: "Іменники",
      total_words: 12,
      due_count: 3,
      new_count: 5,
    },
    {
      category: "verb",
      label_ua: "Дієслова",
      total_words: 8,
      due_count: 2,
      new_count: 1,
    },
    {
      category: "adjective",
      label_ua: "Прикметники",
      total_words: 4,
      due_count: 1,
      new_count: 2,
    },
    {
      category: "other",
      label_ua: "Інше",
      total_words: 3,
      due_count: 0,
      new_count: 1,
    },
  ];
  const totalWords =
    overrides.total_words ??
    categories.reduce((sum, item) => sum + item.total_words, 0);
  return {
    categories,
    total_words: totalWords,
  };
}

function makeCard(overrides: Partial<CardItem> = {}): CardItem {
  return {
    word_id: 101,
    word_de: "die Übung",
    translation_ua: "вправа",
    translation_en: null,
    part_of_speech: "noun",
    partizip_ii: null,
    cefr_level: "A2",
    example_de: "Diese **Übung** ist sehr hilfreich.",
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
    ...overrides,
  };
}

function makeNextResponse(
  overrides: Partial<NextCardResponse> = {},
): NextCardResponse {
  return {
    card: makeCard(),
    due_count: 3,
    new_count: 5,
    total_words: 12,
    is_practice_ahead: false,
    ...overrides,
  };
}

function makeReviewResponse(
  wordId: number,
  rating: CardRating,
): CardReviewResponse {
  return {
    word_id: wordId,
    rating,
    state: 1,
    stability: 2.4,
    difficulty: 5.1,
    due_at: "2026-11-29T10:10:00Z",
    reps: 1,
    lapses: 0,
    last_review: "2026-11-29T10:00:00Z",
    next_interval_label_ua: "10 хв",
  };
}

async function openCategory(label: string) {
  await waitFor(() => {
    expect(screen.getByRole("button", { name: new RegExp(label) })).toBeTruthy();
  });
  fireEvent.click(screen.getByRole("button", { name: new RegExp(label) }));
}

function setDocumentVisibility(state: DocumentVisibilityState): void {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
}

describe("CardsPage", () => {
  beforeEach(() => {
    window.localStorage.clear();
    setDocumentVisibility("visible");
  });

  afterEach(() => {
    vi.useRealTimers();
    cleanup();
    setDocumentVisibility("visible");
    vi.restoreAllMocks();
    window.localStorage.clear();
  });

  it("opens on category selection screen, calls loadCategories without premature loadNextCard, and ignores responses after unmount", async () => {
    let resolveCategories!: (value: CardCategoriesResponse) => void;
    const loadCategories = vi.fn(
      () =>
        new Promise<CardCategoriesResponse>((resolve) => {
          resolveCategories = resolve;
        }),
    );
    const loadNextCard = vi.fn();

    const { unmount } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    const statusEl = screen.getByRole("status");
    expect(statusEl.getAttribute("aria-live")).toBe("polite");
    expect(statusEl.getAttribute("aria-busy")).toBe("true");
    expect(screen.getByText(/Завантажуємо категорії/i)).toBeTruthy();
    expect(loadCategories).toHaveBeenCalledTimes(1);
    expect(loadNextCard).not.toHaveBeenCalled();

    unmount();
    resolveCategories(makeCategoriesResponse());
    await Promise.resolve();
    expect(loadNextCard).not.toHaveBeenCalled();
  });

  it("shows Ukrainian error alert with retry button when loadCategories fails (401, 5xx, network)", async () => {
    const loadCategories = vi
      .fn<() => Promise<CardCategoriesResponse>>()
      .mockRejectedValueOnce(
        new ApiError(
          "Помилка авторизації Telegram. Відкрийте застосунок повторно з бота.",
          { status: 401, code: "unauthorized" },
        ),
      )
      .mockRejectedValueOnce(
        new ApiError("Помилка сервера. Спробуйте ще раз трохи згодом.", {
          status: 503,
          code: "server",
        }),
      )
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(makeCategoriesResponse());
    const loadNextCard = vi.fn();

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toMatch(/авторизації/i);
    });
    fireEvent.click(screen.getByRole("button", { name: "Спробувати ще раз" }));

    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toMatch(/Помилка сервера/i);
    });
    fireEvent.click(screen.getByRole("button", { name: "Спробувати ще раз" }));

    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toMatch(
        /Не вдалося завантажити категорії/i,
      );
    });
    fireEvent.click(screen.getByRole("button", { name: "Спробувати ще раз" }));

    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });
    expect(loadCategories).toHaveBeenCalledTimes(4);
    expect(loadNextCard).not.toHaveBeenCalled();
  });

  it("renders empty dictionary state when top-level total_words === 0 and navigates to Dictionary tab", async () => {
    const onNavigateToDictionary = vi.fn();
    const loadCategories = vi.fn().mockResolvedValue(
      makeCategoriesResponse({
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
      }),
    );
    const loadNextCard = vi.fn();

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
        onNavigateToDictionary={onNavigateToDictionary}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Словник поки що порожній")).toBeTruthy();
    });
    expect(screen.queryByRole("switch", { name: "Partizip II" })).toBeNull();
    expect(loadNextCard).not.toHaveBeenCalled();

    fireEvent.click(
      screen.getByRole("button", { name: "Перейти до словника" }),
    );
    expect(onNavigateToDictionary).toHaveBeenCalledTimes(1);
  });

  it("renders exactly 4 category cards in backend order with counters, disabled empty category, and no Mix/Вирази or Partizip switch", async () => {
    const loadCategories = vi.fn().mockResolvedValue(
      makeCategoriesResponse({
        categories: [
          {
            category: "noun",
            label_ua: "Іменники",
            total_words: 10,
            due_count: 4,
            new_count: 2,
          },
          {
            category: "verb",
            label_ua: "Дієслова",
            total_words: 7,
            due_count: 1,
            new_count: 3,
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
            total_words: 2,
            due_count: 0,
            new_count: 2,
          },
        ],
        total_words: 19,
      }),
    );
    const loadNextCard = vi.fn();

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });

    const group = screen.getByRole("group", { name: "Категорії частин мови" });
    const buttons = within(group).getAllByRole("button") as HTMLButtonElement[];
    expect(buttons).toHaveLength(4);
    expect(buttons.map((b) => b.getAttribute("data-category"))).toEqual([
      "noun",
      "verb",
      "adjective",
      "other",
    ]);

    // No Mix / All words / Phrases option and no Partizip II switch on category screen
    expect(screen.queryByText(/Усі слова|Мікс|Вирази/i)).toBeNull();
    expect(screen.queryByRole("switch", { name: "Partizip II" })).toBeNull();

    // Verify counters on non-empty noun card
    expect(within(buttons[0]!).getByText("Іменники")).toBeTruthy();
    expect(within(buttons[0]!).getByText("Дозріло: 4")).toBeTruthy();
    expect(within(buttons[0]!).getByText("Нових: 2")).toBeTruthy();
    expect(within(buttons[0]!).getByText("Усього: 10")).toBeTruthy();
    expect(buttons[0]!.disabled).toBe(false);

    // Verify disabled empty category card
    expect(buttons[2]!.disabled).toBe(true);
    expect(within(buttons[2]!).getByText("Прикметники")).toBeTruthy();
    expect(within(buttons[2]!).getByText("Немає слів")).toBeTruthy();
    expect(within(buttons[2]!).getByText("Дозріло: 0")).toBeTruthy();
    expect(within(buttons[2]!).getByText("Нових: 0")).toBeTruthy();
    expect(within(buttons[2]!).getByText("Усього: 0")).toBeTruthy();

    fireEvent.click(buttons[2]!);
    expect(loadNextCard).not.toHaveBeenCalled();
  });

  it("renders all 4 disabled categories cleanly when top-level total_words > 0 but every category has 0 words", async () => {
    const loadCategories = vi.fn().mockResolvedValue(
      makeCategoriesResponse({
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
        total_words: 5,
      }),
    );
    const loadNextCard = vi.fn();

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });

    const group = screen.getByRole("group", { name: "Категорії частин мови" });
    const buttons = within(group).getAllByRole("button") as HTMLButtonElement[];
    expect(buttons).toHaveLength(4);
    for (const btn of buttons) {
      expect(btn.disabled).toBe(true);
      expect(within(btn).getByText("Немає слів")).toBeTruthy();
      expect(within(btn).getByText("Дозріло: 0")).toBeTruthy();
      expect(within(btn).getByText("Нових: 0")).toBeTruthy();
      expect(within(btn).getByText("Усього: 0")).toBeTruthy();
    }
    expect(loadNextCard).not.toHaveBeenCalled();
  });

  it("shows '← Категорії' nav bar with active category label in loading, error, empty category, all-caught-up, and active front/back states", async () => {
    let resolveLoadingCard!: (value: NextCardResponse) => void;
    const onNavigateToDictionary = vi.fn();
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      .mockImplementationOnce(
        () =>
          new Promise<NextCardResponse>((resolve) => {
            resolveLoadingCard = resolve;
          }),
      )
      .mockRejectedValueOnce(
        new ApiError("Помилка сервера. Спробуйте ще раз трохи згодом.", {
          status: 500,
          code: "server",
        }),
      )
      .mockResolvedValueOnce(
        makeNextResponse({
          card: null,
          due_count: 0,
          new_count: 0,
          total_words: 0,
          is_practice_ahead: false,
        }),
      )
      .mockResolvedValueOnce(
        makeNextResponse({
          card: null,
          due_count: 0,
          new_count: 0,
          total_words: 3,
          is_practice_ahead: false,
        }),
      )
      .mockResolvedValueOnce(makeNextResponse());

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
        onNavigateToDictionary={onNavigateToDictionary}
      />,
    );

    // 1. Loading card state
    await openCategory("Іменники");
    expect(screen.getByRole("button", { name: "← Категорії" })).toBeTruthy();
    expect(screen.getByText("Іменники")).toBeTruthy();
    expect(screen.getByRole("status").getAttribute("aria-busy")).toBe("true");
    expect(loadNextCard).toHaveBeenNthCalledWith(1, { category: "noun" });

    // Resolve first card -> returns to categories and open Adjective for error state
    resolveLoadingCard(makeNextResponse());
    await waitFor(() => {
      expect(screen.getByText("вправа")).toBeTruthy();
    });
    // Front side nav bar
    expect(screen.getByRole("button", { name: "← Категорії" })).toBeTruthy();
    expect(screen.getByText("Іменники")).toBeTruthy();
    // Back side nav bar
    fireEvent.click(
      screen.getByRole("button", { name: "Не знаю / Показати" }),
    );
    expect(screen.getByTestId("flashcard-back")).toBeTruthy();
    expect(screen.getByRole("button", { name: "← Категорії" })).toBeTruthy();
    expect(screen.getByText("Іменники")).toBeTruthy();

    // 2. Error state -> retry passes { category: "adjective" }
    fireEvent.click(screen.getByRole("button", { name: "← Категорії" }));
    await openCategory("Прикметники");
    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });
    expect(screen.getByRole("button", { name: "← Категорії" })).toBeTruthy();
    expect(screen.getByText("Прикметники")).toBeTruthy();

    // Retry -> 3. Empty category state (total_words === 0 from /cards/next)
    fireEvent.click(screen.getByRole("button", { name: "Спробувати ще раз" }));
    await waitFor(() => {
      expect(
        screen.getByText("У цій категорії поки немає слів"),
      ).toBeTruthy();
    });
    expect(loadNextCard).toHaveBeenNthCalledWith(3, { category: "adjective" });
    expect(screen.getByRole("button", { name: "← Категорії" })).toBeTruthy();
    expect(screen.getByText("Прикметники")).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: "Перейти до словника" }),
    );
    expect(onNavigateToDictionary).toHaveBeenCalledTimes(1);

    // 4. All-caught-up state
    fireEvent.click(screen.getByRole("button", { name: "← Категорії" }));
    await openCategory("Інше");
    await waitFor(() => {
      expect(screen.getByText("Усе на сьогодні повторено!")).toBeTruthy();
    });
    expect(screen.getByRole("button", { name: "← Категорії" })).toBeTruthy();
    expect(screen.getByText("Інше")).toBeTruthy();
  });

  it("handles '← Категорії' race condition, resets practiceAheadMode, and refreshes category counts", async () => {
    let resolveSlowCard!: (value: NextCardResponse) => void;
    const loadCategories = vi
      .fn<() => Promise<CardCategoriesResponse>>()
      .mockResolvedValueOnce(makeCategoriesResponse())
      .mockResolvedValueOnce(
        makeCategoriesResponse({
          categories: [
            {
              category: "noun",
              label_ua: "Іменники",
              total_words: 12,
              due_count: 1,
              new_count: 4,
            },
            {
              category: "verb",
              label_ua: "Дієслова",
              total_words: 8,
              due_count: 2,
              new_count: 1,
            },
            {
              category: "adjective",
              label_ua: "Прикметники",
              total_words: 4,
              due_count: 1,
              new_count: 2,
            },
            {
              category: "other",
              label_ua: "Інше",
              total_words: 3,
              due_count: 0,
              new_count: 1,
            },
          ],
          total_words: 27,
        }),
      )
      .mockResolvedValueOnce(makeCategoriesResponse());

    const loadNextCard = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      // First visit to noun -> all caught up
      .mockResolvedValueOnce(
        makeNextResponse({
          card: null,
          due_count: 0,
          new_count: 0,
          total_words: 2,
          is_practice_ahead: false,
        }),
      )
      // Start practice ahead in noun -> slow pending request
      .mockImplementationOnce(
        () =>
          new Promise<NextCardResponse>((resolve) => {
            resolveSlowCard = resolve;
          }),
      )
      // Entering verb after going back -> must NOT carry practiceAhead: true
      .mockResolvedValueOnce(
        makeNextResponse({
          card: makeCard({
            word_id: 301,
            word_de: "gehen",
            translation_ua: "йти",
            part_of_speech: "verb",
            partizip_ii: "ist gegangen",
          }),
        }),
      );

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByText("Усе на сьогодні повторено!")).toBeTruthy();
    });

    // Trigger practice-ahead (slow in-flight request)
    fireEvent.click(
      screen.getByRole("button", { name: "Потренувати наперед" }),
    );
    expect(loadNextCard).toHaveBeenNthCalledWith(2, {
      category: "noun",
      practiceAhead: true,
    });

    // Click '← Категорії' while slow getNextCard is still pending
    fireEvent.click(screen.getByRole("button", { name: "← Категорії" }));

    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });
    expect(loadCategories).toHaveBeenCalledTimes(2);
    // Updated counter from refreshed categories is displayed on the Noun card
    const nounCard = screen.getByRole("button", { name: /Іменники/ });
    expect(within(nounCard).getByText("Дозріло: 1")).toBeTruthy();
    expect(within(nounCard).getByText("Нових: 4")).toBeTruthy();

    // Now the stale slow card response arrives -> must be ignored!
    resolveSlowCard(
      makeNextResponse({
        card: makeCard({ translation_ua: "запізніла картка" }),
        is_practice_ahead: true,
      }),
    );
    await Promise.resolve();
    expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    expect(screen.queryByText("запізніла картка")).toBeNull();

    // Now open Дієслова -> practiceAheadMode was reset to false
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("йти")).toBeTruthy();
    });
    expect(loadNextCard).toHaveBeenNthCalledWith(3, { category: "verb" });
  });

  it("renders all-caught-up state, starts practice-ahead with category, and cycles with category + excludeWordId", async () => {
    const firstAheadCard = makeCard({
      word_id: 201,
      word_de: "der Zug",
      translation_ua: "потяг",
      part_of_speech: null,
    });
    const secondAheadCard = makeCard({
      word_id: 202,
      word_de: "die Straße",
      translation_ua: "вулиця",
      part_of_speech: "іменник",
    });

    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      .mockResolvedValueOnce(
        makeNextResponse({
          card: null,
          due_count: 0,
          new_count: 0,
          total_words: 2,
          is_practice_ahead: false,
        }),
      )
      .mockResolvedValueOnce(
        makeNextResponse({
          card: firstAheadCard,
          due_count: 0,
          new_count: 0,
          total_words: 2,
          is_practice_ahead: true,
        }),
      )
      .mockResolvedValueOnce(
        makeNextResponse({
          card: secondAheadCard,
          due_count: 0,
          new_count: 0,
          total_words: 2,
          is_practice_ahead: true,
        }),
      );

    const submitReview = vi
      .fn<(wordId: number, rating: CardRating) => Promise<CardReviewResponse>>()
      .mockResolvedValue(makeReviewResponse(201, 3));

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
        submitReview={submitReview}
      />,
    );

    await openCategory("Іменники");

    await waitFor(() => {
      expect(screen.getByText("Усе на сьогодні повторено!")).toBeTruthy();
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Потренувати наперед" }),
    );

    await waitFor(() => {
      expect(screen.getByText("потяг")).toBeTruthy();
    });
    expect(screen.getByText("Повторення наперед")).toBeTruthy();
    expect(loadNextCard).toHaveBeenNthCalledWith(2, {
      category: "noun",
      practiceAhead: true,
    });
    // part_of_speech is null -> hidden
    expect(screen.queryByText("іменник")).toBeNull();

    // Check answer and rate
    const input = screen.getByLabelText("Введіть слово німецькою");
    fireEvent.change(input, { target: { value: "der Zug" } });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    fireEvent.click(screen.getByRole("button", { name: /Добре/ }));

    await waitFor(() => {
      expect(screen.getByText("вулиця")).toBeTruthy();
    });
    expect(submitReview).toHaveBeenCalledWith(201, 3, expect.any(Number));
    expect(loadNextCard).toHaveBeenNthCalledWith(3, {
      category: "noun",
      practiceAhead: true,
      excludeWordId: 201,
    });
  });

  it("places Partizip II switch FIRST (left) in .cards-queue-bar ONLY in 'verb' category (active card & all-caught-up)", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      .mockResolvedValueOnce(
        makeNextResponse({
          card: null,
          due_count: 0,
          new_count: 0,
          total_words: 3,
          is_practice_ahead: false,
        }),
      )
      .mockResolvedValueOnce(
        makeNextResponse({
          card: makeCard({
            word_id: 301,
            word_de: "geben",
            translation_ua: "давати",
            part_of_speech: "verb",
            partizip_ii: "hat gegeben",
          }),
          due_count: 1,
          new_count: 2,
          total_words: 3,
          is_practice_ahead: true,
        }),
      );

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    // Not rendered on category selection screen
    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });
    expect(screen.queryByRole("switch", { name: "Partizip II" })).toBeNull();

    // Enter Дієслова -> all-caught-up screen
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("Усе на сьогодні повторено!")).toBeTruthy();
    });

    const doneBar = screen.getByLabelText("Стан черги карток");
    const doneChildren = Array.from(doneBar.children);
    expect(doneChildren).toHaveLength(4);
    expect(doneChildren[0]?.getAttribute("role")).toBe("switch");
    expect(doneChildren[0]?.textContent).toContain("Partizip II");
    expect(doneChildren[1]?.getAttribute("role")).toBe("switch");
    expect(doneChildren[1]?.textContent).toContain("English");
    expect(doneChildren[2]?.textContent).toBe("Дозріло: 0");
    expect(doneChildren[3]?.textContent).toBe("Нових: 0");

    // Toggle ON from all-caught-up screen and persist to localStorage
    const doneSwitch = screen.getByRole("switch", { name: "Partizip II" });
    expect(doneSwitch.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(doneSwitch);
    expect(doneSwitch.getAttribute("aria-checked")).toBe("true");
    expect(window.localStorage.getItem(PARTIZIP_MODE_STORAGE_KEY)).toBe("true");

    // Enter practice-ahead -> active card queue bar order: [Partizip II, English, Дозріло, Нових, Повторення наперед]
    fireEvent.click(
      screen.getByRole("button", { name: "Потренувати наперед" }),
    );
    await waitFor(() => {
      expect(screen.getByText("давати")).toBeTruthy();
    });

    const activeBar = screen.getByLabelText("Стан черги карток");
    const activeChildren = Array.from(activeBar.children);
    expect(activeChildren).toHaveLength(5);
    expect(activeChildren[0]?.getAttribute("role")).toBe("switch");
    expect(activeChildren[0]?.textContent).toContain("Partizip II");
    expect(activeChildren[1]?.getAttribute("role")).toBe("switch");
    expect(activeChildren[1]?.textContent).toContain("English");
    expect(activeChildren[2]?.textContent).toBe("Дозріло: 1");
    expect(activeChildren[3]?.textContent).toBe("Нових: 2");
    expect(activeChildren[4]?.textContent).toBe("Повторення наперед");
    expect(screen.getByText("+ Partizip II")).toBeTruthy();
  });

  it("hides Partizip II switch and disables Partizip II checks in noun, adjective, and other even when localStorage='true' and card has partizip_ii", async () => {
    window.localStorage.setItem(PARTIZIP_MODE_STORAGE_KEY, "true");
    const nonVerbCases: Array<{
      category: CardCategory;
      label: string;
      word: string;
      translation: string;
    }> = [
      {
        category: "noun",
        label: "Іменники",
        word: "der Zug",
        translation: "потяг",
      },
      {
        category: "adjective",
        label: "Прикметники",
        word: "schnell",
        translation: "швидкий",
      },
      {
        category: "other",
        label: "Інше",
        word: "immer",
        translation: "завжди",
      },
    ];

    for (const tc of nonVerbCases) {
      const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
      const loadNextCard = vi.fn().mockResolvedValue(
        makeNextResponse({
          card: makeCard({
            word_id: 901,
            word_de: tc.word,
            translation_ua: tc.translation,
            part_of_speech: tc.category,
            // Even if a non-verb card has non-empty partizip_ii, Partizip II mode must NOT activate!
            partizip_ii: "hat gegeben",
          }),
        }),
      );

      const { container, unmount } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNextCard}
        />,
      );

      await openCategory(tc.label);
      await waitFor(() => {
        expect(screen.getByText(tc.translation)).toBeTruthy();
      });

      // Switch is NOT in DOM
      expect(screen.queryByRole("switch", { name: "Partizip II" })).toBeNull();
      // Badge is NOT shown
      expect(screen.queryByText("+ Partizip II")).toBeNull();
      // Placeholder is NOT verb placeholder
      const input = screen.getByLabelText(
        "Введіть слово німецькою",
      ) as HTMLInputElement;
      expect(input.placeholder).toBe("Наприклад: der Zug");

      // Typing word_de alone is evaluated with requirePartizipII: false -> exact 2-row match, no verdict banner
      fireEvent.change(input, { target: { value: tc.word } });
      fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));
      expect(container.querySelector(".verdict-banner")).toBeNull();
      expect(screen.getByTestId("diff-user-answer").textContent).toBe(tc.word);
      expect(screen.getByTestId("diff-expected-answer").textContent).toBe(
        tc.word,
      );
      expect(
        screen
          .getByTestId("diff-user-answer")
          .querySelector("[data-diff-kind='match']")?.textContent,
      ).toBe(tc.word);
      // Expected answer is word_de only, NOT appended with ", hat gegeben"
      expect(container.querySelector(".flashcard-answer-word")?.textContent).toBe(
        tc.word,
      );
      expect(screen.queryByText(`${tc.word}, hat gegeben`)).toBeNull();

      unmount();
    }

    // Also verify switch is absent on non-verb all-caught-up screen
    const loadCategoriesDone = vi
      .fn()
      .mockResolvedValue(makeCategoriesResponse());
    const loadNextDone = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: null,
        due_count: 0,
        new_count: 0,
        total_words: 4,
        is_practice_ahead: false,
      }),
    );
    render(
      <CardsPage
        loadCategories={loadCategoriesDone}
        loadNextCard={loadNextDone}
      />,
    );
    await openCategory("Прикметники");
    await waitFor(() => {
      expect(screen.getByText("Усе на сьогодні повторено!")).toBeTruthy();
    });
    expect(screen.queryByRole("switch", { name: "Partizip II" })).toBeNull();
  });

  it("handles corrupt localStorage data and SecurityError safely in verb category", async () => {
    window.localStorage.setItem(PARTIZIP_MODE_STORAGE_KEY, "{broken-json");
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: makeCard({
          word_id: 305,
          word_de: "kommen",
          translation_ua: "приходити",
          part_of_speech: "verb",
          partizip_ii: "ist gekommen",
        }),
      }),
    );

    const { unmount } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("приходити")).toBeTruthy();
    });
    expect(
      screen
        .getByRole("switch", { name: "Partizip II" })
        .getAttribute("aria-checked"),
    ).toBe("false");
    unmount();

    // Simulate SecurityError on both getItem and setItem
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("Blocked", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Blocked", "SecurityError");
    });

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("приходити")).toBeTruthy();
    });

    const sw = screen.getByRole("switch", { name: "Partizip II" });
    expect(sw.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(sw);
    expect(sw.getAttribute("aria-checked")).toBe("true");
  });

  it("handles mid-card Partizip II toggling on both front and back sides in verb category without losing typed text", async () => {
    const verbCard = makeCard({
      word_id: 501,
      word_de: "Beginnen",
      translation_ua: "починати",
      part_of_speech: "verb",
      partizip_ii: "hat begonnen",
    });
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi
      .fn()
      .mockResolvedValue(makeNextResponse({ card: verbCard }));

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("починати")).toBeTruthy();
    });

    const sw = screen.getByRole("switch", { name: "Partizip II" });
    const input = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;

    fireEvent.change(input, { target: { value: "beginnen" } });
    expect(screen.queryByText("+ Partizip II")).toBeNull();
    expect(input.placeholder).toBe("Наприклад: der Zug");

    // Toggle ON on front side -> badge & placeholder update immediately while keeping typed text
    fireEvent.click(sw);
    expect(screen.getByText("+ Partizip II")).toBeTruthy();
    expect(input.placeholder).toBe("Наприклад: geben, hat gegeben");
    expect(input.value).toBe("beginnen");

    // Toggle OFF and check -> exact
    fireEvent.click(sw);
    expect(screen.queryByText("+ Partizip II")).toBeNull();
    expect(input.value).toBe("beginnen");

    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));
    expect(screen.getByTestId("flashcard-answer-word").textContent).toBe(
      "Beginnen",
    );
    expect(screen.getByTestId("diff-user-answer").textContent).toBe("beginnen");
    expect(screen.getByTestId("diff-expected-answer").textContent).toBe(
      "Beginnen",
    );
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='match']")?.textContent,
    ).toBe("beginnen");
    const group = screen.getByRole("group", { name: "Оцінка картки за FSRS" });
    expect(
      within(group)
        .getByRole("button", { name: /Добре/ })
        .getAttribute("data-recommended"),
    ).toBe("true");

    // Toggle ON while on back side -> immediately recomputes to missing Partizip II diff and full target
    fireEvent.click(sw);
    expect(screen.getByTestId("flashcard-answer-word").textContent).toBe(
      "Beginnen, hat begonnen",
    );
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='missing']")?.textContent,
    ).toBe("-".repeat(", hat begonnen".length));
    expect(
      screen
        .getByTestId("diff-expected-answer")
        .querySelector("[data-diff-kind='missed']")?.textContent,
    ).toBe(", hat begonnen");
    expect(
      within(group)
        .getByRole("button", { name: /Важко/ })
        .getAttribute("data-recommended"),
    ).toBe("true");

    // Toggle OFF again on back side -> immediately restores exact single-word diff
    fireEvent.click(sw);
    expect(screen.getByTestId("flashcard-answer-word").textContent).toBe(
      "Beginnen",
    );
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='missing']"),
    ).toBeNull();
  });

  it("shows full target '<word_de>, <partizip_ii>' and 2-row diff for auxiliary error in verb Partizip II mode", async () => {
    window.localStorage.setItem(PARTIZIP_MODE_STORAGE_KEY, "true");
    const verbCard = makeCard({
      word_id: 502,
      word_de: "kommen",
      translation_ua: "приходити",
      part_of_speech: "verb",
      partizip_ii: "ist gekommen",
    });
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi
      .fn()
      .mockResolvedValue(makeNextResponse({ card: verbCard }));

    const { container } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("приходити")).toBeTruthy();
    });

    const verbInput = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;
    expect(verbInput.placeholder).toBe("Наприклад: geben, hat gegeben");
    fireEvent.change(verbInput, { target: { value: "kommen, hat gekommen" } });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    expect(container.querySelector(".verdict-banner")).toBeNull();
    expect(screen.getByTestId("flashcard-answer-word").textContent).toBe(
      "kommen, ist gekommen",
    );
    expect(screen.getByTestId("diff-arrow").textContent).toBe("↓");
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='wrong']")?.textContent,
    ).toBe("ha");
    expect(
      screen
        .getByTestId("diff-expected-answer")
        .querySelector("[data-diff-kind='missed']")?.textContent,
    ).toBe("is");
  });

  it("renders front counters, translation, CEFR + German POS badges without article spoiler, and input mobile-autocorrect attributes", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());
    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByText("вправа")).toBeTruthy();
    });

    expect(screen.getByText("Дозріло: 3")).toBeTruthy();
    expect(screen.getByText("Нових: 5")).toBeTruthy();
    expect(screen.getByTestId("badge-cefr").textContent).toBe("A2");
    expect(screen.getByTestId("badge-pos").textContent).toBe("NOMEN");
    expect(screen.queryByTestId("badge-article")).toBeNull();
    expect(screen.getByTestId("flashcard").getAttribute("data-card-tone")).toBe(
      "purple",
    );

    const input = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;
    expect(input.getAttribute("autocapitalize")).toBe("off");
    expect(input.getAttribute("autocorrect")).toBe("off");
    expect(input.getAttribute("autocomplete")).toBe("off");
    expect(input.getAttribute("spellcheck")).toBe("false");
  });

  it("inserts ä, ö, ü, ß at cursor/selection position while preserving input focus", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());
    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });

    const input = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;

    fireEvent.change(input, { target: { value: "die bung" } });
    input.focus();
    input.setSelectionRange(4, 4);

    fireEvent.click(screen.getByRole("button", { name: "ü" }));
    expect(input.value).toBe("die übung");
    expect(document.activeElement).toBe(input);
    expect(input.selectionStart).toBe(5);
    expect(input.selectionEnd).toBe(5);

    fireEvent.change(input, { target: { value: "die Strasse" } });
    input.focus();
    input.setSelectionRange(8, 10);

    fireEvent.click(screen.getByRole("button", { name: "ß" }));
    expect(input.value).toBe("die Straße");
    expect(document.activeElement).toBe(input);
    expect(input.selectionStart).toBe(9);
    expect(input.selectionEnd).toBe(9);

    fireEvent.click(screen.getByRole("button", { name: "ä" }));
    fireEvent.click(screen.getByRole("button", { name: "ö" }));
    expect(input.value).toBe("die Straßäöe");
  });

  it("guards against empty/whitespace submit and flips on valid click or Enter key", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());
    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });

    const input = screen.getByLabelText("Введіть слово німецькою");
    const checkBtn = screen.getByRole("button", { name: "Перевірити" });

    fireEvent.click(checkBtn);
    expect(screen.queryByTestId("flashcard-back")).toBeNull();

    fireEvent.change(input, { target: { value: "    " } });
    fireEvent.submit(input.closest("form")!);
    expect(screen.queryByTestId("flashcard-back")).toBeNull();

    fireEvent.change(input, { target: { value: "die Ubung" } });
    fireEvent.submit(input.closest("form")!);

    expect(screen.getByTestId("flashcard-back")).toBeTruthy();
    expect(screen.getByTestId("flashcard-answer-word").textContent).toBe(
      "die Übung",
    );
    expect(screen.getByTestId("diff-arrow").textContent).toBe("↓");
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='wrong']")?.textContent,
    ).toBe("U");
    expect(
      screen
        .getByTestId("diff-expected-answer")
        .querySelector("[data-diff-kind='missed']")?.textContent,
    ).toBe("Ü");
  });

  it("reveals answer, recommends rating 1, lets user pick any rating, and sends category on next card fetch", async () => {
    const nextCard = makeCard({
      word_id: 102,
      word_de: "das Haus",
      translation_ua: "будинок",
    });
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      .mockResolvedValueOnce(makeNextResponse())
      .mockResolvedValueOnce(makeNextResponse({ card: nextCard }));
    const submitReview = vi
      .fn<(wordId: number, rating: CardRating) => Promise<CardReviewResponse>>()
      .mockResolvedValue(makeReviewResponse(101, 4));

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
        submitReview={submitReview}
      />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      ).toBeTruthy();
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Не знаю / Показати" }),
    );

    const group = screen.getByRole("group", { name: "Оцінка картки за FSRS" });
    const againBtn = within(group).getByRole("button", { name: /Знову/ });
    const easyBtn = within(group).getByRole("button", { name: /Легко/ });

    expect(againBtn.getAttribute("data-recommended")).toBe("true");
    expect(easyBtn.getAttribute("data-recommended")).toBeNull();

    fireEvent.click(easyBtn);

    await waitFor(() => {
      expect(screen.getByText("будинок")).toBeTruthy();
    });
    expect(submitReview).toHaveBeenCalledWith(101, 4, expect.any(Number));
    expect(loadNextCard).toHaveBeenNthCalledWith(2, { category: "noun" });
    expect(
      (screen.getByLabelText("Введіть слово німецькою") as HTMLInputElement)
        .value,
    ).toBe("");
  });

  it("renders HTML-like characters safely as text without dangerouslySetInnerHTML", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());
    const { container } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });

    const input = screen.getByLabelText("Введіть слово німецькою");
    fireEvent.change(input, {
      target: { value: "<script>alert(1)</script> & <b>x</b>" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    const userLine = screen.getByTestId("diff-user-answer");
    const nonMissingText = Array.from(
      userLine.querySelectorAll("[data-diff-kind]"),
    )
      .filter((el) => el.getAttribute("data-diff-kind") !== "missing")
      .map((el) => el.textContent)
      .join("");
    expect(nonMissingText).toBe("<script>alert(1)</script> & <b>x</b>");
  });

  it("disables all 4 rating buttons during review submission and preserves back side on review error", async () => {
    let resolveReview!: (value: CardReviewResponse) => void;
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi
      .fn()
      .mockResolvedValueOnce(makeNextResponse())
      .mockResolvedValueOnce(
        makeNextResponse({
          card: makeCard({ word_id: 109, translation_ua: "місто" }),
        }),
      );
    const submitReview = vi
      .fn<(wordId: number, rating: CardRating) => Promise<CardReviewResponse>>()
      .mockRejectedValueOnce(
        new ApiError("Помилка сервера. Спробуйте ще раз трохи згодом.", {
          status: 500,
          code: "server",
        }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<CardReviewResponse>((resolve) => {
            resolveReview = resolve;
          }),
      );

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
        submitReview={submitReview}
      />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });

    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "die Übung" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    const group = screen.getByRole("group", { name: "Оцінка картки за FSRS" });
    const buttons = within(group).getAllByRole("button") as HTMLButtonElement[];

    // First click rejects -> preserves back side and shows alert
    fireEvent.click(buttons[2]!);
    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toMatch(/Помилка сервера/i);
    });
    expect(screen.getByTestId("flashcard-back")).toBeTruthy();

    // Retry while pending -> disables all 4 buttons and blocks double-clicks
    fireEvent.click(buttons[2]!);
    fireEvent.click(buttons[2]!);
    fireEvent.click(buttons[3]!);

    expect(submitReview).toHaveBeenCalledTimes(2);
    for (const btn of buttons) {
      expect(btn.disabled).toBe(true);
    }

    resolveReview(makeReviewResponse(101, 3));
    await waitFor(() => {
      expect(screen.getByText("місто")).toBeTruthy();
    });
  });

  it("keeps front card purple with no article spoiler, and applies der/das/die gender tones and article badge ONLY on back for nouns", async () => {
    const genderCases: Array<{
      word: string;
      translation: string;
      expectedGender: "der" | "das" | "die";
    }> = [
      { word: "der Zug", translation: "потяг", expectedGender: "der" },
      { word: "das Haus", translation: "будинок", expectedGender: "das" },
      { word: "DIE Übung", translation: "вправа", expectedGender: "die" },
    ];

    for (const tc of genderCases) {
      const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
      const loadNextCard = vi.fn().mockResolvedValue(
        makeNextResponse({
          card: makeCard({
            word_de: tc.word,
            translation_ua: tc.translation,
            part_of_speech: "noun",
            cefr_level: "B1",
          }),
        }),
      );

      const { unmount } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNextCard}
        />,
      );

      await openCategory("Іменники");
      await waitFor(() => {
        expect(screen.getByText(tc.translation)).toBeTruthy();
      });

      // Front side MUST be purple with NO article badge
      const flashcardFront = screen.getByTestId("flashcard");
      expect(flashcardFront.getAttribute("data-card-tone")).toBe("purple");
      expect(flashcardFront.className).toContain("flashcard--purple");
      expect(screen.queryByTestId("badge-article")).toBeNull();
      expect(screen.getByTestId("badge-cefr").textContent).toBe("B1");
      expect(screen.getByTestId("badge-pos").textContent).toBe("NOMEN");

      // Flip to back via reveal
      fireEvent.click(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      );

      const flashcardBack = screen.getByTestId("flashcard");
      expect(flashcardBack.getAttribute("data-card-tone")).toBe(
        tc.expectedGender,
      );
      expect(flashcardBack.className).toContain(
        `flashcard--${tc.expectedGender}`,
      );
      const articleBadge = screen.getByTestId("badge-article");
      expect(articleBadge.textContent).toBe(tc.expectedGender);
      expect(articleBadge.getAttribute("data-article")).toBe(tc.expectedGender);

      unmount();
    }
  });

  it("keeps purple theme and omits article badge on back for non-nouns and genderless nouns, and maps all POS badges", async () => {
    const cases: Array<{
      categoryLabel: string;
      word: string;
      translation: string;
      pos: string | null;
      expectedPosBadge: string | null;
      cefr: string | null;
      expectedCefrBadge: string | null;
    }> = [
      {
        categoryLabel: "Іменники",
        word: "Haus",
        translation: "дім",
        pos: "noun",
        expectedPosBadge: "NOMEN",
        cefr: "A1",
        expectedCefrBadge: "A1",
      },
      {
        categoryLabel: "Дієслова",
        word: "gehen",
        translation: "йти",
        pos: "verb",
        expectedPosBadge: "VERB",
        cefr: "  a2 ",
        expectedCefrBadge: "A2",
      },
      {
        categoryLabel: "Прикметники",
        word: "schnell",
        translation: "швидкий",
        pos: "adjective",
        expectedPosBadge: "ADJEKTIV",
        cefr: null,
        expectedCefrBadge: null,
      },
      {
        categoryLabel: "Інше",
        word: "manchmal",
        translation: "іноді",
        pos: "adverb",
        expectedPosBadge: "ADVERB",
        cefr: "   ",
        expectedCefrBadge: null,
      },
      {
        categoryLabel: "Інше",
        word: "der ganze Tag",
        translation: "весь день",
        pos: "phrase",
        expectedPosBadge: "AUSDRUCK",
        cefr: "B2",
        expectedCefrBadge: "B2",
      },
      {
        categoryLabel: "Інше",
        word: "immer",
        translation: "завжди",
        pos: "other",
        expectedPosBadge: "SONSTIGES",
        cefr: "C1",
        expectedCefrBadge: "C1",
      },
      {
        categoryLabel: "Інше",
        word: "zwischen",
        translation: "між",
        pos: "preposition",
        expectedPosBadge: "PREPOSITION",
        cefr: null,
        expectedCefrBadge: null,
      },
      {
        categoryLabel: "Інше",
        word: "der Bahnhof",
        translation: "вокзал",
        pos: null,
        expectedPosBadge: null,
        cefr: null,
        expectedCefrBadge: null,
      },
    ];

    for (const tc of cases) {
      const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
      const loadNextCard = vi.fn().mockResolvedValue(
        makeNextResponse({
          card: makeCard({
            word_de: tc.word,
            translation_ua: tc.translation,
            part_of_speech: tc.pos,
            cefr_level: tc.cefr,
          }),
        }),
      );

      const { unmount } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNextCard}
        />,
      );

      await openCategory(tc.categoryLabel);
      await waitFor(() => {
        expect(screen.getByText(tc.translation)).toBeTruthy();
      });

      if (tc.expectedCefrBadge) {
        expect(screen.getByTestId("badge-cefr").textContent).toBe(
          tc.expectedCefrBadge,
        );
      } else {
        expect(screen.queryByTestId("badge-cefr")).toBeNull();
      }

      if (tc.expectedPosBadge) {
        expect(screen.getByTestId("badge-pos").textContent).toBe(
          tc.expectedPosBadge,
        );
      } else {
        expect(screen.queryByTestId("badge-pos")).toBeNull();
      }

      fireEvent.click(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      );

      const cardBack = screen.getByTestId("flashcard");
      expect(cardBack.getAttribute("data-card-tone")).toBe("purple");
      expect(cardBack.className).toContain("flashcard--purple");
      expect(screen.queryByTestId("badge-article")).toBeNull();

      unmount();
    }
  });

  it("renders 2-row Anki diff with arrow for typed answers, hides diff on reveal, ignores case for non-nouns, and never renders .verdict-banner", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());

    // 1. Missing character inside noun -> 'die Spätsc-icht' / ↓ / 'die Spätschicht'
    const loadSpats = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: makeCard({
          word_de: "die Spätschicht",
          translation_ua: "пізня зміна",
          part_of_speech: "noun",
        }),
      }),
    );
    const { container: c1, unmount: u1 } = render(
      <CardsPage loadCategories={loadCategories} loadNextCard={loadSpats} />,
    );
    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByText("пізня зміна")).toBeTruthy();
    });
    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "die Spätscicht" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    expect(c1.querySelector(".verdict-banner")).toBeNull();
    expect(screen.getByTestId("anki-diff")).toBeTruthy();
    expect(screen.getByTestId("diff-user-answer").textContent).toBe(
      "die Spätsc-icht",
    );
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='missing']")?.textContent,
    ).toBe("-");
    expect(screen.getByTestId("diff-arrow").textContent).toBe("↓");
    expect(screen.getByTestId("diff-expected-answer").textContent).toBe(
      "die Spätschicht",
    );
    expect(
      screen
        .getByTestId("diff-expected-answer")
        .querySelector("[data-diff-kind='missed']")?.textContent,
    ).toBe("h");
    u1();

    // 2. Non-noun case-insensitive exact match: 'Schnell' vs 'schnell'
    const loadAdj = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: makeCard({
          word_de: "schnell",
          translation_ua: "швидкий",
          part_of_speech: "adjective",
        }),
      }),
    );
    const { container: c2, unmount: u2 } = render(
      <CardsPage loadCategories={loadCategories} loadNextCard={loadAdj} />,
    );
    await openCategory("Прикметники");
    await waitFor(() => {
      expect(screen.getByText("швидкий")).toBeTruthy();
    });
    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "Schnell" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    expect(c2.querySelector(".verdict-banner")).toBeNull();
    expect(screen.getByTestId("diff-user-answer").textContent).toBe("Schnell");
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelectorAll("[data-diff-kind='match']"),
    ).toHaveLength(1);
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='wrong']"),
    ).toBeNull();
    expect(screen.getByTestId("diff-expected-answer").textContent).toBe(
      "schnell",
    );
    expect(
      screen
        .getByTestId("diff-expected-answer")
        .querySelectorAll("[data-diff-kind='match']"),
    ).toHaveLength(1);
    u2();

    // 3. Reveal ('Не знаю / Показати') -> NO Anki diff rendered and NO .verdict-banner
    const { container: c3, unmount: u3 } = render(
      <CardsPage loadCategories={loadCategories} loadNextCard={loadSpats} />,
    );
    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByText("пізня зміна")).toBeTruthy();
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Не знаю / Показати" }),
    );
    expect(c3.querySelector(".verdict-banner")).toBeNull();
    expect(screen.queryByTestId("anki-diff")).toBeNull();
    expect(screen.getByTestId("flashcard-answer-word").textContent).toBe(
      "die Spätschicht",
    );
    u3();
  });

  it("renders BEISPIEL block with CEFR eyebrow, safe <strong> bold parsing, XSS protection, and hides when example_de is empty", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());

    // 1. Multiple **...** spans + unclosed ** + HTML-like content (XSS test) + B1 eyebrow
    const loadWithExample = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: makeCard({
          word_de: "aufstehen",
          translation_ua: "вставати",
          part_of_speech: "verb",
          cefr_level: "B1",
          example_de:
            "Ich **stehe** <script>alert(1)</script> früh **auf** & **<img src=x> unclosed",
        }),
      }),
    );
    const { container, unmount } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadWithExample}
      />,
    );
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("вставати")).toBeTruthy();
    });

    // Not visible on front side
    expect(screen.queryByTestId("flashcard-example")).toBeNull();

    fireEvent.click(
      screen.getByRole("button", { name: "Не знаю / Показати" }),
    );

    expect(screen.getByTestId("flashcard-example-label").textContent).toBe(
      "BEISPIEL (A2–B1)",
    );
    const exampleTextEl = screen.getByTestId("flashcard-example-text");
    const strongEls = Array.from(exampleTextEl.querySelectorAll("strong"));
    expect(strongEls.map((el) => el.textContent)).toEqual(["stehe", "auf"]);
    // Unclosed ** and HTML-like strings stay literal escaped text with zero DOM injection
    expect(exampleTextEl.textContent).toBe(
      "Ich stehe <script>alert(1)</script> früh auf & **<img src=x> unclosed",
    );
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    unmount();

    // 2. Hidden when example_de is null or whitespace
    for (const emptyExample of [null, "   "]) {
      const loadNoExample = vi.fn().mockResolvedValue(
        makeNextResponse({
          card: makeCard({
            word_de: "der Zug",
            translation_ua: "потяг",
            part_of_speech: "noun",
            cefr_level: null,
            example_de: emptyExample,
          }),
        }),
      );
      const { unmount: unmountEmpty } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNoExample}
        />,
      );
      await openCategory("Іменники");
      await waitFor(() => {
        expect(screen.getByText("потяг")).toBeTruthy();
      });
      fireEvent.click(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      );
      expect(screen.queryByTestId("flashcard-example")).toBeNull();
      unmountEmpty();
    }
  });

  it("never renders GRAMMATIK on front side, renders it on back after both submit and reveal, and preserves exact DOM order with and without BEISPIEL", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());

    // 1. Typed answer + grammar_note + example_de + reviewError -> exact DOM order
    const verbCard = makeCard({
      word_id: 601,
      word_de: "warten",
      translation_ua: "чекати",
      part_of_speech: "verb",
      partizip_ii: "hat gewartet",
      cefr_level: "A2",
      grammar_note: "  auf + Akkusativ  ",
      example_de: "Ich **warte** auf den Bus.",
    });
    const loadVerb = vi
      .fn()
      .mockResolvedValue(makeNextResponse({ card: verbCard }));
    const failingReview = vi
      .fn()
      .mockRejectedValue(
        new ApiError("Помилка збереження оцінки.", {
          status: 500,
          code: "server",
        }),
      );

    const { container: c1, unmount: u1 } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadVerb}
        submitReview={failingReview}
      />,
    );
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("чекати")).toBeTruthy();
    });

    // Front side MUST NOT render GRAMMATIK or leak grammar_note text
    expect(screen.queryByTestId("flashcard-grammar")).toBeNull();
    expect(screen.queryByTestId("flashcard-grammar-label")).toBeNull();
    expect(screen.queryByTestId("flashcard-grammar-text")).toBeNull();
    expect(screen.queryByText(/auf \+ Akkusativ/)).toBeNull();

    // Submit answer -> back side shows GRAMMATIK
    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "warten" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    expect(screen.getByTestId("flashcard-grammar")).toBeTruthy();
    expect(screen.getByTestId("flashcard-grammar-label").textContent).toBe(
      "GRAMMATIK",
    );
    expect(screen.getByTestId("flashcard-grammar-text").textContent).toBe(
      "auf + Akkusativ",
    );

    // Trigger review error to also verify order with error banner
    fireEvent.click(screen.getByRole("button", { name: /Добре/ }));
    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });

    const answerEl = screen.getByTestId("flashcard-answer-word");
    const diffEl = screen.getByTestId("anki-diff");
    const grammarEl = screen.getByTestId("flashcard-grammar");
    const exampleEl = screen.getByTestId("flashcard-example");
    const errorEl = screen.getByRole("alert");
    const ratingSectionEl = c1.querySelector(".anki-rating-section")!;

    expect(
      answerEl.compareDocumentPosition(diffEl) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      diffEl.compareDocumentPosition(grammarEl) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      grammarEl.compareDocumentPosition(exampleEl) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      exampleEl.compareDocumentPosition(errorEl) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      errorEl.compareDocumentPosition(ratingSectionEl) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    u1();

    // 2. Reveal ("Не знаю / Показати") when example_de is absent -> GRAMMATIK directly above FSRS buttons
    for (const emptyExample of [null, "", "   "]) {
      const loadNoExample = vi.fn().mockResolvedValue(
        makeNextResponse({
          card: makeCard({
            word_id: 602,
            word_de: "helfen",
            translation_ua: "допомагати",
            part_of_speech: "verb",
            grammar_note: "+ Dativ (jdm. helfen)",
            example_de: emptyExample,
          }),
        }),
      );
      const { container, unmount } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNoExample}
        />,
      );
      await openCategory("Дієслова");
      await waitFor(() => {
        expect(screen.getByText("допомагати")).toBeTruthy();
      });

      expect(screen.queryByTestId("flashcard-grammar")).toBeNull();
      fireEvent.click(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      );

      expect(screen.queryByTestId("anki-diff")).toBeNull();
      expect(screen.queryByTestId("flashcard-example")).toBeNull();
      const revAnswer = screen.getByTestId("flashcard-answer-word");
      const revGrammar = screen.getByTestId("flashcard-grammar");
      const revRating = container.querySelector(".anki-rating-section")!;

      expect(screen.getByTestId("flashcard-grammar-label").textContent).toBe(
        "GRAMMATIK",
      );
      expect(screen.getByTestId("flashcard-grammar-text").textContent).toBe(
        "+ Dativ (jdm. helfen)",
      );
      expect(
        revAnswer.compareDocumentPosition(revGrammar) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(
        revGrammar.compareDocumentPosition(revRating) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      // Directly preceding sibling of .anki-rating-section (no error, no example)
      expect(revGrammar.nextElementSibling).toBe(revRating);
      unmount();
    }
  });

  it("hides GRAMMATIK completely when grammar_note is null, empty, whitespace/newlines, or undefined at runtime", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const emptyNotes: Array<string | null | undefined> = [
      null,
      "",
      "   \n\t ",
      undefined,
    ];

    for (const emptyNote of emptyNotes) {
      const card = makeCard({
        word_id: 610,
        word_de: "gehen",
        translation_ua: "йти",
        part_of_speech: "verb",
        grammar_note: emptyNote as string | null,
      });
      if (emptyNote === undefined) {
        delete (card as Partial<CardItem>).grammar_note;
      }

      const loadNextCard = vi
        .fn()
        .mockResolvedValue(makeNextResponse({ card }));
      const { container, unmount } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNextCard}
        />,
      );

      await openCategory("Дієслова");
      await waitFor(() => {
        expect(screen.getByText("йти")).toBeTruthy();
      });

      fireEvent.click(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      );

      expect(screen.queryByTestId("flashcard-grammar")).toBeNull();
      expect(container.querySelector(".flashcard-grammar")).toBeNull();
      unmount();
    }
  });

  it("renders grammar_note safely against XSS and supports **bold** markdown with unclosed ** fallback", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: makeCard({
          word_id: 620,
          word_de: "sich interessieren",
          translation_ua: "цікавитися",
          part_of_speech: "verb",
          grammar_note:
            "**sich** <script>alert(1)</script> + **für + Akk** & <img src=x onerror=alert(1)> **unclosed",
        }),
      }),
    );

    const { container } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("цікавитися")).toBeTruthy();
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Не знаю / Показати" }),
    );

    const grammarTextEl = screen.getByTestId("flashcard-grammar-text");
    const strongEls = Array.from(grammarTextEl.querySelectorAll("strong"));
    expect(strongEls.map((el) => el.textContent)).toEqual([
      "sich",
      "für + Akk",
    ]);
    expect(grammarTextEl.textContent).toBe(
      "sich <script>alert(1)</script> + für + Akk & <img src=x onerror=alert(1)> **unclosed",
    );
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
  });

  it("keeps grammar_note purely informational without affecting spelling check verdict or recommended FSRS rating (Partizip II OFF and ON)", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const verbCard = makeCard({
      word_id: 630,
      word_de: "warten",
      translation_ua: "чекати",
      part_of_speech: "verb",
      partizip_ii: "hat gewartet",
      grammar_note: "auf + Akkusativ (wartet auf jdn./etw.)",
    });
    const loadNextCard = vi
      .fn()
      .mockResolvedValue(makeNextResponse({ card: verbCard }));

    // 1. Partizip II OFF -> typing only word_de yields exact match & Good (rating 3) recommended
    const { unmount } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("чекати")).toBeTruthy();
    });

    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "warten" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    expect(screen.getByTestId("diff-user-answer").textContent).toBe("warten");
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='wrong']"),
    ).toBeNull();
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='missing']"),
    ).toBeNull();
    expect(screen.getByTestId("flashcard-grammar-text").textContent).toBe(
      "auf + Akkusativ (wartet auf jdn./etw.)",
    );
    const groupOff = screen.getByRole("group", {
      name: "Оцінка картки за FSRS",
    });
    expect(
      within(groupOff)
        .getByRole("button", { name: /Добре/ })
        .getAttribute("data-recommended"),
    ).toBe("true");
    unmount();

    // 2. Partizip II ON -> typing "warten, hat gewartet" without grammar_note yields exact match & Good (rating 3) recommended
    window.localStorage.setItem(PARTIZIP_MODE_STORAGE_KEY, "true");
    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("чекати")).toBeTruthy();
    });

    expect(screen.queryByTestId("flashcard-grammar")).toBeNull();
    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "warten, hat gewartet" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    expect(screen.getByTestId("flashcard-answer-word").textContent).toBe(
      "warten, hat gewartet",
    );
    expect(
      screen
        .getByTestId("diff-user-answer")
        .querySelector("[data-diff-kind='wrong']"),
    ).toBeNull();
    expect(screen.getByTestId("flashcard-grammar-text").textContent).toBe(
      "auf + Akkusativ (wartet auf jdn./etw.)",
    );
    const groupOn = screen.getByRole("group", {
      name: "Оцінка картки за FSRS",
    });
    expect(
      within(groupOn)
        .getByRole("button", { name: /Добре/ })
        .getAttribute("data-recommended"),
    ).toBe("true");
  });

  it("clears previous grammar_note across next card and category switches, and works across purple and der/das/die card tones", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const longNote =
      "reflexiv (sich erinnern) + an + Akkusativ — використовується з прийменником an у знахідному відмінку; при запереченні nicht стоїть перед прийменником, у Perfekt із допоміжним дієсловом haben.";
    const verbWithNote = makeCard({
      word_id: 701,
      word_de: "sich erinnern",
      translation_ua: "пригадувати",
      part_of_speech: "verb",
      grammar_note: longNote,
    });
    const verbWithoutNote = makeCard({
      word_id: 702,
      word_de: "lesen",
      translation_ua: "читати",
      part_of_speech: "verb",
      grammar_note: null,
    });
    const derNounWithNote = makeCard({
      word_id: 703,
      word_de: "der Bedarf",
      translation_ua: "потреба",
      part_of_speech: "noun",
      grammar_note: "an + Dativ (Bedarf an etw.)",
    });
    const dasNounWithNote = makeCard({
      word_id: 704,
      word_de: "das Interesse",
      translation_ua: "інтерес",
      part_of_speech: "noun",
      grammar_note: "an + Dativ (Interesse an etw.)",
    });
    const dieNounWithNote = makeCard({
      word_id: 705,
      word_de: "die Angst",
      translation_ua: "страх",
      part_of_speech: "noun",
      grammar_note: "vor + Dativ (Angst vor etw.)",
    });

    const loadNextCard = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      .mockResolvedValueOnce(makeNextResponse({ card: verbWithNote }))
      .mockResolvedValueOnce(makeNextResponse({ card: verbWithoutNote }))
      .mockResolvedValueOnce(makeNextResponse({ card: derNounWithNote }))
      .mockResolvedValueOnce(makeNextResponse({ card: dasNounWithNote }))
      .mockResolvedValueOnce(makeNextResponse({ card: dieNounWithNote }));

    const submitReview = vi
      .fn<(wordId: number, rating: CardRating) => Promise<CardReviewResponse>>()
      .mockImplementation(async (wordId, rating) =>
        makeReviewResponse(wordId, rating),
      );

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
        submitReview={submitReview}
      />,
    );

    // 1. Verb with long grammar_note (purple tone on back)
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("пригадувати")).toBeTruthy();
    });
    expect(screen.queryByTestId("flashcard-grammar")).toBeNull();

    fireEvent.click(
      screen.getByRole("button", { name: "Не знаю / Показати" }),
    );
    expect(screen.getByTestId("flashcard").getAttribute("data-card-tone")).toBe(
      "purple",
    );
    expect(screen.getByTestId("flashcard-grammar-text").textContent).toBe(
      longNote,
    );

    // Rate card -> next verb has grammar_note: null -> must NOT stick!
    fireEvent.click(screen.getByRole("button", { name: /Добре/ }));
    await waitFor(() => {
      expect(screen.getByText("читати")).toBeTruthy();
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Не знаю / Показати" }),
    );
    expect(screen.queryByTestId("flashcard-grammar")).toBeNull();
    expect(screen.queryByText(longNote)).toBeNull();

    // 2. Switch category to Іменники -> check der, das, die tones with grammar_note
    fireEvent.click(screen.getByRole("button", { name: "← Категорії" }));
    await openCategory("Іменники");

    const nounExpectations: Array<{
      translation: string;
      tone: "der" | "das" | "die";
      note: string;
    }> = [
      {
        translation: "потреба",
        tone: "der",
        note: "an + Dativ (Bedarf an etw.)",
      },
      {
        translation: "інтерес",
        tone: "das",
        note: "an + Dativ (Interesse an etw.)",
      },
      {
        translation: "страх",
        tone: "die",
        note: "vor + Dativ (Angst vor etw.)",
      },
    ];

    for (let index = 0; index < nounExpectations.length; index += 1) {
      const expected = nounExpectations[index]!;
      await waitFor(() => {
        expect(screen.getByText(expected.translation)).toBeTruthy();
      });
      // Front side is always purple with NO grammar note
      expect(
        screen.getByTestId("flashcard").getAttribute("data-card-tone"),
      ).toBe("purple");
      expect(screen.queryByTestId("flashcard-grammar")).toBeNull();

      fireEvent.click(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      );
      expect(
        screen.getByTestId("flashcard").getAttribute("data-card-tone"),
      ).toBe(expected.tone);
      expect(screen.getByTestId("flashcard-grammar-label").textContent).toBe(
        "GRAMMATIK",
      );
      expect(screen.getByTestId("flashcard-grammar-text").textContent).toBe(
        expected.note,
      );

      if (index < nounExpectations.length - 1) {
        fireEvent.click(screen.getByRole("button", { name: /Добре/ }));
      }
    }
  });

  it("ignores definite article case for noun cards while preserving noun stem case sensitivity, gender badge/tone, and FSRS recommendations", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const antwortCard = makeCard({
      word_id: 801,
      word_de: "Die Antwort",
      translation_ua: "відповідь",
      part_of_speech: "noun",
    });
    const loadAntwort = vi
      .fn()
      .mockResolvedValue(makeNextResponse({ card: antwortCard }));

    // 1. "die Antwort" vs "Die Antwort" -> 100% match, die tone/badge, rating 3 ("Добре") recommended
    const { unmount: unmountExact } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadAntwort}
      />,
    );
    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByText("відповідь")).toBeTruthy();
    });

    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "die Antwort" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    const exactCardEl = screen.getByTestId("flashcard");
    expect(exactCardEl.getAttribute("data-card-tone")).toBe("die");
    expect(exactCardEl.className).toContain("flashcard--die");
    expect(screen.getByTestId("badge-article").getAttribute("data-article")).toBe(
      "die",
    );
    expect(screen.getByTestId("badge-article").textContent).toBe("die");

    const exactUserDiff = screen.getByTestId("diff-user-answer");
    const exactUserSegs = Array.from(
      exactUserDiff.querySelectorAll("[data-diff-kind]"),
    );
    expect(exactUserSegs).toHaveLength(1);
    expect(exactUserSegs[0]?.getAttribute("data-diff-kind")).toBe("match");
    expect(exactUserSegs[0]?.textContent).toBe("die Antwort");
    expect(exactUserDiff.querySelector("[data-diff-kind='wrong']")).toBeNull();
    expect(exactUserDiff.querySelector("[data-diff-kind='missing']")).toBeNull();

    const exactExpectedDiff = screen.getByTestId("diff-expected-answer");
    const exactExpectedSegs = Array.from(
      exactExpectedDiff.querySelectorAll("[data-diff-kind]"),
    );
    expect(exactExpectedSegs).toHaveLength(1);
    expect(exactExpectedSegs[0]?.getAttribute("data-diff-kind")).toBe("match");
    expect(exactExpectedSegs[0]?.textContent).toBe("Die Antwort");
    expect(
      exactExpectedDiff.querySelector("[data-diff-kind='missed']"),
    ).toBeNull();

    const exactRatingGroup = screen.getByRole("group", {
      name: "Оцінка картки за FSRS",
    });
    expect(
      within(exactRatingGroup)
        .getByRole("button", { name: /Добре/ })
        .getAttribute("data-recommended"),
    ).toBe("true");
    expect(
      within(exactRatingGroup)
        .getByRole("button", { name: /Важко/ })
        .getAttribute("data-recommended"),
    ).toBeNull();
    unmountExact();

    // 2. "die antwort" vs "Die Antwort" -> "die " match, "a"/"A" wrong/missed, rating 2 ("Важко") recommended
    const { unmount: unmountLowerStem } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadAntwort}
      />,
    );
    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByText("відповідь")).toBeTruthy();
    });

    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "die antwort" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    const lowerCardEl = screen.getByTestId("flashcard");
    expect(lowerCardEl.getAttribute("data-card-tone")).toBe("die");
    expect(screen.getByTestId("badge-article").getAttribute("data-article")).toBe(
      "die",
    );

    const lowerUserSegs = Array.from(
      screen
        .getByTestId("diff-user-answer")
        .querySelectorAll("[data-diff-kind]"),
    ).map((el) => ({
      text: el.textContent,
      kind: el.getAttribute("data-diff-kind"),
    }));
    expect(lowerUserSegs).toEqual([
      { text: "die ", kind: "match" },
      { text: "a", kind: "wrong" },
      { text: "ntwort", kind: "match" },
    ]);

    const lowerExpectedSegs = Array.from(
      screen
        .getByTestId("diff-expected-answer")
        .querySelectorAll("[data-diff-kind]"),
    ).map((el) => ({
      text: el.textContent,
      kind: el.getAttribute("data-diff-kind"),
    }));
    expect(lowerExpectedSegs).toEqual([
      { text: "Die ", kind: "match" },
      { text: "A", kind: "missed" },
      { text: "ntwort", kind: "match" },
    ]);

    const lowerRatingGroup = screen.getByRole("group", {
      name: "Оцінка картки за FSRS",
    });
    expect(
      within(lowerRatingGroup)
        .getByRole("button", { name: /Важко/ })
        .getAttribute("data-recommended"),
    ).toBe("true");
    expect(
      within(lowerRatingGroup)
        .getByRole("button", { name: /Добре/ })
        .getAttribute("data-recommended"),
    ).toBeNull();
    unmountLowerStem();
  });

  it("renders iOS English switch with exact ARIA/markup and exact queue-bar order across all 4 categories on active card and all-caught-up states", async () => {
    const categoryCases: Array<{
      category: CardCategory;
      label: string;
      hasPartizip: boolean;
      word: string;
      translationUa: string;
      translationEn: string;
    }> = [
      {
        category: "verb",
        label: "Дієслова",
        hasPartizip: true,
        word: "geben",
        translationUa: "давати",
        translationEn: "to give",
      },
      {
        category: "noun",
        label: "Іменники",
        hasPartizip: false,
        word: "die Spätschicht",
        translationUa: "Вечірня зміна",
        translationEn: "Late shift",
      },
      {
        category: "adjective",
        label: "Прикметники",
        hasPartizip: false,
        word: "schnell",
        translationUa: "швидкий",
        translationEn: "fast",
      },
      {
        category: "other",
        label: "Інше",
        hasPartizip: false,
        word: "immer",
        translationUa: "завжди",
        translationEn: "always",
      },
    ];

    for (const tc of categoryCases) {
      const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
      const loadNextCard = vi
        .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
        .mockResolvedValueOnce(
          makeNextResponse({
            card: null,
            due_count: 0,
            new_count: 0,
            total_words: 3,
            is_practice_ahead: false,
          }),
        )
        .mockResolvedValueOnce(
          makeNextResponse({
            card: makeCard({
              word_id: 950,
              word_de: tc.word,
              translation_ua: tc.translationUa,
              translation_en: tc.translationEn,
              part_of_speech: tc.category,
              partizip_ii: tc.hasPartizip ? "hat gegeben" : null,
            }),
            due_count: 2,
            new_count: 4,
            total_words: 6,
            is_practice_ahead: true,
          }),
        );

      const { unmount } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNextCard}
        />,
      );

      await openCategory(tc.label);

      // 1. All-caught-up screen
      await waitFor(() => {
        expect(screen.getByText("Усе на сьогодні повторено!")).toBeTruthy();
      });

      const doneBar = screen.getByLabelText("Стан черги карток");
      const doneChildren = Array.from(doneBar.children);
      if (tc.hasPartizip) {
        expect(doneChildren).toHaveLength(4);
        expect(doneChildren[0]?.getAttribute("role")).toBe("switch");
        expect(doneChildren[0]?.textContent).toBe("Partizip II");
        expect(doneChildren[1]?.getAttribute("role")).toBe("switch");
        expect(doneChildren[1]?.textContent).toBe("English");
        expect(doneChildren[2]?.textContent).toBe("Дозріло: 0");
        expect(doneChildren[3]?.textContent).toBe("Нових: 0");
      } else {
        expect(doneChildren).toHaveLength(3);
        expect(doneChildren[0]?.getAttribute("role")).toBe("switch");
        expect(doneChildren[0]?.textContent).toBe("English");
        expect(doneChildren[1]?.textContent).toBe("Дозріло: 0");
        expect(doneChildren[2]?.textContent).toBe("Нових: 0");
        expect(screen.queryByRole("switch", { name: "Partizip II" })).toBeNull();
      }

      // Verify exact iOS switch markup and ARIA attributes
      const englishSwitchDone = screen.getByRole("switch", { name: "English" });
      expect(englishSwitchDone.tagName).toBe("BUTTON");
      expect(englishSwitchDone.getAttribute("type")).toBe("button");
      expect(englishSwitchDone.getAttribute("aria-checked")).toBe("false");
      expect(englishSwitchDone.className).toContain("ios-switch-control");
      expect(
        englishSwitchDone.querySelector(".ios-switch-label")?.textContent,
      ).toBe("English");
      const track = englishSwitchDone.querySelector(".ios-switch-track");
      expect(track?.getAttribute("aria-hidden")).toBe("true");
      expect(track?.querySelector(".ios-switch-thumb")).toBeTruthy();

      // 2. Active card (practice-ahead) -> front and back
      fireEvent.click(
        screen.getByRole("button", { name: "Потренувати наперед" }),
      );
      await waitFor(() => {
        expect(screen.getByText(tc.translationUa)).toBeTruthy();
      });

      const assertActiveOrder = () => {
        const activeBar = screen.getByLabelText("Стан черги карток");
        const activeChildren = Array.from(activeBar.children);
        if (tc.hasPartizip) {
          expect(activeChildren).toHaveLength(5);
          expect(activeChildren[0]?.getAttribute("role")).toBe("switch");
          expect(activeChildren[0]?.textContent).toBe("Partizip II");
          expect(activeChildren[1]?.getAttribute("role")).toBe("switch");
          expect(activeChildren[1]?.textContent).toBe("English");
          expect(activeChildren[2]?.textContent).toBe("Дозріло: 2");
          expect(activeChildren[3]?.textContent).toBe("Нових: 4");
          expect(activeChildren[4]?.textContent).toBe("Повторення наперед");
        } else {
          expect(activeChildren).toHaveLength(4);
          expect(activeChildren[0]?.getAttribute("role")).toBe("switch");
          expect(activeChildren[0]?.textContent).toBe("English");
          expect(activeChildren[1]?.textContent).toBe("Дозріло: 2");
          expect(activeChildren[2]?.textContent).toBe("Нових: 4");
          expect(activeChildren[3]?.textContent).toBe("Повторення наперед");
          expect(
            screen.queryByRole("switch", { name: "Partizip II" }),
          ).toBeNull();
        }
      };

      assertActiveOrder();
      fireEvent.click(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      );
      expect(screen.getByTestId("flashcard-back")).toBeTruthy();
      assertActiveOrder();

      unmount();
    }
  });

  it("hides English switch on category selection, loading, error, empty dictionary, and empty category states", async () => {
    // 1. Categories loading -> categories error -> empty dictionary
    let resolveCatLoading!: (value: CardCategoriesResponse) => void;
    const loadCategoriesFlow = vi
      .fn<() => Promise<CardCategoriesResponse>>()
      .mockImplementationOnce(
        () =>
          new Promise<CardCategoriesResponse>((resolve) => {
            resolveCatLoading = resolve;
          }),
      )
      .mockRejectedValueOnce(new TypeError("Offline"))
      .mockResolvedValueOnce(
        makeCategoriesResponse({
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
        }),
      );

    const { unmount: u1 } = render(
      <CardsPage loadCategories={loadCategoriesFlow} loadNextCard={vi.fn()} />,
    );

    // Categories loading
    expect(screen.queryByRole("switch", { name: "English" })).toBeNull();
    resolveCatLoading(makeCategoriesResponse());

    // Category selection screen
    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });
    expect(screen.queryByRole("switch", { name: "English" })).toBeNull();
    u1();

    // Categories error & empty dictionary
    const { unmount: u2 } = render(
      <CardsPage loadCategories={loadCategoriesFlow} loadNextCard={vi.fn()} />,
    );
    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });
    expect(screen.queryByRole("switch", { name: "English" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Спробувати ще раз" }));
    await waitFor(() => {
      expect(screen.getByText("Словник поки що порожній")).toBeTruthy();
    });
    expect(screen.queryByRole("switch", { name: "English" })).toBeNull();
    u2();

    // 2. Card loading -> card error -> empty category
    let resolveCardLoading!: (value: NextCardResponse) => void;
    const loadCategoriesReady = vi
      .fn()
      .mockResolvedValue(makeCategoriesResponse());
    const loadNextCardFlow = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      .mockImplementationOnce(
        () =>
          new Promise<NextCardResponse>((resolve) => {
            resolveCardLoading = resolve;
          }),
      )
      .mockRejectedValueOnce(new TypeError("Failed"))
      .mockResolvedValueOnce(
        makeNextResponse({
          card: null,
          due_count: 0,
          new_count: 0,
          total_words: 0,
        }),
      );

    render(
      <CardsPage
        loadCategories={loadCategoriesReady}
        loadNextCard={loadNextCardFlow}
      />,
    );

    await openCategory("Іменники");
    // Card loading
    expect(screen.getByRole("status").getAttribute("aria-busy")).toBe("true");
    expect(screen.queryByRole("switch", { name: "English" })).toBeNull();

    // Resolve and go back to test error & empty category
    resolveCardLoading(makeNextResponse());
    await waitFor(() => {
      expect(screen.getByText("вправа")).toBeTruthy();
    });
    fireEvent.click(screen.getByRole("button", { name: "← Категорії" }));

    // Card error
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });
    expect(screen.queryByRole("switch", { name: "English" })).toBeNull();

    // Retry -> empty category
    fireEvent.click(screen.getByRole("button", { name: "Спробувати ще раз" }));
    await waitFor(() => {
      expect(
        screen.getByText("У цій категорії поки немає слів"),
      ).toBeTruthy();
    });
    expect(screen.queryByRole("switch", { name: "English" })).toBeNull();
  });

  it("persists English switch in localStorage across categories and reloads, and handles corrupt values and SecurityError/QuotaExceededError safely", async () => {
    expect(ENGLISH_MODE_STORAGE_KEY).toBe("deutsch_cards_show_english");

    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: makeCard({
          word_id: 960,
          word_de: "die Spätschicht",
          translation_ua: "Вечірня зміна",
          translation_en: "Late shift",
          part_of_speech: "noun",
        }),
      }),
    );

    // 1. Default false -> toggle ON -> persists across category switch and remount
    const { unmount: unmountFirst } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByText("Вечірня зміна")).toBeTruthy();
    });

    const sw = screen.getByRole("switch", { name: "English" });
    expect(sw.getAttribute("aria-checked")).toBe("false");

    fireEvent.click(sw);
    expect(sw.getAttribute("aria-checked")).toBe("true");
    expect(window.localStorage.getItem(ENGLISH_MODE_STORAGE_KEY)).toBe("true");
    expect(screen.getByText("Вечірня зміна | Late shift")).toBeTruthy();

    // Switch category -> remains ON
    fireEvent.click(screen.getByRole("button", { name: "← Категорії" }));
    await openCategory("Дієслова");
    await waitFor(() => {
      expect(screen.getByText("Вечірня зміна | Late shift")).toBeTruthy();
    });
    expect(
      screen
        .getByRole("switch", { name: "English" })
        .getAttribute("aria-checked"),
    ).toBe("true");
    unmountFirst();

    // Remount -> reads persisted "true" from localStorage, toggle OFF writes "false"
    const { unmount: unmountSecond } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    await openCategory("Прикметники");
    await waitFor(() => {
      expect(screen.getByText("Вечірня зміна | Late shift")).toBeTruthy();
    });
    const swReloaded = screen.getByRole("switch", { name: "English" });
    expect(swReloaded.getAttribute("aria-checked")).toBe("true");
    fireEvent.click(swReloaded);
    expect(swReloaded.getAttribute("aria-checked")).toBe("false");
    expect(window.localStorage.getItem(ENGLISH_MODE_STORAGE_KEY)).toBe("false");
    expect(screen.getByText("Вечірня зміна")).toBeTruthy();
    unmountSecond();

    // 2. Corrupted values safely default to false
    for (const corruptValue of ["", "{broken", "1", "yes"]) {
      window.localStorage.setItem(ENGLISH_MODE_STORAGE_KEY, corruptValue);
      const { unmount } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNextCard}
        />,
      );
      await openCategory("Іменники");
      await waitFor(() => {
        expect(screen.getByText("Вечірня зміна")).toBeTruthy();
      });
      expect(
        screen
          .getByRole("switch", { name: "English" })
          .getAttribute("aria-checked"),
      ).toBe("false");
      unmount();
    }

    // 3. SecurityError on getItem and QuotaExceededError on setItem -> no crash, in-memory toggle works
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("Storage blocked", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByText("Вечірня зміна")).toBeTruthy();
    });

    const swBlocked = screen.getByRole("switch", { name: "English" });
    expect(swBlocked.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(swBlocked);
    expect(swBlocked.getAttribute("aria-checked")).toBe("true");
    expect(screen.getByText("Вечірня зміна | Late shift")).toBeTruthy();
    fireEvent.click(swBlocked);
    expect(swBlocked.getAttribute("aria-checked")).toBe("false");
    expect(screen.getByText("Вечірня зміна")).toBeTruthy();
  });

  it("renders 'UA | EN' with trimmed translation_en on front & back, omits '|' for null/empty/whitespace/undefined, and escapes XSS safely", async () => {
    window.localStorage.setItem(ENGLISH_MODE_STORAGE_KEY, "true");
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());

    // 1. Trimmed bilingual examples (including "/" in UA and outer spaces in EN)
    const bilingualCases = [
      {
        translationUa: "шкільна освіта / атестат",
        translationEn: "  School diploma  ",
        expected: "шкільна освіта / атестат | School diploma",
      },
      {
        translationUa: "Доглядальник/-ця за літніми",
        translationEn: "\tElderly caregiver\n",
        expected: "Доглядальник/-ця за літніми | Elderly caregiver",
      },
    ];

    for (const tc of bilingualCases) {
      const loadNextCard = vi.fn().mockResolvedValue(
        makeNextResponse({
          card: makeCard({
            word_de: "der Schulabschluss",
            translation_ua: tc.translationUa,
            translation_en: tc.translationEn,
          }),
        }),
      );
      const { container, unmount } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNextCard}
        />,
      );

      await openCategory("Іменники");
      await waitFor(() => {
        expect(
          container.querySelector(".flashcard-translation")?.textContent,
        ).toBe(tc.expected);
      });

      fireEvent.click(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      );
      expect(
        container.querySelector(".flashcard-translation-reminder")?.textContent,
      ).toBe(tc.expected);
      unmount();
    }

    // 2. Empty / missing translation_en (null, "", "   ", runtime undefined) -> UA only, no dangling "|"
    const emptyEnValues: Array<string | null | undefined> = [
      null,
      "",
      "   ",
      undefined,
    ];
    for (const emptyEn of emptyEnValues) {
      const card = makeCard({
        word_de: "der Zug",
        translation_ua: "потяг",
        translation_en: emptyEn as string | null,
      });
      if (emptyEn === undefined) {
        delete (card as Partial<CardItem>).translation_en;
      }

      const loadNextCard = vi
        .fn()
        .mockResolvedValue(makeNextResponse({ card }));
      const { container, unmount } = render(
        <CardsPage
          loadCategories={loadCategories}
          loadNextCard={loadNextCard}
        />,
      );

      await openCategory("Іменники");
      await waitFor(() => {
        expect(
          container.querySelector(".flashcard-translation")?.textContent,
        ).toBe("потяг");
      });
      expect(
        container.querySelector(".flashcard-translation")?.textContent,
      ).not.toContain("|");

      fireEvent.click(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      );
      expect(
        container.querySelector(".flashcard-translation-reminder")?.textContent,
      ).toBe("потяг");
      expect(
        container.querySelector(".flashcard-translation-reminder")?.textContent,
      ).not.toContain("|");
      unmount();
    }

    // 3. XSS safety: HTML / script payloads rendered strictly as escaped text
    const xssPayload = "<img src=x onerror=alert(1)> <script>alert(2)</script>";
    const loadXssCard = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: makeCard({
          word_de: "der Test",
          translation_ua: "тест",
          translation_en: xssPayload,
        }),
      }),
    );

    const { container } = render(
      <CardsPage loadCategories={loadCategories} loadNextCard={loadXssCard} />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(
        container.querySelector(".flashcard-translation")?.textContent,
      ).toBe(`тест | ${xssPayload}`);
    });
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();

    fireEvent.click(
      screen.getByRole("button", { name: "Не знаю / Показати" }),
    );
    expect(
      container.querySelector(".flashcard-translation-reminder")?.textContent,
    ).toBe(`тест | ${xssPayload}`);
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
  });

  it("toggles English instantly on front and back without losing typed input, flipping card, changing diff/FSRS rating, affecting Partizip II, or triggering API calls", async () => {
    const verbCard = makeCard({
      word_id: 980,
      word_de: "beginnen",
      translation_ua: "починати",
      translation_en: "to begin",
      part_of_speech: "verb",
      partizip_ii: "hat begonnen",
    });
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi
      .fn()
      .mockResolvedValue(makeNextResponse({ card: verbCard }));

    const { container } = render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Дієслова");
    await waitFor(() => {
      expect(
        container.querySelector(".flashcard-translation")?.textContent,
      ).toBe("починати");
    });

    expect(loadCategories).toHaveBeenCalledTimes(1);
    expect(loadNextCard).toHaveBeenCalledTimes(1);

    const englishSwitch = screen.getByRole("switch", { name: "English" });
    const partizipSwitch = screen.getByRole("switch", { name: "Partizip II" });
    const input = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;

    // Type partial answer with a typo on front side
    fireEvent.change(input, { target: { value: "beginen" } });

    // Toggle English ON on front side
    fireEvent.click(englishSwitch);
    expect(englishSwitch.getAttribute("aria-checked")).toBe("true");
    expect(
      container.querySelector(".flashcard-translation")?.textContent,
    ).toBe("починати | to begin");
    expect(input.value).toBe("beginen");
    expect(screen.getByTestId("flashcard").getAttribute("data-card-side")).toBe(
      "front",
    );
    expect(partizipSwitch.getAttribute("aria-checked")).toBe("false");
    expect(window.localStorage.getItem(PARTIZIP_MODE_STORAGE_KEY)).toBeNull();
    expect(loadNextCard).toHaveBeenCalledTimes(1);
    expect(loadCategories).toHaveBeenCalledTimes(1);

    // Toggle Partizip II ON -> must NOT affect English state
    fireEvent.click(partizipSwitch);
    expect(partizipSwitch.getAttribute("aria-checked")).toBe("true");
    expect(englishSwitch.getAttribute("aria-checked")).toBe("true");
    expect(window.localStorage.getItem(ENGLISH_MODE_STORAGE_KEY)).toBe("true");
    expect(
      container.querySelector(".flashcard-translation")?.textContent,
    ).toBe("починати | to begin");
    // Turn Partizip II back OFF before checking single-word typo
    fireEvent.click(partizipSwitch);
    expect(englishSwitch.getAttribute("aria-checked")).toBe("true");

    // Toggle English OFF on front side -> keeps typed text
    fireEvent.click(englishSwitch);
    expect(
      container.querySelector(".flashcard-translation")?.textContent,
    ).toBe("починати");
    expect(input.value).toBe("beginen");

    // Check answer -> back side with diff and recommended FSRS rating ("Знову")
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));
    expect(screen.getByTestId("flashcard").getAttribute("data-card-side")).toBe(
      "back",
    );
    expect(
      container.querySelector(".flashcard-translation-reminder")?.textContent,
    ).toBe("починати");
    const initialUserDiff = screen.getByTestId("diff-user-answer").textContent;
    const initialExpectedDiff = screen.getByTestId(
      "diff-expected-answer",
    ).textContent;
    const ratingGroup = screen.getByRole("group", {
      name: "Оцінка картки за FSRS",
    });
    expect(
      within(ratingGroup)
        .getByRole("button", { name: /Знову/ })
        .getAttribute("data-recommended"),
    ).toBe("true");

    // Toggle English ON while on back side -> updates reminder instantly without resetting side, diff, rating, or Partizip II
    fireEvent.click(englishSwitch);
    expect(screen.getByTestId("flashcard").getAttribute("data-card-side")).toBe(
      "back",
    );
    expect(
      container.querySelector(".flashcard-translation-reminder")?.textContent,
    ).toBe("починати | to begin");
    expect(screen.getByTestId("diff-user-answer").textContent).toBe(
      initialUserDiff,
    );
    expect(screen.getByTestId("diff-expected-answer").textContent).toBe(
      initialExpectedDiff,
    );
    expect(
      within(ratingGroup)
        .getByRole("button", { name: /Знову/ })
        .getAttribute("data-recommended"),
    ).toBe("true");
    expect(partizipSwitch.getAttribute("aria-checked")).toBe("false");

    // Toggle English OFF on back side -> reverts reminder instantly
    fireEvent.click(englishSwitch);
    expect(
      container.querySelector(".flashcard-translation-reminder")?.textContent,
    ).toBe("починати");
    expect(screen.getByTestId("flashcard").getAttribute("data-card-side")).toBe(
      "back",
    );

    // Zero extra API calls throughout all toggles
    expect(loadNextCard).toHaveBeenCalledTimes(1);
    expect(loadCategories).toHaveBeenCalledTimes(1);
  });

  it("silently refreshes category counters and exits empty dictionary state on isActive false -> true and visibilitychange without skeleton, keeping categories on transient error", async () => {
    let resolveSecond!: (value: CardCategoriesResponse) => void;
    const emptyResponse = makeCategoriesResponse({
      categories: [
        { category: "noun", label_ua: "Іменники", total_words: 0, due_count: 0, new_count: 0 },
        { category: "verb", label_ua: "Дієслова", total_words: 0, due_count: 0, new_count: 0 },
        { category: "adjective", label_ua: "Прикметники", total_words: 0, due_count: 0, new_count: 0 },
        { category: "other", label_ua: "Інше", total_words: 0, due_count: 0, new_count: 0 },
      ],
      total_words: 0,
    });
    const populatedResponse = makeCategoriesResponse({
      categories: [
        { category: "noun", label_ua: "Іменники", total_words: 2, due_count: 1, new_count: 1 },
        { category: "verb", label_ua: "Дієслова", total_words: 0, due_count: 0, new_count: 0 },
        { category: "adjective", label_ua: "Прикметники", total_words: 0, due_count: 0, new_count: 0 },
        { category: "other", label_ua: "Інше", total_words: 0, due_count: 0, new_count: 0 },
      ],
      total_words: 2,
    });
    const updatedViaVisibility = makeCategoriesResponse({
      categories: [
        { category: "noun", label_ua: "Іменники", total_words: 2, due_count: 1, new_count: 1 },
        { category: "verb", label_ua: "Дієслова", total_words: 3, due_count: 2, new_count: 1 },
        { category: "adjective", label_ua: "Прикметники", total_words: 0, due_count: 0, new_count: 0 },
        { category: "other", label_ua: "Інше", total_words: 0, due_count: 0, new_count: 0 },
      ],
      total_words: 5,
    });

    const loadCategories = vi
      .fn<() => Promise<CardCategoriesResponse>>()
      .mockResolvedValueOnce(emptyResponse)
      .mockImplementationOnce(
        () =>
          new Promise<CardCategoriesResponse>((resolve) => {
            resolveSecond = resolve;
          }),
      )
      .mockResolvedValueOnce(updatedViaVisibility)
      .mockRejectedValueOnce(new TypeError("Offline"));
    const loadNextCard = vi.fn();

    const { rerender } = render(
      <CardsPage
        isActive={true}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Словник поки що порожній")).toBeTruthy();
    });

    // Reactivate -> silent refresh without loading skeleton
    rerender(
      <CardsPage
        isActive={false}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    rerender(
      <CardsPage
        isActive={true}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    expect(loadCategories).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/Завантажуємо категорії/i)).toBeNull();
    expect(screen.getByText("Словник поки що порожній")).toBeTruthy();

    resolveSecond(populatedResponse);
    await waitFor(() => {
      expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    });
    const verbBtnBefore = screen.getByRole("button", {
      name: /Дієслова/,
    }) as HTMLButtonElement;
    expect(verbBtnBefore.disabled).toBe(true);

    // visibilitychange visible -> unlocks verb category silently
    setDocumentVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    await waitFor(() => {
      const verbBtnAfter = screen.getByRole("button", {
        name: /Дієслова/,
      }) as HTMLButtonElement;
      expect(verbBtnAfter.disabled).toBe(false);
      expect(within(verbBtnAfter).getByText("Усього: 3")).toBeTruthy();
    });

    // Transient error on next reactivation -> categories remain visible without alert
    rerender(
      <CardsPage
        isActive={false}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    rerender(
      <CardsPage
        isActive={true}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    await waitFor(() => {
      expect(loadCategories).toHaveBeenCalledTimes(4);
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("Оберіть частину мови")).toBeTruthy();
    expect(loadNextCard).not.toHaveBeenCalled();
  });

  it("does not trigger any API requests and preserves active card, draft, and open back on isActive/visibilitychange when category is selected", async () => {
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());

    const { rerender } = render(
      <CardsPage
        isActive={true}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );

    await openCategory("Іменники");
    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });

    const input = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;
    fireEvent.change(input, { target: { value: "die Üb" } });

    rerender(
      <CardsPage
        isActive={false}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    rerender(
      <CardsPage
        isActive={true}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    setDocumentVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));

    expect(loadCategories).toHaveBeenCalledTimes(1);
    expect(loadNextCard).toHaveBeenCalledTimes(1);
    expect(
      (screen.getByLabelText("Введіть слово німецькою") as HTMLInputElement)
        .value,
    ).toBe("die Üb");

    // Open back side and repeat deactivation/reactivation
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));
    expect(screen.getByTestId("flashcard-back")).toBeTruthy();

    rerender(
      <CardsPage
        isActive={false}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    rerender(
      <CardsPage
        isActive={true}
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
      />,
    );
    document.dispatchEvent(new Event("visibilitychange"));

    expect(loadCategories).toHaveBeenCalledTimes(1);
    expect(loadNextCard).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("flashcard-back")).toBeTruthy();
  });

  it("passes measured durationMs to submitReview without resetting on switch toggles or spelling checks", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-01T10:00:00.000Z"));

    const verbCard = makeCard({
      word_id: 501,
      word_de: "gehen",
      translation_ua: "йти",
      translation_en: "to go",
      part_of_speech: "verb",
      partizip_ii: "ist gegangen",
    });
    const loadCategories = vi.fn().mockResolvedValue(makeCategoriesResponse());
    const loadNextCard = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      .mockResolvedValueOnce(makeNextResponse({ card: verbCard }))
      .mockResolvedValueOnce(
        makeNextResponse({
          card: null,
          due_count: 0,
          new_count: 0,
          total_words: 8,
        }),
      );
    const submitReview = vi
      .fn<
        (
          wordId: number,
          rating: CardRating,
          durationMs?: number,
        ) => Promise<CardReviewResponse>
      >()
      .mockResolvedValue(makeReviewResponse(501, 3));

    render(
      <CardsPage
        loadCategories={loadCategories}
        loadNextCard={loadNextCard}
        submitReview={submitReview}
      />,
    );

    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByRole("button", { name: /Дієслова/ })).toBeTruthy();

    vi.advanceTimersByTime(10_000);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Дієслова/ }));
      await Promise.resolve();
    });
    expect(screen.getByText("йти")).toBeTruthy();

    // Toggling switches & typing/checking answer must NOT reset elapsed timer
    vi.advanceTimersByTime(1_000);
    fireEvent.click(screen.getByRole("switch", { name: "Partizip II" }));
    fireEvent.click(screen.getByRole("switch", { name: "English" }));

    vi.advanceTimersByTime(1_500);
    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "gehen, ist gegangen" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    vi.advanceTimersByTime(850);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Добре/ }));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText("Усе на сьогодні повторено!")).toBeTruthy();

    expect(submitReview).toHaveBeenCalledTimes(1);
    expect(submitReview).toHaveBeenCalledWith(501, 3, 3350);
  });
});
