import { useState } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { GermanTextInput, type GermanTextInputProps } from "./GermanTextInput";

function ControlledHarness(
  props: Omit<GermanTextInputProps, "value" | "onChange"> & {
    initialValue?: string;
    onValueChange?: (value: string) => void;
  },
) {
  const { initialValue = "", onValueChange, ...rest } = props;
  const [value, setValue] = useState(initialValue);

  return (
    <GermanTextInput
      {...rest}
      value={value}
      onChange={(next) => {
        setValue(next);
        onValueChange?.(next);
      }}
    />
  );
}

describe("GermanTextInput", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders single-line <input> by default with German input attributes, accessible label, and optional hint", () => {
    render(
      <ControlledHarness
        id="german-word"
        label="Введіть слово німецькою"
        placeholder="Наприклад: der Zug"
        hint="Введіть відповідь."
      />,
    );

    const input = screen.getByLabelText(
      "Введіть слово німецькою",
    ) as HTMLInputElement;
    expect(input.tagName).toBe("INPUT");
    expect(input.type).toBe("text");
    expect(input.id).toBe("german-word");
    expect(input.getAttribute("autocapitalize")).toBe("off");
    expect(input.getAttribute("autocorrect")).toBe("off");
    expect(input.getAttribute("autocomplete")).toBe("off");
    expect(input.getAttribute("spellcheck")).toBe("false");

    const status = screen.getByRole("status");
    expect(status.textContent).toBe("Введіть відповідь.");

    const quickGroup = screen.getByRole("group", {
      name: "Швидка вставка німецьких літер",
    });
    expect(quickGroup.querySelectorAll("button")).toHaveLength(4);
  });

  it("renders multi-line <textarea> when multiline={true} and omits hint when absent", () => {
    render(
      <ControlledHarness
        label="Ваша відповідь"
        multiline
        rows={4}
        placeholder="Напишіть речення німецькою"
      />,
    );

    const textarea = screen.getByLabelText(
      "Ваша відповідь",
    ) as HTMLTextAreaElement;
    expect(textarea.tagName).toBe("TEXTAREA");
    expect(textarea.rows).toBe(4);
    expect(textarea.getAttribute("autocapitalize")).toBe("off");
    expect(textarea.getAttribute("autocorrect")).toBe("off");
    expect(textarea.getAttribute("autocomplete")).toBe("off");
    expect(textarea.getAttribute("spellcheck")).toBe("false");
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("inserts ä, ö, ü, ß at caret position inside single-line input, replaces selection, and prevents focus loss on mousedown", () => {
    render(
      <ControlledHarness
        label="Слово"
        initialValue="die Strae"
      />,
    );

    const input = screen.getByLabelText("Слово") as HTMLInputElement;
    input.focus();
    input.setSelectionRange(8, 8);

    const eszettBtn = screen.getByRole("button", { name: "ß" });
    const mouseDownEvent = new MouseEvent("mousedown", {
      bubbles: true,
      cancelable: true,
    });
    eszettBtn.dispatchEvent(mouseDownEvent);
    expect(mouseDownEvent.defaultPrevented).toBe(true);

    fireEvent.click(eszettBtn);
    expect(input.value).toBe("die Straße");
    expect(input.selectionStart).toBe(9);
    expect(input.selectionEnd).toBe(9);

    // Replace selected range with ü
    input.setSelectionRange(4, 9);
    fireEvent.click(screen.getByRole("button", { name: "ü" }));
    expect(input.value).toBe("die üe");
    expect(input.selectionStart).toBe(5);
    expect(input.selectionEnd).toBe(5);
  });

  it("inserts ä, ö, ü, ß into the middle of multi-line textarea while preserving caret position", () => {
    render(
      <ControlledHarness
        label="Речення"
        multiline
        initialValue="Ich mchte fahren."
      />,
    );

    const textarea = screen.getByLabelText("Речення") as HTMLTextAreaElement;
    textarea.focus();
    textarea.setSelectionRange(5, 5);

    fireEvent.click(screen.getByRole("button", { name: "ö" }));
    expect(textarea.value).toBe("Ich möchte fahren.");
    expect(textarea.selectionStart).toBe(6);
    expect(textarea.selectionEnd).toBe(6);

    textarea.setSelectionRange(12, 13);
    fireEvent.click(screen.getByRole("button", { name: "ä" }));
    expect(textarea.value).toBe("Ich möchte fähren.");
    expect(textarea.selectionStart).toBe(13);
    expect(textarea.selectionEnd).toBe(13);
  });

  it("disables input and quick-insert buttons when disabled={true}", () => {
    const onValueChange = vi.fn();
    render(
      <ControlledHarness
        label="Поле"
        initialValue="Hallo"
        disabled
        onValueChange={onValueChange}
      />,
    );

    const input = screen.getByLabelText("Поле") as HTMLInputElement;
    expect(input.disabled).toBe(true);

    for (const char of ["ä", "ö", "ü", "ß"]) {
      const btn = screen.getByRole("button", { name: char }) as HTMLButtonElement;
      expect(btn.disabled).toBe(true);
      fireEvent.click(btn);
    }
    expect(onValueChange).not.toHaveBeenCalled();
  });
});
