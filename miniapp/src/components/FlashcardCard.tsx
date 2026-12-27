import { Fragment, useMemo, useRef, type FormEvent } from "react";

import type { CardItem, CardRating } from "../api/types";
import type { CardSide } from "../hooks/useCardsQueue";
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
import { GermanTextInput } from "./GermanTextInput";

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

export interface FlashcardCardProps {
  card: CardItem;
  side: CardSide;
  answer: string;
  submittedAnswer: string | null;
  inputHint: string | null;
  isPartizipActiveForCard: boolean;
  showEnglish: boolean;
  isSubmittingReview: boolean;
  reviewError: string | null;
  onAnswerChange: (value: string) => void;
  onCheckSubmit: () => boolean;
  onRevealAnswer: () => void;
  onSelectRating: (rating: CardRating) => void;
}

export function FlashcardCard({
  card,
  side,
  answer,
  submittedAnswer,
  inputHint,
  isPartizipActiveForCard,
  showEnglish,
  isSubmittingReview,
  reviewError,
  onAnswerChange,
  onCheckSubmit,
  onRevealAnswer,
  onSelectRating,
}: FlashcardCardProps) {
  const inputRef = useRef<HTMLInputElement | HTMLTextAreaElement | null>(null);

  const trimmedTranslationEn =
    typeof card.translation_en === "string" ? card.translation_en.trim() : "";
  const trimmedPartizip = card.partizip_ii?.trim() ?? "";
  const trimmedGrammarNote =
    typeof card.grammar_note === "string" ? card.grammar_note.trim() : "";
  const trimmedExampleDe = card.example_de?.trim() ?? "";

  const checkResult: SpellingCheckResult | null = useMemo(() => {
    if (side !== "back" || submittedAnswer === null) {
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
    () =>
      trimmedExampleDe.length > 0 ? parseBoldMarkdown(trimmedExampleDe) : [],
    [trimmedExampleDe],
  );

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

  const handleFormSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const accepted = onCheckSubmit();
    if (!accepted) {
      inputRef.current?.focus();
    }
  };

  return (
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

          <form className="stack-form" onSubmit={handleFormSubmit} noValidate>
            <GermanTextInput
              id="card-answer-input"
              label="Введіть слово німецькою"
              value={answer}
              onChange={onAnswerChange}
              placeholder={
                isPartizipActiveForCard
                  ? "Наприклад: geben, hat gegeben"
                  : "Наприклад: der Zug"
              }
              hint={inputHint}
              inputClassName="flashcard-input"
              enterKeyHint="done"
              inputRef={inputRef}
            />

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
                onClick={onRevealAnswer}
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
            <div className="flashcard-grammar" data-testid="flashcard-grammar">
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
            <div className="flashcard-example" data-testid="flashcard-example">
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
            <p className="feedback-banner feedback-banner--error" role="alert">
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
                    onClick={() => onSelectRating(item.rating)}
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
  );
}
