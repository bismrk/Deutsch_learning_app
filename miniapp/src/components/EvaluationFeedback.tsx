import type { ExerciseEvaluation } from "../api/types";

export interface EvaluationFeedbackProps {
  evaluation: ExerciseEvaluation;
  className?: string;
}

export function EvaluationFeedback({
  evaluation,
  className,
}: EvaluationFeedbackProps) {
  const verdictTone = evaluation.is_correct ? "correct" : "incorrect";
  const verdictLabel = evaluation.is_correct ? "✅ Чудово!" : "❌ Є помилки";
  const trimmedSummary = evaluation.summary_ua.trim();
  const trimmedYoutubeTopic = evaluation.youtube_topic.trim();
  const youtubeUrl =
    trimmedYoutubeTopic.length > 0
      ? `https://www.youtube.com/results?search_query=${encodeURIComponent(
          trimmedYoutubeTopic,
        )}`
      : null;

  return (
    <section
      className={
        className
          ? `evaluation-feedback evaluation-feedback--${verdictTone} ${className}`
          : `evaluation-feedback evaluation-feedback--${verdictTone}`
      }
      data-testid="evaluation-feedback"
      data-verdict={verdictTone}
      aria-label="Результат перевірки вправи"
    >
      <div className="evaluation-header">
        <h3 className="evaluation-verdict">{verdictLabel}</h3>
        <span className="evaluation-score">
          Оцінка граматики: {evaluation.grammar_score}/100
        </span>
      </div>

      {trimmedSummary.length > 0 ? (
        <p className="evaluation-summary">{trimmedSummary}</p>
      ) : null}

      <div className="evaluation-block" data-testid="evaluation-corrected">
        <span className="evaluation-block-label">Правильний варіант:</span>
        <p className="evaluation-corrected-text">
          {evaluation.corrected_answer}
        </p>
      </div>

      {evaluation.errors.length > 0 ? (
        <div className="evaluation-block" data-testid="evaluation-errors">
          <span className="evaluation-block-label">Розбір помилок:</span>
          <ul className="evaluation-errors-list">
            {evaluation.errors.map((item, index) => (
              <li
                key={`${index}-${item.wrong_part}-${item.correct_part}`}
                className="evaluation-error-item"
              >
                <div className="evaluation-error-diff">
                  <span className="evaluation-error-wrong">
                    {item.wrong_part}
                  </span>
                  <span className="evaluation-error-arrow" aria-hidden="true">
                    {" → "}
                  </span>
                  <span className="evaluation-error-correct">
                    {item.correct_part}
                  </span>
                </div>
                <p className="evaluation-error-explanation">
                  {item.explanation_ua}
                </p>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {youtubeUrl !== null ? (
        <a
          href={youtubeUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="youtube-link evaluation-youtube-link"
        >
          Пояснення на YouTube: {trimmedYoutubeTopic}
        </a>
      ) : null}
    </section>
  );
}
