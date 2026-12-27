import type {
  CardCategoriesResponse,
  CardCategorySummary,
} from "../api/types";
import type { CardsLoadStatus } from "../hooks/useCardsQueue";

export interface CardsCategoryPickerProps {
  status: CardsLoadStatus;
  response: CardCategoriesResponse | null;
  error: string | null;
  onRetry: () => void;
  onSelectCategory: (item: CardCategorySummary) => void;
  onNavigateToDictionary?: () => void;
}

export function CardsCategoryPicker({
  status,
  response,
  error,
  onRetry,
  onSelectCategory,
  onNavigateToDictionary,
}: CardsCategoryPickerProps) {
  if (status === "loading") {
    return (
      <div className="cards-page">
        <section className="surface-card" aria-label="Завантаження категорій">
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

  if (status === "error") {
    return (
      <div className="cards-page">
        <section
          className="surface-card"
          aria-label="Помилка завантаження категорій"
        >
          <div className="error-state" role="alert">
            <h2 className="card-title">Не вдалося завантажити категорії</h2>
            <p className="card-description">
              {error ??
                "Сталася помилка під час звернення до сервера. Спробуйте ще раз."}
            </p>
            <button type="button" className="retry-button" onClick={onRetry}>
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
          {response.categories.map((item) => {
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
                onClick={() => onSelectCategory(item)}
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
