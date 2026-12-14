import { useEffect, useEffectEvent, type RefObject } from "react";

export function useArcadeSpace(area: RefObject<HTMLDivElement | null>, enabled: boolean, start: () => void) {
  const activate = useEffectEvent(start);
  useEffect(() => {
    if (!enabled) return;
    function keyDown(event: KeyboardEvent) {
      if (event.code !== "Space" || event.defaultPrevented || event.isComposing ||
        event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || document.querySelector("dialog:modal")) return;
      if (event.target instanceof Element && event.target.closest(
        "a, button, input, select, textarea, summary, [role=button], [role=combobox], [role=slider], [contenteditable]:not([contenteditable=false])",
      )) return;
      const bounds = area.current?.getBoundingClientRect();
      if (!bounds || Math.min(bounds.bottom, window.innerHeight) - Math.max(bounds.top, 0) <
        Math.min(bounds.height, window.innerHeight) / 2) return;
      event.preventDefault();
      if (!event.repeat) activate();
    }
    window.addEventListener("keydown", keyDown);
    return () => window.removeEventListener("keydown", keyDown);
  }, [area, enabled]);
}
