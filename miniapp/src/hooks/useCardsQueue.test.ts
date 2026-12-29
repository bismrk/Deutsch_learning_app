import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import type {
  CardCategoriesResponse,
  CardCategorySummary,
  CardItem,
  CardRating,
  CardReviewResponse,
  GetNextCardParams,
  NextCardResponse,
} from "../api/types";
import {
  ENGLISH_MODE_STORAGE_KEY,
  PARTIZIP_MODE_STORAGE_KEY,
  useCardsQueue,
} from "./useCardsQueue";

function makeCategories(): CardCategoriesResponse {
  return {
    categories: [
      {
        category: "noun",
        label_ua: "Іменники",
        total_words: 5,
        due_count: 2,
        new_count: 1,
      },
      {
        category: "verb",
        label_ua: "Дієслова",
        total_words: 3,
        due_count: 1,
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
        total_words: 1,
        due_count: 0,
        new_count: 1,
      },
    ],
    total_words: 9,
  };
}

function makeCard(overrides: Partial<CardItem> = {}): CardItem {
  return {
    word_id: 10,
    word_de: "der Zug",
    translation_ua: "потяг",
    translation_en: "train",
    part_of_speech: "noun",
    partizip_ii: null,
    cefr_level: "A1",
    example_de: null,
    grammar_note: null,
    state: 0,
    stability: 0,
    difficulty: 0,
    due_at: "2026-12-01T10:00:00Z",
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

function makeNext(overrides: Partial<NextCardResponse> = {}): NextCardResponse {
  return {
    card: makeCard(),
    due_count: 2,
    new_count: 1,
    total_words: 5,
    is_practice_ahead: false,
    ...overrides,
  };
}

function makeReview(wordId: number, rating: CardRating): CardReviewResponse {
  return {
    word_id: wordId,
    rating,
    state: 1,
    stability: 2.0,
    difficulty: 5.0,
    due_at: "2026-12-01T10:10:00Z",
    reps: 1,
    lapses: 0,
    last_review: "2026-12-01T10:00:00Z",
    next_interval_label_ua: "10 хв",
  };
}

function setDocumentVisibility(state: DocumentVisibilityState): void {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
}

describe("useCardsQueue", () => {
  beforeEach(() => {
    window.localStorage.clear();
    setDocumentVisibility("visible");
  });

  afterEach(() => {
    setDocumentVisibility("visible");
    vi.restoreAllMocks();
    window.localStorage.clear();
  });

  it("loads categories on mount, ignores empty category selection, and loads cards for selected category", async () => {
    const categories = makeCategories();
    const loadCategories = vi.fn().mockResolvedValue(categories);
    const loadNextCard = vi.fn().mockResolvedValue(makeNext());

    const { result } = renderHook(() =>
      useCardsQueue({ loadCategories, loadNextCard }),
    );

    await waitFor(() => {
      expect(result.current.categoriesStatus).toBe("ready");
    });
    expect(result.current.categoriesResponse).toEqual(categories);
    expect(loadNextCard).not.toHaveBeenCalled();

    // Selecting empty category is ignored
    act(() => {
      result.current.selectCategory(categories.categories[2]!);
    });
    expect(result.current.selectedCategory).toBeNull();
    expect(loadNextCard).not.toHaveBeenCalled();

    // Selecting non-empty category fetches next card
    act(() => {
      result.current.selectCategory(categories.categories[0]!);
    });
    await waitFor(() => {
      expect(result.current.cardStatus).toBe("ready");
    });
    expect(result.current.selectedCategory).toBe("noun");
    expect(result.current.activeCategoryLabel).toBe("Іменники");
    expect(result.current.card?.word_de).toBe("der Zug");
    expect(loadNextCard).toHaveBeenCalledWith({ category: "noun" });
  });

  it("persists partizipMode and showEnglish to localStorage and tolerates SecurityError / QuotaExceededError", async () => {
    window.localStorage.setItem(PARTIZIP_MODE_STORAGE_KEY, "true");
    window.localStorage.setItem(ENGLISH_MODE_STORAGE_KEY, "true");

    const loadCategories = vi.fn().mockResolvedValue(makeCategories());
    const { result, unmount } = renderHook(() =>
      useCardsQueue({ loadCategories }),
    );

    await waitFor(() => {
      expect(result.current.categoriesStatus).toBe("ready");
    });
    expect(result.current.partizipMode).toBe(true);
    expect(result.current.showEnglish).toBe(true);

    act(() => {
      result.current.togglePartizipMode();
      result.current.toggleEnglishMode();
    });
    expect(result.current.partizipMode).toBe(false);
    expect(result.current.showEnglish).toBe(false);
    expect(window.localStorage.getItem(PARTIZIP_MODE_STORAGE_KEY)).toBe("false");
    expect(window.localStorage.getItem(ENGLISH_MODE_STORAGE_KEY)).toBe("false");
    unmount();

    // Storage throws SecurityError / QuotaExceededError
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("Denied", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Full", "QuotaExceededError");
    });

    const { result: safeResult } = renderHook(() =>
      useCardsQueue({ loadCategories }),
    );
    await waitFor(() => {
      expect(safeResult.current.categoriesStatus).toBe("ready");
    });
    expect(safeResult.current.partizipMode).toBe(false);
    expect(safeResult.current.showEnglish).toBe(false);

    act(() => {
      safeResult.current.togglePartizipMode();
      safeResult.current.toggleEnglishMode();
    });
    expect(safeResult.current.partizipMode).toBe(true);
    expect(safeResult.current.showEnglish).toBe(true);
  });

  it("guards against double submit on selectRating and passes excludeWordId in practiceAheadMode", async () => {
    let resolveReview!: (value: CardReviewResponse) => void;
    const categories = makeCategories();
    const loadCategories = vi.fn().mockResolvedValue(categories);
    const loadNextCard = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      .mockResolvedValueOnce(
        makeNext({ card: null, due_count: 0, new_count: 0, is_practice_ahead: false }),
      )
      .mockResolvedValueOnce(
        makeNext({ card: makeCard({ word_id: 21 }), is_practice_ahead: true }),
      )
      .mockResolvedValueOnce(
        makeNext({ card: makeCard({ word_id: 22 }), is_practice_ahead: true }),
      );
    const submitReview = vi.fn(
      () =>
        new Promise<CardReviewResponse>((resolve) => {
          resolveReview = resolve;
        }),
    );

    const { result } = renderHook(() =>
      useCardsQueue({ loadCategories, loadNextCard, submitReview }),
    );

    await waitFor(() => {
      expect(result.current.categoriesStatus).toBe("ready");
    });

    act(() => {
      result.current.selectCategory(categories.categories[0]!);
    });
    await waitFor(() => {
      expect(result.current.cardStatus).toBe("ready");
      expect(result.current.card).toBeNull();
    });

    act(() => {
      result.current.startPracticeAhead();
    });
    await waitFor(() => {
      expect(result.current.card?.word_id).toBe(21);
      expect(result.current.practiceAheadMode).toBe(true);
    });

    // Empty check sets hint; non-empty check flips to back
    let accepted = true;
    act(() => {
      accepted = result.current.checkAnswer();
    });
    expect(accepted).toBe(false);
    expect(result.current.inputHint).toMatch(/Введіть відповідь/);

    act(() => {
      result.current.updateAnswer("der Zug");
    });
    expect(result.current.inputHint).toBeNull();
    act(() => {
      accepted = result.current.checkAnswer();
    });
    expect(accepted).toBe(true);
    expect(result.current.side).toBe("back");

    // Trigger two rapid rating submissions -> only one API call fires
    act(() => {
      void result.current.selectRating(3);
      void result.current.selectRating(4);
    });
    expect(submitReview).toHaveBeenCalledTimes(1);
    expect(submitReview).toHaveBeenCalledWith(21, 3);
    expect(result.current.isSubmittingReview).toBe(true);

    await act(async () => {
      resolveReview(makeReview(21, 3));
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(result.current.card?.word_id).toBe(22);
      expect(result.current.isSubmittingReview).toBe(false);
    });
    expect(loadNextCard).toHaveBeenLastCalledWith({
      category: "noun",
      practiceAhead: true,
      excludeWordId: 21,
    });
  });

  it("discards stale card responses after backToCategories and handles API errors safely", async () => {
    let resolveSlowCard!: (value: NextCardResponse) => void;
    const nounCategory: CardCategorySummary = makeCategories().categories[0]!;
    const loadCategories = vi
      .fn<() => Promise<CardCategoriesResponse>>()
      .mockResolvedValue(makeCategories());
    const loadNextCard = vi
      .fn<(params?: GetNextCardParams) => Promise<NextCardResponse>>()
      .mockImplementationOnce(
        () =>
          new Promise<NextCardResponse>((resolve) => {
            resolveSlowCard = resolve;
          }),
      )
      .mockRejectedValueOnce(
        new ApiError("Помилка сервера.", { status: 500, code: "server" }),
      );

    const { result } = renderHook(() =>
      useCardsQueue({ loadCategories, loadNextCard }),
    );
    await waitFor(() => {
      expect(result.current.categoriesStatus).toBe("ready");
    });

    act(() => {
      result.current.selectCategory(nounCategory);
    });
    expect(result.current.selectedCategory).toBe("noun");

    // Navigate back before slow card resolves
    act(() => {
      result.current.backToCategories();
    });
    expect(result.current.selectedCategory).toBeNull();

    // Resolve stale card -> must not overwrite state
    await act(async () => {
      resolveSlowCard(makeNext());
      await Promise.resolve();
    });
    expect(result.current.selectedCategory).toBeNull();
    expect(result.current.card).toBeNull();

    // Selecting again hits API error -> exposes Ukrainian message
    act(() => {
      result.current.selectCategory(nounCategory);
    });
    await waitFor(() => {
      expect(result.current.cardStatus).toBe("error");
    });
    expect(result.current.loadError).toBe("Помилка сервера.");
  });

  it("silently refreshes categories on isActive false -> true and visibilitychange when selectedCategory === null without loading flash, and keeps data on transient error", async () => {
    let resolveSilent!: (value: CardCategoriesResponse) => void;
    const emptyCategories: CardCategoriesResponse = {
      categories: makeCategories().categories.map((cat) => ({
        ...cat,
        total_words: 0,
        due_count: 0,
        new_count: 0,
      })),
      total_words: 0,
    };
    const updatedCategories = makeCategories();
    const visibleUpdatedCategories: CardCategoriesResponse = {
      ...updatedCategories,
      total_words: 12,
    };

    const loadCategories = vi
      .fn<() => Promise<CardCategoriesResponse>>()
      .mockResolvedValueOnce(emptyCategories)
      .mockImplementationOnce(
        () =>
          new Promise<CardCategoriesResponse>((resolve) => {
            resolveSilent = resolve;
          }),
      )
      .mockResolvedValueOnce(visibleUpdatedCategories)
      .mockRejectedValueOnce(new TypeError("Offline"));

    const { result, rerender } = renderHook(
      ({ isActive }) => useCardsQueue({ isActive, loadCategories }),
      { initialProps: { isActive: true } },
    );

    await waitFor(() => {
      expect(result.current.categoriesStatus).toBe("ready");
    });
    expect(result.current.categoriesResponse?.total_words).toBe(0);
    expect(loadCategories).toHaveBeenCalledTimes(1);

    // Deactivate -> reactivate: silent refresh keeps categoriesStatus === "ready"
    rerender({ isActive: false });
    rerender({ isActive: true });

    expect(loadCategories).toHaveBeenCalledTimes(2);
    expect(result.current.categoriesStatus).toBe("ready");
    expect(result.current.categoriesResponse?.total_words).toBe(0);

    await act(async () => {
      resolveSilent(updatedCategories);
      await Promise.resolve();
    });
    expect(result.current.categoriesResponse?.total_words).toBe(9);
    expect(result.current.categoriesStatus).toBe("ready");

    // visibilitychange hidden -> ignored
    setDocumentVisibility("hidden");
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(loadCategories).toHaveBeenCalledTimes(2);

    // visibilitychange visible -> silent refresh #3
    setDocumentVisibility("visible");
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() => {
      expect(result.current.categoriesResponse?.total_words).toBe(12);
    });
    expect(result.current.categoriesStatus).toBe("ready");

    // Transient silent error -> keeps already loaded categories
    rerender({ isActive: false });
    rerender({ isActive: true });
    await waitFor(() => {
      expect(loadCategories).toHaveBeenCalledTimes(4);
    });
    expect(result.current.categoriesStatus).toBe("ready");
    expect(result.current.categoriesResponse?.total_words).toBe(12);
    expect(result.current.categoriesError).toBeNull();
  });

  it("performs visible retry when categoriesResponse === null and ignores late category response after selectCategory", async () => {
    let resolveRecovery!: (value: CardCategoriesResponse) => void;
    let resolveLateSilent!: (value: CardCategoriesResponse) => void;

    const loadCategories = vi
      .fn<() => Promise<CardCategoriesResponse>>()
      .mockRejectedValueOnce(new TypeError("Offline"))
      .mockImplementationOnce(
        () =>
          new Promise<CardCategoriesResponse>((resolve) => {
            resolveRecovery = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<CardCategoriesResponse>((resolve) => {
            resolveLateSilent = resolve;
          }),
      );
    const loadNextCard = vi.fn().mockResolvedValue(makeNext());

    const { result, rerender } = renderHook(
      ({ isActive }) =>
        useCardsQueue({ isActive, loadCategories, loadNextCard }),
      { initialProps: { isActive: true } },
    );

    await waitFor(() => {
      expect(result.current.categoriesStatus).toBe("error");
    });

    // Reactivate -> visible retry (loading)
    rerender({ isActive: false });
    rerender({ isActive: true });
    expect(result.current.categoriesStatus).toBe("loading");

    const initialCategories = makeCategories();
    await act(async () => {
      resolveRecovery(initialCategories);
      await Promise.resolve();
    });
    expect(result.current.categoriesStatus).toBe("ready");

    // Trigger silent category refresh, then immediately pick a category before it settles
    rerender({ isActive: false });
    rerender({ isActive: true });
    expect(loadCategories).toHaveBeenCalledTimes(3);

    act(() => {
      result.current.selectCategory(initialCategories.categories[0]!);
    });
    await waitFor(() => {
      expect(result.current.cardStatus).toBe("ready");
    });

    // Resolve stale silent categories with different total -> must be discarded
    await act(async () => {
      resolveLateSilent({ ...initialCategories, total_words: 999 });
      await Promise.resolve();
    });
    expect(result.current.selectedCategory).toBe("noun");
    expect(result.current.categoriesResponse?.total_words).toBe(9);
  });

  it("never fetches categories or next card on activation or visibilitychange when selectedCategory !== null", async () => {
    const categories = makeCategories();
    const loadCategories = vi.fn().mockResolvedValue(categories);
    const loadNextCard = vi.fn().mockResolvedValue(makeNext());

    const { result, rerender } = renderHook(
      ({ isActive }) =>
        useCardsQueue({ isActive, loadCategories, loadNextCard }),
      { initialProps: { isActive: true } },
    );

    await waitFor(() => {
      expect(result.current.categoriesStatus).toBe("ready");
    });

    act(() => {
      result.current.selectCategory(categories.categories[0]!);
    });
    await waitFor(() => {
      expect(result.current.card?.word_de).toBe("der Zug");
    });

    // Type a draft answer on front side
    act(() => {
      result.current.updateAnswer("der Zu");
    });

    // Switch tab away & back and fire visibilitychange -> zero extra calls, draft preserved
    rerender({ isActive: false });
    rerender({ isActive: true });
    setDocumentVisibility("visible");
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    expect(loadCategories).toHaveBeenCalledTimes(1);
    expect(loadNextCard).toHaveBeenCalledTimes(1);
    expect(result.current.selectedCategory).toBe("noun");
    expect(result.current.card?.word_de).toBe("der Zug");
    expect(result.current.answer).toBe("der Zu");
    expect(result.current.side).toBe("front");

    // Flip to back side -> switch tab away & back -> still preserved with zero extra calls
    act(() => {
      result.current.checkAnswer();
    });
    expect(result.current.side).toBe("back");

    rerender({ isActive: false });
    rerender({ isActive: true });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    expect(loadCategories).toHaveBeenCalledTimes(1);
    expect(loadNextCard).toHaveBeenCalledTimes(1);
    expect(result.current.side).toBe("back");
    expect(result.current.submittedAnswer).toBe("der Zu");
  });
});
