import type { ThemeMode } from "../theme/ThemeProvider";

export type UserLevel = "A1" | "A2" | "B1";
export type UserTheme = ThemeMode;

export interface UserProfile {
  telegram_id: number;
  level: UserLevel;
  exercises_per_set: number;
  theme: UserTheme;
  sheets_url: string | null;
  reminder_hour: number;
  timezone: string;
  daily_llm_calls: number;
  created_at: string;
}

export interface UserSettingsUpdate {
  level?: UserLevel;
  exercises_per_set?: number;
  theme?: UserTheme;
  sheets_url?: string | null;
  reminder_hour?: number;
  timezone?: string;
}

export type RadarAxisKey =
  | "vocab"
  | "grammar"
  | "consistency"
  | "writing"
  | "listening";

export type RadarAxisStatus = "active" | "coming_soon";

export interface RadarAxis {
  axis: RadarAxisKey;
  label_ua: string;
  score: number;
  status: RadarAxisStatus;
}

export interface WeakTopicItem {
  grammar_topic: string;
  avg_grammar_score: number;
  attempts_count: number;
  youtube_topic: string | null;
}

export interface RadarStatsResponse {
  axes: RadarAxis[];
  weak_topics: WeakTopicItem[];
}

export type WordSource = "text" | "file" | "sheets" | "system";

export interface WordItem {
  id: number;
  word_de: string;
  translation_ua: string;
  translation_en: string | null;
  part_of_speech: string | null;
  partizip_ii: string | null;
  cefr_level: string | null;
  example_de: string | null;
  grammar_note: string | null;
  source: WordSource;
  state: number;
  stability: number;
  difficulty: number;
  due_at: string | null;
  reps: number;
  lapses: number;
}

export interface WordListResponse {
  items: WordItem[];
  total: number;
}

export interface GetWordsParams {
  search?: string;
  limit?: number;
  offset?: number;
}

export interface WordImportResponse {
  imported: number;
  duplicates: number;
  skipped: number;
}

export interface SheetsSyncRequest {
  sheets_url?: string | null;
}

export interface EnrichPartizipResponse {
  processed: number;
  verbs_updated: number;
  remaining: number;
}

export type CardRating = 1 | 2 | 3 | 4;

export type CardCategory = "noun" | "verb" | "adjective" | "other";

export interface CardCategorySummary {
  category: CardCategory;
  label_ua: string;
  total_words: number;
  due_count: number;
  new_count: number;
}

export interface CardCategoriesResponse {
  categories: CardCategorySummary[];
  total_words: number;
}

export interface CardIntervalPreview {
  rating: CardRating;
  interval_seconds: number;
  label_ua: string;
}

export interface CardItem {
  word_id: number;
  word_de: string;
  translation_ua: string;
  translation_en: string | null;
  part_of_speech: string | null;
  partizip_ii: string | null;
  cefr_level: string | null;
  example_de: string | null;
  grammar_note: string | null;
  state: number;
  stability: number;
  difficulty: number;
  due_at: string | null;
  reps: number;
  lapses: number;
  last_review: string | null;
  interval_previews: CardIntervalPreview[];
}

export interface NextCardResponse {
  card: CardItem | null;
  due_count: number;
  new_count: number;
  total_words: number;
  is_practice_ahead: boolean;
}

export interface GetNextCardParams {
  category?: CardCategory;
  practiceAhead?: boolean;
  excludeWordId?: number;
}

export interface CardReviewRequest {
  rating: CardRating;
  duration_ms?: number;
}

export interface CardReviewResponse {
  word_id: number;
  rating: CardRating;
  state: number;
  stability: number;
  difficulty: number;
  due_at: string;
  reps: number;
  lapses: number;
  last_review: string;
  next_interval_label_ua: string;
}

export type ExerciseType =
  | "translation"
  | "fill_blank"
  | "find_error"
  | "combine_sentences";

export interface ExercisePublic {
  exercise_type: ExerciseType;
  level: UserLevel;
  grammar_topic: string;
  target_word_ids: number[];
  instruction_ua: string;
  task_text: string;
}

export interface WordRating {
  word_id: number;
  word_de: string;
  fsrs_rating: CardRating;
  note_ua: string;
}

export interface ExerciseError {
  wrong_part: string;
  correct_part: string;
  explanation_ua: string;
}

export interface ExerciseEvaluation {
  is_correct: boolean;
  grammar_score: number;
  corrected_answer: string;
  word_ratings: WordRating[];
  errors: ExerciseError[];
  youtube_topic: string;
  summary_ua: string;
}

export type SessionMode = "mix" | "topic";

export type SessionStatus = "active" | "completed" | "abandoned";

export interface SessionStartRequest {
  mode?: SessionMode;
  target_topic?: string | null;
  total_exercises?: number | null;
}

export interface SessionStartResponse {
  session_id: number;
  mode: SessionMode;
  target_topic: string | null;
  total_exercises: number;
  completed_exercises: number;
  current_exercise_number: number;
  status: SessionStatus;
  created_at: string;
  attempt_id: number;
  used_hint: boolean;
  exercise: ExercisePublic;
}

export interface ActiveSessionResponse {
  session_id: number;
  mode: SessionMode;
  target_topic: string | null;
  total_exercises: number;
  completed_exercises: number;
  current_exercise_number: number;
  status: SessionStatus;
  created_at: string;
  attempt_id: number;
  used_hint: boolean;
  exercise: ExercisePublic;
  hint_ua?: string | null;
}

export interface SessionHintResponse {
  hint_ua: string;
  used_hint: true;
}

export interface SessionAnswerRequest {
  user_answer: string;
  attempt_id?: number;
}

export interface SessionSummary {
  total_exercises: number;
  correct_count: number;
  avg_grammar_score: number;
  weak_topics: string[];
}

export interface SessionAnswerResponse {
  session_id: number;
  attempt_id: number;
  status: SessionStatus;
  completed_exercises: number;
  total_exercises: number;
  used_hint: boolean;
  evaluation: ExerciseEvaluation;
  next_attempt_id: number | null;
  next_exercise: ExercisePublic | null;
  summary: SessionSummary | null;
}

export interface SessionAbandonResponse {
  session_id: number;
  status: "abandoned";
  completed_exercises: number;
  total_exercises: number;
}
