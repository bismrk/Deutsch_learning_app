import type {
  CardCategoriesResponse,
  CardRating,
  CardReviewResponse,
  GetNextCardParams,
  NextCardResponse,
} from "../api/types";
import { CardsCategoryPicker } from "../components/CardsCategoryPicker";
import { FlashcardCard } from "../components/FlashcardCard";
import { IosSwitch } from "../components/IosSwitch";
import {
  ENGLISH_MODE_STORAGE_KEY,
  PARTIZIP_MODE_STORAGE_KEY,
  useCardsQueue,
} from "../hooks/useCardsQueue";

export { ENGLISH_MODE_STORAGE_KEY, PARTIZIP_MODE_STORAGE_KEY };

export interface CardsPageProps {
  isActive?: boolean;
  onNavigateToDictionary?: () => void;
  loadCategories?: () => Promise<CardCategoriesResponse>;
  loadNextCard?: (params?: GetNextCardParams) => Promise<NextCardResponse>;
  submitReview?: (
    wordId: number,
    rating: CardRating,
    durationMs?: number,
  ) => Promise<CardReviewResponse>;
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
  isActive = true,
  onNavigateToDictionary,
  loadCategories,
  loadNextCard,
  submitReview,
}: CardsPageProps) {
  const {
    categoriesStatus,
    categoriesResponse,
    categoriesError,
    selectedCategory,
    activeCategoryLabel,
    cardStatus,
    response,
    card,
    loadError,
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
  } = useCardsQueue({
    isActive,
    loadCategories,
    loadNextCard,
    submitReview,
  });

  if (selectedCategory === null || activeCategoryLabel === null) {
    return (
      <CardsCategoryPicker
        status={categoriesStatus}
        response={categoriesResponse}
        error={categoriesError}
        onRetry={() => void fetchCategories()}
        onSelectCategory={selectCategory}
        onNavigateToDictionary={onNavigateToDictionary}
      />
    );
  }

  if (cardStatus === "loading") {
    return (
      <div className="cards-page">
        <TrainingNavBar
          categoryLabel={activeCategoryLabel}
          onBack={backToCategories}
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
          onBack={backToCategories}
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
              onClick={() => void retryCard()}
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
          onBack={backToCategories}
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

  const showPartizipSwitch = selectedCategory === "verb";

  if (card === null) {
    return (
      <div className="cards-page">
        <TrainingNavBar
          categoryLabel={activeCategoryLabel}
          onBack={backToCategories}
        />
        <section className="surface-card" aria-labelledby="cards-done-title">
          <div className="cards-queue-bar" aria-label="Стан черги карток">
            {showPartizipSwitch ? (
              <IosSwitch
                label="Partizip II"
                checked={partizipMode}
                onToggle={togglePartizipMode}
              />
            ) : null}
            <IosSwitch
              label="English"
              checked={showEnglish}
              onToggle={toggleEnglishMode}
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
              onClick={startPracticeAhead}
            >
              Потренувати наперед
            </button>
          </div>
        </section>
      </div>
    );
  }

  const trimmedPartizip = card.partizip_ii?.trim() ?? "";
  const isPartizipActiveForCard =
    selectedCategory === "verb" && partizipMode && trimmedPartizip.length > 0;

  return (
    <div className="cards-page">
      <TrainingNavBar
        categoryLabel={activeCategoryLabel}
        onBack={backToCategories}
      />

      <div className="cards-queue-bar" aria-label="Стан черги карток">
        {showPartizipSwitch ? (
          <IosSwitch
            label="Partizip II"
            checked={partizipMode}
            onToggle={togglePartizipMode}
          />
        ) : null}
        <IosSwitch
          label="English"
          checked={showEnglish}
          onToggle={toggleEnglishMode}
        />
        <span className="count-pill">Дозріло: {response.due_count}</span>
        <span className="count-pill">Нових: {response.new_count}</span>
        {response.is_practice_ahead ? (
          <span className="count-pill count-pill--accent">
            Повторення наперед
          </span>
        ) : null}
      </div>

      <FlashcardCard
        card={card}
        side={side}
        answer={answer}
        submittedAnswer={submittedAnswer}
        inputHint={inputHint}
        isPartizipActiveForCard={isPartizipActiveForCard}
        showEnglish={showEnglish}
        isSubmittingReview={isSubmittingReview}
        reviewError={reviewError}
        onAnswerChange={updateAnswer}
        onCheckSubmit={checkAnswer}
        onRevealAnswer={revealAnswer}
        onSelectRating={(rating) => void selectRating(rating)}
      />
    </div>
  );
}
