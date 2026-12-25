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
  CardItem,
  CardRating,
  CardReviewResponse,
  GetNextCardParams,
  NextCardResponse,
} from "../api/types";
import { CardsPage, PARTIZIP_MODE_STORAGE_KEY } from "./CardsPage";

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

describe("CardsPage", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    window.localStorage.clear();
  });

  it("shows loading state and safely ignores responses resolving after unmount", async () => {
    let resolveLoad!: (value: NextCardResponse) => void;
    const loadNextCard = vi.fn(
      () =>
        new Promise<NextCardResponse>((resolve) => {
          resolveLoad = resolve;
        }),
    );

    const { unmount } = render(<CardsPage loadNextCard={loadNextCard} />);

    const statusEl = screen.getByRole("status");
    expect(statusEl.getAttribute("aria-busy")).toBe("true");
    expect(screen.getByText(/Завантажуємо наступну картку/i)).toBeTruthy();

    unmount();
    resolveLoad(makeNextResponse());
    await Promise.resolve();
    expect(loadNextCard).toHaveBeenCalledTimes(1);
  });

  it("renders empty dictionary state and navigates to Dictionary tab on button click", async () => {
    const onNavigateToDictionary = vi.fn();
    const loadNextCard = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: null,
        due_count: 0,
        new_count: 0,
        total_words: 0,
        is_practice_ahead: false,
      }),
    );

    render(
      <CardsPage
        loadNextCard={loadNextCard}
        onNavigateToDictionary={onNavigateToDictionary}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Словник поки що порожній")).toBeTruthy();
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Перейти до словника" }),
    );
    expect(onNavigateToDictionary).toHaveBeenCalledTimes(1);
  });

  it("renders all-caught-up state, starts practice-ahead, and cycles with excludeWordId", async () => {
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
      <CardsPage loadNextCard={loadNextCard} submitReview={submitReview} />,
    );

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
    expect(loadNextCard).toHaveBeenNthCalledWith(2, { practiceAhead: true });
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
      practiceAhead: true,
      excludeWordId: 201,
    });
  });

  it("renders front counters, translation, part_of_speech, and input mobile-autocorrect attributes", async () => {
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());
    render(<CardsPage loadNextCard={loadNextCard} />);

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
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());
    render(<CardsPage loadNextCard={loadNextCard} />);

    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });

    const input = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;

    // Insert at cursor in middle of text
    fireEvent.change(input, { target: { value: "die bung" } });
    input.focus();
    input.setSelectionRange(4, 4);

    fireEvent.click(screen.getByRole("button", { name: "ü" }));
    expect(input.value).toBe("die übung");
    expect(document.activeElement).toBe(input);
    expect(input.selectionStart).toBe(5);
    expect(input.selectionEnd).toBe(5);

    // Replace selected substring with ß
    fireEvent.change(input, { target: { value: "die Strasse" } });
    input.focus();
    input.setSelectionRange(8, 10); // selects "ss"

    fireEvent.click(screen.getByRole("button", { name: "ß" }));
    expect(input.value).toBe("die Straße");
    expect(document.activeElement).toBe(input);
    expect(input.selectionStart).toBe(9);
    expect(input.selectionEnd).toBe(9);

    // Verify ä and ö buttons also exist and insert
    fireEvent.click(screen.getByRole("button", { name: "ä" }));
    fireEvent.click(screen.getByRole("button", { name: "ö" }));
    expect(input.value).toBe("die Straßäöe");
  });

  it("guards against empty/whitespace submit and flips on valid click or Enter key", async () => {
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());
    render(<CardsPage loadNextCard={loadNextCard} />);

    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });

    const input = screen.getByLabelText("Введіть слово німецькою");
    const checkBtn = screen.getByRole("button", { name: "Перевірити" });

    // Empty click should not flip
    fireEvent.click(checkBtn);
    expect(screen.queryByTestId("flashcard-back")).toBeNull();

    // Whitespace-only Enter submit should not flip
    fireEvent.change(input, { target: { value: "    " } });
    fireEvent.submit(input.closest("form")!);
    expect(screen.queryByTestId("flashcard-back")).toBeNull();

    // Valid answer submitted via form Enter flips to back
    fireEvent.change(input, { target: { value: "die Ubung" } });
    fireEvent.submit(input.closest("form")!);

    const back = screen.getByTestId("flashcard-back");
    expect(back).toBeTruthy();
    expect(screen.getByText("Дрібна неточність")).toBeTruthy();
    expect(screen.getByText("die Übung")).toBeTruthy();
  });

  it("reveals answer on 'Не знаю / Показати', recommends rating 1, and lets user pick any of the 4 ratings", async () => {
    const nextCard = makeCard({
      word_id: 102,
      word_de: "das Haus",
      translation_ua: "будинок",
    });
    const loadNextCard = vi
      .fn()
      .mockResolvedValueOnce(makeNextResponse())
      .mockResolvedValueOnce(makeNextResponse({ card: nextCard }));
    const submitReview = vi
      .fn<(wordId: number, rating: CardRating) => Promise<CardReviewResponse>>()
      .mockResolvedValue(makeReviewResponse(101, 4));

    render(
      <CardsPage loadNextCard={loadNextCard} submitReview={submitReview} />,
    );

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
    const hardBtn = within(group).getByRole("button", { name: /Важко/ });
    const goodBtn = within(group).getByRole("button", { name: /Добре/ });
    const easyBtn = within(group).getByRole("button", { name: /Легко/ });

    expect(within(againBtn).getByText("1 хв")).toBeTruthy();
    expect(within(hardBtn).getByText("5 хв")).toBeTruthy();
    expect(within(goodBtn).getByText("10 хв")).toBeTruthy();
    expect(within(easyBtn).getByText("4 дн")).toBeTruthy();

    // Recommended rating is 1 ("Знову")
    expect(againBtn.getAttribute("data-recommended")).toBe("true");
    expect(easyBtn.getAttribute("data-recommended")).toBeNull();

    // User freely chooses a non-recommended rating (4 "Легко")
    fireEvent.click(easyBtn);

    await waitFor(() => {
      expect(screen.getByText("будинок")).toBeTruthy();
    });
    expect(submitReview).toHaveBeenCalledWith(101, 4);
    expect(
      (screen.getByLabelText("Введіть слово німецькою") as HTMLInputElement)
        .value,
    ).toBe("");
  });

  it("renders HTML-like characters safely as text without dangerouslySetInnerHTML", async () => {
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());
    const { container } = render(<CardsPage loadNextCard={loadNextCard} />);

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

  it("disables all 4 rating buttons during review submission to prevent double-clicks", async () => {
    let resolveReview!: (value: CardReviewResponse) => void;
    const submitReview = vi.fn(
      () =>
        new Promise<CardReviewResponse>((resolve) => {
          resolveReview = resolve;
        }),
    );
    const loadNextCard = vi
      .fn()
      .mockResolvedValueOnce(makeNextResponse())
      .mockResolvedValueOnce(
        makeNextResponse({
          card: makeCard({ word_id: 109, translation_ua: "місто" }),
        }),
      );

    render(
      <CardsPage loadNextCard={loadNextCard} submitReview={submitReview} />,
    );

    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });

    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "die Übung" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    const group = screen.getByRole("group", { name: "Оцінка картки за FSRS" });
    const buttons = within(group).getAllByRole("button") as HTMLButtonElement[];
    expect(buttons).toHaveLength(4);

    fireEvent.click(buttons[2]!); // Добре
    fireEvent.click(buttons[2]!); // rapid duplicate click
    fireEvent.click(buttons[3]!); // click another rating while pending

    expect(submitReview).toHaveBeenCalledTimes(1);
    for (const btn of buttons) {
      expect(btn.disabled).toBe(true);
    }

    resolveReview(makeReviewResponse(101, 3));
    await waitFor(() => {
      expect(screen.getByText("місто")).toBeTruthy();
    });
  });

  it("preserves back side on review error, shows alert, and allows retry without losing card", async () => {
    const loadNextCard = vi
      .fn()
      .mockResolvedValueOnce(makeNextResponse())
      .mockResolvedValueOnce(
        makeNextResponse({
          card: makeCard({ word_id: 110, translation_ua: "книга" }),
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
      .mockResolvedValueOnce(makeReviewResponse(101, 3));

    render(
      <CardsPage loadNextCard={loadNextCard} submitReview={submitReview} />,
    );

    await waitFor(() => {
      expect(screen.getByLabelText("Введіть слово німецькою")).toBeTruthy();
    });

    fireEvent.change(screen.getByLabelText("Введіть слово німецькою"), {
      target: { value: "die Übung" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    fireEvent.click(screen.getByRole("button", { name: /Добре/ }));

    await waitFor(() => {
      expect(screen.getByRole("alert").textContent).toMatch(/Помилка сервера/i);
    });

    // Back side and card word are preserved
    expect(screen.getByTestId("flashcard-back")).toBeTruthy();
    expect(screen.getAllByText("die Übung").length).toBeGreaterThanOrEqual(1);

    // Retry succeeds and advances to next card
    fireEvent.click(screen.getByRole("button", { name: /Добре/ }));

    await waitFor(() => {
      expect(screen.getByText("книга")).toBeTruthy();
    });
    expect(submitReview).toHaveBeenCalledTimes(2);
  });

  it("shows error alert with retry button when initial card load fails", async () => {
    const loadNextCard = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiError(
          "Помилка авторизації Telegram. Відкрийте застосунок повторно з бота.",
          { status: 401, code: "unauthorized" },
        ),
      )
      .mockResolvedValueOnce(makeNextResponse());

    render(<CardsPage loadNextCard={loadNextCard} />);

    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });
    expect(screen.getByRole("alert").textContent).toMatch(/авторизації/i);

    fireEvent.click(screen.getByRole("button", { name: "Спробувати ще раз" }));

    await waitFor(() => {
      expect(screen.getByText("вправа")).toBeTruthy();
    });
    expect(loadNextCard).toHaveBeenCalledTimes(2);
  });

  it("renders Partizip II switch on both active card and all-caught-up screen and persists state in localStorage", async () => {
    const loadNextCard = vi
      .fn()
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
          new_count: 0,
          total_words: 3,
          is_practice_ahead: true,
        }),
      );

    const { unmount } = render(<CardsPage loadNextCard={loadNextCard} />);

    await waitFor(() => {
      expect(screen.getByText("Усе на сьогодні повторено!")).toBeTruthy();
    });

    const doneSwitch = screen.getByRole("switch", { name: "Partizip II" });
    expect(doneSwitch.getAttribute("aria-checked")).toBe("false");

    // Toggle ON from all-caught-up screen
    fireEvent.click(doneSwitch);
    expect(doneSwitch.getAttribute("aria-checked")).toBe("true");
    expect(window.localStorage.getItem(PARTIZIP_MODE_STORAGE_KEY)).toBe("true");

    // Enter practice-ahead -> switch stays ON and active verb shows + Partizip II badge
    fireEvent.click(
      screen.getByRole("button", { name: "Потренувати наперед" }),
    );
    await waitFor(() => {
      expect(screen.getByText("давати")).toBeTruthy();
    });
    expect(
      screen.getByRole("switch", { name: "Partizip II" }).getAttribute("aria-checked"),
    ).toBe("true");
    expect(screen.getByText("+ Partizip II")).toBeTruthy();
    unmount();

    // Remounting restores stored "true" state
    const reloadMock = vi.fn().mockResolvedValue(
      makeNextResponse({
        card: makeCard({
          word_id: 301,
          word_de: "geben",
          translation_ua: "давати",
          part_of_speech: "verb",
          partizip_ii: "hat gegeben",
        }),
      }),
    );
    render(<CardsPage loadNextCard={reloadMock} />);
    await waitFor(() => {
      expect(screen.getByText("давати")).toBeTruthy();
    });
    expect(
      screen.getByRole("switch", { name: "Partizip II" }).getAttribute("aria-checked"),
    ).toBe("true");
  });

  it("handles corrupt localStorage data and SecurityError safely without crashing", async () => {
    window.localStorage.setItem(PARTIZIP_MODE_STORAGE_KEY, "{broken-json");
    const loadNextCard = vi.fn().mockResolvedValue(makeNextResponse());

    const { unmount } = render(<CardsPage loadNextCard={loadNextCard} />);
    await waitFor(() => {
      expect(screen.getByText("вправа")).toBeTruthy();
    });
    expect(
      screen.getByRole("switch", { name: "Partizip II" }).getAttribute("aria-checked"),
    ).toBe("false");
    unmount();

    // Simulate SecurityError on both getItem and setItem
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("Blocked", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Blocked", "SecurityError");
    });

    render(<CardsPage loadNextCard={loadNextCard} />);
    await waitFor(() => {
      expect(screen.getByText("вправа")).toBeTruthy();
    });

    const sw = screen.getByRole("switch", { name: "Partizip II" });
    expect(sw.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(sw);
    expect(sw.getAttribute("aria-checked")).toBe("true");
  });

  it("keeps nouns in queue without + Partizip II badge while enabling Partizip II mode for verbs", async () => {
    window.localStorage.setItem(PARTIZIP_MODE_STORAGE_KEY, "true");
    const nounCard = makeCard({
      word_id: 401,
      word_de: "der Zug",
      translation_ua: "потяг",
      part_of_speech: "noun",
      partizip_ii: null,
    });
    const verbCard = makeCard({
      word_id: 402,
      word_de: "kommen",
      translation_ua: "приходити",
      part_of_speech: "verb",
      partizip_ii: "ist gekommen",
    });

    const loadNextCard = vi
      .fn()
      .mockResolvedValueOnce(makeNextResponse({ card: nounCard }))
      .mockResolvedValueOnce(makeNextResponse({ card: verbCard }));
    const submitReview = vi
      .fn<(wordId: number, rating: CardRating) => Promise<CardReviewResponse>>()
      .mockResolvedValue(makeReviewResponse(401, 3));

    render(<CardsPage loadNextCard={loadNextCard} submitReview={submitReview} />);

    // Noun stays in queue (standard GET /cards/next, no filtering)
    await waitFor(() => {
      expect(screen.getByText("потяг")).toBeTruthy();
    });
    expect(loadNextCard).toHaveBeenCalledWith(undefined);
    expect(screen.queryByText("+ Partizip II")).toBeNull();
    const nounInput = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;
    expect(nounInput.placeholder).toBe("Наприклад: der Zug");

    // Check noun normally -> exact
    fireEvent.change(nounInput, { target: { value: "der Zug" } });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));
    expect(screen.getByText("Точно!")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Добре/ }));

    // Next card is a verb with partizip_ii -> shows + Partizip II badge and verb placeholder
    await waitFor(() => {
      expect(screen.getByText("приходити")).toBeTruthy();
    });
    expect(screen.getByText("+ Partizip II")).toBeTruthy();
    const verbInput = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;
    expect(verbInput.placeholder).toBe("Наприклад: geben, hat gegeben");

    // Wrong auxiliary hat instead of ist -> auxiliary_error recommending Hard (2)
    fireEvent.change(verbInput, { target: { value: "kommen, hat gekommen" } });
    fireEvent.click(screen.getByRole("button", { name: "Перевірити" }));

    expect(screen.getByText("Помилка в допоміжному дієслові")).toBeTruthy();
    expect(screen.getByText(/Правильно — «ist»/)).toBeTruthy();
    expect(screen.getByText("kommen, ist gekommen")).toBeTruthy();
    const group = screen.getByRole("group", { name: "Оцінка картки за FSRS" });
    expect(
      within(group)
        .getByRole("button", { name: /Важко/ })
        .getAttribute("data-recommended"),
    ).toBe("true");
  });

  it("handles mid-card Partizip II toggling on both front and back sides predictably", async () => {
    const verbCard = makeCard({
      word_id: 501,
      word_de: "Beginnen",
      translation_ua: "починати",
      part_of_speech: "verb",
      partizip_ii: "hat begonnen",
    });
    const loadNextCard = vi
      .fn()
      .mockResolvedValue(makeNextResponse({ card: verbCard }));

    render(<CardsPage loadNextCard={loadNextCard} />);

    await waitFor(() => {
      expect(screen.getByText("починати")).toBeTruthy();
    });

    const sw = screen.getByRole("switch", { name: "Partizip II" });
    const input = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;

    // Type lowercase infinitive on front side (DB has "Beginnen")
    fireEvent.change(input, { target: { value: "beginnen" } });
    expect(screen.queryByText("+ Partizip II")).toBeNull();
    expect(input.placeholder).toBe("Наприклад: der Zug");

    // Toggle ON on front side -> badge & placeholder update immediately while keeping typed text
    fireEvent.click(sw);
    expect(screen.getByText("+ Partizip II")).toBeTruthy();
    expect(input.placeholder).toBe("Наприклад: geben, hat gegeben");
    expect(input.value).toBe("beginnen");

    // Toggle OFF and check -> verb lowercase tolerance evaluates "beginnen" vs "Beginnen" as exact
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

    // Toggle ON while on back side -> immediately recomputes to missing_partizip and full target!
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

  it("shows full target '<word_de>, <partizip_ii>' on reveal in Partizip II mode", async () => {
    window.localStorage.setItem(PARTIZIP_MODE_STORAGE_KEY, "true");
    const verbCard = makeCard({
      word_id: 502,
      word_de: "geben",
      translation_ua: "давати",
      part_of_speech: "verb",
      partizip_ii: "hat gegeben",
    });
    const loadNextCard = vi
      .fn()
      .mockResolvedValue(makeNextResponse({ card: verbCard }));

    render(<CardsPage loadNextCard={loadNextCard} />);

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Не знаю / Показати" }),
      ).toBeTruthy();
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Не знаю / Показати" }),
    );

    expect(screen.getByText("geben, hat gegeben")).toBeTruthy();
    const group = screen.getByRole("group", { name: "Оцінка картки за FSRS" });
    expect(
      within(group)
        .getByRole("button", { name: /Знову/ })
        .getAttribute("data-recommended"),
    ).toBe("true");
  });
});
