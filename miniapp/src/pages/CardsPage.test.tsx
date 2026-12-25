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
  CardCategoriesResponse,
  CardCategory,
  CardCategorySummary,
  CardItem,
  CardRating,
  CardReviewResponse,
  GetNextCardParams,
  NextCardResponse,
} from "../api/types";
import { CardsPage, PARTIZIP_MODE_STORAGE_KEY } from "./CardsPage";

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
    part_of_speech: "іменник",
    partizip_ii: null,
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

describe("CardsPage", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    cleanup();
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
    expect(submitReview).toHaveBeenCalledWith(201, 3);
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
    expect(doneChildren[0]?.getAttribute("role")).toBe("switch");
    expect(doneChildren[0]?.textContent).toContain("Partizip II");
    expect(doneChildren[1]?.textContent).toBe("Дозріло: 0");
    expect(doneChildren[2]?.textContent).toBe("Нових: 0");

    // Toggle ON from all-caught-up screen and persist to localStorage
    const doneSwitch = screen.getByRole("switch", { name: "Partizip II" });
    expect(doneSwitch.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(doneSwitch);
    expect(doneSwitch.getAttribute("aria-checked")).toBe("true");
    expect(window.localStorage.getItem(PARTIZIP_MODE_STORAGE_KEY)).toBe("true");

    // Enter practice-ahead -> active card queue bar order: [Switch, Дозріло, Нових, Повторення наперед]
    fireEvent.click(
      screen.getByRole("button", { name: "Потренувати наперед" }),
    );
    await waitFor(() => {
      expect(screen.getByText("давати")).toBeTruthy();
    });

    const activeBar = screen.getByLabelText("Стан черги карток");
    const activeChildren = Array.from(activeBar.children);
    expect(activeChildren).toHaveLength(4);
    expect(activeChildren[0]?.getAttribute("role")).toBe("switch");
    expect(activeChildren[0]?.textContent).toContain("Partizip II");
    expect(activeChildren[1]?.textContent).toBe("Дозріло: 1");
    expect(activeChildren[2]?.textContent).toBe("Нових: 2");
    expect(activeChildren[3]?.textContent).toBe("Повторення наперед");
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

      // Typing word_de alone is evaluated with requirePartizipII: false -> "Точно!"
      fireEvent.change(input, { target: { value: tc.word } });
      fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));
      expect(screen.getByText("Точно!")).toBeTruthy();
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
    expect(screen.getByText("Точно!")).toBeTruthy();
    expect(screen.getByText("Beginnen")).toBeTruthy();
    const group = screen.getByRole("group", { name: "Оцінка картки за FSRS" });
    expect(
      within(group)
        .getByRole("button", { name: /Добре/ })
        .getAttribute("data-recommended"),
    ).toBe("true");

    // Toggle ON while on back side -> immediately recomputes to missing_partizip and full target
    fireEvent.click(sw);
    expect(screen.getByText("Не вказано Partizip II")).toBeTruthy();
    expect(screen.getByText("Beginnen, hat begonnen")).toBeTruthy();
    expect(
      within(group)
        .getByRole("button", { name: /Важко/ })
        .getAttribute("data-recommended"),
    ).toBe("true");

    // Toggle OFF again on back side -> immediately restores exact single-word verdict
    fireEvent.click(sw);
    expect(screen.getByText("Точно!")).toBeTruthy();
    expect(screen.getByText("Beginnen")).toBeTruthy();
  });

  it("shows full target '<word_de>, <partizip_ii>' on reveal and auxiliary_error in verb Partizip II mode", async () => {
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

    const verbInput = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;
    expect(verbInput.placeholder).toBe("Наприклад: geben, hat gegeben");
    fireEvent.change(verbInput, { target: { value: "kommen, hat gekommen" } });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    expect(screen.getByText("Помилка в допоміжному дієслові")).toBeTruthy();
    expect(screen.getByText(/Правильно — «ist»/)).toBeTruthy();
    expect(screen.getByText("kommen, ist gekommen")).toBeTruthy();
  });

  it("renders front counters, translation, part_of_speech, and input mobile-autocorrect attributes", async () => {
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
    expect(screen.getByText("іменник")).toBeTruthy();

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
    expect(screen.getByText("Дрібна неточність")).toBeTruthy();
    expect(screen.getByText("die Übung")).toBeTruthy();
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
    expect(submitReview).toHaveBeenCalledWith(101, 4);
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
    expect(screen.getByTestId("diff-user-answer").textContent).toBe(
      "<script>alert(1)</script> & <b>x</b>",
    );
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
});
