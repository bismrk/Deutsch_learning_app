import { describe, expect, it } from "vitest";

import {
  checkGermanSpelling,
  normalizeWhitespace,
  type SpellingCheckResult,
} from "./spellingCheck";

function assertDiffInvariants(result: SpellingCheckResult) {
  const reconstructedTarget = result.segments
    .filter((segment) => segment.kind !== "extra")
    .map((segment) => segment.text)
    .join("");
  const reconstructedUser = result.segments
    .filter((segment) => segment.kind !== "missing")
    .map((segment) => segment.text)
    .join("");

  expect(reconstructedTarget).toBe(result.normalizedTarget);
  expect(reconstructedUser).toBe(result.normalizedAnswer);
  expect(result.userSegments.map((s) => s.text).join("")).toBe(
    result.normalizedAnswer,
  );
  expect(result.targetSegments.map((s) => s.text).join("")).toBe(
    result.normalizedTarget,
  );
}

describe("spellingCheck", () => {
  it("normalizes leading, trailing, repeated internal whitespace and Unicode NFC", () => {
    expect(normalizeWhitespace("   der   Zug \t ")).toBe("der Zug");
    expect(normalizeWhitespace("die\n\tU\u0308bung")).toBe("die Übung");
  });

  it("classifies exact match including article, case, umlauts, and ß", () => {
    const result = checkGermanSpelling("  die   Straße  ", "die Straße");

    expect(result.verdict).toBe("exact");
    expect(result.recommendedRating).toBe(3);
    expect(result.normalizedAnswer).toBe("die Straße");
    expect(result.normalizedTarget).toBe("die Straße");
    expect(result.segments).toEqual([{ text: "die Straße", kind: "equal" }]);
    assertDiffInvariants(result);
  });

  it("classifies exact match for NFD-encoded umlaut input", () => {
    const result = checkGermanSpelling("die U\u0308bung", "die Übung");

    expect(result.verdict).toBe("exact");
    expect(result.recommendedRating).toBe(3);
    assertDiffInvariants(result);
  });

  it("classifies case-only differences as minor_typo with case explanation", () => {
    const result = checkGermanSpelling("der zug", "der Zug");

    expect(result.verdict).toBe("minor_typo");
    expect(result.recommendedRating).toBe(2);
    expect(result.explanation).toMatch(/регістр/i);
    expect(result.userSegments).toEqual([
      { text: "der ", kind: "equal" },
      { text: "z", kind: "minor" },
      { text: "ug", kind: "equal" },
    ]);
    assertDiffInvariants(result);
  });

  it("classifies missing umlaut as minor_typo with umlaut explanation", () => {
    const result = checkGermanSpelling("die Ubung", "die Übung");

    expect(result.verdict).toBe("minor_typo");
    expect(result.recommendedRating).toBe(2);
    expect(result.explanation).toMatch(/умляут/i);
    assertDiffInvariants(result);
  });

  it("classifies transliterated umlaut (ae/oe/ue) as minor_typo with umlaut explanation", () => {
    const ueResult = checkGermanSpelling("die Uebung", "die Übung");
    expect(ueResult.verdict).toBe("minor_typo");
    expect(ueResult.recommendedRating).toBe(2);
    expect(ueResult.explanation).toMatch(/умляут/i);
    expect(ueResult.explanation).not.toMatch(/регістр/i);
    assertDiffInvariants(ueResult);

    const aeResult = checkGermanSpelling("die Verspaetung", "die Verspätung");
    expect(aeResult.verdict).toBe("minor_typo");
    expect(aeResult.explanation).toMatch(/умляут/i);
    assertDiffInvariants(aeResult);

    const oeResult = checkGermanSpelling("oeffnen", "öffnen");
    expect(oeResult.verdict).toBe("minor_typo");
    expect(oeResult.explanation).toMatch(/умляут/i);
    assertDiffInvariants(oeResult);
  });

  it("classifies ss/ß differences as minor_typo with ß explanation", () => {
    const result = checkGermanSpelling("die Strasse", "die Straße");

    expect(result.verdict).toBe("minor_typo");
    expect(result.recommendedRating).toBe(2);
    expect(result.explanation).toContain("ß");
    expect(result.userSegments).toEqual([
      { text: "die Stra", kind: "equal" },
      { text: "ss", kind: "minor" },
      { text: "e", kind: "equal" },
    ]);
    expect(result.targetSegments).toEqual([
      { text: "die Stra", kind: "equal" },
      { text: "ß", kind: "minor" },
      { text: "e", kind: "equal" },
    ]);
    assertDiffInvariants(result);
  });

  it("combines multiple minor orthography explanations when case and umlaut/ß both differ", () => {
    const result = checkGermanSpelling("die ubung", "die Übung");

    expect(result.verdict).toBe("minor_typo");
    expect(result.explanation).toMatch(/регістр/i);
    expect(result.explanation).toMatch(/умляут/i);
    assertDiffInvariants(result);
  });

  it("classifies wrong definite article as article_error and states the correct article", () => {
    const result = checkGermanSpelling("die Zug", "der Zug");

    expect(result.verdict).toBe("article_error");
    expect(result.recommendedRating).toBe(2);
    expect(result.explanation).toContain("der");
    expect(result.userSegments[0]).toEqual({ text: "die", kind: "mismatch" });
    expect(result.targetSegments[0]).toEqual({ text: "der", kind: "missing" });
    assertDiffInvariants(result);
  });

  it("classifies missing definite article as article_error and states the correct article", () => {
    const result = checkGermanSpelling("Zug", "der Zug");

    expect(result.verdict).toBe("article_error");
    expect(result.recommendedRating).toBe(2);
    expect(result.explanation).toMatch(/пропущено артикль/i);
    expect(result.explanation).toContain("der");
    assertDiffInvariants(result);
  });

  it("does not trigger article_error falsely on words without an article", () => {
    const addedArticle = checkGermanSpelling("der gehen", "gehen");
    expect(addedArticle.verdict).toBe("mismatch");
    expect(addedArticle.recommendedRating).toBe(1);
    assertDiffInvariants(addedArticle);

    const singleArticleWord = checkGermanSpelling("der", "die");
    expect(singleArticleWord.verdict).toBe("mismatch");
    expect(singleArticleWord.recommendedRating).toBe(1);
    assertDiffInvariants(singleArticleWord);

    const differentVerb = checkGermanSpelling("fahren", "gehen");
    expect(differentVerb.verdict).toBe("mismatch");
    expect(differentVerb.recommendedRating).toBe(1);
    assertDiffInvariants(differentVerb);
  });

  it("classifies empty/whitespace answer (reveal) as mismatch recommending rating 1", () => {
    const result = checkGermanSpelling("   ", "der Bahnhof");

    expect(result.verdict).toBe("mismatch");
    expect(result.recommendedRating).toBe(1);
    expect(result.userSegments).toEqual([]);
    expect(result.segments).toEqual([{ text: "der Bahnhof", kind: "missing" }]);
    assertDiffInvariants(result);
  });

  it("classifies unrelated word as mismatch with character diff segments", () => {
    const result = checkGermanSpelling("der Bus", "der Zug");

    expect(result.verdict).toBe("mismatch");
    expect(result.recommendedRating).toBe(1);
    expect(result.segments.some((s) => s.kind === "equal" && s.text === "der ")).toBe(
      true,
    );
    expect(result.segments.some((s) => s.kind === "extra")).toBe(true);
    expect(result.segments.some((s) => s.kind === "missing")).toBe(true);
    assertDiffInvariants(result);
  });

  it("preserves HTML-special characters as raw plain text segments", () => {
    const result = checkGermanSpelling("<script>&alert</script>", "der Zug");

    expect(result.verdict).toBe("mismatch");
    assertDiffInvariants(result);
    const joinedUser = result.userSegments.map((s) => s.text).join("");
    expect(joinedUser).toBe("<script>&alert</script>");
  });
});
