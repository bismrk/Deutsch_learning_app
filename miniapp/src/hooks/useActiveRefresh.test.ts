import { renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useActiveRefresh } from "./useActiveRefresh";

function setDocumentVisibility(state: DocumentVisibilityState): void {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
}

describe("useActiveRefresh", () => {
  afterEach(() => {
    setDocumentVisibility("visible");
    vi.restoreAllMocks();
  });

  it("does not trigger onRefresh on initial mount whether isActive starts true or false", () => {
    const onRefreshTrue = vi.fn();
    renderHook(() => useActiveRefresh(true, onRefreshTrue));
    expect(onRefreshTrue).not.toHaveBeenCalled();

    const onRefreshFalse = vi.fn();
    renderHook(() => useActiveRefresh(false, onRefreshFalse));
    expect(onRefreshFalse).not.toHaveBeenCalled();
  });

  it("triggers onRefresh strictly on isActive false -> true transitions", () => {
    const onRefresh = vi.fn();
    const { rerender } = renderHook(
      ({ isActive }) => useActiveRefresh(isActive, onRefresh),
      { initialProps: { isActive: true } },
    );

    expect(onRefresh).not.toHaveBeenCalled();

    // true -> true: no refresh
    rerender({ isActive: true });
    expect(onRefresh).not.toHaveBeenCalled();

    // true -> false: no refresh
    rerender({ isActive: false });
    expect(onRefresh).not.toHaveBeenCalled();

    // false -> true: refresh #1
    rerender({ isActive: true });
    expect(onRefresh).toHaveBeenCalledTimes(1);

    // true -> false -> true: refresh #2
    rerender({ isActive: false });
    rerender({ isActive: true });
    expect(onRefresh).toHaveBeenCalledTimes(2);
  });

  it("triggers onRefresh on visibilitychange only when visible and isActive === true, and cleans up listeners", () => {
    const addSpy = vi.spyOn(document, "addEventListener");
    const removeSpy = vi.spyOn(document, "removeEventListener");
    const onRefresh = vi.fn();

    setDocumentVisibility("visible");

    const { rerender, unmount } = renderHook(
      ({ isActive }) => useActiveRefresh(isActive, onRefresh),
      { initialProps: { isActive: true } },
    );

    expect(
      addSpy.mock.calls.filter(([event]) => event === "visibilitychange"),
    ).toHaveLength(1);

    // hidden -> does not trigger
    setDocumentVisibility("hidden");
    document.dispatchEvent(new Event("visibilitychange"));
    expect(onRefresh).not.toHaveBeenCalled();

    // visible while active -> triggers
    setDocumentVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    expect(onRefresh).toHaveBeenCalledTimes(1);

    // Deactivate -> removes listener immediately, visible event ignored
    rerender({ isActive: false });
    expect(
      removeSpy.mock.calls.filter(([event]) => event === "visibilitychange"),
    ).toHaveLength(1);

    setDocumentVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    expect(onRefresh).toHaveBeenCalledTimes(1);

    // Reactivate -> triggers activation refresh and re-subscribes
    rerender({ isActive: true });
    expect(onRefresh).toHaveBeenCalledTimes(2);
    expect(
      addSpy.mock.calls.filter(([event]) => event === "visibilitychange"),
    ).toHaveLength(2);

    // Unmount -> removes listener cleanly, subsequent events ignored
    unmount();
    expect(
      removeSpy.mock.calls.filter(([event]) => event === "visibilitychange"),
    ).toHaveLength(2);

    setDocumentVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    expect(onRefresh).toHaveBeenCalledTimes(2);
  });

  it("uses latest callback reference without re-subscribing listeners or re-firing activation", () => {
    const addSpy = vi.spyOn(document, "addEventListener");
    const firstCallback = vi.fn();
    const secondCallback = vi.fn();

    const { rerender } = renderHook(
      ({ isActive, cb }) => useActiveRefresh(isActive, cb),
      { initialProps: { isActive: true, cb: firstCallback } },
    );

    rerender({ isActive: true, cb: secondCallback });
    expect(firstCallback).not.toHaveBeenCalled();
    expect(secondCallback).not.toHaveBeenCalled();
    expect(
      addSpy.mock.calls.filter(([event]) => event === "visibilitychange"),
    ).toHaveLength(1);

    setDocumentVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    expect(firstCallback).not.toHaveBeenCalled();
    expect(secondCallback).toHaveBeenCalledTimes(1);
  });
});
