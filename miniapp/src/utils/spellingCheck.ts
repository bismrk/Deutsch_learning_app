import type { CardRating } from "../api/types";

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

export type DiffSegmentKind =
  | "equal"
  | "minor"
  | "missing"
  | "extra"
  | "mismatch";

export interface DiffSegment {
  text: string;
  kind: DiffSegmentKind;
}

export interface SpellingCheckResult {
  verdict: SpellingVerdict;
  recommendedRating: CardRating;
  badgeLabel: string;
  explanation: string;
  normalizedAnswer: string;
  normalizedTarget: string;
  segments: DiffSegment[];
  userSegments: DiffSegment[];
  targetSegments: DiffSegment[];
}

const ARTICLE_PREFIX_RE = /^(der|die|das)\s+(.+)$/i;
const AUX_PREFIX_RE = /^(hat|ist)\s+(.+)$/i;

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

interface MinorStep {
  uText: string;
  tText: string;
  kind: "equal" | "minor";
  caseDiff: boolean;
  umlautDiff: boolean;
  eszettDiff: boolean;
}

interface MinorMatch {
  steps: MinorStep[];
  caseDiff: boolean;
  umlautDiff: boolean;
  eszettDiff: boolean;
}

export function normalizeWhitespace(value: string): string {
  return value.normalize("NFC").trim().replace(/\s+/g, " ");
}

function isUpperChar(char: string): boolean {
  return char !== char.toLowerCase() && char === char.toUpperCase();
}

function isDigraphCaseMismatch(digraph: string, singleChar: string): boolean {
  if (isUpperChar(singleChar)) {
    // Uppercase Ä/Ö/Ü matches Ae/AE, Oe/OE, Ue/UE (first char uppercase).
    return !isUpperChar(digraph[0] ?? "");
  }
  // Lowercase ä/ö/ü matches ae/oe/ue (both chars lowercase).
  return digraph !== digraph.toLowerCase();
}

function isEszettCaseMismatch(ssText: string, eszettChar: string): boolean {
  if (eszettChar === "ẞ") {
    return ssText !== "SS";
  }
  return ssText !== "ss";
}

function mergeSegments(segments: DiffSegment[]): DiffSegment[] {
  const merged: DiffSegment[] = [];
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

function matchMinorOrthography(user: string, target: string): MinorMatch | null {
  const u = Array.from(user);
  const t = Array.from(target);
  const n = u.length;
  const m = t.length;

  interface Cell {
    cost: number;
    prevI: number;
    prevJ: number;
    step: MinorStep | null;
  }

  const dp: Array<Array<Cell | null>> = Array.from({ length: n + 1 }, () =>
    Array.from({ length: m + 1 }, () => null),
  );
  dp[0]![0] = { cost: 0, prevI: -1, prevJ: -1, step: null };

  const relax = (
    nextI: number,
    nextJ: number,
    cost: number,
    prevI: number,
    prevJ: number,
    step: MinorStep,
  ) => {
    const existing = dp[nextI]![nextJ];
    if (existing === null || cost < existing.cost) {
      dp[nextI]![nextJ] = { cost, prevI, prevJ, step };
    }
  };

  for (let i = 0; i <= n; i += 1) {
    for (let j = 0; j <= m; j += 1) {
      const current = dp[i]![j];
      if (!current) {
        continue;
      }

      if (i < n && j < m) {
        const uChar = u[i]!;
        const tChar = t[j]!;
        const uLow = uChar.toLowerCase();
        const tLow = tChar.toLowerCase();

        if (uChar === tChar) {
          relax(i + 1, j + 1, current.cost, i, j, {
            uText: uChar,
            tText: tChar,
            kind: "equal",
            caseDiff: false,
            umlautDiff: false,
            eszettDiff: false,
          });
        } else if (uLow === tLow) {
          relax(i + 1, j + 1, current.cost + 1, i, j, {
            uText: uChar,
            tText: tChar,
            kind: "minor",
            caseDiff: true,
            umlautDiff: false,
            eszettDiff: false,
          });
        } else if (
          UMLAUT_TO_BASE[tLow] === uLow ||
          UMLAUT_TO_BASE[uLow] === tLow
        ) {
          const caseDiff = isUpperChar(uChar) !== isUpperChar(tChar);
          relax(i + 1, j + 1, current.cost + 2 + (caseDiff ? 1 : 0), i, j, {
            uText: uChar,
            tText: tChar,
            kind: "minor",
            caseDiff,
            umlautDiff: true,
            eszettDiff: false,
          });
        }
      }

      if (i + 1 < n && j < m) {
        const uPair = `${u[i]!}${u[i + 1]!}`;
        const uPairLow = uPair.toLowerCase();
        const tChar = t[j]!;
        const tLow = tChar.toLowerCase();

        if (UMLAUT_TO_DIGRAPH[tLow] === uPairLow) {
          const caseDiff = isDigraphCaseMismatch(uPair, tChar);
          relax(i + 2, j + 1, current.cost + 2 + (caseDiff ? 1 : 0), i, j, {
            uText: uPair,
            tText: tChar,
            kind: "minor",
            caseDiff,
            umlautDiff: true,
            eszettDiff: false,
          });
        } else if ((tChar === "ß" || tChar === "ẞ") && uPairLow === "ss") {
          const caseDiff = isEszettCaseMismatch(uPair, tChar);
          relax(i + 2, j + 1, current.cost + 2 + (caseDiff ? 1 : 0), i, j, {
            uText: uPair,
            tText: tChar,
            kind: "minor",
            caseDiff,
            umlautDiff: false,
            eszettDiff: true,
          });
        }
      }

      if (i < n && j + 1 < m) {
        const uChar = u[i]!;
        const uLow = uChar.toLowerCase();
        const tPair = `${t[j]!}${t[j + 1]!}`;
        const tPairLow = tPair.toLowerCase();

        if (UMLAUT_TO_DIGRAPH[uLow] === tPairLow) {
          const caseDiff = isDigraphCaseMismatch(tPair, uChar);
          relax(i + 1, j + 2, current.cost + 2 + (caseDiff ? 1 : 0), i, j, {
            uText: uChar,
            tText: tPair,
            kind: "minor",
            caseDiff,
            umlautDiff: true,
            eszettDiff: false,
          });
        } else if ((uChar === "ß" || uChar === "ẞ") && tPairLow === "ss") {
          const caseDiff = isEszettCaseMismatch(tPair, uChar);
          relax(i + 1, j + 2, current.cost + 2 + (caseDiff ? 1 : 0), i, j, {
            uText: uChar,
            tText: tPair,
            kind: "minor",
            caseDiff,
            umlautDiff: false,
            eszettDiff: true,
          });
        }
      }
    }
  }

  const endCell = dp[n]![m];
  if (!endCell) {
    return null;
  }

  const steps: MinorStep[] = [];
  let ci = n;
  let cj = m;
  let caseDiff = false;
  let umlautDiff = false;
  let eszettDiff = false;

  while (ci > 0 || cj > 0) {
    const cell = dp[ci]![cj]!;
    if (cell.step) {
      steps.push(cell.step);
      caseDiff = caseDiff || cell.step.caseDiff;
      umlautDiff = umlautDiff || cell.step.umlautDiff;
      eszettDiff = eszettDiff || cell.step.eszettDiff;
    }
    ci = cell.prevI;
    cj = cell.prevJ;
  }

  steps.reverse();
  return { steps, caseDiff, umlautDiff, eszettDiff };
}

function buildSegmentsFromMinorSteps(steps: MinorStep[]): {
  segments: DiffSegment[];
  userSegments: DiffSegment[];
  targetSegments: DiffSegment[];
} {
  const unified: DiffSegment[] = [];
  const userSegments: DiffSegment[] = [];
  const targetSegments: DiffSegment[] = [];

  for (const step of steps) {
    if (step.kind === "equal") {
      if (step.uText === step.tText) {
        unified.push({ text: step.tText, kind: "equal" });
      } else {
        unified.push({ text: step.uText, kind: "extra" });
        unified.push({ text: step.tText, kind: "missing" });
      }
      userSegments.push({ text: step.uText, kind: "equal" });
      targetSegments.push({ text: step.tText, kind: "equal" });
    } else {
      unified.push({ text: step.uText, kind: "extra" });
      unified.push({ text: step.tText, kind: "missing" });
      userSegments.push({ text: step.uText, kind: "minor" });
      targetSegments.push({ text: step.tText, kind: "minor" });
    }
  }

  return {
    segments: mergeSegments(unified),
    userSegments: mergeSegments(userSegments),
    targetSegments: mergeSegments(targetSegments),
  };
}

function formatMinorExplanation(match: MinorMatch): string {
  const reasons: string[] = [];
  if (match.caseDiff) {
    reasons.push("регістр літер");
  }
  if (match.umlautDiff) {
    reasons.push("умляут (ä, ö, ü)");
  }
  if (match.eszettDiff) {
    reasons.push("написання «ß»");
  }

  if (reasons.length === 0) {
    return "Слово майже точне — перевірте написання нижче.";
  }
  if (reasons.length === 1) {
    return `Слово правильне, але зверніть увагу на ${reasons[0]!}.`;
  }
  if (reasons.length === 2) {
    return `Слово правильне, але зверніть увагу на ${reasons[0]!} та ${reasons[1]!}.`;
  }
  return `Слово правильне, але зверніть увагу на ${reasons[0]!}, ${reasons[1]!} та ${reasons[2]!}.`;
}

function buildLcsDiff(user: string, target: string): {
  segments: DiffSegment[];
  userSegments: DiffSegment[];
  targetSegments: DiffSegment[];
} {
  const u = Array.from(user);
  const t = Array.from(target);
  const n = u.length;
  const m = t.length;

  if (n * m > 40_000) {
    return {
      segments: mergeSegments([
        { text: user, kind: "extra" },
        { text: target, kind: "missing" },
      ]),
      userSegments: user ? [{ text: user, kind: "mismatch" }] : [],
      targetSegments: target ? [{ text: target, kind: "missing" }] : [],
    };
  }

  const lcs: number[][] = Array.from({ length: n + 1 }, () =>
    Array.from({ length: m + 1 }, () => 0),
  );

  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      if (u[i] === t[j]) {
        lcs[i]![j] = lcs[i + 1]![j + 1]! + 1;
      } else {
        lcs[i]![j] = Math.max(lcs[i + 1]![j]!, lcs[i]![j + 1]!);
      }
    }
  }

  const unified: DiffSegment[] = [];
  const userSegments: DiffSegment[] = [];
  const targetSegments: DiffSegment[] = [];

  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (u[i] === t[j]) {
      const char = u[i]!;
      unified.push({ text: char, kind: "equal" });
      userSegments.push({ text: char, kind: "equal" });
      targetSegments.push({ text: char, kind: "equal" });
      i += 1;
      j += 1;
    } else if (lcs[i + 1]![j]! >= lcs[i]![j + 1]!) {
      const char = u[i]!;
      unified.push({ text: char, kind: "extra" });
      userSegments.push({ text: char, kind: "mismatch" });
      i += 1;
    } else {
      const char = t[j]!;
      unified.push({ text: char, kind: "missing" });
      targetSegments.push({ text: char, kind: "missing" });
      j += 1;
    }
  }

  while (i < n) {
    const char = u[i]!;
    unified.push({ text: char, kind: "extra" });
    userSegments.push({ text: char, kind: "mismatch" });
    i += 1;
  }

  while (j < m) {
    const char = t[j]!;
    unified.push({ text: char, kind: "missing" });
    targetSegments.push({ text: char, kind: "missing" });
    j += 1;
  }

  return {
    segments: mergeSegments(unified),
    userSegments: mergeSegments(userSegments),
    targetSegments: mergeSegments(targetSegments),
  };
}

interface InfinitiveMatch {
  kind: "exact" | "minor";
  steps: MinorStep[];
  caseDiff: boolean;
  umlautDiff: boolean;
  eszettDiff: boolean;
}

interface SplitUserVerbAnswer {
  infinitive: string;
  separator: string;
  partizip: string;
}

function matchInfinitive(
  userInfinitive: string,
  targetInfinitive: string,
  tolerateInitialLowercase: boolean,
): InfinitiveMatch | null {
  if (userInfinitive === targetInfinitive) {
    return {
      kind: "exact",
      steps: [
        {
          uText: userInfinitive,
          tText: targetInfinitive,
          kind: "equal",
          caseDiff: false,
          umlautDiff: false,
          eszettDiff: false,
        },
      ],
      caseDiff: false,
      umlautDiff: false,
      eszettDiff: false,
    };
  }

  const minorMatch = matchMinorOrthography(userInfinitive, targetInfinitive);
  if (minorMatch === null) {
    return null;
  }

  let steps = minorMatch.steps;
  let caseDiff = minorMatch.caseDiff;
  let umlautDiff = minorMatch.umlautDiff;
  let eszettDiff = minorMatch.eszettDiff;

  if (tolerateInitialLowercase && steps.length > 0) {
    const first = steps[0]!;
    const firstTargetChar = Array.from(first.tText)[0] ?? "";
    const firstUserChar = Array.from(first.uText)[0] ?? "";
    if (
      first.caseDiff &&
      isUpperChar(firstTargetChar) &&
      !isUpperChar(firstUserChar) &&
      first.uText === first.uText.toLowerCase()
    ) {
      const updatedFirst: MinorStep = {
        ...first,
        caseDiff: false,
        kind: !first.umlautDiff && !first.eszettDiff ? "equal" : "minor",
      };
      steps = [updatedFirst, ...steps.slice(1)];
      caseDiff = steps.some((step) => step.caseDiff);
      umlautDiff = steps.some((step) => step.umlautDiff);
      eszettDiff = steps.some((step) => step.eszettDiff);
    }
  }

  return {
    kind: !caseDiff && !umlautDiff && !eszettDiff ? "exact" : "minor",
    steps,
    caseDiff,
    umlautDiff,
    eszettDiff,
  };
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
    };
  }

  const targetInfWords = normalizedInfinitive.split(" ").length;
  const userTokens = normalizedAnswer.split(" ");
  if (userTokens.length <= targetInfWords) {
    return {
      infinitive: normalizedAnswer,
      separator: "",
      partizip: "",
    };
  }

  return {
    infinitive: userTokens.slice(0, targetInfWords).join(" "),
    separator: " ",
    partizip: userTokens.slice(targetInfWords).join(" "),
  };
}

function buildSeparatorSegments(
  userSep: string,
  targetSep: string,
): {
  segments: DiffSegment[];
  userSegments: DiffSegment[];
  targetSegments: DiffSegment[];
} {
  return {
    segments: buildLcsDiff(userSep, targetSep).segments,
    userSegments: userSep ? [{ text: userSep, kind: "equal" }] : [],
    targetSegments: targetSep ? [{ text: targetSep, kind: "equal" }] : [],
  };
}

function checkVerbWithPartizipII(
  normalizedAnswer: string,
  normalizedInfinitive: string,
  normalizedPartizip: string,
  tolerateInitialLowercase: boolean,
): SpellingCheckResult {
  const fullTarget = `${normalizedInfinitive}, ${normalizedPartizip}`;
  const split = splitUserVerbAnswer(normalizedAnswer, normalizedInfinitive);
  const infMatch =
    split.infinitive.length > 0
      ? matchInfinitive(
          split.infinitive,
          normalizedInfinitive,
          tolerateInitialLowercase,
        )
      : null;

  if (split.partizip.length === 0) {
    if (infMatch !== null) {
      const infBuilt = buildSegmentsFromMinorSteps(infMatch.steps);
      if (split.separator.length === 0) {
        return {
          verdict: "missing_partizip",
          recommendedRating: 2,
          badgeLabel: "Не вказано Partizip II",
          explanation:
            infMatch.kind === "exact"
              ? `Інфінітив правильний, але пропущено форму Partizip II («${normalizedPartizip}»).`
              : `Інфінітив майже точний, але пропущено форму Partizip II («${normalizedPartizip}»).`,
          normalizedAnswer,
          normalizedTarget: fullTarget,
          segments: mergeSegments([
            ...infBuilt.segments,
            { text: `, ${normalizedPartizip}`, kind: "missing" },
          ]),
          userSegments: infBuilt.userSegments,
          targetSegments: mergeSegments([
            ...infBuilt.targetSegments,
            { text: `, ${normalizedPartizip}`, kind: "missing" },
          ]),
        };
      }

      const sepBuilt = buildSeparatorSegments(split.separator, ", ");
      return {
        verdict: "missing_partizip",
        recommendedRating: 2,
        badgeLabel: "Не вказано Partizip II",
        explanation:
          infMatch.kind === "exact"
            ? `Інфінітив правильний, але пропущено форму Partizip II («${normalizedPartizip}»).`
            : `Інфінітив майже точний, але пропущено форму Partizip II («${normalizedPartizip}»).`,
        normalizedAnswer,
        normalizedTarget: fullTarget,
        segments: mergeSegments([
          ...infBuilt.segments,
          ...sepBuilt.segments,
          { text: normalizedPartizip, kind: "missing" },
        ]),
        userSegments: mergeSegments([
          ...infBuilt.userSegments,
          ...sepBuilt.userSegments,
        ]),
        targetSegments: mergeSegments([
          ...infBuilt.targetSegments,
          ...sepBuilt.targetSegments,
          { text: normalizedPartizip, kind: "missing" },
        ]),
      };
    }

    const diff = buildLcsDiff(normalizedAnswer, fullTarget);
    return {
      verdict: "mismatch",
      recommendedRating: 1,
      badgeLabel: "Не збігається",
      explanation:
        "Відповідь не збігається з правильним варіантом. Перевірте інфінітив і форму Partizip II нижче.",
      normalizedAnswer,
      normalizedTarget: fullTarget,
      ...diff,
    };
  }

  if (infMatch === null) {
    const diff = buildLcsDiff(normalizedAnswer, fullTarget);
    return {
      verdict: "mismatch",
      recommendedRating: 1,
      badgeLabel: "Не збігається",
      explanation:
        "Відповідь не збігається з правильним варіантом. Перевірте інфінітив і форму Partizip II нижче.",
      normalizedAnswer,
      normalizedTarget: fullTarget,
      ...diff,
    };
  }

  const infBuilt = buildSegmentsFromMinorSteps(infMatch.steps);
  const sepBuilt = buildSeparatorSegments(split.separator, ", ");
  const partizipMatch = matchMinorOrthography(
    split.partizip,
    normalizedPartizip,
  );

  if (partizipMatch !== null) {
    const partizipExact =
      !partizipMatch.caseDiff &&
      !partizipMatch.umlautDiff &&
      !partizipMatch.eszettDiff;

    if (infMatch.kind === "exact" && partizipExact) {
      return {
        verdict: "exact",
        recommendedRating: 3,
        badgeLabel: "Точно!",
        explanation: "Ідеальний збіг інфінітива та форми Partizip II.",
        normalizedAnswer,
        normalizedTarget: fullTarget,
        segments:
          normalizedAnswer === fullTarget
            ? [{ text: fullTarget, kind: "equal" }]
            : mergeSegments([
                ...infBuilt.segments,
                ...sepBuilt.segments,
                { text: normalizedPartizip, kind: "equal" },
              ]),
        userSegments: [{ text: normalizedAnswer, kind: "equal" }],
        targetSegments: [{ text: fullTarget, kind: "equal" }],
      };
    }

    const partizipBuilt = buildSegmentsFromMinorSteps(partizipMatch.steps);
    const combinedMatch: MinorMatch = {
      steps: [],
      caseDiff: infMatch.caseDiff || partizipMatch.caseDiff,
      umlautDiff: infMatch.umlautDiff || partizipMatch.umlautDiff,
      eszettDiff: infMatch.eszettDiff || partizipMatch.eszettDiff,
    };

    return {
      verdict: "minor_typo",
      recommendedRating: 2,
      badgeLabel: "Дрібна неточність",
      explanation: formatMinorExplanation(combinedMatch),
      normalizedAnswer,
      normalizedTarget: fullTarget,
      segments: mergeSegments([
        ...infBuilt.segments,
        ...sepBuilt.segments,
        ...partizipBuilt.segments,
      ]),
      userSegments: mergeSegments([
        ...infBuilt.userSegments,
        ...sepBuilt.userSegments,
        ...partizipBuilt.userSegments,
      ]),
      targetSegments: mergeSegments([
        ...infBuilt.targetSegments,
        ...sepBuilt.targetSegments,
        ...partizipBuilt.targetSegments,
      ]),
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

      if (userAux.toLowerCase() !== targetAux.toLowerCase()) {
        const participleMatch = matchMinorOrthography(
          userParticiple,
          targetParticiple,
        );
        if (participleMatch !== null) {
          const participleBuilt = buildSegmentsFromMinorSteps(
            participleMatch.steps,
          );
          return {
            verdict: "auxiliary_error",
            recommendedRating: 2,
            badgeLabel: "Помилка в допоміжному дієслові",
            explanation: `Інфінітив і форма Partizip II правильні, але допоміжне дієслово інше. Правильно — «${targetAux}».`,
            normalizedAnswer,
            normalizedTarget: fullTarget,
            segments: mergeSegments([
              ...infBuilt.segments,
              ...sepBuilt.segments,
              { text: userAux, kind: "extra" },
              { text: targetAux, kind: "missing" },
              { text: " ", kind: "equal" },
              ...participleBuilt.segments,
            ]),
            userSegments: mergeSegments([
              ...infBuilt.userSegments,
              ...sepBuilt.userSegments,
              { text: userAux, kind: "mismatch" },
              { text: " ", kind: "equal" },
              ...participleBuilt.userSegments,
            ]),
            targetSegments: mergeSegments([
              ...infBuilt.targetSegments,
              ...sepBuilt.targetSegments,
              { text: targetAux, kind: "missing" },
              { text: " ", kind: "equal" },
              ...participleBuilt.targetSegments,
            ]),
          };
        }
      }
    } else {
      const participleMatch = matchMinorOrthography(
        split.partizip,
        targetParticiple,
      );
      if (participleMatch !== null) {
        const participleBuilt = buildSegmentsFromMinorSteps(
          participleMatch.steps,
        );
        return {
          verdict: "auxiliary_error",
          recommendedRating: 2,
          badgeLabel: "Помилка в допоміжному дієслові",
          explanation: `Інфінітив і дієприкметник правильні, але пропущено допоміжне дієслово. Правильно — «${targetAux}».`,
          normalizedAnswer,
          normalizedTarget: fullTarget,
          segments: mergeSegments([
            ...infBuilt.segments,
            ...sepBuilt.segments,
            { text: `${targetAux} `, kind: "missing" },
            ...participleBuilt.segments,
          ]),
          userSegments: mergeSegments([
            ...infBuilt.userSegments,
            ...sepBuilt.userSegments,
            ...participleBuilt.userSegments,
          ]),
          targetSegments: mergeSegments([
            ...infBuilt.targetSegments,
            ...sepBuilt.targetSegments,
            { text: `${targetAux} `, kind: "missing" },
            ...participleBuilt.targetSegments,
          ]),
        };
      }
    }
  }

  const diff = buildLcsDiff(normalizedAnswer, fullTarget);
  return {
    verdict: "mismatch",
    recommendedRating: 1,
    badgeLabel: "Не збігається",
    explanation:
      "Відповідь не збігається з правильним варіантом. Перевірте інфінітив і форму Partizip II нижче.",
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
  const isVerb = normalizedPos === "verb" || hasPartizip;
  const isVerbInfinitive =
    isVerb &&
    normalizedTarget.length > 0 &&
    !ARTICLE_PREFIX_RE.test(normalizedTarget);

  const displayTarget = requirePartizip
    ? `${normalizedTarget}, ${normalizedPartizip}`
    : normalizedTarget;

  if (normalizedAnswer.length === 0) {
    const targetSegs: DiffSegment[] = displayTarget
      ? [{ text: displayTarget, kind: "missing" }]
      : [];
    return {
      verdict: "mismatch",
      recommendedRating: 1,
      badgeLabel: "Відповідь показано",
      explanation:
        "Відповідь показано. Запам'ятайте написання й оберіть оцінку нижче.",
      normalizedAnswer,
      normalizedTarget: displayTarget,
      segments: targetSegs,
      userSegments: [],
      targetSegments: targetSegs,
    };
  }

  if (requirePartizip) {
    return checkVerbWithPartizipII(
      normalizedAnswer,
      normalizedTarget,
      normalizedPartizip,
      isVerbInfinitive,
    );
  }

  const infMatch = matchInfinitive(
    normalizedAnswer,
    normalizedTarget,
    isVerbInfinitive,
  );
  if (infMatch !== null) {
    if (infMatch.kind === "exact") {
      const built = buildSegmentsFromMinorSteps(infMatch.steps);
      return {
        verdict: "exact",
        recommendedRating: 3,
        badgeLabel: "Точно!",
        explanation: "Ідеальний збіг з артиклем, регістром та усіма літерами.",
        normalizedAnswer,
        normalizedTarget,
        segments:
          normalizedAnswer === normalizedTarget
            ? [{ text: normalizedTarget, kind: "equal" }]
            : built.segments,
        userSegments: [{ text: normalizedAnswer, kind: "equal" }],
        targetSegments: [{ text: normalizedTarget, kind: "equal" }],
      };
    }

    const built = buildSegmentsFromMinorSteps(infMatch.steps);
    return {
      verdict: "minor_typo",
      recommendedRating: 2,
      badgeLabel: "Дрібна неточність",
      explanation: formatMinorExplanation(infMatch),
      normalizedAnswer,
      normalizedTarget,
      ...built,
    };
  }

  const targetArticleMatch = ARTICLE_PREFIX_RE.exec(normalizedTarget);
  if (targetArticleMatch) {
    const targetArticle = targetArticleMatch[1]!;
    const targetRest = targetArticleMatch[2]!;
    const userArticleMatch = ARTICLE_PREFIX_RE.exec(normalizedAnswer);

    if (userArticleMatch) {
      const userArticle = userArticleMatch[1]!;
      const userRest = userArticleMatch[2]!;

      if (userArticle.toLowerCase() !== targetArticle.toLowerCase()) {
        const restMinor = matchMinorOrthography(userRest, targetRest);
        if (restMinor !== null) {
          const restBuilt = buildSegmentsFromMinorSteps(restMinor.steps);
          return {
            verdict: "article_error",
            recommendedRating: 2,
            badgeLabel: "Помилка в артиклі",
            explanation: `Слово правильне, але артикль інший. Правильний артикль — «${targetArticle}».`,
            normalizedAnswer,
            normalizedTarget,
            segments: mergeSegments([
              { text: userArticle, kind: "extra" },
              { text: targetArticle, kind: "missing" },
              { text: " ", kind: "equal" },
              ...restBuilt.segments,
            ]),
            userSegments: mergeSegments([
              { text: userArticle, kind: "mismatch" },
              { text: " ", kind: "equal" },
              ...restBuilt.userSegments,
            ]),
            targetSegments: mergeSegments([
              { text: targetArticle, kind: "missing" },
              { text: " ", kind: "equal" },
              ...restBuilt.targetSegments,
            ]),
          };
        }
      }
    } else {
      const restMinor = matchMinorOrthography(normalizedAnswer, targetRest);
      if (restMinor !== null) {
        const restBuilt = buildSegmentsFromMinorSteps(restMinor.steps);
        return {
          verdict: "article_error",
          recommendedRating: 2,
          badgeLabel: "Помилка в артиклі",
          explanation: `Слово правильне, але пропущено артикль. Правильний артикль — «${targetArticle}».`,
          normalizedAnswer,
          normalizedTarget,
          segments: mergeSegments([
            { text: `${targetArticle} `, kind: "missing" },
            ...restBuilt.segments,
          ]),
          userSegments: restBuilt.userSegments,
          targetSegments: mergeSegments([
            { text: `${targetArticle} `, kind: "missing" },
            ...restBuilt.targetSegments,
          ]),
        };
      }
    }
  }

  const diff = buildLcsDiff(normalizedAnswer, normalizedTarget);
  return {
    verdict: "mismatch",
    recommendedRating: 1,
    badgeLabel: "Не збігається",
    explanation:
      "Відповідь не збігається з правильним варіантом. Перевірте написання нижче.",
    normalizedAnswer,
    normalizedTarget,
    ...diff,
  };
}
