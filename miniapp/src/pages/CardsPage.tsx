import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";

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
import {
  checkGermanSpelling,
  detectNounGender,
  formatBeispielLabel,
  formatPartOfSpeechDe,
  normalizeCefrLevel,
  parseBoldMarkdown,
  type AnkiExpectedSegment,
  type AnkiUserSegment,
  type NounGender,
  type SpellingCheckResult,
} from "../utils/spellingCheck";

type LoadStatus = "loading" | "error" | "ready";
type CardSide = "front" | "back";

const GERMAN_QUICK_CHARS = ["ä", "ö", "ü", "ß"] as const;

export const PARTIZIP_MODE_STORAGE_KEY = "deutsch_cards_partizip_ii";
export const ENGLISH_MODE_STORAGE_KEY = "deutsch_cards_show_english";

const CATEGORY_LABELS_UA: Record<CardCategory, string> = {
  noun: "Іменники",
  verb: "Дієслова",
  adjective: "Прикметники",
  other: "Інше",
};

function readStoredPartizipMode(): boolean {
  try {
    return window.localStorage.getItem(PARTIZIP_MODE_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

function writeStoredPartizipMode(enabled: boolean): void {
  try {
    window.localStorage.setItem(
      PARTIZIP_MODE_STORAGE_KEY,
      enabled ? "true" : "false",
    );
  } catch {
    // Ignore storage errors (e.g., SecurityError or QuotaExceededError).
  }
}

function readStoredEnglishMode(): boolean {
  try {
    return window.localStorage.getItem(ENGLISH_MODE_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

function writeStoredEnglishMode(enabled: boolean): void {
  try {
    window.localStorage.setItem(
      ENGLISH_MODE_STORAGE_KEY,
      enabled ? "true" : "false",
    );
  } catch {
    // Ignore storage errors (e.g., SecurityError or QuotaExceededError).
  }
}

const ANKI_RATINGS: ReadonlyArray<{
  rating: CardRating;
  label: string;
  tone: "again" | "hard" | "good" | "easy";
}> = [
  { rating: 1, label: "Знову", tone: "again" },
  { rating: 2, label: "Важко", tone: "hard" },
  { rating: 3, label: "Добре", tone: "good" },
  { rating: 4, label: "Легко", tone: "easy" },
];

export interface CardsPageProps {
  onNavigateToDictionary?: () => void;
  loadCategories?: () => Promise<CardCategoriesResponse>;
  loadNextCard?: (params?: GetNextCardParams) => Promise<NextCardResponse>;
  submitReview?: (
    wordId: number,
    rating: CardRating,
  ) => Promise<CardReviewResponse>;
}

function getPreviewLabel(card: CardItem, rating: CardRating): string {
  const match = card.interval_previews.find((item) => item.rating === rating);
  return match?.label_ua ?? "";
}

function AnkiDiffLine({
  segments,
  testId,
}: {
  segments: ReadonlyArray<AnkiUserSegment | AnkiExpectedSegment>;
  testId: string;
}) {
  return (
    <div className="anki-diff-line" data-testid={testId}>
      {segments.map((segment, index) => (
        <span
          key={`${index}-${segment.kind}`}
          className={`anki-seg anki-seg--${segment.kind}`}
          data-diff-kind={segment.kind}
        >
          {segment.text}
        </span>
      ))}
    </div>
  );
}

function IosSwitch({
  label,
  checked,
  onToggle,
}: {
  label: string;
  checked: boolean;
  onToggle: () => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      className="ios-switch-control"
      onClick={onToggle}
    >
      <span className="ios-switch-label">{label}</span>
      <span className="ios-switch-track" aria-hidden="true">
        <span className="ios-switch-thumb" />
      </span>
    </button>
  );
}

function TrainingNavBar({
  categoryLabel,
  onBack,
}: {
  categoryLabel: string;
  onBack: () => void;
}) {
  return (
    <div className="cards-nav-bar" aria-label="Навігація тренування">
      <button type="button" className="cards-back-btn" onClick={onBack}>
        ← Категорії
      </button>
      <span className="cards-active-category">{categoryLabel}</span>
    </div>
  );
}

export function CardsPage({
  onNavigateToDictionary,
  loadCategories,
  loadNextCard,
  submitReview,
}: CardsPageProps) {
  const [categoriesStatus, setCategoriesStatus] =
    useState<LoadStatus>("loading");
  const [categoriesResponse, setCategoriesResponse] =
    useState<CardCategoriesResponse | null>(null);
  const [categoriesError, setCategoriesError] = useState<string | null>(null);

  const [selectedCategory, setSelectedCategory] = useState<CardCategory | null>(
    null,
  );
  const [selectedCategoryLabel, setSelectedCategoryLabel] = useState<
    string | null
  >(null);

  const [cardStatus, setCardStatus] = useState<LoadStatus>("loading");
  const [response, setResponse] = useState<NextCardResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [practiceAheadMode, setPracticeAheadMode] = useState(false);
  const [partizipMode, setPartizipMode] = useState<boolean>(() =>
    readStoredPartizipMode(),
  );
  const [showEnglish, setShowEnglish] = useState<boolean>(() =>
    readStoredEnglishMode(),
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
  const lastLoadParamsRef = useRef<GetNextCardParams | undefined>(undefined);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const pendingCaretRef = useRef<number | null>(null);

  const fetchCategories = useCallback(async () => {
    const currentRequestId = ++categoriesRequestIdRef.current;
    setCategoriesStatus("loading");
    setCategoriesError(null);

    try {
      const fetcher = loadCategories ?? (() => apiClient.getCardCategories());
      const data = await fetcher();
      if (
        !isMountedRef.current ||
        categoriesRequestIdRef.current !== currentRequestId
      ) {
        return;
      }
      setCategoriesResponse(data);
      setCategoriesStatus("ready");
    } catch (error: unknown) {
      if (
        !isMountedRef.current ||
        categoriesRequestIdRef.current !== currentRequestId
      ) {
        return;
      }
      const message =
        error instanceof ApiError
          ? error.message
          : "Не вдалося завантажити категорії слів. Перевірте з'єднання і спробуйте ще раз.";
      setCategoriesError(message);
      setCategoriesStatus("error");
    }
  }, [loadCategories]);

  const fetchCard = useCallback(
    async (params: GetNextCardParams) => {
      const currentRequestId = ++cardRequestIdRef.current;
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
    };
  }, [fetchCategories]);

  useLayoutEffect(() => {
    if (pendingCaretRef.current === null) {
      return;
    }
    const caret = pendingCaretRef.current;
    pendingCaretRef.current = null;
    const input = inputRef.current;
    if (input) {
      input.focus();
      try {
        input.setSelectionRange(caret, caret);
      } catch {
        // Ignore selection errors if input cannot hold selection.
      }
    }
  }, [answer]);

  const card = response?.card ?? null;
  const trimmedTranslationEn =
    typeof card?.translation_en === "string" ? card.translation_en.trim() : "";
  const trimmedPartizip = card?.partizip_ii?.trim() ?? "";
  const trimmedGrammarNote =
    typeof card?.grammar_note === "string" ? card.grammar_note.trim() : "";
  const trimmedExampleDe = card?.example_de?.trim() ?? "";
  const showPartizipSwitch = selectedCategory === "verb";
  const isPartizipActiveForCard =
    selectedCategory === "verb" && partizipMode && trimmedPartizip.length > 0;

  const checkResult: SpellingCheckResult | null = useMemo(() => {
    if (side !== "back" || !card || submittedAnswer === null) {
      return null;
    }
    return checkGermanSpelling(submittedAnswer, card.word_de, {
      partOfSpeech: card.part_of_speech,
      partizipII: card.partizip_ii,
      requirePartizipII: isPartizipActiveForCard,
    });
  }, [card, isPartizipActiveForCard, side, submittedAnswer]);

  const grammarTokens = useMemo(
    () =>
      trimmedGrammarNote.length > 0
        ? parseBoldMarkdown(trimmedGrammarNote)
        : [],
    [trimmedGrammarNote],
  );

  const exampleTokens = useMemo(
    () => (trimmedExampleDe.length > 0 ? parseBoldMarkdown(trimmedExampleDe) : []),
    [trimmedExampleDe],
  );

  const handleTogglePartizipMode = useCallback(() => {
    setPartizipMode((prev) => {
      const next = !prev;
      writeStoredPartizipMode(next);
      return next;
    });
  }, []);

  const handleToggleEnglishMode = useCallback(() => {
    setShowEnglish((prev) => {
      const next = !prev;
      writeStoredEnglishMode(next);
      return next;
    });
  }, []);

  const handleSelectCategory = useCallback(
    (item: CardCategorySummary) => {
      if (item.total_words === 0) {
        return;
      }
      categoriesRequestIdRef.current += 1;
      trainingSessionIdRef.current += 1;
      isSubmittingReviewRef.current = false;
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

  const handleBackToCategories = useCallback(() => {
    cardRequestIdRef.current += 1;
    trainingSessionIdRef.current += 1;
    isSubmittingReviewRef.current = false;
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

  const handleInsertChar = (char: string) => {
    const input = inputRef.current;
    const start = input?.selectionStart ?? answer.length;
    const end = input?.selectionEnd ?? answer.length;
    const nextValue = `${answer.slice(0, start)}${char}${answer.slice(end)}`;
    pendingCaretRef.current = start + char.length;
    setAnswer(nextValue);
    setInputHint(null);
  };

  const handleCheckSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!card) {
      return;
    }
    if (answer.trim().length === 0) {
      setInputHint("Введіть відповідь або натисніть «Не знаю / Показати».");
      inputRef.current?.focus();
      return;
    }
    setInputHint(null);
    setReviewError(null);
    setSubmittedAnswer(answer);
    setSide("back");
  };

  const handleRevealAnswer = () => {
    if (!card) {
      return;
    }
    setInputHint(null);
    setReviewError(null);
    setSubmittedAnswer("");
    setSide("back");
  };

  const handleStartPracticeAhead = () => {
    if (!selectedCategory) {
      return;
    }
    setPracticeAheadMode(true);
    void fetchCard({ category: selectedCategory, practiceAhead: true });
  };

  const handleSelectRating = async (rating: CardRating) => {
    if (!card || !selectedCategory || isSubmittingReviewRef.current) {
      return;
    }

    const activeCategory = selectedCategory;
    const sessionId = trainingSessionIdRef.current;
    isSubmittingReviewRef.current = true;
    setIsSubmittingReview(true);
    setReviewError(null);

    try {
      const reviewer =
        submitReview ??
        ((wordId: number, selectedRating: CardRating) =>
          apiClient.reviewCard(wordId, selectedRating));
      await reviewer(card.word_id, rating);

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
  };

  if (selectedCategory === null) {
    if (categoriesStatus === "loading") {
      return (
        <div className="cards-page">
          <section
            className="surface-card"
            aria-label="Завантаження категорій"
          >
            <div
              className="loading-state"
              role="status"
              aria-live="polite"
              aria-busy="true"
            >
              <p className="card-description">Завантажуємо категорії слів…</p>
              <div className="cards-categories-grid" aria-hidden="true">
                <div className="skeleton-card category-skeleton-card" />
                <div className="skeleton-card category-skeleton-card" />
                <div className="skeleton-card category-skeleton-card" />
                <div className="skeleton-card category-skeleton-card" />
              </div>
            </div>
          </section>
        </div>
      );
    }

    if (categoriesStatus === "error") {
      return (
        <div className="cards-page">
          <section
            className="surface-card"
            aria-label="Помилка завантаження категорій"
          >
            <div className="error-state" role="alert">
              <h2 className="card-title">Не вдалося завантажити категорії</h2>
              <p className="card-description">
                {categoriesError ??
                  "Сталася помилка під час звернення до сервера. Спробуйте ще раз."}
              </p>
              <button
                type="button"
                className="retry-button"
                onClick={() => void fetchCategories()}
              >
                Спробувати ще раз
              </button>
            </div>
          </section>
        </div>
      );
    }

    if (!categoriesResponse || categoriesResponse.total_words === 0) {
      return (
        <div className="cards-page">
          <section
            className="surface-card"
            aria-labelledby="cards-empty-title"
          >
            <div className="empty-state">
              <h2 id="cards-empty-title" className="card-title">
                Словник поки що порожній
              </h2>
              <p className="card-description">
                Додайте перші німецькі слова у вкладці «Словник», щоб тренувати
                правопис та повторювати їх за картками.
              </p>
              <button
                type="button"
                className="btn-primary submit-full-width"
                onClick={() => onNavigateToDictionary?.()}
              >
                Перейти до словника
              </button>
            </div>
          </section>
        </div>
      );
    }

    return (
      <div className="cards-page">
        <section
          className="surface-card"
          aria-labelledby="cards-categories-title"
        >
          <div className="cards-categories-header">
            <h2 id="cards-categories-title" className="card-title">
              Оберіть частину мови
            </h2>
            <p className="card-description">
              Повторюйте слова окремо за категоріями — інтервали FSRS рахуються
              для кожного слова.
            </p>
          </div>

          <div
            className="cards-categories-grid"
            role="group"
            aria-label="Категорії частин мови"
          >
            {categoriesResponse.categories.map((item) => {
              const isEmpty = item.total_words === 0;
              return (
                <button
                  key={item.category}
                  type="button"
                  className={`category-card${
                    isEmpty ? " category-card--empty" : ""
                  }`}
                  data-category={item.category}
                  disabled={isEmpty}
                  onClick={() => handleSelectCategory(item)}
                >
                  <div className="category-card-header">
                    <span className="category-card-title">{item.label_ua}</span>
                    {isEmpty ? (
                      <span className="category-empty-badge">Немає слів</span>
                    ) : null}
                  </div>
                  <div className="category-card-counters">
                    <span
                      className={`count-pill${
                        item.due_count > 0 ? " count-pill--accent" : ""
                      }`}
                    >
                      Дозріло: {item.due_count}
                    </span>
                    <span className="count-pill">Нових: {item.new_count}</span>
                  </div>
                  <span className="category-card-total">
                    Усього: {item.total_words}
                  </span>
                </button>
              );
            })}
          </div>
        </section>
      </div>
    );
  }

  const activeCategoryLabel =
    selectedCategoryLabel ?? CATEGORY_LABELS_UA[selectedCategory];

  if (cardStatus === "loading") {
    return (
      <div className="cards-page">
        <TrainingNavBar
          categoryLabel={activeCategoryLabel}
          onBack={handleBackToCategories}
        />
        <section className="surface-card" aria-label="Завантаження картки">
          <div
            className="loading-state"
            role="status"
            aria-live="polite"
            aria-busy="true"
          >
            <p className="card-description">Завантажуємо наступну картку…</p>
            <div className="skeleton-list" aria-hidden="true">
              <div className="skeleton-card cards-skeleton-hero" />
              <div className="skeleton-card" />
            </div>
          </div>
        </section>
      </div>
    );
  }

  if (cardStatus === "error") {
    return (
      <div className="cards-page">
        <TrainingNavBar
          categoryLabel={activeCategoryLabel}
          onBack={handleBackToCategories}
        />
        <section className="surface-card" aria-label="Помилка завантаження">
          <div className="error-state" role="alert">
            <h2 className="card-title">Не вдалося завантажити картку</h2>
            <p className="card-description">
              {loadError ??
                "Сталася помилка під час звернення до сервера. Спробуйте ще раз."}
            </p>
            <button
              type="button"
              className="retry-button"
              onClick={() =>
                void fetchCard(
                  lastLoadParamsRef.current ?? { category: selectedCategory },
                )
              }
            >
              Спробувати ще раз
            </button>
          </div>
        </section>
      </div>
    );
  }

  if (!response || response.total_words === 0) {
    return (
      <div className="cards-page">
        <TrainingNavBar
          categoryLabel={activeCategoryLabel}
          onBack={handleBackToCategories}
        />
        <section
          className="surface-card"
          aria-labelledby="cards-category-empty-title"
        >
          <div className="empty-state">
            <h2 id="cards-category-empty-title" className="card-title">
              У цій категорії поки немає слів
            </h2>
            <p className="card-description">
              Слова категорії «{activeCategoryLabel}» відсутні у словнику.
              Поверніться до списку категорій або додайте нові слова у вкладці
              «Словник».
            </p>
            <button
              type="button"
              className="btn-primary submit-full-width"
              onClick={() => onNavigateToDictionary?.()}
            >
              Перейти до словника
            </button>
          </div>
        </section>
      </div>
    );
  }

  if (card === null) {
    return (
      <div className="cards-page">
        <TrainingNavBar
          categoryLabel={activeCategoryLabel}
          onBack={handleBackToCategories}
        />
        <section className="surface-card" aria-labelledby="cards-done-title">
          <div className="cards-queue-bar" aria-label="Стан черги карток">
            {showPartizipSwitch ? (
              <IosSwitch
                label="Partizip II"
                checked={partizipMode}
                onToggle={handleTogglePartizipMode}
              />
            ) : null}
            <IosSwitch
              label="English"
              checked={showEnglish}
              onToggle={handleToggleEnglishMode}
            />
            <span className="count-pill">Дозріло: {response.due_count}</span>
            <span className="count-pill">Нових: {response.new_count}</span>
          </div>

          <div className="empty-state">
            <h2 id="cards-done-title" className="card-title">
              Усе на сьогодні повторено!
            </h2>
            <p className="card-description">
              На сьогодні немає запланованих слів. Можете повернутися пізніше
              або потренувати картки наперед.
            </p>
            <button
              type="button"
              className="btn-primary submit-full-width"
              onClick={handleStartPracticeAhead}
            >
              Потренувати наперед
            </button>
          </div>
        </section>
      </div>
    );
  }

  const cefrLabel = normalizeCefrLevel(card.cefr_level);
  const posLabelDe = formatPartOfSpeechDe(card.part_of_speech);
  const nounGender = detectNounGender(card.word_de, card.part_of_speech);
  const cardTone: "purple" | NounGender =
    side === "back" && nounGender ? nounGender : "purple";
  const showArticleBadge = side === "back" && nounGender !== null;
  const hasBadges =
    cefrLabel !== null ||
    posLabelDe !== null ||
    isPartizipActiveForCard ||
    showArticleBadge;
  const expectedAnswerDisplay = isPartizipActiveForCard
    ? `${card.word_de}, ${trimmedPartizip}`
    : card.word_de;
  const displayTranslation =
    showEnglish && trimmedTranslationEn.length > 0
      ? `${card.translation_ua} | ${trimmedTranslationEn}`
      : card.translation_ua;
  const beispielLabel = formatBeispielLabel(card.cefr_level);

  return (
    <div className="cards-page">
      <TrainingNavBar
        categoryLabel={activeCategoryLabel}
        onBack={handleBackToCategories}
      />

      <div className="cards-queue-bar" aria-label="Стан черги карток">
        {showPartizipSwitch ? (
          <IosSwitch
            label="Partizip II"
            checked={partizipMode}
            onToggle={handleTogglePartizipMode}
          />
        ) : null}
        <IosSwitch
          label="English"
          checked={showEnglish}
          onToggle={handleToggleEnglishMode}
        />
        <span className="count-pill">Дозріло: {response.due_count}</span>
        <span className="count-pill">Нових: {response.new_count}</span>
        {response.is_practice_ahead ? (
          <span className="count-pill count-pill--accent">
            Повторення наперед
          </span>
        ) : null}
      </div>

      <section
        className={`surface-card flashcard flashcard--${cardTone}`}
        data-card-tone={cardTone}
        data-card-side={side}
        data-testid="flashcard"
        aria-label="Картка слова"
      >
        {hasBadges ? (
          <div className="flashcard-badges" data-testid="flashcard-badges">
            {cefrLabel ? (
              <span
                className="flashcard-badge flashcard-badge--cefr"
                data-testid="badge-cefr"
              >
                {cefrLabel}
              </span>
            ) : null}
            {posLabelDe ? (
              <span
                className="flashcard-badge flashcard-badge--pos"
                data-testid="badge-pos"
              >
                {posLabelDe}
              </span>
            ) : null}
            {isPartizipActiveForCard ? (
              <span
                className="flashcard-badge flashcard-badge--partizip"
                data-testid="badge-partizip"
              >
                + Partizip II
              </span>
            ) : null}
            {showArticleBadge ? (
              <span
                className={`flashcard-badge flashcard-badge--article flashcard-badge--article-${nounGender}`}
                data-testid="badge-article"
                data-article={nounGender}
              >
                {nounGender}
              </span>
            ) : null}
          </div>
        ) : null}

        {side === "front" ? (
          <>
            <div className="flashcard-prompt">
              <h2 className="flashcard-translation">{displayTranslation}</h2>
            </div>

            <form
              className="stack-form"
              onSubmit={handleCheckSubmit}
              noValidate
            >
              <div className="form-field">
                <label htmlFor="card-answer-input" className="field-label">
                  Введіть слово німецькою
                </label>
                <input
                  ref={inputRef}
                  id="card-answer-input"
                  type="text"
                  className="text-input flashcard-input"
                  value={answer}
                  onChange={(event) => {
                    setAnswer(event.target.value);
                    if (inputHint !== null) {
                      setInputHint(null);
                    }
                  }}
                  placeholder={
                    isPartizipActiveForCard
                      ? "Наприклад: geben, hat gegeben"
                      : "Наприклад: der Zug"
                  }
                  autoCapitalize="off"
                  autoCorrect="off"
                  autoComplete="off"
                  spellCheck={false}
                  enterKeyHint="done"
                />
                {inputHint ? (
                  <span className="field-hint" role="status">
                    {inputHint}
                  </span>
                ) : null}
              </div>

              <div
                className="german-chars-row"
                role="group"
                aria-label="Швидка вставка німецьких літер"
              >
                {GERMAN_QUICK_CHARS.map((char) => (
                  <button
                    key={char}
                    type="button"
                    className="german-char-btn"
                    title={`Вставити «${char}»`}
                    onMouseDown={(event) => event.preventDefault()}
                    onClick={() => handleInsertChar(char)}
                  >
                    {char}
                  </button>
                ))}
              </div>

              <div className="flashcard-actions">
                <button
                  type="submit"
                  className="btn-primary flashcard-submit-btn submit-full-width"
                >
                  Перевірити
                </button>
                <button
                  type="button"
                  className="btn-secondary submit-full-width"
                  onClick={handleRevealAnswer}
                >
                  Не знаю / Показати
                </button>
              </div>
            </form>
          </>
        ) : (
          <div className="flashcard-back" data-testid="flashcard-back">
            <div className="flashcard-back-prompt">
              <p className="flashcard-translation-reminder">
                {displayTranslation}
              </p>
            </div>

            <p
              className="flashcard-answer-word"
              data-testid="flashcard-answer-word"
            >
              {expectedAnswerDisplay}
            </p>

            {checkResult && checkResult.normalizedAnswer.length > 0 ? (
              <div
                className="anki-diff"
                data-testid="anki-diff"
                aria-label="Порівняння відповіді"
              >
                <AnkiDiffLine
                  segments={checkResult.userSegments}
                  testId="diff-user-answer"
                />
                <div
                  className="anki-diff-arrow"
                  aria-hidden="true"
                  data-testid="diff-arrow"
                >
                  ↓
                </div>
                <AnkiDiffLine
                  segments={checkResult.expectedSegments}
                  testId="diff-expected-answer"
                />
              </div>
            ) : null}

            {trimmedGrammarNote.length > 0 ? (
              <div
                className="flashcard-grammar"
                data-testid="flashcard-grammar"
              >
                <span
                  className="flashcard-grammar-eyebrow"
                  data-testid="flashcard-grammar-label"
                >
                  GRAMMATIK
                </span>
                <p
                  className="flashcard-grammar-text"
                  data-testid="flashcard-grammar-text"
                >
                  {grammarTokens.map((token, index) =>
                    token.bold ? (
                      <strong key={index} className="flashcard-grammar-bold">
                        {token.text}
                      </strong>
                    ) : (
                      <Fragment key={index}>{token.text}</Fragment>
                    ),
                  )}
                </p>
              </div>
            ) : null}

            {trimmedExampleDe.length > 0 ? (
              <div
                className="flashcard-example"
                data-testid="flashcard-example"
              >
                <span
                  className="flashcard-example-eyebrow"
                  data-testid="flashcard-example-label"
                >
                  {beispielLabel}
                </span>
                <p
                  className="flashcard-example-text"
                  data-testid="flashcard-example-text"
                >
                  {exampleTokens.map((token, index) =>
                    token.bold ? (
                      <strong key={index} className="flashcard-example-bold">
                        {token.text}
                      </strong>
                    ) : (
                      <Fragment key={index}>{token.text}</Fragment>
                    ),
                  )}
                </p>
              </div>
            ) : null}

            {reviewError ? (
              <p
                className="feedback-banner feedback-banner--error"
                role="alert"
              >
                {reviewError}
              </p>
            ) : null}

            <div className="anki-rating-section">
              <p className="anki-rating-prompt">Оцініть пригадування</p>
              <div
                className="anki-rating-grid"
                role="group"
                aria-label="Оцінка картки за FSRS"
              >
                {ANKI_RATINGS.map((item) => {
                  const isRecommended =
                    checkResult?.recommendedRating === item.rating;
                  const intervalLabel = getPreviewLabel(card, item.rating);

                  return (
                    <button
                      key={item.rating}
                      type="button"
                      className={`anki-rating-btn anki-rating-btn--${item.tone}${
                        isRecommended ? " anki-rating-btn--recommended" : ""
                      }`}
                      data-rating={item.rating}
                      data-recommended={isRecommended ? "true" : undefined}
                      disabled={isSubmittingReview}
                      onClick={() => void handleSelectRating(item.rating)}
                    >
                      <span className="anki-rating-label">{item.label}</span>
                      <span className="anki-rating-interval">
                        {intervalLabel}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
