import { useEffect, useEffectEvent, type RefObject } from "react";

export function useArcadeSpace(area: RefObject<HTMLDivElement | null>, enabled: boolean, start: () => void) {
  const activate = useEffectEvent(start);
  useEffect(() => {
    if (!enabled) return;
    function keyDown(event: KeyboardEvent) {
      if (event.code !== "Space" || event.defaultPrevented || event.isComposing || event.repeat ||
        event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || document.querySelector("dialog:modal")) return;
      // Space belongs to whatever has focus (a video, a scroll region). Take it only from
      // the page itself or from inside the game area.
      const target = event.target;
      if (target !== document.body && target !== document.documentElement &&
        !(target instanceof Node && area.current?.contains(target))) return;
      if (target instanceof Element && target.closest(
        "a, button, input, select, textarea, summary, [role=button], [role=combobox], [role=slider], [contenteditable]:not([contenteditable=false])",
      )) return;
      const bounds = area.current?.getBoundingClientRect();
      if (!bounds || Math.min(bounds.bottom, window.innerHeight) - Math.max(bounds.top, 0) <
        Math.min(bounds.height, window.innerHeight) / 2) return;
      event.preventDefault();
      activate();
    }
    window.addEventListener("keydown", keyDown);
    return () => window.removeEventListener("keydown", keyDown);
  }, [area, enabled]);
}
