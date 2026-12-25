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

  for (const segment of result.userSegments) {
    expect(segment.text.length).toBeGreaterThan(0);
    if (segment.kind === "missing") {
      expect(segment.text).toMatch(/^-+$/);
    }
  }

  for (const segment of result.expectedSegments) {
    expect(segment.text.length).toBeGreaterThan(0);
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
      expect(upperArticleNoun.isExact).toBe(false);
      expect(upperArticleNoun.verdict).toBe("minor_typo");
      expect(upperArticleNoun.userSegments).toEqual([
        { text: "DER", kind: "wrong" },
        { text: " Zug", kind: "match" },
      ]);
      expect(upperArticleNoun.expectedSegments).toEqual([
        { text: "der", kind: "missed" },
        { text: " Zug", kind: "match" },
      ]);
      assertAnkiDiffInvariants(upperArticleNoun);

      const bareNounLower = checkGermanSpelling("haus", "Haus", {
        partOfSpeech: "noun",
      });
      expect(bareNounLower.isExact).toBe(false);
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

    it("handles NFD-encoded umlauts identically to NFC", () => {
      const result = checkGermanSpelling("die U\u0308bung", "die Übung", {
        partOfSpeech: "noun",
      });

      expect(result.isExact).toBe(true);
      expect(result.verdict).toBe("exact");
      expect(result.userSegments).toEqual([
        { text: "die Übung", kind: "match" },
      ]);
      assertAnkiDiffInvariants(result);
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
