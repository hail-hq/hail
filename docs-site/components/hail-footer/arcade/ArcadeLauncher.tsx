"use client";

import { useEffect, useRef, useState, type ComponentType } from "react";
import { FooterScene } from "../FooterScene";
import { PixelBird } from "../PixelBird";
import { ARCADE_ANCHOR, arcadeView, DEFAULT_GAME, type ArcadeView } from "./catalog";

type Panel = ComponentType<{ initial: ArcadeView; autoPlay: boolean; close: () => void }>;

export function ArcadeLauncher() {
  const [panel, setPanel] = useState<{ Game: Panel; view: ArcadeView; autoPlay: boolean } | null>(null);
  const [opening, setOpening] = useState(false);
  const [failed, setFailed] = useState(false);
  const pending = useRef(false);
  const launcher = useRef<HTMLButtonElement>(null);
  const chooseButton = useRef<HTMLButtonElement>(null);
  const lastLauncher = useRef<"play" | "choose">("play");
  const wrapper = useRef<HTMLDivElement>(null);

  async function open(view: ArcadeView, action?: "play" | "choose") {
    if (pending.current) return;
    pending.current = true;
    setFailed(false);
    setOpening(true);
    lastLauncher.current = action ?? "play";
    try {
      const { default: Game } = await import("./Arcade");
      setPanel({ Game, view, autoPlay: action === "play" });
    } catch {
      setFailed(true);
    } finally {
      pending.current = false;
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
  }, [panel]);

  function close() {
    const action = lastLauncher.current;
    setPanel(null);
    requestAnimationFrame(() => {
      const target = action === "choose" ? chooseButton.current : launcher.current;
      target?.focus({ preventScroll: true });
    });
  }

  return (
    <div id={ARCADE_ANCHOR} className="hail-footer-arcade" ref={wrapper}>
      {panel ? <panel.Game initial={panel.view} autoPlay={panel.autoPlay} close={close} /> : (
        <>
          <FooterScene showBird={false} />
          <div className="hail-footer-invite">
            <div className="hail-footer-invite-bird"><PixelBird /></div>
            <div className="hail-footer-invite-copy">
              <h2>Parcel Stack</h2>
              <p>Drop each parcel onto the stack.</p>
            </div>
            <div className="hail-footer-invite-actions">
              <button ref={launcher} className="hail-footer-play" type="button" aria-disabled={opening}
                aria-label={opening ? undefined : "Play Parcel Stack"}
                onClick={() => void open({ kind: "game", game: DEFAULT_GAME }, "play")}>
                {opening ? "Opening games…" : "Play"}
              </button>
              <button ref={chooseButton} className="hail-footer-choose" type="button" aria-disabled={opening}
                onClick={() => void open({ kind: "game", game: DEFAULT_GAME }, "choose")}>Choose a game</button>
            </div>
            {failed && <p className="hail-footer-play-note" role="status">Couldn’t open the games. Try again.</p>}
          </div>
        </>
      )}
    </div>
  );
}
