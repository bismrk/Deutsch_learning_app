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

  describe("verb infinitive case tolerance and Partizip II mode", () => {
    it("accepts lowercase verb infinitive when DB stores capitalized word_de (via partOfSpeech or partizipII)", () => {
      const viaPos = checkGermanSpelling("beginnen", "Beginnen", {
        partOfSpeech: "  VERB  ",
        requirePartizipII: false,
      });
      expect(viaPos.verdict).toBe("exact");
      expect(viaPos.recommendedRating).toBe(3);
      expect(viaPos.userSegments).toEqual([{ text: "beginnen", kind: "equal" }]);
      assertDiffInvariants(viaPos);

      const viaPartizip = checkGermanSpelling("beginnen", "Beginnen", {
        partOfSpeech: null,
        partizipII: "hat begonnen",
        requirePartizipII: false,
      });
      expect(viaPartizip.verdict).toBe("exact");
      expect(viaPartizip.recommendedRating).toBe(3);
      assertDiffInvariants(viaPartizip);

      const reflexive = checkGermanSpelling("sich freuen", "Sich freuen", {
        partOfSpeech: "verb",
      });
      expect(reflexive.verdict).toBe("exact");
      expect(reflexive.recommendedRating).toBe(3);
      assertDiffInvariants(reflexive);

      const umlautVerb = checkGermanSpelling("öffnen", "Öffnen", {
        partOfSpeech: "verb",
      });
      expect(umlautVerb.verdict).toBe("exact");
      expect(umlautVerb.recommendedRating).toBe(3);
      assertDiffInvariants(umlautVerb);
    });

    it("still flags non-canonical verb casing or umlaut errors cleanly", () => {
      const umlautOnly = checkGermanSpelling("oeffnen", "Öffnen", {
        partOfSpeech: "verb",
      });
      expect(umlautOnly.verdict).toBe("minor_typo");
      expect(umlautOnly.recommendedRating).toBe(2);
      expect(umlautOnly.explanation).toMatch(/умляут/i);
      expect(umlautOnly.explanation).not.toMatch(/регістр/i);
      assertDiffInvariants(umlautOnly);

      const unexpectedUpper = checkGermanSpelling("Beginnen", "beginnen", {
        partOfSpeech: "verb",
      });
      expect(unexpectedUpper.verdict).toBe("minor_typo");
      expect(unexpectedUpper.recommendedRating).toBe(2);
      expect(unexpectedUpper.explanation).toMatch(/регістр/i);
      assertDiffInvariants(unexpectedUpper);
    });

    it("keeps strict capitalization and article rules for nouns and words with articles", () => {
      const lowerNounWithArticle = checkGermanSpelling("der zug", "der Zug", {
        partOfSpeech: "noun",
        partizipII: null,
        requirePartizipII: true,
      });
      expect(lowerNounWithArticle.verdict).toBe("minor_typo");
      expect(lowerNounWithArticle.recommendedRating).toBe(2);
      assertDiffInvariants(lowerNounWithArticle);

      const wrongArticle = checkGermanSpelling("die Zug", "der Zug", {
        partOfSpeech: "noun",
        partizipII: null,
        requirePartizipII: true,
      });
      expect(wrongArticle.verdict).toBe("article_error");
      expect(wrongArticle.recommendedRating).toBe(2);
      assertDiffInvariants(wrongArticle);

      const missingArticle = checkGermanSpelling("Zug", "der Zug", {
        partOfSpeech: "noun",
        partizipII: null,
        requirePartizipII: true,
      });
      expect(missingArticle.verdict).toBe("article_error");
      expect(missingArticle.recommendedRating).toBe(2);
      assertDiffInvariants(missingArticle);

      const bareNounLower = checkGermanSpelling("haus", "Haus", {
        partOfSpeech: "noun",
      });
      expect(bareNounLower.verdict).toBe("minor_typo");
      expect(bareNounLower.recommendedRating).toBe(2);
      assertDiffInvariants(bareNounLower);
    });

    it("accepts flexible single-field Partizip II formats (with comma, without space, without comma, reflexive)", () => {
      const cases: Array<{
        user: string;
        target: string;
        partizip: string;
      }> = [
        { user: "geben, hat gegeben", target: "geben", partizip: "hat gegeben" },
        { user: "geben,hat gegeben", target: "geben", partizip: "hat gegeben" },
        { user: "geben hat gegeben", target: "geben", partizip: "hat gegeben" },
        {
          user: "  geben ,   hat   gegeben ",
          target: "geben",
          partizip: "hat gegeben",
        },
        {
          user: "beginnen, hat begonnen",
          target: "Beginnen",
          partizip: "hat begonnen",
        },
        {
          user: "beginnen hat begonnen",
          target: "Beginnen",
          partizip: "hat begonnen",
        },
        {
          user: "Beginnen, hat begonnen",
          target: "Beginnen",
          partizip: "hat begonnen",
        },
        {
          user: "sich freuen, hat sich gefreut",
          target: "sich freuen",
          partizip: "hat sich gefreut",
        },
        {
          user: "sich freuen,hat sich gefreut",
          target: "sich freuen",
          partizip: "hat sich gefreut",
        },
        {
          user: "sich freuen hat sich gefreut",
          target: "sich freuen",
          partizip: "hat sich gefreut",
        },
      ];

      for (const testCase of cases) {
        const result = checkGermanSpelling(testCase.user, testCase.target, {
          partOfSpeech: "verb",
          partizipII: testCase.partizip,
          requirePartizipII: true,
        });
        expect(result.verdict).toBe("exact");
        expect(result.recommendedRating).toBe(3);
        expect(result.normalizedTarget).toBe(
          `${testCase.target}, ${testCase.partizip}`,
        );
        assertDiffInvariants(result);
      }
    });

    it("classifies minor orthography issues (umlaut/ß/case) in infinitive or Partizip II as minor_typo", () => {
      const eszettResult = checkGermanSpelling(
        "geniessen, hat genossen",
        "genießen",
        {
          partOfSpeech: "verb",
          partizipII: "hat genossen",
          requirePartizipII: true,
        },
      );
      expect(eszettResult.verdict).toBe("minor_typo");
      expect(eszettResult.recommendedRating).toBe(2);
      expect(eszettResult.explanation).toContain("ß");
      assertDiffInvariants(eszettResult);

      const umlautPartizip = checkGermanSpelling(
        "öffnen hat geoeffnet",
        "öffnen",
        {
          partOfSpeech: "verb",
          partizipII: "hat geöffnet",
          requirePartizipII: true,
        },
      );
      expect(umlautPartizip.verdict).toBe("minor_typo");
      expect(umlautPartizip.recommendedRating).toBe(2);
      expect(umlautPartizip.explanation).toMatch(/умляут/i);
      assertDiffInvariants(umlautPartizip);

      const casePartizip = checkGermanSpelling(
        "geben, Hat gegeben",
        "geben",
        {
          partOfSpeech: "verb",
          partizipII: "hat gegeben",
          requirePartizipII: true,
        },
      );
      expect(casePartizip.verdict).toBe("minor_typo");
      expect(casePartizip.recommendedRating).toBe(2);
      expect(casePartizip.explanation).toMatch(/регістр/i);
      assertDiffInvariants(casePartizip);
    });

    it("classifies wrong auxiliary (hat vs ist) as auxiliary_error recommending Hard (2)", () => {
      const wrongHat = checkGermanSpelling("kommen, hat gekommen", "kommen", {
        partOfSpeech: "verb",
        partizipII: "ist gekommen",
        requirePartizipII: true,
      });
      expect(wrongHat.verdict).toBe("auxiliary_error");
      expect(wrongHat.recommendedRating).toBe(2);
      expect(wrongHat.explanation).toContain("ist");
      assertDiffInvariants(wrongHat);

      const wrongIstNoComma = checkGermanSpelling(
        "sich freuen ist sich gefreut",
        "sich freuen",
        {
          partOfSpeech: "verb",
          partizipII: "hat sich gefreut",
          requirePartizipII: true,
        },
      );
      expect(wrongIstNoComma.verdict).toBe("auxiliary_error");
      expect(wrongIstNoComma.recommendedRating).toBe(2);
      expect(wrongIstNoComma.explanation).toContain("hat");
      assertDiffInvariants(wrongIstNoComma);

      const missingAux = checkGermanSpelling("kommen, gekommen", "kommen", {
        partOfSpeech: "verb",
        partizipII: "ist gekommen",
        requirePartizipII: true,
      });
      expect(missingAux.verdict).toBe("auxiliary_error");
      expect(missingAux.recommendedRating).toBe(2);
      expect(missingAux.explanation).toContain("ist");
      assertDiffInvariants(missingAux);
    });

    it("classifies infinitive-only answer in Partizip II mode as missing_partizip recommending Hard (2) with missing diff", () => {
      const onlyInf = checkGermanSpelling("geben", "geben", {
        partOfSpeech: "verb",
        partizipII: "hat gegeben",
        requirePartizipII: true,
      });
      expect(onlyInf.verdict).toBe("missing_partizip");
      expect(onlyInf.recommendedRating).toBe(2);
      expect(onlyInf.explanation).toContain("hat gegeben");
      expect(
        onlyInf.segments.some(
          (segment) =>
            segment.kind === "missing" && segment.text.includes("hat gegeben"),
        ),
      ).toBe(true);
      assertDiffInvariants(onlyInf);

      const lowerDbCap = checkGermanSpelling("beginnen", "Beginnen", {
        partOfSpeech: "verb",
        partizipII: "hat begonnen",
        requirePartizipII: true,
      });
      expect(lowerDbCap.verdict).toBe("missing_partizip");
      expect(lowerDbCap.recommendedRating).toBe(2);
      assertDiffInvariants(lowerDbCap);

      const trailingComma = checkGermanSpelling("geben,", "geben", {
        partOfSpeech: "verb",
        partizipII: "hat gegeben",
        requirePartizipII: true,
      });
      expect(trailingComma.verdict).toBe("missing_partizip");
      expect(trailingComma.recommendedRating).toBe(2);
      assertDiffInvariants(trailingComma);
    });

    it("classifies substantive errors in infinitive or Partizip II as mismatch recommending Again (1)", () => {
      const wrongParticiple = checkGermanSpelling(
        "geben, hat gegebt",
        "geben",
        {
          partOfSpeech: "verb",
          partizipII: "hat gegeben",
          requirePartizipII: true,
        },
      );
      expect(wrongParticiple.verdict).toBe("mismatch");
      expect(wrongParticiple.recommendedRating).toBe(1);
      assertDiffInvariants(wrongParticiple);

      const wrongInfinitive = checkGermanSpelling(
        "fahren, hat gegeben",
        "geben",
        {
          partOfSpeech: "verb",
          partizipII: "hat gegeben",
          requirePartizipII: true,
        },
      );
      expect(wrongInfinitive.verdict).toBe("mismatch");
      expect(wrongInfinitive.recommendedRating).toBe(1);
      assertDiffInvariants(wrongInfinitive);
    });

    it("shows full target '<word_de>, <partizip_ii>' on empty answer (reveal) in Partizip II mode", () => {
      const result = checkGermanSpelling("", "geben", {
        partOfSpeech: "verb",
        partizipII: "hat gegeben",
        requirePartizipII: true,
      });

      expect(result.verdict).toBe("mismatch");
      expect(result.recommendedRating).toBe(1);
      expect(result.normalizedTarget).toBe("geben, hat gegeben");
      expect(result.segments).toEqual([
        { text: "geben, hat gegeben", kind: "missing" },
      ]);
      assertDiffInvariants(result);
    });

    it("falls back to single-word mode when requirePartizipII is true but partizipII is empty or null", () => {
      const result = checkGermanSpelling("beginnen", "Beginnen", {
        partOfSpeech: "verb",
        partizipII: "   ",
        requirePartizipII: true,
      });

      expect(result.verdict).toBe("exact");
      expect(result.recommendedRating).toBe(3);
      expect(result.normalizedTarget).toBe("Beginnen");
      assertDiffInvariants(result);
    });
  });
});
