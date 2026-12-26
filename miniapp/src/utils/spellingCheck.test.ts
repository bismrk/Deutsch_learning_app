import { describe, expect, it } from "vitest";

import {
  checkGermanSpelling,
  detectNounGender,
  formatBeispielLabel,
  formatPartOfSpeechDe,
  normalizeCefrLevel,
  normalizeWhitespace,
  parseBoldMarkdown,
  type SpellingCheckResult,
} from "./spellingCheck";

function assertAnkiDiffInvariants(result: SpellingCheckResult) {
  expect(result.expectedSegments.map((s) => s.text).join("")).toBe(
    result.normalizedTarget,
  );

  const userNonMissing = result.userSegments
    .filter((s) => s.kind !== "missing")
    .map((s) => s.text)
    .join("");
  expect(userNonMissing).toBe(result.normalizedAnswer);

  for (let i = 0; i < result.userSegments.length; i += 1) {
    const segment = result.userSegments[i]!;
    expect(segment.text.length).toBeGreaterThan(0);
    if (segment.kind === "missing") {
      expect(segment.text).toMatch(/^-+$/);
    }
    if (i > 0) {
      expect(segment.kind).not.toBe(result.userSegments[i - 1]!.kind);
    }
  }

  for (let i = 0; i < result.expectedSegments.length; i += 1) {
    const segment = result.expectedSegments[i]!;
    expect(segment.text.length).toBeGreaterThan(0);
    if (i > 0) {
      expect(segment.kind).not.toBe(result.expectedSegments[i - 1]!.kind);
    }
  }
}

describe("spellingCheck", () => {
  describe("normalization & case rules", () => {
    it("normalizes leading, trailing, repeated whitespace and Unicode NFC", () => {
      expect(normalizeWhitespace("   der   Zug \t ")).toBe("der Zug");
      expect(normalizeWhitespace("die\n\tU\u0308bung")).toBe("die Übung");
    });

    it("enforces case sensitivity ONLY when partOfSpeech normalizes to 'noun'", () => {
      const exactNoun = checkGermanSpelling("  der   Zug ", "der Zug", {
        partOfSpeech: "  NOUN  ",
      });
      expect(exactNoun.isExact).toBe(true);
      expect(exactNoun.verdict).toBe("exact");
      expect(exactNoun.recommendedRating).toBe(3);
      expect(exactNoun.userSegments).toEqual([
        { text: "der Zug", kind: "match" },
      ]);
      expect(exactNoun.expectedSegments).toEqual([
        { text: "der Zug", kind: "match" },
      ]);
      assertAnkiDiffInvariants(exactNoun);

      const lowerNoun = checkGermanSpelling("der zug", "der Zug", {
        partOfSpeech: "noun",
      });
      expect(lowerNoun.isExact).toBe(false);
      expect(lowerNoun.verdict).toBe("minor_typo");
      expect(lowerNoun.recommendedRating).toBe(2);
      expect(lowerNoun.userSegments).toEqual([
        { text: "der ", kind: "match" },
        { text: "z", kind: "wrong" },
        { text: "ug", kind: "match" },
      ]);
      expect(lowerNoun.expectedSegments).toEqual([
        { text: "der ", kind: "match" },
        { text: "Z", kind: "missed" },
        { text: "ug", kind: "match" },
      ]);
      assertAnkiDiffInvariants(lowerNoun);

      const upperArticleNoun = checkGermanSpelling("DER Zug", "der Zug", {
        partOfSpeech: "noun",
      });
      expect(upperArticleNoun.isExact).toBe(true);
      expect(upperArticleNoun.verdict).toBe("exact");
      expect(upperArticleNoun.recommendedRating).toBe(3);
      expect(upperArticleNoun.normalizedAnswer).toBe("DER Zug");
      expect(upperArticleNoun.normalizedTarget).toBe("der Zug");
      expect(upperArticleNoun.userSegments).toEqual([
        { text: "DER Zug", kind: "match" },
      ]);
      expect(upperArticleNoun.expectedSegments).toEqual([
        { text: "der Zug", kind: "match" },
      ]);
      assertAnkiDiffInvariants(upperArticleNoun);

      const bareNounLower = checkGermanSpelling("haus", "Haus", {
        partOfSpeech: "noun",
      });
      expect(bareNounLower.isExact).toBe(false);
      expect(bareNounLower.verdict).toBe("minor_typo");
      expect(bareNounLower.recommendedRating).toBe(2);
      expect(bareNounLower.userSegments).toEqual([
        { text: "h", kind: "wrong" },
        { text: "aus", kind: "match" },
      ]);
      expect(bareNounLower.expectedSegments).toEqual([
        { text: "H", kind: "missed" },
        { text: "aus", kind: "match" },
      ]);
      assertAnkiDiffInvariants(bareNounLower);
    });

    it("compares definite noun articles (der/die/das + space) case-insensitively in both directions while keeping noun stems strictly case-sensitive", () => {
      // Target capitalized article -> any case of user article is exact
      for (const answer of [
        "die Antwort",
        "Die Antwort",
        "DIE Antwort",
        "dIe Antwort",
        "  die   Antwort ",
      ]) {
        const result = checkGermanSpelling(answer, "Die Antwort", {
          partOfSpeech: "  Noun ",
        });
        expect(result.isExact).toBe(true);
        expect(result.verdict).toBe("exact");
        expect(result.recommendedRating).toBe(3);
        expect(result.normalizedAnswer).toBe(normalizeWhitespace(answer));
        expect(result.normalizedTarget).toBe("Die Antwort");
        expect(result.userSegments).toEqual([
          { text: normalizeWhitespace(answer), kind: "match" },
        ]);
        expect(result.expectedSegments).toEqual([
          { text: "Die Antwort", kind: "match" },
        ]);
        assertAnkiDiffInvariants(result);
      }

      // Reverse direction: target lowercase article -> capitalized/uppercase user article is exact
      for (const answer of ["Die Antwort", "DIE Antwort"]) {
        const result = checkGermanSpelling(answer, "die Antwort", {
          partOfSpeech: "noun",
        });
        expect(result.isExact).toBe(true);
        expect(result.verdict).toBe("exact");
        expect(result.recommendedRating).toBe(3);
        expect(result.normalizedAnswer).toBe(answer);
        expect(result.normalizedTarget).toBe("die Antwort");
        expect(result.userSegments).toEqual([{ text: answer, kind: "match" }]);
        expect(result.expectedSegments).toEqual([
          { text: "die Antwort", kind: "match" },
        ]);
        assertAnkiDiffInvariants(result);
      }

      // der / das variants
      const derExact = checkGermanSpelling("der Garten", "Der Garten", {
        partOfSpeech: "noun",
      });
      expect(derExact.isExact).toBe(true);
      expect(derExact.verdict).toBe("exact");
      expect(derExact.recommendedRating).toBe(3);
      assertAnkiDiffInvariants(derExact);

      const dasExact = checkGermanSpelling("DAS Haus", "Das Haus", {
        partOfSpeech: "noun",
      });
      expect(dasExact.isExact).toBe(true);
      expect(dasExact.verdict).toBe("exact");
      expect(dasExact.recommendedRating).toBe(3);
      assertAnkiDiffInvariants(dasExact);

      // Noun stem remains strictly case-sensitive
      const lowerStem = checkGermanSpelling("die antwort", "Die Antwort", {
        partOfSpeech: "noun",
      });
      expect(lowerStem.isExact).toBe(false);
      expect(lowerStem.verdict).toBe("minor_typo");
      expect(lowerStem.recommendedRating).toBe(2);
      expect(lowerStem.userSegments).toEqual([
        { text: "die ", kind: "match" },
        { text: "a", kind: "wrong" },
        { text: "ntwort", kind: "match" },
      ]);
      expect(lowerStem.expectedSegments).toEqual([
        { text: "Die ", kind: "match" },
        { text: "A", kind: "missed" },
        { text: "ntwort", kind: "match" },
      ]);
      assertAnkiDiffInvariants(lowerStem);

      const lowerSpats = checkGermanSpelling(
        "Die spätschicht",
        "Die Spätschicht",
        { partOfSpeech: "noun" },
      );
      expect(lowerSpats.isExact).toBe(false);
      expect(lowerSpats.verdict).toBe("minor_typo");
      expect(lowerSpats.recommendedRating).toBe(2);
      expect(lowerSpats.userSegments).toEqual([
        { text: "Die ", kind: "match" },
        { text: "s", kind: "wrong" },
        { text: "pätschicht", kind: "match" },
      ]);
      expect(lowerSpats.expectedSegments).toEqual([
        { text: "Die ", kind: "match" },
        { text: "S", kind: "missed" },
        { text: "pätschicht", kind: "match" },
      ]);
      assertAnkiDiffInvariants(lowerSpats);

      const upperArticleLowerStem = checkGermanSpelling(
        "DER garten",
        "Der Garten",
        { partOfSpeech: "noun" },
      );
      expect(upperArticleLowerStem.isExact).toBe(false);
      expect(upperArticleLowerStem.verdict).toBe("minor_typo");
      expect(upperArticleLowerStem.recommendedRating).toBe(2);
      expect(upperArticleLowerStem.userSegments).toEqual([
        { text: "DER ", kind: "match" },
        { text: "g", kind: "wrong" },
        { text: "arten", kind: "match" },
      ]);
      expect(upperArticleLowerStem.expectedSegments).toEqual([
        { text: "Der ", kind: "match" },
        { text: "G", kind: "missed" },
        { text: "arten", kind: "match" },
      ]);
      assertAnkiDiffInvariants(upperArticleLowerStem);
    });

    it("keeps nouns starting with der/die/das without whitespace strictly case-sensitive", () => {
      for (const [answer, target, rest] of [
        ["dienstag", "Dienstag", "ienstag"],
        ["derivat", "Derivat", "erivat"],
        ["dasein", "Dasein", "asein"],
      ] as const) {
        const result = checkGermanSpelling(answer, target, {
          partOfSpeech: "noun",
        });
        expect(result.isExact).toBe(false);
        expect(result.verdict).toBe("minor_typo");
        expect(result.recommendedRating).toBe(2);
        expect(result.userSegments).toEqual([
          { text: "d", kind: "wrong" },
          { text: rest, kind: "match" },
        ]);
        expect(result.expectedSegments).toEqual([
          { text: "D", kind: "missed" },
          { text: rest, kind: "match" },
        ]);
        assertAnkiDiffInvariants(result);
      }
    });

    it("does not flag article case when the noun has a typo or minor orthography deviation", () => {
      const missingLetter = checkGermanSpelling("die Antwrt", "Die Antwort", {
        partOfSpeech: "noun",
      });
      expect(missingLetter.isExact).toBe(false);
      expect(missingLetter.verdict).toBe("mismatch");
      expect(missingLetter.recommendedRating).toBe(1);
      expect(missingLetter.userSegments).toEqual([
        { text: "die Antw", kind: "match" },
        { text: "-", kind: "missing" },
        { text: "rt", kind: "match" },
      ]);
      expect(missingLetter.expectedSegments).toEqual([
        { text: "Die Antw", kind: "match" },
        { text: "o", kind: "missed" },
        { text: "rt", kind: "match" },
      ]);
      assertAnkiDiffInvariants(missingLetter);

      const umlaut = checkGermanSpelling("die Ubung", "Die Übung", {
        partOfSpeech: "noun",
      });
      expect(umlaut.isExact).toBe(false);
      expect(umlaut.verdict).toBe("minor_typo");
      expect(umlaut.recommendedRating).toBe(2);
      expect(umlaut.userSegments).toEqual([
        { text: "die ", kind: "match" },
        { text: "U", kind: "wrong" },
        { text: "bung", kind: "match" },
      ]);
      expect(umlaut.expectedSegments).toEqual([
        { text: "Die ", kind: "match" },
        { text: "Ü", kind: "missed" },
        { text: "bung", kind: "match" },
      ]);
      assertAnkiDiffInvariants(umlaut);

      const eszett = checkGermanSpelling("die Strasse", "Die Straße", {
        partOfSpeech: "noun",
      });
      expect(eszett.isExact).toBe(false);
      expect(eszett.verdict).toBe("minor_typo");
      expect(eszett.recommendedRating).toBe(2);
      expect(eszett.userSegments).toEqual([
        { text: "die Stra", kind: "match" },
        { text: "ss", kind: "wrong" },
        { text: "e", kind: "match" },
      ]);
      expect(eszett.expectedSegments).toEqual([
        { text: "Die Stra", kind: "match" },
        { text: "ß", kind: "missed" },
        { text: "e", kind: "match" },
      ]);
      assertAnkiDiffInvariants(eszett);
    });

    it("detects wrong, missing, and extra articles cleanly regardless of article case", () => {
      const wrongLower = checkGermanSpelling("der Antwort", "Die Antwort", {
        partOfSpeech: "noun",
      });
      expect(wrongLower.isExact).toBe(false);
      expect(wrongLower.verdict).toBe("article_error");
      expect(wrongLower.recommendedRating).toBe(2);
      expect(wrongLower.userSegments).toEqual([
        { text: "d", kind: "match" },
        { text: "er", kind: "wrong" },
        { text: " Antwort", kind: "match" },
      ]);
      expect(wrongLower.expectedSegments).toEqual([
        { text: "D", kind: "match" },
        { text: "ie", kind: "missed" },
        { text: " Antwort", kind: "match" },
      ]);
      assertAnkiDiffInvariants(wrongLower);

      const wrongUpper = checkGermanSpelling("DER Antwort", "Die Antwort", {
        partOfSpeech: "noun",
      });
      expect(wrongUpper.isExact).toBe(false);
      expect(wrongUpper.verdict).toBe("article_error");
      expect(wrongUpper.recommendedRating).toBe(2);
      expect(wrongUpper.userSegments).toEqual([
        { text: "D", kind: "match" },
        { text: "ER", kind: "wrong" },
        { text: " Antwort", kind: "match" },
      ]);
      expect(wrongUpper.expectedSegments).toEqual([
        { text: "D", kind: "match" },
        { text: "ie", kind: "missed" },
        { text: " Antwort", kind: "match" },
      ]);
      assertAnkiDiffInvariants(wrongUpper);

      const wrongArticleAndStemTypo = checkGermanSpelling(
        "der Antwrt",
        "Die Antwort",
        { partOfSpeech: "noun" },
      );
      expect(wrongArticleAndStemTypo.isExact).toBe(false);
      expect(wrongArticleAndStemTypo.verdict).toBe("mismatch");
      expect(wrongArticleAndStemTypo.recommendedRating).toBe(1);
      expect(wrongArticleAndStemTypo.userSegments).toEqual([
        { text: "d", kind: "match" },
        { text: "er", kind: "wrong" },
        { text: " Antw", kind: "match" },
        { text: "-", kind: "missing" },
        { text: "rt", kind: "match" },
      ]);
      expect(wrongArticleAndStemTypo.expectedSegments).toEqual([
        { text: "D", kind: "match" },
        { text: "ie", kind: "missed" },
        { text: " Antw", kind: "match" },
        { text: "o", kind: "missed" },
        { text: "rt", kind: "match" },
      ]);
      assertAnkiDiffInvariants(wrongArticleAndStemTypo);

      const missingArticle = checkGermanSpelling("Antwort", "Die Antwort", {
        partOfSpeech: "noun",
      });
      expect(missingArticle.isExact).toBe(false);
      expect(missingArticle.verdict).toBe("article_error");
      expect(missingArticle.recommendedRating).toBe(2);
      expect(missingArticle.userSegments).toEqual([
        { text: "----", kind: "missing" },
        { text: "Antwort", kind: "match" },
      ]);
      expect(missingArticle.expectedSegments).toEqual([
        { text: "Die ", kind: "missed" },
        { text: "Antwort", kind: "match" },
      ]);
      assertAnkiDiffInvariants(missingArticle);

      const extraArticle = checkGermanSpelling("die Antwort", "Antwort", {
        partOfSpeech: "noun",
      });
      expect(extraArticle.isExact).toBe(false);
      expect(extraArticle.verdict).toBe("mismatch");
      expect(extraArticle.recommendedRating).toBe(1);
      expect(extraArticle.userSegments).toEqual([
        { text: "die ", kind: "wrong" },
        { text: "Antwort", kind: "match" },
      ]);
      expect(extraArticle.expectedSegments).toEqual([
        { text: "Antwort", kind: "match" },
      ]);
      assertAnkiDiffInvariants(extraArticle);
    });

    it("handles compound comma-separated noun entries with case-insensitive definite articles at start and after ', '", () => {
      const target = "Der Altenpfleger, die Altenpflegerin";

      const exactCompound = checkGermanSpelling(
        "der Altenpfleger, Die Altenpflegerin",
        target,
        { partOfSpeech: "noun" },
      );
      expect(exactCompound.isExact).toBe(true);
      expect(exactCompound.verdict).toBe("exact");
      expect(exactCompound.recommendedRating).toBe(3);
      expect(exactCompound.userSegments).toEqual([
        { text: "der Altenpfleger, Die Altenpflegerin", kind: "match" },
      ]);
      expect(exactCompound.expectedSegments).toEqual([
        { text: target, kind: "match" },
      ]);
      assertAnkiDiffInvariants(exactCompound);

      const lowerSecondNoun = checkGermanSpelling(
        "der Altenpfleger, die altenpflegerin",
        target,
        { partOfSpeech: "noun" },
      );
      expect(lowerSecondNoun.isExact).toBe(false);
      expect(lowerSecondNoun.verdict).toBe("minor_typo");
      expect(lowerSecondNoun.recommendedRating).toBe(2);
      expect(lowerSecondNoun.userSegments).toEqual([
        { text: "der Altenpfleger, die ", kind: "match" },
        { text: "a", kind: "wrong" },
        { text: "ltenpflegerin", kind: "match" },
      ]);
      expect(lowerSecondNoun.expectedSegments).toEqual([
        { text: "Der Altenpfleger, die ", kind: "match" },
        { text: "A", kind: "missed" },
        { text: "ltenpflegerin", kind: "match" },
      ]);
      assertAnkiDiffInvariants(lowerSecondNoun);

      const missingSecondPart = checkGermanSpelling(
        "der Altenpfleger",
        target,
        { partOfSpeech: "noun" },
      );
      expect(missingSecondPart.isExact).toBe(false);
      expect(missingSecondPart.verdict).toBe("mismatch");
      expect(missingSecondPart.recommendedRating).toBe(1);
      expect(missingSecondPart.userSegments).toEqual([
        { text: "der Altenpfleger", kind: "match" },
        { text: "-".repeat(", die Altenpflegerin".length), kind: "missing" },
      ]);
      expect(missingSecondPart.expectedSegments).toEqual([
        { text: "Der Altenpfleger", kind: "match" },
        { text: ", die Altenpflegerin", kind: "missed" },
      ]);
      assertAnkiDiffInvariants(missingSecondPart);

      const tripleCompound = checkGermanSpelling(
        "der Mann, DIE Frau, Das Kind",
        "Der Mann, die Frau, das Kind",
        { partOfSpeech: "noun" },
      );
      expect(tripleCompound.isExact).toBe(true);
      expect(tripleCompound.verdict).toBe("exact");
      expect(tripleCompound.recommendedRating).toBe(3);
      assertAnkiDiffInvariants(tripleCompound);
    });

    it("completely ignores case for all non-noun parts of speech (verb, adjective, adverb, phrase, other, null, undefined, unknown)", () => {
      const cases: Array<{
        user: string;
        target: string;
        options?: Parameters<typeof checkGermanSpelling>[2];
      }> = [
        {
          user: "Schnell",
          target: "schnell",
          options: { partOfSpeech: "adjective" },
        },
        {
          user: "GEBEN, HAT GEGEBEN",
          target: "geben",
          options: {
            partOfSpeech: "verb",
            partizipII: "hat gegeben",
            requirePartizipII: true,
          },
        },
        {
          user: "Manchmal",
          target: "manchmal",
          options: { partOfSpeech: "adverb" },
        },
        {
          user: "Üben",
          target: "üben",
          options: { partOfSpeech: "verb" },
        },
        {
          user: "beginnen",
          target: "Beginnen",
          options: { partOfSpeech: "  VERB " },
        },
        {
          user: "GUTEN TAG",
          target: "guten Tag",
          options: { partOfSpeech: "phrase" },
        },
        {
          user: "IMMER",
          target: "immer",
          options: { partOfSpeech: "other" },
        },
        {
          user: "IMMER",
          target: "immer",
          options: { partOfSpeech: null },
        },
        {
          user: "IMMER",
          target: "immer",
          options: undefined,
        },
        {
          user: "ZWISCHEN",
          target: "zwischen",
          options: { partOfSpeech: "preposition" },
        },
      ];

      for (const tc of cases) {
        const result = checkGermanSpelling(tc.user, tc.target, tc.options);
        expect(result.isExact).toBe(true);
        expect(result.verdict).toBe("exact");
        expect(result.recommendedRating).toBe(3);
        expect(result.userSegments).toEqual([
          { text: normalizeWhitespace(tc.user), kind: "match" },
        ]);
        expect(result.expectedSegments).toEqual([
          { text: result.normalizedTarget, kind: "match" },
        ]);
        assertAnkiDiffInvariants(result);
      }
    });

    it("marks case-differing letters as 'match' (not 'wrong') when a non-noun also has a real spelling error", () => {
      const result = checkGermanSpelling("Schnel", "schnell", {
        partOfSpeech: "adjective",
      });

      expect(result.isExact).toBe(false);
      expect(result.verdict).toBe("mismatch");
      expect(result.userSegments).toEqual([
        { text: "Schnel", kind: "match" },
        { text: "-", kind: "missing" },
      ]);
      expect(result.expectedSegments).toEqual([
        { text: "schnel", kind: "match" },
        { text: "l", kind: "missed" },
      ]);
      assertAnkiDiffInvariants(result);
    });

    it("handles NFD-encoded umlauts identically to NFC (including article case differences)", () => {
      const result = checkGermanSpelling("die U\u0308bung", "die Übung", {
        partOfSpeech: "noun",
      });

      expect(result.isExact).toBe(true);
      expect(result.verdict).toBe("exact");
      expect(result.recommendedRating).toBe(3);
      expect(result.userSegments).toEqual([
        { text: "die Übung", kind: "match" },
      ]);
      assertAnkiDiffInvariants(result);

      const nfdCapitalArticle = checkGermanSpelling(
        "die U\u0308bung",
        "Die Übung",
        { partOfSpeech: "noun" },
      );
      expect(nfdCapitalArticle.isExact).toBe(true);
      expect(nfdCapitalArticle.verdict).toBe("exact");
      expect(nfdCapitalArticle.recommendedRating).toBe(3);
      expect(nfdCapitalArticle.userSegments).toEqual([
        { text: "die Übung", kind: "match" },
      ]);
      expect(nfdCapitalArticle.expectedSegments).toEqual([
        { text: "Die Übung", kind: "match" },
      ]);
      assertAnkiDiffInvariants(nfdCapitalArticle);
    });
  });

  describe("two-row Anki diff alignment", () => {
    it("marks missing target characters as '-' (missing) in Row 1 and 'missed' in Row 2", () => {
      const missingH = checkGermanSpelling(
        "die Spätscicht",
        "die Spätschicht",
        { partOfSpeech: "noun" },
      );
      expect(missingH.isExact).toBe(false);
      expect(missingH.userSegments).toEqual([
        { text: "die Spätsc", kind: "match" },
        { text: "-", kind: "missing" },
        { text: "icht", kind: "match" },
      ]);
      expect(missingH.expectedSegments).toEqual([
        { text: "die Spätsc", kind: "match" },
        { text: "h", kind: "missed" },
        { text: "icht", kind: "match" },
      ]);
      assertAnkiDiffInvariants(missingH);

      const missingEnding = checkGermanSpelling(
        "der Altenpfleger",
        "der Altenpfleger, die Altenpflegerin",
        { partOfSpeech: "noun" },
      );
      expect(missingEnding.userSegments).toEqual([
        { text: "der Altenpfleger", kind: "match" },
        { text: "-".repeat(", die Altenpflegerin".length), kind: "missing" },
      ]);
      expect(missingEnding.expectedSegments).toEqual([
        { text: "der Altenpfleger", kind: "match" },
        { text: ", die Altenpflegerin", kind: "missed" },
      ]);
      assertAnkiDiffInvariants(missingEnding);

      const missingArticle = checkGermanSpelling("Zug", "der Zug", {
        partOfSpeech: "noun",
      });
      expect(missingArticle.verdict).toBe("article_error");
      expect(missingArticle.recommendedRating).toBe(2);
      expect(missingArticle.userSegments).toEqual([
        { text: "----", kind: "missing" },
        { text: "Zug", kind: "match" },
      ]);
      expect(missingArticle.expectedSegments).toEqual([
        { text: "der ", kind: "missed" },
        { text: "Zug", kind: "match" },
      ]);
      assertAnkiDiffInvariants(missingArticle);
    });

    it("renders 1-to-1 substitutions as wrong/missed without spurious dashes", () => {
      const busVsZug = checkGermanSpelling("der Bus", "der Zug", {
        partOfSpeech: "noun",
      });
      expect(busVsZug.verdict).toBe("mismatch");
      expect(busVsZug.recommendedRating).toBe(1);
      expect(busVsZug.userSegments).toEqual([
        { text: "der ", kind: "match" },
        { text: "B", kind: "wrong" },
        { text: "u", kind: "match" },
        { text: "s", kind: "wrong" },
      ]);
      expect(busVsZug.expectedSegments).toEqual([
        { text: "der ", kind: "match" },
        { text: "Z", kind: "missed" },
        { text: "u", kind: "match" },
        { text: "g", kind: "missed" },
      ]);
      assertAnkiDiffInvariants(busVsZug);

      const ubung = checkGermanSpelling("die Ubung", "die Übung", {
        partOfSpeech: "noun",
      });
      expect(ubung.verdict).toBe("minor_typo");
      expect(ubung.recommendedRating).toBe(2);
      expect(ubung.userSegments).toEqual([
        { text: "die ", kind: "match" },
        { text: "U", kind: "wrong" },
        { text: "bung", kind: "match" },
      ]);
      expect(ubung.expectedSegments).toEqual([
        { text: "die ", kind: "match" },
        { text: "Ü", kind: "missed" },
        { text: "bung", kind: "match" },
      ]);
      assertAnkiDiffInvariants(ubung);

      const wrongArticle = checkGermanSpelling("die Zug", "der Zug", {
        partOfSpeech: "noun",
      });
      expect(wrongArticle.verdict).toBe("article_error");
      expect(wrongArticle.recommendedRating).toBe(2);
      expect(wrongArticle.userSegments).toEqual([
        { text: "d", kind: "match" },
        { text: "ie", kind: "wrong" },
        { text: " Zug", kind: "match" },
      ]);
      expect(wrongArticle.expectedSegments).toEqual([
        { text: "d", kind: "match" },
        { text: "er", kind: "missed" },
        { text: " Zug", kind: "match" },
      ]);
      assertAnkiDiffInvariants(wrongArticle);
    });

    it("renders extra user characters as 'wrong' in Row 1 without changing Row 2", () => {
      const extraChar = checkGermanSpelling("der Zugg", "der Zug", {
        partOfSpeech: "noun",
      });
      expect(extraChar.userSegments).toEqual([
        { text: "der Zug", kind: "match" },
        { text: "g", kind: "wrong" },
      ]);
      expect(extraChar.expectedSegments).toEqual([
        { text: "der Zug", kind: "match" },
      ]);
      assertAnkiDiffInvariants(extraChar);

      const strasse = checkGermanSpelling("die Strasse", "die Straße", {
        partOfSpeech: "noun",
      });
      expect(strasse.verdict).toBe("minor_typo");
      expect(strasse.userSegments).toEqual([
        { text: "die Stra", kind: "match" },
        { text: "ss", kind: "wrong" },
        { text: "e", kind: "match" },
      ]);
      expect(strasse.expectedSegments).toEqual([
        { text: "die Stra", kind: "match" },
        { text: "ß", kind: "missed" },
        { text: "e", kind: "match" },
      ]);
      assertAnkiDiffInvariants(strasse);
    });

    it("returns empty userSegments on blank answer (reveal) and keeps HTML-like text raw", () => {
      const revealed = checkGermanSpelling("   ", "der Bahnhof", {
        partOfSpeech: "noun",
      });
      expect(revealed.isExact).toBe(false);
      expect(revealed.recommendedRating).toBe(1);
      expect(revealed.normalizedAnswer).toBe("");
      expect(revealed.userSegments).toEqual([]);
      expect(revealed.expectedSegments).toEqual([
        { text: "der Bahnhof", kind: "missed" },
      ]);
      assertAnkiDiffInvariants(revealed);

      const xss = checkGermanSpelling("<script>&alert</script>", "der Zug", {
        partOfSpeech: "noun",
      });
      assertAnkiDiffInvariants(xss);
      expect(
        xss.userSegments
          .filter((s) => s.kind !== "missing")
          .map((s) => s.text)
          .join(""),
      ).toBe("<script>&alert</script>");
    });

    it("guards against very long strings (n * m > 40_000) without freezing", () => {
      const longUser = "a".repeat(250);
      const longTarget = "b".repeat(250);
      const result = checkGermanSpelling(longUser, longTarget, {
        partOfSpeech: "noun",
      });

      expect(result.isExact).toBe(false);
      expect(result.verdict).toBe("mismatch");
      expect(result.userSegments).toEqual([{ text: longUser, kind: "wrong" }]);
      expect(result.expectedSegments).toEqual([
        { text: longTarget, kind: "missed" },
      ]);
      assertAnkiDiffInvariants(result);

      const longWithArticle = checkGermanSpelling(
        `die ${longUser}`,
        `Die ${longTarget}`,
        { partOfSpeech: "noun" },
      );
      expect(longWithArticle.isExact).toBe(false);
      expect(longWithArticle.verdict).toBe("mismatch");
      expect(longWithArticle.userSegments).toEqual([
        { text: "die ", kind: "match" },
        { text: longUser, kind: "wrong" },
      ]);
      expect(longWithArticle.expectedSegments).toEqual([
        { text: "Die ", kind: "match" },
        { text: longTarget, kind: "missed" },
      ]);
      assertAnkiDiffInvariants(longWithArticle);
    });
  });

  describe("Partizip II mode", () => {
    it("accepts flexible separators and case-insensitivity for verbs", () => {
      const cases = [
        { user: "geben, hat gegeben", target: "geben", partizip: "hat gegeben" },
        { user: "geben,hat gegeben", target: "geben", partizip: "hat gegeben" },
        { user: "geben hat gegeben", target: "geben", partizip: "hat gegeben" },
        {
          user: "  geben ,   hat   gegeben ",
          target: "geben",
          partizip: "hat gegeben",
        },
        {
          user: "GEBEN, HAT GEGEBEN",
          target: "geben",
          partizip: "hat gegeben",
        },
        {
          user: "beginnen hat begonnen",
          target: "Beginnen",
          partizip: "hat begonnen",
        },
        {
          user: "sich freuen hat sich gefreut",
          target: "sich freuen",
          partizip: "hat sich gefreut",
        },
      ];

      for (const tc of cases) {
        const result = checkGermanSpelling(tc.user, tc.target, {
          partOfSpeech: "verb",
          partizipII: tc.partizip,
          requirePartizipII: true,
        });
        expect(result.isExact).toBe(true);
        expect(result.verdict).toBe("exact");
        expect(result.recommendedRating).toBe(3);
        expect(result.normalizedTarget).toBe(`${tc.target}, ${tc.partizip}`);
        expect(result.userSegments).toEqual([
          { text: normalizeWhitespace(tc.user), kind: "match" },
        ]);
        expect(result.expectedSegments).toEqual([
          { text: `${tc.target}, ${tc.partizip}`, kind: "match" },
        ]);
        assertAnkiDiffInvariants(result);
      }
    });

    it("produces aligned 2-row diff for missing Partizip II, auxiliary errors, and typos", () => {
      const missingPartizip = checkGermanSpelling("geben", "geben", {
        partOfSpeech: "verb",
        partizipII: "hat gegeben",
        requirePartizipII: true,
      });
      expect(missingPartizip.verdict).toBe("missing_partizip");
      expect(missingPartizip.recommendedRating).toBe(2);
      expect(missingPartizip.userSegments).toEqual([
        { text: "geben", kind: "match" },
        { text: "-".repeat(", hat gegeben".length), kind: "missing" },
      ]);
      expect(missingPartizip.expectedSegments).toEqual([
        { text: "geben", kind: "match" },
        { text: ", hat gegeben", kind: "missed" },
      ]);
      assertAnkiDiffInvariants(missingPartizip);

      const wrongAux = checkGermanSpelling("kommen, hat gekommen", "kommen", {
        partOfSpeech: "verb",
        partizipII: "ist gekommen",
        requirePartizipII: true,
      });
      expect(wrongAux.verdict).toBe("auxiliary_error");
      expect(wrongAux.recommendedRating).toBe(2);
      expect(wrongAux.userSegments).toEqual([
        { text: "kommen, ", kind: "match" },
        { text: "ha", kind: "wrong" },
        { text: "t gekommen", kind: "match" },
      ]);
      expect(wrongAux.expectedSegments).toEqual([
        { text: "kommen, ", kind: "match" },
        { text: "is", kind: "missed" },
        { text: "t gekommen", kind: "match" },
      ]);
      assertAnkiDiffInvariants(wrongAux);

      const missingAux = checkGermanSpelling("kommen, gekommen", "kommen", {
        partOfSpeech: "verb",
        partizipII: "ist gekommen",
        requirePartizipII: true,
      });
      expect(missingAux.verdict).toBe("auxiliary_error");
      expect(missingAux.userSegments).toEqual([
        { text: "kommen, ", kind: "match" },
        { text: "----", kind: "missing" },
        { text: "gekommen", kind: "match" },
      ]);
      expect(missingAux.expectedSegments).toEqual([
        { text: "kommen, ", kind: "match" },
        { text: "ist ", kind: "missed" },
        { text: "gekommen", kind: "match" },
      ]);
      assertAnkiDiffInvariants(missingAux);

      const revealed = checkGermanSpelling("", "geben", {
        partOfSpeech: "verb",
        partizipII: "hat gegeben",
        requirePartizipII: true,
      });
      expect(revealed.normalizedTarget).toBe("geben, hat gegeben");
      expect(revealed.userSegments).toEqual([]);
      expect(revealed.expectedSegments).toEqual([
        { text: "geben, hat gegeben", kind: "missed" },
      ]);
      assertAnkiDiffInvariants(revealed);

      const fallbackNoPartizip = checkGermanSpelling("beginnen", "Beginnen", {
        partOfSpeech: "verb",
        partizipII: "   ",
        requirePartizipII: true,
      });
      expect(fallbackNoPartizip.isExact).toBe(true);
      expect(fallbackNoPartizip.normalizedTarget).toBe("Beginnen");
      assertAnkiDiffInvariants(fallbackNoPartizip);
    });
  });

  describe("card metadata helpers", () => {
    it("detects grammatical gender ONLY for nouns with leading der/das/die", () => {
      expect(detectNounGender("der Zug", "noun")).toBe("der");
      expect(detectNounGender("  DER  Bahnhof ", "  NOUN ")).toBe("der");
      expect(detectNounGender("das Haus", "noun")).toBe("das");
      expect(detectNounGender("Das Treffen", "Noun")).toBe("das");
      expect(detectNounGender("die Übung", "noun")).toBe("die");
      expect(detectNounGender("DIE Straße", "noun")).toBe("die");

      // Genderless nouns or malformed prefixes
      expect(detectNounGender("Haus", "noun")).toBeNull();
      expect(detectNounGender("derzeit", "noun")).toBeNull();
      expect(detectNounGender("der   ", "noun")).toBeNull();

      // Non-nouns never get gender color even if starting with der/die/das
      expect(detectNounGender("der Bahnhof", "phrase")).toBeNull();
      expect(detectNounGender("das Beste", "other")).toBeNull();
      expect(detectNounGender("die ganze Zeit", "adverb")).toBeNull();
      expect(detectNounGender("der Zug", null)).toBeNull();
      expect(detectNounGender("der Zug", undefined)).toBeNull();
    });

    it("maps part_of_speech to German uppercase labels with safe fallback", () => {
      expect(formatPartOfSpeechDe("noun")).toBe("NOMEN");
      expect(formatPartOfSpeechDe("  Noun ")).toBe("NOMEN");
      expect(formatPartOfSpeechDe("verb")).toBe("VERB");
      expect(formatPartOfSpeechDe("adjective")).toBe("ADJEKTIV");
      expect(formatPartOfSpeechDe("adverb")).toBe("ADVERB");
      expect(formatPartOfSpeechDe("phrase")).toBe("AUSDRUCK");
      expect(formatPartOfSpeechDe("other")).toBe("SONSTIGES");
      expect(formatPartOfSpeechDe("preposition")).toBe("PREPOSITION");
      expect(formatPartOfSpeechDe("іменник")).toBe("ІМЕННИК");
      expect(formatPartOfSpeechDe(null)).toBeNull();
      expect(formatPartOfSpeechDe(undefined)).toBeNull();
      expect(formatPartOfSpeechDe("")).toBeNull();
      expect(formatPartOfSpeechDe("   ")).toBeNull();
    });

    it("normalizes CEFR levels and formats BEISPIEL eyebrow labels", () => {
      expect(normalizeCefrLevel(" a1 ")).toBe("A1");
      expect(normalizeCefrLevel("b2")).toBe("B2");
      expect(normalizeCefrLevel("   ")).toBeNull();
      expect(normalizeCefrLevel(null)).toBeNull();

      expect(formatBeispielLabel("A1")).toBe("BEISPIEL (A1)");
      expect(formatBeispielLabel(" a2 ")).toBe("BEISPIEL (A2)");
      expect(formatBeispielLabel("B1")).toBe("BEISPIEL (A2–B1)");
      expect(formatBeispielLabel("b2")).toBe("BEISPIEL (B1–B2)");
      expect(formatBeispielLabel("C1")).toBe("BEISPIEL (B2–C1)");
      expect(formatBeispielLabel("C2")).toBe("BEISPIEL (C1–C2)");
      expect(formatBeispielLabel(null)).toBe("BEISPIEL");
      expect(formatBeispielLabel("")).toBe("BEISPIEL");
      expect(formatBeispielLabel("   ")).toBe("BEISPIEL");
      expect(formatBeispielLabel("D1")).toBe("BEISPIEL");
    });

    it("parses **...** bold markdown safely including multiple spans, unclosed markers, and HTML-like strings", () => {
      expect(parseBoldMarkdown("Der **Zug** fährt ab.")).toEqual([
        { text: "Der ", bold: false },
        { text: "Zug", bold: true },
        { text: " fährt ab.", bold: false },
      ]);

      expect(
        parseBoldMarkdown("Ich **stehe** jeden Morgen früh **auf**."),
      ).toEqual([
        { text: "Ich ", bold: false },
        { text: "stehe", bold: true },
        { text: " jeden Morgen früh ", bold: false },
        { text: "auf", bold: true },
        { text: ".", bold: false },
      ]);

      expect(parseBoldMarkdown("Das ist **unclosed")).toEqual([
        { text: "Das ist **unclosed", bold: false },
      ]);

      expect(parseBoldMarkdown("Der **Zug** kommt **bald")).toEqual([
        { text: "Der ", bold: false },
        { text: "Zug", bold: true },
        { text: " kommt **bald", bold: false },
      ]);

      expect(parseBoldMarkdown("Leer **** hier")).toEqual([
        { text: "Leer **** hier", bold: false },
      ]);

      expect(
        parseBoldMarkdown("<script>x</script> **<img src=x> & y**"),
      ).toEqual([
        { text: "<script>x</script> ", bold: false },
        { text: "<img src=x> & y", bold: true },
      ]);

      expect(parseBoldMarkdown("")).toEqual([]);
    });
  });
});
