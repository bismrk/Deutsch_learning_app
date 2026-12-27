import {
  useCallback,
  useId,
  useLayoutEffect,
  useRef,
  type RefObject,
} from "react";

export const GERMAN_QUICK_CHARS = ["ä", "ö", "ü", "ß"] as const;

export interface GermanTextInputProps {
  id?: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  multiline?: boolean;
  rows?: number;
  placeholder?: string;
  hint?: string | null;
  disabled?: boolean;
  inputClassName?: string;
  enterKeyHint?:
    | "enter"
    | "done"
    | "go"
    | "next"
    | "previous"
    | "search"
    | "send";
  inputRef?: RefObject<HTMLInputElement | HTMLTextAreaElement | null>;
}

export function GermanTextInput({
  id,
  label,
  value,
  onChange,
  multiline = false,
  rows = 3,
  placeholder,
  hint,
  disabled = false,
  inputClassName,
  enterKeyHint,
  inputRef,
}: GermanTextInputProps) {
  const generatedId = useId();
  const fieldId = id ?? generatedId;

  const internalRef = useRef<HTMLInputElement | HTMLTextAreaElement | null>(
    null,
  );
  const pendingCaretRef = useRef<number | null>(null);

  const assignRef = useCallback(
    (node: HTMLInputElement | HTMLTextAreaElement | null) => {
      internalRef.current = node;
      if (inputRef) {
        inputRef.current = node;
      }
    },
    [inputRef],
  );

  useLayoutEffect(() => {
    if (pendingCaretRef.current === null) {
      return;
    }
    const caret = pendingCaretRef.current;
    pendingCaretRef.current = null;
    const element = internalRef.current;
    if (element) {
      element.focus();
      try {
        element.setSelectionRange(caret, caret);
      } catch {
        // Ignore selection errors if element cannot hold selection.
      }
    }
  }, [value]);

  const handleInsertChar = (char: string) => {
    if (disabled) {
      return;
    }
    const element = internalRef.current;
    const start = element?.selectionStart ?? value.length;
    const end = element?.selectionEnd ?? value.length;
    const nextValue = `${value.slice(0, start)}${char}${value.slice(end)}`;
    pendingCaretRef.current = start + char.length;
    onChange(nextValue);
  };

  const resolvedClassName = multiline
    ? inputClassName
      ? `text-area ${inputClassName}`
      : "text-area"
    : inputClassName
      ? `text-input ${inputClassName}`
      : "text-input";

  return (
    <div className="german-text-input">
      <div className="form-field">
        <label htmlFor={fieldId} className="field-label">
          {label}
        </label>
        {multiline ? (
          <textarea
            ref={assignRef}
            id={fieldId}
            rows={rows}
            className={resolvedClassName}
            value={value}
            onChange={(event) => onChange(event.target.value)}
            placeholder={placeholder}
            disabled={disabled}
            autoCapitalize="off"
            autoCorrect="off"
            autoComplete="off"
            spellCheck={false}
            enterKeyHint={enterKeyHint}
          />
        ) : (
          <input
            ref={assignRef}
            id={fieldId}
            type="text"
            className={resolvedClassName}
            value={value}
            onChange={(event) => onChange(event.target.value)}
            placeholder={placeholder}
            disabled={disabled}
            autoCapitalize="off"
            autoCorrect="off"
            autoComplete="off"
            spellCheck={false}
            enterKeyHint={enterKeyHint}
          />
        )}
        {hint ? (
          <span className="field-hint" role="status">
            {hint}
          </span>
        ) : null}
      </div>

      <div
        className="german-chars-row"
        role="group"
        aria-label="Швидка вставка німецьких літер"
      >
        {GERMAN_QUICK_CHARS.map((char) => (
          <button
            key={char}
            type="button"
            className="german-char-btn"
            title={`Вставити «${char}»`}
            disabled={disabled}
            onMouseDown={(event) => event.preventDefault()}
            onClick={() => handleInsertChar(char)}
          >
            {char}
          </button>
        ))}
      </div>
    </div>
  );
}
