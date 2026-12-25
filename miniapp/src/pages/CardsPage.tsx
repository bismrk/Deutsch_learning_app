import {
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
  CardItem,
  CardRating,
  CardReviewResponse,
  GetNextCardParams,
  NextCardResponse,
} from "../api/types";
import {
  checkGermanSpelling,
  type DiffSegment,
  type SpellingCheckResult,
} from "../utils/spellingCheck";

type LoadStatus = "loading" | "error" | "ready";
type CardSide = "front" | "back";

const GERMAN_QUICK_CHARS = ["ä", "ö", "ü", "ß"] as const;

export const PARTIZIP_MODE_STORAGE_KEY = "deutsch_cards_partizip_ii";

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

function DiffSegmentText({
  segments,
  testId,
}: {
  segments: DiffSegment[];
  testId?: string;
}) {
  return (
    <span className="diff-text" data-testid={testId}>
      {segments.map((segment, index) => (
        <span
          key={`${index}-${segment.kind}`}
          className={`diff-seg diff-seg--${segment.kind}`}
          data-diff-kind={segment.kind}
        >
          {segment.text}
        </span>
      ))}
    </span>
  );
}

function PartizipSwitch({
  checked,
  onToggle,
}: {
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
      <span className="ios-switch-label">Partizip II</span>
      <span className="ios-switch-track" aria-hidden="true">
        <span className="ios-switch-thumb" />
      </span>
    </button>
  );
}

export function CardsPage({
  onNavigateToDictionary,
  loadNextCard,
  submitReview,
}: CardsPageProps) {
  const [status, setStatus] = useState<LoadStatus>("loading");
  const [response, setResponse] = useState<NextCardResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [practiceAheadMode, setPracticeAheadMode] = useState(false);
  const [partizipMode, setPartizipMode] = useState<boolean>(() =>
    readStoredPartizipMode(),
  );

  const [side, setSide] = useState<CardSide>("front");
  const [answer, setAnswer] = useState("");
  const [submittedAnswer, setSubmittedAnswer] = useState<string | null>(null);
  const [inputHint, setInputHint] = useState<string | null>(null);

  const [isSubmittingReview, setIsSubmittingReview] = useState(false);
  const [reviewError, setReviewError] = useState<string | null>(null);

  const isMountedRef = useRef(true);
  const requestIdRef = useRef(0);
  const isSubmittingReviewRef = useRef(false);
  const lastLoadParamsRef = useRef<GetNextCardParams | undefined>(undefined);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const pendingCaretRef = useRef<number | null>(null);

  const fetchCard = useCallback(
    async (params?: GetNextCardParams) => {
      const currentRequestId = ++requestIdRef.current;
      lastLoadParamsRef.current = params;
      setStatus("loading");
      setLoadError(null);

      try {
        const fetcher =
          loadNextCard ??
          ((nextParams?: GetNextCardParams) =>
            apiClient.getNextCard(nextParams));
        const data = await fetcher(params);
        if (
          !isMountedRef.current ||
          requestIdRef.current !== currentRequestId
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
        setStatus("ready");
      } catch (error: unknown) {
        if (
          !isMountedRef.current ||
          requestIdRef.current !== currentRequestId
        ) {
          return;
        }
        const message =
          error instanceof ApiError
            ? error.message
            : "Не вдалося завантажити картку. Перевірте з'єднання і спробуйте ще раз.";
        setLoadError(message);
        setStatus("error");
      }
    },
    [loadNextCard],
  );

  useEffect(() => {
    isMountedRef.current = true;
    void fetchCard();
    return () => {
      isMountedRef.current = false;
      requestIdRef.current += 1;
    };
  }, [fetchCard]);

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
  const trimmedPartizip = card?.partizip_ii?.trim() ?? "";
  const isPartizipActiveForCard = partizipMode && trimmedPartizip.length > 0;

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

  const handleTogglePartizipMode = useCallback(() => {
    setPartizipMode((prev) => {
      const next = !prev;
      writeStoredPartizipMode(next);
      return next;
    });
  }, []);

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
    setPracticeAheadMode(true);
    void fetchCard({ practiceAhead: true });
  };

  const handleSelectRating = async (rating: CardRating) => {
    if (!card || isSubmittingReviewRef.current) {
      return;
    }

    isSubmittingReviewRef.current = true;
    setIsSubmittingReview(true);
    setReviewError(null);

    try {
      const reviewer =
        submitReview ??
        ((wordId: number, selectedRating: CardRating) =>
          apiClient.reviewCard(wordId, selectedRating));
      await reviewer(card.word_id, rating);

      if (!isMountedRef.current) {
        return;
      }

      const stayInPracticeAhead =
        practiceAheadMode || Boolean(response?.is_practice_ahead);
      const nextParams: GetNextCardParams | undefined = stayInPracticeAhead
        ? { practiceAhead: true, excludeWordId: card.word_id }
        : undefined;

      await fetchCard(nextParams);
    } catch (error: unknown) {
      if (!isMountedRef.current) {
        return;
      }
      const message =
        error instanceof ApiError
          ? error.message
          : "Не вдалося зберегти оцінку. Спробуйте ще раз.";
      setReviewError(message);
    } finally {
      isSubmittingReviewRef.current = false;
      if (isMountedRef.current) {
        setIsSubmittingReview(false);
      }
    }
  };

  if (status === "loading") {
    return (
      <div className="cards-page">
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

  if (status === "error") {
    return (
      <div className="cards-page">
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
              onClick={() => void fetchCard(lastLoadParamsRef.current)}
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
        <section className="surface-card" aria-labelledby="cards-empty-title">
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

  if (card === null) {
    return (
      <div className="cards-page">
        <section className="surface-card" aria-labelledby="cards-done-title">
          <div className="cards-queue-bar" aria-label="Стан черги карток">
            <span className="count-pill">Дозріло: {response.due_count}</span>
            <span className="count-pill">Нових: {response.new_count}</span>
            <PartizipSwitch
              checked={partizipMode}
              onToggle={handleTogglePartizipMode}
            />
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

  const hasPartOfSpeech =
    card.part_of_speech !== null && card.part_of_speech.trim().length > 0;
  const expectedAnswerDisplay = isPartizipActiveForCard
    ? `${card.word_de}, ${trimmedPartizip}`
    : card.word_de;

  return (
    <div className="cards-page">
      <div className="cards-queue-bar" aria-label="Стан черги карток">
        <span className="count-pill">Дозріло: {response.due_count}</span>
        <span className="count-pill">Нових: {response.new_count}</span>
        {response.is_practice_ahead ? (
          <span className="count-pill count-pill--accent">
            Повторення наперед
          </span>
        ) : null}
        <PartizipSwitch
          checked={partizipMode}
          onToggle={handleTogglePartizipMode}
        />
      </div>

      <section className="surface-card flashcard" aria-label="Картка слова">
        <div className="flashcard-prompt">
          <span className="flashcard-eyebrow">Переклад українською</span>
          <h2 className="flashcard-translation">{card.translation_ua}</h2>
          {hasPartOfSpeech || isPartizipActiveForCard ? (
            <div className="flashcard-badges">
              {hasPartOfSpeech ? (
                <span className="flashcard-pos-badge">
                  {card.part_of_speech}
                </span>
              ) : null}
              {isPartizipActiveForCard ? (
                <span className="flashcard-pos-badge flashcard-partizip-badge">
                  + Partizip II
                </span>
              ) : null}
            </div>
          ) : null}
        </div>

        {side === "front" ? (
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
                className="btn-primary submit-full-width"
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
        ) : (
          <div className="flashcard-back" data-testid="flashcard-back">
            {checkResult ? (
              <div
                className={`verdict-banner verdict-banner--${checkResult.verdict}`}
                data-verdict={checkResult.verdict}
              >
                <span className="verdict-badge">{checkResult.badgeLabel}</span>
                <p className="verdict-explanation">{checkResult.explanation}</p>
              </div>
            ) : null}

            <div className="flashcard-answer-box">
              <span className="flashcard-eyebrow">Правильний варіант</span>
              <p className="flashcard-answer-word">{expectedAnswerDisplay}</p>

              {checkResult && checkResult.normalizedAnswer.length > 0 ? (
                <div className="diff-comparison">
                  <div className="diff-row">
                    <span className="diff-row-label">Ваша відповідь:</span>
                    <DiffSegmentText
                      segments={checkResult.userSegments}
                      testId="diff-user-answer"
                    />
                  </div>
                  {checkResult.verdict !== "exact" ? (
                    <div className="diff-row">
                      <span className="diff-row-label">Порівняння:</span>
                      <DiffSegmentText
                        segments={checkResult.segments}
                        testId="diff-segments"
                      />
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>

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
