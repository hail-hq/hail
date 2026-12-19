"use client";

import { useEffect, useRef, useState, type ComponentType, type RefObject } from "react";
import { FooterScene } from "../FooterScene";
import { useArcadeSpace } from "./activation";
import { ARCADE_ANCHOR, ARCADE_GAMES, arcadeView, DEFAULT_GAME, findArcadeGame, type ArcadeView, type GameId } from "./catalog";

type Panel = ComponentType<{
  initial: ArcadeView; autoPlay: boolean; chooseGame: (game: GameId) => void; close: () => void;
  challengeBox: RefObject<HTMLDivElement | null>;
}>;

export function ArcadeLauncher() {
  const [panel, setPanel] = useState<{ Game: Panel; view: ArcadeView; autoPlay: boolean } | null>(null);
  const [chosenGame, setChosenGame] = useState<GameId | "">("");
  const [opening, setOpening] = useState(false);
  const [failed, setFailed] = useState(false);
  const pending = useRef(false);
  const launcher = useRef<HTMLButtonElement>(null);
  const wrapper = useRef<HTMLDivElement>(null);
  const challengeBox = useRef<HTMLDivElement>(null);
  const invitation = useRef<HTMLDivElement>(null);
  const game = findArcadeGame(chosenGame || DEFAULT_GAME) ?? ARCADE_GAMES[0];

  async function open(view: ArcadeView, autoPlay = false) {
    if (pending.current) return;
    pending.current = true;
    setFailed(false);
    setOpening(true);
    try {
      const { default: Game } = await import("./Arcade");
      setPanel({ Game, view, autoPlay });
    } catch {
      setFailed(true);
    } finally {
      pending.current = false;
      setOpening(false);
    }
  }

  const play = () => { void open({ kind: "game", game: game.id }, true); };
  useArcadeSpace(wrapper, !panel && !opening, play);

  useEffect(() => {
    const linked = arcadeView(new URLSearchParams(window.location.search).get("footer-game"));
    if (!linked || window.location.pathname !== "/") return;
    // The shared link still targets the footer while the game module loads.
    const frame = requestAnimationFrame(() => { void open(linked); });
    return () => cancelAnimationFrame(frame);
  }, []);

  useEffect(() => {
    if (panel) wrapper.current?.scrollIntoView({ block: "nearest" });
  }, [panel]);

  // With a mouse, the tag waits in the scene's corner and follows the pointer while it is over the scene.
  useEffect(() => {
    const area = invitation.current;
    const tag = launcher.current;
    if (!area || !tag) return;
    // Over the tag's own corner it stays put, so it can be clicked like any button. The corner is kept
    // relative to the scene, so a scroll does not move it.
    let corner = { left: 0, top: 0, right: 0, bottom: 0 };
    function measureCorner() {
      if (!area || !tag || tag.hasAttribute("data-following")) return;
      const box = area.getBoundingClientRect();
      const rect = tag.getBoundingClientRect();
      corner = { left: rect.left - box.left, top: rect.top - box.top, right: rect.right - box.left, bottom: rect.bottom - box.top };
    }
    function follow(event: PointerEvent) {
      if (!area || !tag) return;
      if (event.pointerType !== "mouse") return;
      measureCorner();
      const box = area.getBoundingClientRect();
      const x = event.clientX - box.left;
      const y = event.clientY - box.top;
      if (x >= corner.left - 8 && x <= corner.right + 8 && y >= corner.top - 8 && y <= corner.bottom + 8) {
        tag.removeAttribute("data-following");
        return;
      }
      tag.style.setProperty("--tag-x", `${x}px`);
      tag.style.setProperty("--tag-y", `${y}px`);
      tag.toggleAttribute("data-flip", x > box.width - tag.offsetWidth - 40);
      // Near the bottom of the page, the tag goes above the pointer instead of past the page end.
      tag.toggleAttribute("data-flip-up", y > box.height - tag.offsetHeight - 20);
      tag.setAttribute("data-following", "");
    }
    const park = () => tag.removeAttribute("data-following");
    area.addEventListener("pointermove", follow);
    area.addEventListener("pointerleave", park);
    return () => {
      area.removeEventListener("pointermove", follow);
      area.removeEventListener("pointerleave", park);
    };
  }, [panel]);

  function close() {
    setPanel(null);
    requestAnimationFrame(() => launcher.current?.focus());
  }

  return (
    <div id={ARCADE_ANCHOR} className="hail-footer-arcade" ref={wrapper}>
      <FooterScene showBird={!panel} />
      {panel ? <panel.Game initial={panel.view} autoPlay={panel.autoPlay} chooseGame={setChosenGame} close={close} challengeBox={challengeBox} /> : (
        <div className="hail-footer-invitation" ref={invitation} onClick={(event) => {
          if (event.target instanceof Element && !event.target.closest("button")) play();
        }}>
          <button ref={launcher} className="hail-footer-play-tag" type="button" aria-disabled={opening}
            aria-keyshortcuts="Space" onClick={play}>
            {opening ? "Opening games…" : "Play a game?"}
          </button>
          {failed && <p className="hail-footer-play-note" role="status">Couldn’t open the games. Try again.</p>}
        </div>
      )}
      {/* Cloudflare shows its bot check here only when it needs a click. It stays after Close, so a
          score still posting can finish. */}
      <div className="hail-footer-challenge" ref={challengeBox} />
    </div>
  );
}
