"use client";

import { Component, useCallback, useEffect, useEffectEvent, useLayoutEffect, useRef, useState, type KeyboardEvent, type PointerEvent, type ReactNode, type RefObject } from "react";
import {
  ARCADE_API, ARCADE_GAMES, ARCADE_TELEMETRY, arcadeScoreUnit, DEFAULT_GAME, findArcadeGame, GAMES_VERSION, getArcadeContext, isPublicScore,
  type ArcadeView, type GameId, type PublicScore,
} from "./catalog";
import { clamp, createRound, HEIGHT, PADDLE_LEFT, PADDLE_RIGHT, PADDLE_STOP, WIDTH, type Command, type Round } from "./engine";
import { PixelBirdShape } from "../FooterScene";
import { GameCursor } from "./GameCursor";
import { arcadeDrawing } from "./draw";
import { useArcadeSpace } from "./activation";
import { challengeToken, loadChallenge } from "./challenge";
import { playArcadeRound, type ControlSource } from "./play-round";
import { Leaderboard, Score } from "./Results";
import styles from "./arcade.module.css";

type Mode = "ready" | "playing" | "paused" | "result";
type Ticket = { ticket: string; nickname: string; seed: number; challenge?: string | null };
type Saved = { best: PublicScore; improved: boolean };
type Session = {
  roundId: string; game: GameId; played: boolean;
  ticket: Ticket | null; controller: ReturnType<typeof playArcadeRound>;
};
type Summary = { title: string; score: number };
type PaddleKey = "ArrowLeft" | "ArrowRight";

type ApiResult<T> = { data: T | null; retryable: boolean; status: number };

async function withTimeout<T>(duration: number, run: (signal: AbortSignal) => Promise<T>) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), duration);
  try {
    return await run(controller.signal);
  } finally {
    window.clearTimeout(timer);
  }
}

async function request<T>(data: Record<string, unknown>, timeout = 5500): Promise<ApiResult<T>> {
  try {
    return await withTimeout(timeout, async (signal) => {
      const response = await fetch(data.action === "play" ? ARCADE_TELEMETRY : ARCADE_API, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...data, ...getArcadeContext() }),
        signal,
      });
      return { data: response.ok ? await response.json() as T : null, retryable: response.status === 429 || response.status >= 500, status: response.status };
    });
  } catch {
    return { data: null, retryable: true, status: 0 };
  }
}

// A quick game switch can start again before the first response sets the cookie.
let ticketQueue: Promise<ApiResult<Ticket> | null> = Promise.resolve(null);
function startTicket(game: GameId) {
  ticketQueue = ticketQueue.then(async () => {
    const start = () => request<Ticket>({ action: "start", game, version: GAMES_VERSION }, 3200);
    if (!navigator.locks) return start();
    // Wait for another tab to receive the shared player cookie before asking for a ticket.
    return withTimeout(3200, (signal) => navigator.locks.request("hail-arcade-ticket", { signal }, start)).catch(start);
  });
  return ticketQueue;
}

function release(activeSession: Session, control: ControlSource, cancel = false) {
  if (activeSession.game === "rooftop-hop") activeSession.controller.input(cancel ? 2 : 0, control);
  if (activeSession.game === "return-to-thunder") activeSession.controller.input(PADDLE_STOP, control);
}

type ArcadeProps = {
  initial: ArcadeView; autoPlay: boolean; chooseGame: (game: GameId) => void; close: () => void;
  /** The launcher owns this box, so a bot check still running after Close can finish and post the score. */
  challengeBox: RefObject<HTMLDivElement | null>;
};

function Arcade({ initial, autoPlay, chooseGame, close, challengeBox }: ArcadeProps) {
  const [gameId, setGame] = useState(initial.kind === "score" ? DEFAULT_GAME : initial.game);
  const [view, setView] = useState(initial);
  const [shownScore, setShownScore] = useState<PublicScore>();

  const game = findArcadeGame(gameId) ?? ARCADE_GAMES[0];
  const [mode, setMode] = useState<Mode>("ready");
  const [summary, setSummary] = useState<Summary | null>(null);
  const [preparing, setPreparing] = useState(false);
  const [practice, setPractice] = useState<"offline" | "stale" | null>(null);
  const [nickname, setNickname] = useState("");
  const [saved, setSaved] = useState<Saved | null>(null);
  const [saveState, setSaveState] = useState<"pending" | "failed" | "rejected" | null>(null);
  const [retrySave, setRetrySave] = useState<(() => void) | null>(null);
  const [error, setError] = useState("");
  const canvas = useRef<HTMLCanvasElement>(null);
  const mascot = useRef<SVGSVGElement>(null);
  const panel = useRef<HTMLElement>(null);
  const roundTools = useRef<HTMLDivElement>(null);
  const stage = useRef<HTMLDivElement>(null);
  const start = useRef<HTMLButtonElement>(null);
  const picker = useRef<HTMLSelectElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const pauseButton = useRef<HTMLButtonElement>(null);
  const endButton = useRef<HTMLButtonElement>(null);
  const followPlay = useRef(true);
  const previousView = useRef(view.kind);
  const scoreOutput = useRef<HTMLSpanElement>(null);
  const timeOutput = useRef<HTMLSpanElement>(null);
  const active = useRef<Session | null>(null);
  const endedAt = useRef(-Infinity);
  const lastRound = useRef("");
  const pointer = useRef<number | null>(null);
  const paddleKeys = useRef<PaddleKey[]>([]);

  function exit() {
    active.current?.controller.pause();
    active.current = null;
    pointer.current = null;
    paddleKeys.current = [];
    lastRound.current = "";
    setPreparing(false);
    setPractice(null);
    setMode("ready");
  }

  function select(next: GameId) {
    if (next !== gameId || view.kind === "score") exit();
    chooseGame(next);
    setGame(next);
    setView({ kind: "game", game: next });
    setError("");
  }

  function showBoard(next: GameId) {
    if (mode === "playing") pause();
    setView({ kind: "leaderboard", game: next });
  }

  function showScore(score: PublicScore) {
    setShownScore(score);
    setView({ kind: "score", id: score.id });
  }

  const pause = useCallback((playerRequested = false) => {
    const session = active.current;
    if (!session) return;
    followPlay.current = playerRequested;
    session.controller.pause();
    release(session, "keyboard", true);
    pointer.current = null;
    paddleKeys.current = [];
    setMode("paused");
  }, []);

  useLayoutEffect(() => {
    const returnedToGame = previousView.current !== "game" && view.kind === "game";
    previousView.current = view.kind;
    if (view.kind !== "game") closeButton.current?.focus({ preventScroll: true });
    else if (mode === "playing") {
      active.current?.controller.preview();
      if (followPlay.current) {
        panel.current?.scrollIntoView({ block: "start" });
        stage.current?.focus({ preventScroll: true });
      }
    } else if ((mode === "paused" || mode === "result") && followPlay.current) {
      const focused = document.activeElement;
      if (mode === "result" && !returnedToGame && focused !== stage.current && focused !== document.body) return;
      (mode === "result" ? roundTools.current : start.current)?.scrollIntoView({ block: "nearest" });
      start.current?.focus({ preventScroll: true });
    } else if (mode === "ready" && document.activeElement !== picker.current) {
      start.current?.focus({ preventScroll: true });
    }
  }, [mode, view.kind]);

  useEffect(() => {
    if (mode !== "ready" || view.kind !== "game" || !canvas.current || !mascot.current) return;
    try {
      arcadeDrawing(canvas.current, mascot.current)(createRound(gameId));
    } catch {
      // Starting the game reports an unavailable canvas through the normal error UI.
    }
  }, [gameId, mode, view.kind]);

  useEffect(() => {
    if (view.kind !== "game" || mode !== "playing" || !stage.current) return;
    const hide = () => { if (document.hidden) pause(); };
    const observer = new IntersectionObserver(([entry]) => { if (!entry.isIntersecting) pause(); });
    observer.observe(stage.current);
    document.addEventListener("visibilitychange", hide);
    return () => {
      observer.disconnect();
      document.removeEventListener("visibilitychange", hide);
    };
  }, [mode, pause, view.kind]);

  // The site hides its cookie notice while an open game is in view, so its buttons are always there on
  // the rest of the page. The notice's spacing then stays the same from opening to the first move.
  const gameView = view.kind === "game";
  useEffect(() => {
    const area = panel.current;
    if (!gameView || !area) return;
    const observer = new IntersectionObserver(([entry]) => {
      area.toggleAttribute("data-game-in-view", entry.isIntersecting);
    });
    observer.observe(area);
    return () => {
      observer.disconnect();
      area.removeAttribute("data-game-in-view");
    };
  }, [gameView]);

  useEffect(() => () => {
    active.current?.controller.pause();
    lastRound.current = "";
  }, []);

  async function publish(session: Session, round: Round, commands: Command[]) {
    if (lastRound.current === session.roundId) setSaveState("pending");
    const ticket = session.ticket;
    if (!ticket) return;
    const retry = () => () => { void publish(session, round, commands); };
    // Each try gets a fresh bot check token: Cloudflare accepts a token once.
    const challenge = ticket.challenge && challengeBox.current ? await challengeToken(ticket.challenge, challengeBox.current) : null;
    // A player who starts the next round or picks another game meanwhile still gets this score
    // posted: only the messages below belong to the round on screen.
    if (ticket.challenge && !challenge) {
      if (lastRound.current !== session.roundId) return;
      setSaveState("failed");
      setRetrySave(retry);
      return;
    }
    const { data, retryable, status } = await request<Saved>({ action: "finish", ticket: ticket.ticket, ticks: round.tick, inputs: commands, challenge });
    const result = data && isPublicScore(data.best) && typeof data.improved === "boolean" ? data : null;
    if (lastRound.current !== session.roundId) return;
    const canRetry = retryable || status === 200;
    setSaved(result);
    setSaveState(result ? null : canRetry ? "failed" : "rejected");
    setRetrySave(!result && canRetry ? retry : null);
  }

  async function begin() {
    if (mode === "paused" && active.current) {
      followPlay.current = true;
      active.current.controller.resume();
      setMode("playing");
      return;
    }
    if (!canvas.current || !mascot.current || active.current) return;
    // The last taps of a lost round must not start the next one before the player sees the score.
    if (performance.now() - endedAt.current < 600) return;
    let draw;
    try {
      draw = arcadeDrawing(canvas.current, mascot.current);
    } catch {
      setError("The game could not start. Try playing in another browser.");
      return;
    }

    const roundId = crypto.randomUUID();
    lastRound.current = roundId;
    setSaved(null);
    setSummary(null);
    setSaveState(null);
    setRetrySave(null);
    setError("");
    setPractice(null);
    const controller = playArcadeRound(gameId, {
      render(round, fallen) {
        // A new round or a closed panel takes the canvas over from the closing fall.
        if (lastRound.current !== roundId) return;
        draw(round, fallen);
        const currentScore = `${round.score} ${arcadeScoreUnit(game, round.score)}`;
        const remaining = round.id === "return-to-thunder"
          ? `${round.lives} ${round.lives === 1 ? "life" : "lives"}`
          : "";
        if (scoreOutput.current?.textContent !== currentScore && scoreOutput.current) scoreOutput.current.textContent = currentScore;
        if (timeOutput.current?.textContent !== remaining && timeOutput.current) timeOutput.current.textContent = remaining;
      },
      firstControl(input) {
        session.played = true;
        if (session.ticket) void request({ action: "play", ticket: session.ticket.ticket, input });
      },
      finish(round, commands) {
        active.current = null;
        endedAt.current = performance.now();
        const focused = document.activeElement;
        followPlay.current = focused === stage.current || focused === pauseButton.current || focused === endButton.current;
        setSummary({ title: round.result ?? "Round complete", score: round.score });
        setMode("result");
        if (session.played && session.ticket) void publish(session, round, commands);
      },
    });
    const session: Session = { roundId, game: gameId, played: false, ticket: null, controller };
    active.current = session;
    followPlay.current = true;
    controller.resume();
    setPreparing(true);
    setMode("playing");

    const ticketResponse = await startTicket(gameId);
    if (active.current !== session) return;
    const received = ticketResponse?.data;
    const ticket = received && typeof received.ticket === "string" &&
      typeof received.nickname === "string" && Number.isInteger(received.seed) ? received : null;
    session.ticket = ticket;
    setPreparing(false);
    setPractice(ticket ? null : ticketResponse?.status === 409 ? "stale" : "offline");
    if (ticket) setNickname(ticket.nickname);
    // Fetch the bot check while the round runs, so posting the score does not wait for it.
    if (ticket?.challenge) loadChallenge().catch(() => {});
    controller.prepare(ticket?.seed);
  }

  const beginOnOpen = useEffectEvent(() => { void begin(); });
  useArcadeSpace(stage, view.kind === "game" && mode !== "playing", () => { void begin(); });

  useEffect(() => {
    const frame = requestAnimationFrame(() => {
      if (autoPlay) beginOnOpen();
      else {
        picker.current?.scrollIntoView({ block: "nearest" });
        picker.current?.focus({ preventScroll: true });
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [autoPlay]);

  function keys(e: KeyboardEvent<HTMLDivElement>, pressed: boolean) {
    const session = active.current;
    if (!session || mode !== "playing" || e.target !== e.currentTarget || (pressed && (e.altKey || e.metaKey || e.ctrlKey))) return;
    if (pressed && (e.code === "Escape" || e.code === "KeyP")) {
      e.preventDefault();
      pause(true);
      return;
    }
    if (session.game === "return-to-thunder") {
      if (e.code !== "ArrowLeft" && e.code !== "ArrowRight") return;
      e.preventDefault();
      if (e.repeat) return;
      const key = e.code;
      const oldDirection = paddleKeys.current.at(-1);
      paddleKeys.current = paddleKeys.current.filter((held) => held !== key);
      if (pressed) paddleKeys.current.push(key);
      const currentDirection = paddleKeys.current.at(-1);
      if (currentDirection !== oldDirection) {
        const command = currentDirection === "ArrowLeft" ? PADDLE_LEFT : currentDirection === "ArrowRight" ? PADDLE_RIGHT : PADDLE_STOP;
        session.controller.input(command, "keyboard");
      }
      return;
    }
    if (e.code !== "Space") return;
    e.preventDefault();
    if (e.repeat) return;
    if (pressed) session.controller.input(1, "keyboard");
    else if (session.game !== "parcel-stack") release(session, "keyboard");
  }

  function locationInGame(e: PointerEvent) {
    const bounds = canvas.current?.getBoundingClientRect();
    return bounds ? Math.round(clamp((e.clientX - bounds.left) * WIDTH / bounds.width, 0, WIDTH)) : WIDTH / 2;
  }

  function controlSource(e: PointerEvent): ControlSource {
    return e.pointerType === "touch" || e.pointerType === "pen" ? e.pointerType : "mouse";
  }

  function pointerDown(e: PointerEvent<HTMLDivElement>) {
    const session = active.current;
    if (!session || mode !== "playing" || !e.isPrimary || e.button !== 0) return;
    if (e.target !== canvas.current && (e.pointerType !== "mouse" || e.target !== e.currentTarget)) return;
    e.preventDefault();
    pointer.current = e.pointerId;
    e.currentTarget.setPointerCapture(e.pointerId);
    e.currentTarget.focus({ preventScroll: true });
    session.controller.input(session.game === "return-to-thunder" ? locationInGame(e) : 1, controlSource(e));
  }

  function pointerMove(e: PointerEvent<HTMLDivElement>) {
    const session = active.current;
    if (!session || mode !== "playing" || session.game !== "return-to-thunder" ||
      (pointer.current !== e.pointerId && (e.pointerType !== "mouse" ||
        (e.target !== canvas.current && e.target !== e.currentTarget)))) return;
    session.controller.input(locationInGame(e), controlSource(e));
  }

  function pointerEnd(e: PointerEvent<HTMLDivElement>, cancelled = false) {
    const session = active.current;
    if (!session || pointer.current !== e.pointerId) return;
    pointer.current = null;
    if (session.game !== "return-to-thunder") release(session, controlSource(e), cancelled);
  }

  const gameOpen = view.kind === "game";
  // A round without a point is saved but is not a best score to show or share.
  const best = saved && saved.best.score > 0 ? saved : null;
  return (
    <section className={gameOpen ? styles.gamePanel : styles.otherPanel} aria-label="Footer games"
      data-scene-playing={gameOpen ? "" : undefined} ref={panel}>
      <span className={styles.sprite} aria-hidden="true">
        <svg ref={mascot} viewBox="0 0 64 56" width="64" height="56" xmlns="http://www.w3.org/2000/svg" color="#1665ff" shapeRendering="crispEdges"><PixelBirdShape /></svg>
      </span>
      <div className={`${styles.tools} ${styles.topTools}`}>
        <div className={`${styles.toolbar} ${gameOpen ? styles.gameToolbar : ""}`}>
          {gameOpen ? (
            <>
              <div className={`hail-footer-picker-frame ${styles.picker}`}>
                <select ref={picker} className="hail-footer-game-picker" aria-label="Choose a game" value={gameId}
                  onChange={(e) => { const next = findArcadeGame(e.target.value); if (next) select(next.id); }}>
                  {ARCADE_GAMES.map((option) => <option key={option.id} value={option.id}>{option.name}</option>)}
                </select>
              </div>
              {mode === "playing"
                ? <button className={styles.secondary} type="button" ref={pauseButton} onClick={() => pause(true)}>Pause</button>
                : mode !== "result" && <button className={styles.primary} type="button" onClick={begin} ref={start}
                    aria-label={mode === "ready" ? `Play ${game.name}` : undefined}>
                  {mode === "paused" ? "Resume" : "Play"}
                </button>}
            </>
          ) : view.kind === "leaderboard" && <button className={styles.secondary} type="button" onClick={() => {
            followPlay.current = true;
            setView({ kind: "game", game: gameId });
          }}>Back to game</button>}
          <button type="button" className={styles.secondary} ref={closeButton} aria-label="Close footer games" onClick={() => { exit(); close(); }}>Close</button>
        </div>
        {view.kind === "leaderboard" && <Leaderboard key={view.game} game={view.game} showScore={showScore} />}
        {view.kind === "score" && <Score key={view.id} id={view.id} initial={shownScore} play={select} board={showBoard} back={() => select(gameId)} />}
      </div>
      <div className={styles.playfield} hidden={!gameOpen}>
        <div className={styles.hud}>
          <span className={styles.score} ref={scoreOutput}>{mode === "ready" ? `0 ${arcadeScoreUnit(game, 0)}` : undefined}</span>
          <div className={styles.hint}><span>{game.keyboard}</span><span>{game.touch}</span></div>
          <span className={styles.lives} ref={timeOutput} key={`${gameId}:${mode === "ready"}`} />
        </div>
        {/* Fast taps on one spot are how the games are played. PostHog's autocapture would log
            them as clicks and rage clicks, which bill events and fake frustration in replays. */}
        <div className={`${styles.stage} ph-no-autocapture ph-no-rageclick`} data-mode={gameOpen ? mode : undefined} data-game={game.id}
          tabIndex={gameOpen && mode === "playing" ? 0 : -1}
          ref={stage} role="group" aria-label={`${game.name} play area. ${game.keyboard}.`}
          onKeyDown={(e) => keys(e, true)} onKeyUp={(e) => keys(e, false)}
          onPointerDown={pointerDown} onPointerMove={pointerMove} onPointerUp={(e) => pointerEnd(e)}
          onPointerCancel={(e) => pointerEnd(e, true)} onLostPointerCapture={(e) => pointerEnd(e, true)}
          onBlur={() => {
            paddleKeys.current = [];
            if (mode === "playing" && active.current) release(active.current, "keyboard", true);
          }}>
          <canvas width={WIDTH} height={HEIGHT} ref={canvas} aria-hidden="true" className={styles.canvas} />
          {gameOpen && mode === "playing" && game.id !== "return-to-thunder" && <GameCursor />}
          {preparing && <span className={styles.preparing} role="status">Starting…</span>}
          {gameOpen && mode !== "playing" && <div className={styles.stageStart} aria-hidden="true" onClick={() => { void begin(); }}>
            <GameCursor action={mode === "result" ? "play again" : mode === "paused" ? "resume" : "play"} />
          </div>}
        </div>
      </div>
      {/* Stays mounted on the leaderboard, so a bot check still running can finish. */}
      <div className={`${styles.tools} ${styles.roundTools}`} ref={roundTools} hidden={!gameOpen}>
        {mode === "result" && summary && <p className={styles.summary} role="status">
          <strong>{summary.title}.</strong> {summary.score} {arcadeScoreUnit(game, summary.score)}
        </p>}
        <div className={styles.gameTools}>
          {mode === "result" && <button className={styles.primary} type="button" onClick={begin} ref={start}>Play again</button>}
          <button className={styles.secondary} type="button" onClick={() => showBoard(gameId)}>Leaderboard</button>
          {(mode === "playing" || mode === "paused") && <button className={styles.secondary} type="button" ref={endButton} onClick={exit}>End round</button>}
          {mode === "result" && (best || saveState === "pending") && (
            <button className={styles.secondary} type="button" disabled={!best}
              onClick={() => { if (best) showScore(best.best); }}>Share best</button>
          )}
          {mode === "result" && saveState === "failed" && retrySave && <button className={styles.secondary} type="button" onClick={retrySave}>Retry score</button>}
        </div>
        {(mode === "ready" || mode === "paused") && <p className={styles.hint}>{game.goal}</p>}
        <p className={styles.note} role="status">
          {error || (mode === "result" && saveState === "failed" ? "We couldn’t post your score." :
            mode === "result" && saveState === "rejected" ? "This round could not be verified. Play again to post a score." :
            mode === "result" && saveState === "pending" ? "Posting your score…" :
            mode === "result" && best ? `${best.improved ? "New best" : "Best"} for ${best.best.nickname}: ${best.best.score}` :
            practice === "stale" ? "Reload to post scores with the new game version." :
            practice ? "Scores are unavailable. This is a practice round." :
            nickname && mode !== "ready" ? `Playing as ${nickname}` : "Your best scores appear publicly with a random nickname.")}
        </p>
      </div>
    </section>
  );
}

class FooterGameBoundary extends Component<{ children: ReactNode; close: () => void }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch() {
    console.warn("[footer games] Game view could not render");
  }

  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div className={styles.otherPanel}>
        <div className={styles.tools}>
          <p role="status">The game stopped. Close it and try again.</p>
          <button type="button" className={styles.secondary} onClick={this.props.close}>Close footer games</button>
        </div>
      </div>
    );
  }
}

export default function FooterGames(props: ArcadeProps) {
  return <FooterGameBoundary close={props.close}><Arcade {...props} /></FooterGameBoundary>;
}
