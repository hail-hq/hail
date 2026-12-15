"use client";

import { useEffect, useRef, useState, type ComponentType } from "react";
import { FooterScene } from "../FooterScene";
import { PixelBird } from "../PixelBird";
import { useArcadeSpace } from "./activation";
import { ARCADE_ANCHOR, ARCADE_GAMES, arcadeView, DEFAULT_GAME, findArcadeGame, type ArcadeView, type GameId } from "./catalog";

type Panel = ComponentType<{ initial: ArcadeView; autoPlay: boolean; chooseGame: (game: GameId) => void; close: () => void }>;

export function ArcadeLauncher() {
  const [panel, setPanel] = useState<{ Game: Panel; view: ArcadeView; autoPlay: boolean } | null>(null);
  const [chosenGame, setChosenGame] = useState<GameId | "">("");
  const [opening, setOpening] = useState(false);
  const [failed, setFailed] = useState(false);
  const pending = useRef(false);
  const launcher = useRef<HTMLButtonElement>(null);
  const wrapper = useRef<HTMLDivElement>(null);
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
    const area = wrapper.current;
    if (!panel || !area) return;
    area.scrollIntoView({ block: "nearest" });
    if (!document.querySelector(".cookie-banner") || typeof IntersectionObserver !== "function") return;

    const observer = new IntersectionObserver(([entry]) => {
      area.toggleAttribute("data-keep-board-clear", entry.isIntersecting);
    });
    observer.observe(area);
    return () => {
      observer.takeRecords();
      observer.disconnect();
      area.removeAttribute("data-keep-board-clear");
    };
  }, [panel]);

  function close() {
    setPanel(null);
    requestAnimationFrame(() => launcher.current?.focus());
  }

  return (
    <div id={ARCADE_ANCHOR} className="hail-footer-arcade" ref={wrapper}>
      <FooterScene showBird={false} />
      {panel ? <panel.Game initial={panel.view} autoPlay={panel.autoPlay} chooseGame={setChosenGame} close={close} /> : (
        <div className="hail-footer-invitation" onClick={(event) => {
          if (event.target instanceof Element && !event.target.closest("button, select")) play();
        }}>
          <div className="hail-footer-invite">
            <div className="hail-footer-invite-bird"><PixelBird /></div>
            <div className="hail-footer-invite-actions">
              <div className="hail-footer-picker-frame">
                <select className="hail-footer-game-picker" aria-label="Choose a game" value={chosenGame} disabled={opening}
                  onChange={(event) => setChosenGame(findArcadeGame(event.target.value)?.id ?? "")}>
                  <option value="">Choose a game</option>
                  {ARCADE_GAMES.map((option) => <option key={option.id} value={option.id}>{option.name}</option>)}
                </select>
              </div>
              <button ref={launcher} className="hail-footer-play" type="button" aria-disabled={opening}
                aria-label={opening ? undefined : `Play ${game.name}`}
                aria-keyshortcuts="Space" onClick={play}>
                {opening ? "Opening games…" : "Play"}
              </button>
              <p className="hail-footer-start-hint">
                <span>Press <kbd>Space</kbd>{" "}or click the scene to play</span>
                <span>Tap the scene to play</span>
              </p>
            </div>
            {failed && <p className="hail-footer-play-note" role="status">Couldn’t open the games. Try again.</p>}
          </div>
        </div>
      )}
    </div>
  );
}
