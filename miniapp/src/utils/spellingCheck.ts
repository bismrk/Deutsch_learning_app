import type { CardRating } from "../api/types";

export type NounGender = "der" | "das" | "die";

export type SpellingVerdict =
  | "exact"
  | "minor_typo"
  | "article_error"
  | "auxiliary_error"
  | "missing_partizip"
  | "mismatch";

export interface SpellingCheckOptions {
  partOfSpeech?: string | null;
  partizipII?: string | null;
  requirePartizipII?: boolean;
}

export type AnkiUserSegmentKind = "match" | "missing" | "wrong";
export type AnkiExpectedSegmentKind = "match" | "missed";

export interface AnkiUserSegment {
  text: string;
  kind: AnkiUserSegmentKind;
}

export interface AnkiExpectedSegment {
  text: string;
  kind: AnkiExpectedSegmentKind;
}

export interface SpellingCheckResult {
  isExact: boolean;
  verdict: SpellingVerdict;
  recommendedRating: CardRating;
  normalizedAnswer: string;
  normalizedTarget: string;
  userSegments: AnkiUserSegment[];
  expectedSegments: AnkiExpectedSegment[];
}

export interface BoldTextToken {
  text: string;
  bold: boolean;
}

const ARTICLE_PREFIX_RE = /^(der|die|das)\s+(.+)$/i;
const DEFINITE_ARTICLE_AT_BOUNDARY_RE =
  /(^|, )([dD][eE][rR]|[dD][iI][eE]|[dD][aA][sS])(?= )/g;
const NOUN_GENDER_RE = /^(der|das|die)\s+\S/i;
const AUX_PREFIX_RE = /^(hat|ist)\s+(.+)$/i;

const MAX_DP_CELLS = 40_000;

const UMLAUT_TO_BASE: Record<string, string> = {
  ä: "a",
  ö: "o",
  ü: "u",
};

const UMLAUT_TO_DIGRAPH: Record<string, string> = {
  ä: "ae",
  ö: "oe",
  ü: "ue",
};

const POS_LABELS_DE: Record<string, string> = {
  noun: "NOMEN",
  verb: "VERB",
  adjective: "ADJEKTIV",
  adverb: "ADVERB",
  phrase: "AUSDRUCK",
  other: "SONSTIGES",
};

const BEISPIEL_LABELS_BY_CEFR: Record<string, string> = {
  A1: "BEISPIEL (A1)",
  A2: "BEISPIEL (A2)",
  B1: "BEISPIEL (A2\u2013B1)",
  B2: "BEISPIEL (B1\u2013B2)",
  C1: "BEISPIEL (B2\u2013C1)",
  C2: "BEISPIEL (C1\u2013C2)",
};

export function normalizeWhitespace(value: string): string {
  return value.normalize("NFC").trim().replace(/\s+/g, " ");
}

export function detectNounGender(
  wordDe: string,
  partOfSpeech?: string | null,
): NounGender | null {
  const normalizedPos =
    typeof partOfSpeech === "string" ? partOfSpeech.trim().toLowerCase() : "";
  if (normalizedPos !== "noun") {
    return null;
  }
  const match = NOUN_GENDER_RE.exec(wordDe.trim());
  if (!match) {
    return null;
  }
  return match[1]!.toLowerCase() as NounGender;
}

export function formatPartOfSpeechDe(
  partOfSpeech?: string | null,
): string | null {
  if (typeof partOfSpeech !== "string") {
    return null;
  }
  const trimmed = partOfSpeech.trim();
  if (trimmed.length === 0) {
    return null;
  }
  return POS_LABELS_DE[trimmed.toLowerCase()] ?? trimmed.toUpperCase();
}

export function normalizeCefrLevel(cefrLevel?: string | null): string | null {
  if (typeof cefrLevel !== "string") {
    return null;
  }
  const trimmed = cefrLevel.trim();
  return trimmed.length > 0 ? trimmed.toUpperCase() : null;
}

export function formatBeispielLabel(cefrLevel?: string | null): string {
  const normalized = normalizeCefrLevel(cefrLevel);
  if (!normalized) {
    return "BEISPIEL";
  }
  return BEISPIEL_LABELS_BY_CEFR[normalized] ?? "BEISPIEL";
}

export function parseBoldMarkdown(text: string): BoldTextToken[] {
  if (!text) {
    return [];
  }

  const tokens: BoldTextToken[] = [];
  const pushToken = (chunk: string, bold: boolean) => {
    if (chunk.length === 0) {
      return;
    }
    const previous = tokens[tokens.length - 1];
    if (previous && previous.bold === bold) {
      previous.text += chunk;
    } else {
      tokens.push({ text: chunk, bold });
    }
  };

  let cursor = 0;
  while (cursor < text.length) {
    const openIdx = text.indexOf("**", cursor);
    if (openIdx === -1) {
      pushToken(text.slice(cursor), false);
      break;
    }

    const closeIdx = text.indexOf("**", openIdx + 2);
    if (closeIdx === -1) {
      pushToken(text.slice(cursor), false);
      break;
    }

    if (closeIdx === openIdx + 2) {
      pushToken(text.slice(cursor, openIdx + 2), false);
      cursor = openIdx + 2;
      continue;
    }

    if (openIdx > cursor) {
      pushToken(text.slice(cursor, openIdx), false);
    }
    pushToken(text.slice(openIdx + 2, closeIdx), true);
    cursor = closeIdx + 2;
  }

  return tokens;
}

function normalizeNounArticlesForComparison(value: string): string {
  return value.replace(
    DEFINITE_ARTICLE_AT_BOUNDARY_RE,
    (_, boundary: string, article: string) =>
      `${boundary}${article.toLowerCase()}`,
  );
}

function charsEqual(a: string, b: string, caseSensitive: boolean): boolean {
  return caseSensitive ? a === b : a.toLowerCase() === b.toLowerCase();
}

function stringsEqual(a: string, b: string, caseSensitive: boolean): boolean {
  return caseSensitive ? a === b : a.toLowerCase() === b.toLowerCase();
}

function mergeSegments<K extends string>(
  segments: Array<{ text: string; kind: K }>,
): Array<{ text: string; kind: K }> {
  const merged: Array<{ text: string; kind: K }> = [];
  for (const segment of segments) {
    if (segment.text.length === 0) {
      continue;
    }
    const previous = merged[merged.length - 1];
    if (previous && previous.kind === segment.kind) {
      previous.text += segment.text;
    } else {
      merged.push({ text: segment.text, kind: segment.kind });
    }
  }
  return merged;
}

function buildAnkiDiff(
  user: string,
  target: string,
  caseSensitive: boolean,
  compareUser = user,
  compareTarget = target,
): {
  userSegments: AnkiUserSegment[];
  expectedSegments: AnkiExpectedSegment[];
} {
  const u = Array.from(user);
  const t = Array.from(target);
  const uCmp = Array.from(compareUser);
  const tCmp = Array.from(compareTarget);
  const n = u.length;
  const m = t.length;

  if (n === 0 && m === 0) {
    return { userSegments: [], expectedSegments: [] };
  }
  if (n === 0) {
    return {
      userSegments: [{ text: "-".repeat(m), kind: "missing" }],
      expectedSegments: [{ text: target, kind: "missed" }],
    };
  }
  if (m === 0) {
    return {
      userSegments: [{ text: user, kind: "wrong" }],
      expectedSegments: [],
    };
  }

  let prefixLen = 0;
  while (
    prefixLen < n &&
    prefixLen < m &&
    charsEqual(uCmp[prefixLen]!, tCmp[prefixLen]!, caseSensitive)
  ) {
    prefixLen += 1;
  }

  if (prefixLen === n && prefixLen === m) {
    return {
      userSegments: [{ text: user, kind: "match" }],
      expectedSegments: [{ text: target, kind: "match" }],
    };
  }

  let suffixLen = 0;
  while (
    suffixLen < n - prefixLen &&
    suffixLen < m - prefixLen &&
    charsEqual(
      uCmp[n - 1 - suffixLen]!,
      tCmp[m - 1 - suffixLen]!,
      caseSensitive,
    )
  ) {
    suffixLen += 1;
  }

  const userSegments: AnkiUserSegment[] = [];
  const expectedSegments: AnkiExpectedSegment[] = [];

  if (prefixLen > 0) {
    userSegments.push({ text: u.slice(0, prefixLen).join(""), kind: "match" });
    expectedSegments.push({
      text: t.slice(0, prefixLen).join(""),
      kind: "match",
    });
  }

  const uMid = u.slice(prefixLen, n - suffixLen);
  const tMid = t.slice(prefixLen, m - suffixLen);
  const uMidCmp = uCmp.slice(prefixLen, n - suffixLen);
  const tMidCmp = tCmp.slice(prefixLen, m - suffixLen);
  const nu = uMid.length;
  const mt = tMid.length;

  if (nu === 0 && mt > 0) {
    userSegments.push({ text: "-".repeat(mt), kind: "missing" });
    expectedSegments.push({ text: tMid.join(""), kind: "missed" });
  } else if (mt === 0 && nu > 0) {
    userSegments.push({ text: uMid.join(""), kind: "wrong" });
  } else if (nu * mt > MAX_DP_CELLS) {
    userSegments.push({ text: uMid.join(""), kind: "wrong" });
    expectedSegments.push({ text: tMid.join(""), kind: "missed" });
  } else if (nu > 0 && mt > 0) {
    const dp: Int32Array[] = Array.from(
      { length: nu + 1 },
      () => new Int32Array(mt + 1),
    );

    for (let j = 0; j <= mt; j += 1) {
      dp[nu]![j] = mt - j;
    }
    for (let i = 0; i <= nu; i += 1) {
      dp[i]![mt] = nu - i;
    }

    for (let i = nu - 1; i >= 0; i -= 1) {
      const row = dp[i]!;
      const nextRow = dp[i + 1]!;
      const uCmpChar = uMidCmp[i]!;
      for (let j = mt - 1; j >= 0; j -= 1) {
        if (charsEqual(uCmpChar, tMidCmp[j]!, caseSensitive)) {
          row[j] = nextRow[j + 1]!;
        } else {
          const sub = nextRow[j + 1]!;
          const ins = nextRow[j]!;
          const del = row[j + 1]!;
          row[j] = 1 + Math.min(sub, ins, del);
        }
      }
    }

    let i = 0;
    let j = 0;
    while (i < nu && j < mt) {
      const uChar = uMid[i]!;
      const tChar = tMid[j]!;
      const uCmpChar = uMidCmp[i]!;
      const tCmpChar = tMidCmp[j]!;
      const cur = dp[i]![j]!;

      if (
        charsEqual(uCmpChar, tCmpChar, caseSensitive) &&
        cur === dp[i + 1]![j + 1]!
      ) {
        userSegments.push({ text: uChar, kind: "match" });
        expectedSegments.push({ text: tChar, kind: "match" });
        i += 1;
        j += 1;
      } else if (cur === 1 + dp[i + 1]![j + 1]!) {
        userSegments.push({ text: uChar, kind: "wrong" });
        expectedSegments.push({ text: tChar, kind: "missed" });
        i += 1;
        j += 1;
      } else if (cur === 1 + dp[i + 1]![j]!) {
        userSegments.push({ text: uChar, kind: "wrong" });
        i += 1;
      } else {
        userSegments.push({ text: "-", kind: "missing" });
        expectedSegments.push({ text: tChar, kind: "missed" });
        j += 1;
      }
    }

    while (i < nu) {
      userSegments.push({ text: uMid[i]!, kind: "wrong" });
      i += 1;
    }

    while (j < mt) {
      userSegments.push({ text: "-", kind: "missing" });
      expectedSegments.push({ text: tMid[j]!, kind: "missed" });
      j += 1;
    }
  }

  if (suffixLen > 0) {
    userSegments.push({
      text: u.slice(n - suffixLen).join(""),
      kind: "match",
    });
    expectedSegments.push({
      text: t.slice(m - suffixLen).join(""),
      kind: "match",
    });
  }

  return {
    userSegments: mergeSegments(userSegments),
    expectedSegments: mergeSegments(expectedSegments),
  };
}

function isMinorOrthographyMatch(
  user: string,
  target: string,
  caseSensitive: boolean,
): boolean {
  const u = Array.from(user);
  const t = Array.from(target);
  const n = u.length;
  const m = t.length;

  if (n * m > MAX_DP_CELLS) {
    return false;
  }

  const dp: boolean[][] = Array.from({ length: n + 1 }, () =>
    Array.from({ length: m + 1 }, () => false),
  );
  dp[0]![0] = true;

  for (let i = 0; i <= n; i += 1) {
    for (let j = 0; j <= m; j += 1) {
      if (!dp[i]![j]) {
        continue;
      }

      if (i < n && j < m) {
        const uChar = u[i]!;
        const tChar = t[j]!;
        const uLow = uChar.toLowerCase();
        const tLow = tChar.toLowerCase();

        if (
          charsEqual(uChar, tChar, caseSensitive) ||
          uLow === tLow ||
          UMLAUT_TO_BASE[tLow] === uLow ||
          UMLAUT_TO_BASE[uLow] === tLow
        ) {
          dp[i + 1]![j + 1] = true;
        }
      }

      if (i + 1 < n && j < m) {
        const uPairLow = `${u[i]!}${u[i + 1]!}`.toLowerCase();
        const tChar = t[j]!;
        const tLow = tChar.toLowerCase();

        if (
          UMLAUT_TO_DIGRAPH[tLow] === uPairLow ||
          ((tChar === "ß" || tChar === "ẞ") && uPairLow === "ss")
        ) {
          dp[i + 2]![j + 1] = true;
        }
      }

      if (i < n && j + 1 < m) {
        const uChar = u[i]!;
        const uLow = uChar.toLowerCase();
        const tPairLow = `${t[j]!}${t[j + 1]!}`.toLowerCase();

        if (
          UMLAUT_TO_DIGRAPH[uLow] === tPairLow ||
          ((uChar === "ß" || uChar === "ẞ") && tPairLow === "ss")
        ) {
          dp[i + 1]![j + 2] = true;
        }
      }
    }
  }

  return dp[n]![m] === true;
}

interface SplitUserVerbAnswer {
  infinitive: string;
  separator: string;
  partizip: string;
  hasComma: boolean;
}

function splitUserVerbAnswer(
  normalizedAnswer: string,
  normalizedInfinitive: string,
): SplitUserVerbAnswer {
  const commaIndex = normalizedAnswer.indexOf(",");
  if (commaIndex !== -1) {
    const leftRaw = normalizedAnswer.slice(0, commaIndex);
    const rightRaw = normalizedAnswer.slice(commaIndex + 1);
    const infinitive = leftRaw.trimEnd();
    const trailingLeftSpaces = leftRaw.slice(infinitive.length);
    const partizip = rightRaw.trimStart();
    const leadingRightSpaces = rightRaw.slice(
      0,
      rightRaw.length - partizip.length,
    );
    return {
      infinitive,
      separator: `${trailingLeftSpaces},${leadingRightSpaces}`,
      partizip,
      hasComma: true,
    };
  }

  const targetInfWords = normalizedInfinitive.split(" ").length;
  const userTokens = normalizedAnswer.split(" ");
  if (userTokens.length <= targetInfWords) {
    return {
      infinitive: normalizedAnswer,
      separator: "",
      partizip: "",
      hasComma: false,
    };
  }

  return {
    infinitive: userTokens.slice(0, targetInfWords).join(" "),
    separator: " ",
    partizip: userTokens.slice(targetInfWords).join(" "),
    hasComma: false,
  };
}

function checkVerbWithPartizipII(
  normalizedAnswer: string,
  normalizedInfinitive: string,
  normalizedPartizip: string,
  caseSensitive: boolean,
): SpellingCheckResult {
  const fullTarget = `${normalizedInfinitive}, ${normalizedPartizip}`;
  const split = splitUserVerbAnswer(normalizedAnswer, normalizedInfinitive);

  const infExact =
    split.infinitive.length > 0 &&
    stringsEqual(split.infinitive, normalizedInfinitive, caseSensitive);
  const infMinor =
    !infExact &&
    split.infinitive.length > 0 &&
    isMinorOrthographyMatch(
      split.infinitive,
      normalizedInfinitive,
      caseSensitive,
    );
  const infRecognized = infExact || infMinor;

  if (split.partizip.length === 0) {
    const diff = buildAnkiDiff(normalizedAnswer, fullTarget, caseSensitive);
    if (infRecognized) {
      return {
        isExact: false,
        verdict: "missing_partizip",
        recommendedRating: 2,
        normalizedAnswer,
        normalizedTarget: fullTarget,
        ...diff,
      };
    }

    return {
      isExact: false,
      verdict: "mismatch",
      recommendedRating: 1,
      normalizedAnswer,
      normalizedTarget: fullTarget,
      ...diff,
    };
  }

  const usePartwiseDiff = split.hasComma || infRecognized;
  const diff = usePartwiseDiff
    ? (() => {
        const infDiff = buildAnkiDiff(
          split.infinitive,
          normalizedInfinitive,
          caseSensitive,
        );
        const partizipDiff = buildAnkiDiff(
          split.partizip,
          normalizedPartizip,
          caseSensitive,
        );
        return {
          userSegments: mergeSegments<AnkiUserSegmentKind>([
            ...infDiff.userSegments,
            ...(split.separator
              ? [{ text: split.separator, kind: "match" as const }]
              : []),
            ...partizipDiff.userSegments,
          ]),
          expectedSegments: mergeSegments<AnkiExpectedSegmentKind>([
            ...infDiff.expectedSegments,
            { text: ", ", kind: "match" as const },
            ...partizipDiff.expectedSegments,
          ]),
        };
      })()
    : buildAnkiDiff(normalizedAnswer, fullTarget, caseSensitive);

  if (!infRecognized) {
    return {
      isExact: false,
      verdict: "mismatch",
      recommendedRating: 1,
      normalizedAnswer,
      normalizedTarget: fullTarget,
      ...diff,
    };
  }

  const partizipExact = stringsEqual(
    split.partizip,
    normalizedPartizip,
    caseSensitive,
  );
  if (infExact && partizipExact) {
    return {
      isExact: true,
      verdict: "exact",
      recommendedRating: 3,
      normalizedAnswer,
      normalizedTarget: fullTarget,
      userSegments: [{ text: normalizedAnswer, kind: "match" }],
      expectedSegments: [{ text: fullTarget, kind: "match" }],
    };
  }

  const partizipMinor =
    !partizipExact &&
    isMinorOrthographyMatch(split.partizip, normalizedPartizip, caseSensitive);
  if (partizipExact || partizipMinor) {
    return {
      isExact: false,
      verdict: "minor_typo",
      recommendedRating: 2,
      normalizedAnswer,
      normalizedTarget: fullTarget,
      ...diff,
    };
  }

  const targetAuxMatch = AUX_PREFIX_RE.exec(normalizedPartizip);
  if (targetAuxMatch) {
    const targetAux = targetAuxMatch[1]!;
    const targetParticiple = targetAuxMatch[2]!;
    const userAuxMatch = AUX_PREFIX_RE.exec(split.partizip);

    if (userAuxMatch) {
      const userAux = userAuxMatch[1]!;
      const userParticiple = userAuxMatch[2]!;
      if (
        userAux.toLowerCase() !== targetAux.toLowerCase() &&
        (stringsEqual(userParticiple, targetParticiple, caseSensitive) ||
          isMinorOrthographyMatch(
            userParticiple,
            targetParticiple,
            caseSensitive,
          ))
      ) {
        return {
          isExact: false,
          verdict: "auxiliary_error",
          recommendedRating: 2,
          normalizedAnswer,
          normalizedTarget: fullTarget,
          ...diff,
        };
      }
    } else if (
      stringsEqual(split.partizip, targetParticiple, caseSensitive) ||
      isMinorOrthographyMatch(split.partizip, targetParticiple, caseSensitive)
    ) {
      return {
        isExact: false,
        verdict: "auxiliary_error",
        recommendedRating: 2,
        normalizedAnswer,
        normalizedTarget: fullTarget,
        ...diff,
      };
    }
  }

  return {
    isExact: false,
    verdict: "mismatch",
    recommendedRating: 1,
    normalizedAnswer,
    normalizedTarget: fullTarget,
    ...diff,
  };
}

export function checkGermanSpelling(
  userAnswer: string,
  targetWord: string,
  options?: SpellingCheckOptions,
): SpellingCheckResult {
  const normalizedAnswer = normalizeWhitespace(userAnswer);
  const normalizedTarget = normalizeWhitespace(targetWord);
  const normalizedPartizip =
    typeof options?.partizipII === "string"
      ? normalizeWhitespace(options.partizipII)
      : "";
  const hasPartizip = normalizedPartizip.length > 0;
  const requirePartizip = options?.requirePartizipII === true && hasPartizip;

  const normalizedPos =
    typeof options?.partOfSpeech === "string"
      ? options.partOfSpeech.trim().toLowerCase()
      : "";
  const caseSensitive = normalizedPos === "noun";

  const displayTarget = requirePartizip
    ? `${normalizedTarget}, ${normalizedPartizip}`
    : normalizedTarget;

  if (normalizedAnswer.length === 0) {
    return {
      isExact: false,
      verdict: "mismatch",
      recommendedRating: 1,
      normalizedAnswer,
      normalizedTarget: displayTarget,
      userSegments: [],
      expectedSegments: displayTarget
        ? [{ text: displayTarget, kind: "missed" }]
        : [],
    };
  }

  if (requirePartizip) {
    return checkVerbWithPartizipII(
      normalizedAnswer,
      normalizedTarget,
      normalizedPartizip,
      caseSensitive,
    );
  }

  const compareAnswer = caseSensitive
    ? normalizeNounArticlesForComparison(normalizedAnswer)
    : normalizedAnswer;
  const compareTarget = caseSensitive
    ? normalizeNounArticlesForComparison(normalizedTarget)
    : normalizedTarget;

  if (stringsEqual(compareAnswer, compareTarget, caseSensitive)) {
    return {
      isExact: true,
      verdict: "exact",
      recommendedRating: 3,
      normalizedAnswer,
      normalizedTarget,
      userSegments: [{ text: normalizedAnswer, kind: "match" }],
      expectedSegments: [{ text: normalizedTarget, kind: "match" }],
    };
  }

  const diff = buildAnkiDiff(
    normalizedAnswer,
    normalizedTarget,
    caseSensitive,
    compareAnswer,
    compareTarget,
  );

  if (isMinorOrthographyMatch(compareAnswer, compareTarget, caseSensitive)) {
    return {
      isExact: false,
      verdict: "minor_typo",
      recommendedRating: 2,
      normalizedAnswer,
      normalizedTarget,
      ...diff,
    };
  }

  const targetArticleMatch = ARTICLE_PREFIX_RE.exec(compareTarget);
  if (targetArticleMatch) {
    const targetArticle = targetArticleMatch[1]!;
    const targetRest = targetArticleMatch[2]!;
    const userArticleMatch = ARTICLE_PREFIX_RE.exec(compareAnswer);

    if (userArticleMatch) {
      const userArticle = userArticleMatch[1]!;
      const userRest = userArticleMatch[2]!;
      if (
        userArticle.toLowerCase() !== targetArticle.toLowerCase() &&
        (stringsEqual(userRest, targetRest, caseSensitive) ||
          isMinorOrthographyMatch(userRest, targetRest, caseSensitive))
      ) {
        return {
          isExact: false,
          verdict: "article_error",
          recommendedRating: 2,
          normalizedAnswer,
          normalizedTarget,
          ...diff,
        };
      }
    } else if (
      stringsEqual(compareAnswer, targetRest, caseSensitive) ||
      isMinorOrthographyMatch(compareAnswer, targetRest, caseSensitive)
    ) {
      return {
        isExact: false,
        verdict: "article_error",
        recommendedRating: 2,
        normalizedAnswer,
        normalizedTarget,
        ...diff,
      };
    }
  }

  return {
    isExact: false,
    verdict: "mismatch",
    recommendedRating: 1,
    normalizedAnswer,
    normalizedTarget,
    ...diff,
  };
}
