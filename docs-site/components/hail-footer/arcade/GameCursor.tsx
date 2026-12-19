"use client";

import { useEffect, useRef } from "react";

const MAX_TILT = 26;

/**
 * A joystick that replaces the mouse pointer over its parent, with the start hint beside it while no round runs.
 * It leans the way the mouse moves and its button goes down on a click.
 * Buttons and the picker keep the normal pointer. Touch and pen never see it.
 */
export function GameCursor({ action }: { action?: string }) {
  const cursor = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const element = cursor.current;
    const area = element?.parentElement;
    if (!element || !area) return;
    let settle = 0;

    const hide = () => area.removeAttribute("data-game-cursor");
    function move(event: PointerEvent) {
      if (!element || !area) return;
      if (event.pointerType !== "mouse" || (event.target instanceof Element && event.target.closest("a, button, select, input"))) {
        hide();
        return;
      }
      const tilt = Math.max(-MAX_TILT, Math.min(MAX_TILT, event.movementX * 3));
      element.style.setProperty("--cursor-x", `${event.clientX}px`);
      element.style.setProperty("--cursor-y", `${event.clientY}px`);
      element.style.setProperty("--cursor-tilt", `${tilt}deg`);
      element.toggleAttribute("data-flip", event.clientX > window.innerWidth - 280);
      area.setAttribute("data-game-cursor", "");
      window.clearTimeout(settle);
      settle = window.setTimeout(() => element.style.setProperty("--cursor-tilt", "0deg"), 90);
    }
    const press = () => element.setAttribute("data-pressed", "");
    const lift = () => element.removeAttribute("data-pressed");

    area.addEventListener("pointermove", move);
    area.addEventListener("pointerleave", hide);
    area.addEventListener("pointerdown", press);
    window.addEventListener("pointerup", lift);
    return () => {
      window.clearTimeout(settle);
      hide();
      area.removeEventListener("pointermove", move);
      area.removeEventListener("pointerleave", hide);
      area.removeEventListener("pointerdown", press);
      window.removeEventListener("pointerup", lift);
    };
  }, []);

  return (
    <div className="hail-footer-cursor" ref={cursor} aria-hidden="true">
      <svg viewBox="0 0 24 28" width="48" height="56" shapeRendering="crispEdges">
        <g className="hail-footer-cursor-stick">
          <path d="M10 9h4v11h-4z" fill="#111" />
          <path d="M8 1h8v1h2v2h1v6h-1v2h-2v1H8v-1H6v-2H5V4h1V2h2z" fill="#111" />
          <path d="M8 2h8v2h2v6h-2v2H8v-2H6V4h2z" fill="#f6b858" />
          <path d="M9 4h3v1h-1v2H8V5h1z" fill="#fff" />
        </g>
        <path d="M2 18h20v1h1v8H1v-8h1z" fill="#111" />
        <path d="M3 19h18v1H3zM2 20h20v6H2z" fill="#1665ff" />
        <path d="M2 20h20v1H2z" fill="#91b8ff" />
        <path className="hail-footer-cursor-button" d="M16 21h4v2h-4z" fill="#f6b858" />
      </svg>
      {action && <span className="hail-footer-cursor-tag">Press <kbd>Space</kbd> or click to {action}</span>}
    </div>
  );
}
