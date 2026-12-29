import { useCallback, useEffect, useRef, useState } from "react";

import { apiClient, ApiError } from "../api/client";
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
import { useActiveRefresh } from "./useActiveRefresh";

export type CardsLoadStatus = "loading" | "error" | "ready";
export type CardSide = "front" | "back";

export const PARTIZIP_MODE_STORAGE_KEY = "deutsch_cards_partizip_ii";
export const ENGLISH_MODE_STORAGE_KEY = "deutsch_cards_show_english";

const MAX_CARD_REVIEW_DURATION_MS = 3_600_000;

const CATEGORY_LABELS_UA: Record<CardCategory, string> = {
  noun: "Іменники",
  verb: "Дієслова",
  adjective: "Прикметники",
  other: "Інше",
};

function readStoredBoolean(key: string): boolean {
  try {
    return window.localStorage.getItem(key) === "true";
  } catch {
    return false;
  }
}

function writeStoredBoolean(key: string, enabled: boolean): void {
  try {
    window.localStorage.setItem(key, enabled ? "true" : "false");
  } catch {
    // Ignore storage errors (e.g., SecurityError or QuotaExceededError).
  }
}

export interface UseCardsQueueOptions {
  isActive?: boolean;
  loadCategories?: () => Promise<CardCategoriesResponse>;
  loadNextCard?: (params?: GetNextCardParams) => Promise<NextCardResponse>;
  submitReview?: (
    wordId: number,
    rating: CardRating,
    durationMs?: number,
  ) => Promise<CardReviewResponse>;
}

export interface UseCardsQueueResult {
  categoriesStatus: CardsLoadStatus;
  categoriesResponse: CardCategoriesResponse | null;
  categoriesError: string | null;
  selectedCategory: CardCategory | null;
  activeCategoryLabel: string | null;
  cardStatus: CardsLoadStatus;
  response: NextCardResponse | null;
  card: CardItem | null;
  loadError: string | null;
  practiceAheadMode: boolean;
  partizipMode: boolean;
  showEnglish: boolean;
  side: CardSide;
  answer: string;
  submittedAnswer: string | null;
  inputHint: string | null;
  isSubmittingReview: boolean;
  reviewError: string | null;
  fetchCategories: (options?: { silent?: boolean }) => Promise<void>;
  retryCard: () => Promise<void>;
  selectCategory: (item: CardCategorySummary) => void;
  backToCategories: () => void;
  togglePartizipMode: () => void;
  toggleEnglishMode: () => void;
  updateAnswer: (value: string) => void;
  checkAnswer: () => boolean;
  revealAnswer: () => void;
  startPracticeAhead: () => void;
  selectRating: (rating: CardRating) => Promise<void>;
}

export function useCardsQueue(
  options: UseCardsQueueOptions = {},
): UseCardsQueueResult {
  const {
    isActive = true,
    loadCategories,
    loadNextCard,
    submitReview,
  } = options;

  const [categoriesStatus, setCategoriesStatus] =
    useState<CardsLoadStatus>("loading");
  const [categoriesResponse, setCategoriesResponse] =
    useState<CardCategoriesResponse | null>(null);
  const [categoriesError, setCategoriesError] = useState<string | null>(null);

  const [selectedCategory, setSelectedCategory] = useState<CardCategory | null>(
    null,
  );
  const [selectedCategoryLabel, setSelectedCategoryLabel] = useState<
    string | null
  >(null);

  const [cardStatus, setCardStatus] = useState<CardsLoadStatus>("loading");
  const [response, setResponse] = useState<NextCardResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [practiceAheadMode, setPracticeAheadMode] = useState(false);
  const [partizipMode, setPartizipMode] = useState<boolean>(() =>
    readStoredBoolean(PARTIZIP_MODE_STORAGE_KEY),
  );
  const [showEnglish, setShowEnglish] = useState<boolean>(() =>
    readStoredBoolean(ENGLISH_MODE_STORAGE_KEY),
  );

  const [side, setSide] = useState<CardSide>("front");
  const [answer, setAnswer] = useState("");
  const [submittedAnswer, setSubmittedAnswer] = useState<string | null>(null);
  const [inputHint, setInputHint] = useState<string | null>(null);

  const [isSubmittingReview, setIsSubmittingReview] = useState(false);
  const [reviewError, setReviewError] = useState<string | null>(null);

  const isMountedRef = useRef(true);
  const categoriesRequestIdRef = useRef(0);
  const cardRequestIdRef = useRef(0);
  const trainingSessionIdRef = useRef(0);
  const isSubmittingReviewRef = useRef(false);
  const cardShownAtRef = useRef<number | null>(null);
  const lastLoadParamsRef = useRef<GetNextCardParams | undefined>(undefined);
  const categoriesResponseRef = useRef<CardCategoriesResponse | null>(null);
  categoriesResponseRef.current = categoriesResponse;
  const selectedCategoryRef = useRef<CardCategory | null>(null);
  selectedCategoryRef.current = selectedCategory;

  const fetchCategories = useCallback(
    async (fetchOptions?: { silent?: boolean }) => {
      const isSilent =
        Boolean(fetchOptions?.silent) && categoriesResponseRef.current !== null;
      const currentRequestId = ++categoriesRequestIdRef.current;

      if (!isSilent) {
        setCategoriesStatus("loading");
        setCategoriesError(null);
      }

      try {
        const fetcher = loadCategories ?? (() => apiClient.getCardCategories());
        const data = await fetcher();
        if (
          !isMountedRef.current ||
          categoriesRequestIdRef.current !== currentRequestId
        ) {
          return;
        }
        categoriesResponseRef.current = data;
        setCategoriesResponse(data);
        setCategoriesError(null);
        setCategoriesStatus("ready");
      } catch (error: unknown) {
        if (
          !isMountedRef.current ||
          categoriesRequestIdRef.current !== currentRequestId
        ) {
          return;
        }
        if (isSilent) {
          return;
        }
        const message =
          error instanceof ApiError
            ? error.message
            : "Не вдалося завантажити категорії слів. Перевірте з'єднання і спробуйте ще раз.";
        setCategoriesError(message);
        setCategoriesStatus("error");
      }
    },
    [loadCategories],
  );

  const fetchCard = useCallback(
    async (params: GetNextCardParams) => {
      const currentRequestId = ++cardRequestIdRef.current;
      cardShownAtRef.current = null;
      lastLoadParamsRef.current = params;
      setCardStatus("loading");
      setLoadError(null);

      try {
        const fetcher =
          loadNextCard ??
          ((nextParams?: GetNextCardParams) =>
            apiClient.getNextCard(nextParams));
        const data = await fetcher(params);
        if (
          !isMountedRef.current ||
          cardRequestIdRef.current !== currentRequestId
        ) {
          return;
        }
        cardShownAtRef.current = data.card !== null ? Date.now() : null;
        setResponse(data);
        if (data.is_practice_ahead) {
          setPracticeAheadMode(true);
        }
        setSide("front");
        setAnswer("");
        setSubmittedAnswer(null);
        setInputHint(null);
        setReviewError(null);
        setCardStatus("ready");
      } catch (error: unknown) {
        if (
          !isMountedRef.current ||
          cardRequestIdRef.current !== currentRequestId
        ) {
          return;
        }
        cardShownAtRef.current = null;
        const message =
          error instanceof ApiError
            ? error.message
            : "Не вдалося завантажити картку. Перевірте з'єднання і спробуйте ще раз.";
        setLoadError(message);
        setCardStatus("error");
      }
    },
    [loadNextCard],
  );

  useEffect(() => {
    isMountedRef.current = true;
    void fetchCategories();
    return () => {
      isMountedRef.current = false;
      categoriesRequestIdRef.current += 1;
      cardRequestIdRef.current += 1;
      trainingSessionIdRef.current += 1;
      cardShownAtRef.current = null;
    };
  }, [fetchCategories]);

  const handleActiveRefresh = useCallback(() => {
    if (selectedCategoryRef.current !== null) {
      return;
    }
    void fetchCategories({ silent: true });
  }, [fetchCategories]);

  useActiveRefresh(isActive, handleActiveRefresh);

  const togglePartizipMode = useCallback(() => {
    setPartizipMode((prev) => {
      const next = !prev;
      writeStoredBoolean(PARTIZIP_MODE_STORAGE_KEY, next);
      return next;
    });
  }, []);

  const toggleEnglishMode = useCallback(() => {
    setShowEnglish((prev) => {
      const next = !prev;
      writeStoredBoolean(ENGLISH_MODE_STORAGE_KEY, next);
      return next;
    });
  }, []);

  const selectCategory = useCallback(
    (item: CardCategorySummary) => {
      if (item.total_words === 0) {
        return;
      }
      categoriesRequestIdRef.current += 1;
      trainingSessionIdRef.current += 1;
      isSubmittingReviewRef.current = false;
      cardShownAtRef.current = null;
      selectedCategoryRef.current = item.category;
      setIsSubmittingReview(false);
      setSelectedCategory(item.category);
      setSelectedCategoryLabel(item.label_ua);
      setPracticeAheadMode(false);
      setResponse(null);
      setLoadError(null);
      setReviewError(null);
      setSide("front");
      setAnswer("");
      setSubmittedAnswer(null);
      setInputHint(null);
      void fetchCard({ category: item.category });
    },
    [fetchCard],
  );

  const backToCategories = useCallback(() => {
    cardRequestIdRef.current += 1;
    trainingSessionIdRef.current += 1;
    isSubmittingReviewRef.current = false;
    cardShownAtRef.current = null;
    selectedCategoryRef.current = null;
    setIsSubmittingReview(false);
    setSelectedCategory(null);
    setSelectedCategoryLabel(null);
    setPracticeAheadMode(false);
    setResponse(null);
    setLoadError(null);
    setReviewError(null);
    setSide("front");
    setAnswer("");
    setSubmittedAnswer(null);
    setInputHint(null);
    void fetchCategories();
  }, [fetchCategories]);

  const updateAnswer = useCallback((value: string) => {
    setAnswer(value);
    setInputHint((prev) => (prev !== null ? null : prev));
  }, []);

  const card = response?.card ?? null;

  const checkAnswer = useCallback((): boolean => {
    if (!card) {
      return false;
    }
    if (answer.trim().length === 0) {
      setInputHint("Введіть відповідь або натисніть «Не знаю / Показати».");
      return false;
    }
    setInputHint(null);
    setReviewError(null);
    setSubmittedAnswer(answer);
    setSide("back");
    return true;
  }, [answer, card]);

  const revealAnswer = useCallback(() => {
    if (!card) {
      return;
    }
    setInputHint(null);
    setReviewError(null);
    setSubmittedAnswer("");
    setSide("back");
  }, [card]);

  const startPracticeAhead = useCallback(() => {
    if (!selectedCategory) {
      return;
    }
    setPracticeAheadMode(true);
    void fetchCard({ category: selectedCategory, practiceAhead: true });
  }, [fetchCard, selectedCategory]);

  const retryCard = useCallback(async () => {
    if (!selectedCategory) {
      return;
    }
    await fetchCard(
      lastLoadParamsRef.current ?? { category: selectedCategory },
    );
  }, [fetchCard, selectedCategory]);

  const selectRating = useCallback(
    async (rating: CardRating) => {
      if (!card || !selectedCategory || isSubmittingReviewRef.current) {
        return;
      }

      const activeCategory = selectedCategory;
      const sessionId = trainingSessionIdRef.current;
      isSubmittingReviewRef.current = true;
      setIsSubmittingReview(true);
      setReviewError(null);

      try {
        const shownAt = cardShownAtRef.current;
        const durationMs =
          shownAt !== null
            ? Math.min(
                MAX_CARD_REVIEW_DURATION_MS,
                Math.max(0, Math.round(Date.now() - shownAt)),
              )
            : undefined;
        const reviewer =
          submitReview ??
          ((
            wordId: number,
            selectedRating: CardRating,
            elapsedMs?: number,
          ) => apiClient.reviewCard(wordId, selectedRating, elapsedMs));
        await reviewer(card.word_id, rating, durationMs);

        if (
          !isMountedRef.current ||
          trainingSessionIdRef.current !== sessionId
        ) {
          return;
        }

        const stayInPracticeAhead =
          practiceAheadMode || Boolean(response?.is_practice_ahead);
        const nextParams: GetNextCardParams = stayInPracticeAhead
          ? {
              category: activeCategory,
              practiceAhead: true,
              excludeWordId: card.word_id,
            }
          : { category: activeCategory };

        await fetchCard(nextParams);
      } catch (error: unknown) {
        if (
          !isMountedRef.current ||
          trainingSessionIdRef.current !== sessionId
        ) {
          return;
        }
        const message =
          error instanceof ApiError
            ? error.message
            : "Не вдалося зберегти оцінку. Спробуйте ще раз.";
        setReviewError(message);
      } finally {
        if (trainingSessionIdRef.current === sessionId) {
          isSubmittingReviewRef.current = false;
          if (isMountedRef.current) {
            setIsSubmittingReview(false);
          }
        }
      }
    },
    [
      card,
      fetchCard,
      practiceAheadMode,
      response?.is_practice_ahead,
      selectedCategory,
      submitReview,
    ],
  );

  const activeCategoryLabel =
    selectedCategory !== null
      ? (selectedCategoryLabel ?? CATEGORY_LABELS_UA[selectedCategory])
      : null;

  return {
    categoriesStatus,
    categoriesResponse,
    categoriesError,
    selectedCategory,
    activeCategoryLabel,
    cardStatus,
    response,
    card,
    loadError,
    practiceAheadMode,
    partizipMode,
    showEnglish,
    side,
    answer,
    submittedAnswer,
    inputHint,
    isSubmittingReview,
    reviewError,
    fetchCategories,
    retryCard,
    selectCategory,
    backToCategories,
    togglePartizipMode,
    toggleEnglishMode,
    updateAnswer,
    checkAnswer,
    revealAnswer,
    startPracticeAhead,
    selectRating,
  };
}
