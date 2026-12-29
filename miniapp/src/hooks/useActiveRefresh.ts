import { useEffect, useRef } from "react";

/**
 * Triggers `onRefresh` strictly when:
 * 1. `isActive` transitions from `false` to `true` (never on initial mount).
 * 2. `document` fires `visibilitychange` with `visibilityState === "visible"`
 *    while `isActive === true`.
 */
export function useActiveRefresh(
  isActive: boolean,
  onRefresh: () => void,
): void {
  const onRefreshRef = useRef(onRefresh);
  onRefreshRef.current = onRefresh;

  const wasActiveRef = useRef(isActive);

  useEffect(() => {
    const wasActive = wasActiveRef.current;
    wasActiveRef.current = isActive;

    if (!wasActive && isActive) {
      onRefreshRef.current();
    }
  }, [isActive]);

  useEffect(() => {
    if (!isActive || typeof document === "undefined") {
      return;
    }

    const handleVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        onRefreshRef.current();
      }
    };

    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [isActive]);
}
