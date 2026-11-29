import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import type {
  CardItem,
  CardRating,
  CardReviewResponse,
  GetNextCardParams,
  NextCardResponse,
} from "../api/types";
import { CardsPage } from "./CardsPage";

function makeCard(overrides: Partial<CardItem> = {}): CardItem {
  return {
    word_id: 101,
    word_de: "die Übung",
    translation_ua: "вправа",
    part_of_speech: "іменник",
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
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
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
});
