"use client";

import {
  createContext,
  useContext,
  useSyncExternalStore,
  type ReactNode,
} from "react";

// The moment the server rendered this page. Static pages render once at build
// time, so a visitor can open the HTML days later.
const RenderTime = createContext<number | null>(null);

const noSubscription = () => () => {};

export function RenderTimeProvider({
  value,
  children,
}: {
  value: number;
  children: ReactNode;
}) {
  return <RenderTime.Provider value={value}>{children}</RenderTime.Provider>;
}

/**
 * "Now" for text that depends on the date ("Stale 32d", today's date).
 *
 * During hydration it is the server's render time, so the browser's first
 * render matches the HTML and React keeps it. Right after hydration it is the
 * browser's clock.
 */
export function useAsOf(): Date {
  const renderedAt = useContext(RenderTime);
  const hydrated = useSyncExternalStore(
    noSubscription,
    () => true,
    () => false,
  );
  return hydrated || renderedAt === null ? new Date() : new Date(renderedAt);
}

/** Today's date (YYYY-MM-DD) by the same clock as useAsOf. */
export function AsOfDay() {
  return <>{useAsOf().toISOString().slice(0, 10)}</>;
}
