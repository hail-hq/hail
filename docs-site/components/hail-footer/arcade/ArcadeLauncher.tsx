"use client";

import { useEffect, useRef, useState, type ComponentType } from "react";
import { FooterScene } from "../FooterScene";
import { ARCADE_ANCHOR, arcadeView, DEFAULT_GAME, type ArcadeView } from "./catalog";

type Panel = ComponentType<{ initial: ArcadeView; close: () => void }>;

export function ArcadeLauncher() {
  const [panel, setPanel] = useState<{ Game: Panel; view: ArcadeView } | null>(null);
  const [opening, setOpening] = useState(false);
  const [failed, setFailed] = useState(false);
  const launcher = useRef<HTMLButtonElement>(null);
  const wrapper = useRef<HTMLDivElement>(null);

  async function open(view: ArcadeView) {
    setFailed(false);
    setOpening(true);
    try {
      const { default: Game } = await import("./Arcade");
      setPanel({ Game, view });
    } catch {
      setFailed(true);
    } finally {
      setOpening(false);
    }
  }

  useEffect(() => {
    const linked = arcadeView(new URLSearchParams(window.location.search).get("footer-game"));
    if (!linked || window.location.pathname !== "/") return;
    // The shared link still targets the footer while the game module loads.
    const frame = requestAnimationFrame(() => { void open(linked); });
    return () => cancelAnimationFrame(frame);
  }, []);

  useEffect(() => {
    if (!panel) return;
    wrapper.current?.scrollIntoView({ block: "nearest" });
    wrapper.current?.focus({ preventScroll: true });
  }, [panel]);

  function close() {
    setPanel(null);
    requestAnimationFrame(() => launcher.current?.focus({ preventScroll: true }));
  }

  return (
    <div id={ARCADE_ANCHOR} className="hail-footer-arcade" tabIndex={-1} ref={wrapper}>
      {panel ? <panel.Game initial={panel.view} close={close} /> : (
        <>
          <FooterScene />
          <button ref={launcher} className="hail-footer-play" type="button" disabled={opening}
            onClick={() => void open({ kind: "game", game: DEFAULT_GAME })}>
            {opening ? "Opening games…" : "Play footer games"}
          </button>
          {failed && <p className="hail-footer-play-note" role="status">Couldn’t open the games. Try again.</p>}
        </>
      )}
    </div>
  );
}
