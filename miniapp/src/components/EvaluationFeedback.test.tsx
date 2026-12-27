import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import type { ExerciseEvaluation } from "../api/types";
import { EvaluationFeedback } from "./EvaluationFeedback";

function makeEvaluation(
  overrides: Partial<ExerciseEvaluation> = {},
): ExerciseEvaluation {
  return {
    is_correct: true,
    grammar_score: 95,
    corrected_answer: "Ich bin mit dem Zug gefahren.",
    word_ratings: [],
    errors: [],
    youtube_topic: "Perfekt mit sein und haben",
    summary_ua: "Правильний порядок слів і допоміжне дієслово.",
    ...overrides,
  };
}

describe("EvaluationFeedback", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders success verdict, grammar score, corrected answer, hides empty errors block, and builds safe YouTube link", () => {
    render(<EvaluationFeedback evaluation={makeEvaluation()} />);

    const root = screen.getByTestId("evaluation-feedback");
    expect(root.getAttribute("data-verdict")).toBe("correct");
    expect(screen.getByText("✅ Чудово!")).toBeTruthy();
    expect(screen.getByText("Оцінка граматики: 95/100")).toBeTruthy();
    expect(screen.getByText("Правильний варіант:")).toBeTruthy();
    expect(screen.getByText("Ich bin mit dem Zug gefahren.")).toBeTruthy();
    expect(screen.queryByText("Розбір помилок:")).toBeNull();
    expect(screen.queryByTestId("evaluation-errors")).toBeNull();

    const ytLink = screen.getByRole("link", {
      name: /Perfekt mit sein und haben/i,
    }) as HTMLAnchorElement;
    expect(ytLink.href).toBe(
      `https://www.youtube.com/results?search_query=${encodeURIComponent(
        "Perfekt mit sein und haben",
      )}`,
    );
    expect(ytLink.target).toBe("_blank");
    expect(ytLink.rel).toBe("noopener noreferrer");
  });

  it("renders error verdict and detailed errors list (wrong_part → correct_part + explanation_ua)", () => {
    render(
      <EvaluationFeedback
        evaluation={makeEvaluation({
          is_correct: false,
          grammar_score: 52,
          corrected_answer: "Ich bin nach Hause gegangen.",
          errors: [
            {
              wrong_part: "habe gegangen",
              correct_part: "bin gegangen",
              explanation_ua: "Дієслово руху gehen у Perfekt вживається із sein.",
            },
            {
              wrong_part: "zu Hause",
              correct_part: "nach Hause",
              explanation_ua: "Для напрямку руху використовується nach Hause.",
            },
          ],
          youtube_topic: "Perfekt: sein oder haben",
        })}
      />,
    );

    const root = screen.getByTestId("evaluation-feedback");
    expect(root.getAttribute("data-verdict")).toBe("incorrect");
    expect(screen.getByText("❌ Є помилки")).toBeTruthy();
    expect(screen.getByText("Оцінка граматики: 52/100")).toBeTruthy();
    expect(screen.getByText("Розбір помилок:")).toBeTruthy();

    const errorsBlock = screen.getByTestId("evaluation-errors");
    expect(errorsBlock.textContent).toContain("habe gegangen → bin gegangen");
    expect(errorsBlock.textContent).toContain(
      "Дієслово руху gehen у Perfekt вживається із sein.",
    );
    expect(errorsBlock.textContent).toContain("zu Hause → nach Hause");
    expect(errorsBlock.textContent).toContain(
      "Для напрямку руху використовується nach Hause.",
    );
  });

  it("hides YouTube link when youtube_topic is empty or whitespace-only", () => {
    const { rerender } = render(
      <EvaluationFeedback evaluation={makeEvaluation({ youtube_topic: "" })} />,
    );
    expect(screen.queryByRole("link")).toBeNull();

    rerender(
      <EvaluationFeedback
        evaluation={makeEvaluation({ youtube_topic: "   \t  " })}
      />,
    );
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("escapes XSS payloads safely across all fields and encodes malicious youtube_topic", () => {
    const xssPayload = '<script>alert("xss")</script>';
    const imgPayload = '<img src=x onerror="alert(1)">';
    const jsTopic = "javascript:alert(1)&foo=<script>";

    const { container } = render(
      <EvaluationFeedback
        evaluation={makeEvaluation({
          is_correct: false,
          grammar_score: 10,
          corrected_answer: xssPayload,
          summary_ua: imgPayload,
          errors: [
            {
              wrong_part: xssPayload,
              correct_part: imgPayload,
              explanation_ua: xssPayload,
            },
          ],
          youtube_topic: jsTopic,
        })}
      />,
    );

    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByTestId("evaluation-corrected").textContent).toContain(
      xssPayload,
    );

    const ytLink = screen.getByRole("link") as HTMLAnchorElement;
    expect(ytLink.href).toBe(
      `https://www.youtube.com/results?search_query=${encodeURIComponent(
        jsTopic,
      )}`,
    );
    expect(ytLink.href.startsWith("https://www.youtube.com/results?search_query=")).toBe(
      true,
    );
  });
});
