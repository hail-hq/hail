"use client";

import { useEffect, useState } from "react";
import { ARCADE_API, arcadeImagePath, findArcadeGame, isPublicScore, type GameId, type PublicScore } from "./catalog";
import { ArcadeShare } from "./Share";
import styles from "./arcade.module.css";

function useResults<T>(path: string, initial?: T) {
  const [value, setValue] = useState<T | null | undefined>(initial);
  useEffect(() => {
    if (initial !== undefined) return;
    const controller = new AbortController();
    void fetch(path, { signal: controller.signal })
      .then(async (response) => setValue(response.ok ? await response.json() as T : null))
      .catch(() => { if (!controller.signal.aborted) setValue(null); });
    return () => controller.abort();
  }, [path, initial]);
  return value;
}

export function Leaderboard({ game: gameId, showScore }: { game: GameId; showScore: (score: PublicScore) => void }) {
  const [sharing, setSharing] = useState(false);
  const result = useResults<{ scores: PublicScore[] }>(`${ARCADE_API}?leaderboard=${gameId}`);
  const game = findArcadeGame(gameId);
  if (!game) return null;
  const scores = Array.isArray(result?.scores) && result.scores.every((score) => isPublicScore(score) && score.game === gameId)
    ? result.scores : null;
  return (
    <section className={styles.results} aria-label={`${game.name} leaderboard`}>
      <h2>{game.name} leaderboard</h2>
      {result === undefined && <div className={styles.skeleton} role="status" aria-label="Getting scores" />}
      {result !== undefined && !scores && <p>Scores are unavailable right now.</p>}
      {scores?.length === 0 && <p>Play to post the first score.</p>}
      {!!scores?.length && <ol className={styles.ranks}>
        {scores.map((score) => <li key={score.id}>
          <button className={styles.scoreRow} type="button" onClick={() => showScore(score)}>
            <span>{score.nickname}</span><strong>{score.score}</strong>
          </button>
        </li>)}
      </ol>}
      {sharing
        ? <ArcadeShare game={gameId} target={gameId} view={{ kind: "leaderboard", game: gameId }} text={`Can you top the ${game.name} leaderboard?`} />
        : <button type="button" className={styles.secondary} onClick={() => setSharing(true)}>Share leaderboard</button>}
    </section>
  );
}

export function Score({ id, initial, play, board, back }: {
  id: string; initial?: PublicScore; play: (game: GameId) => void; board: (game: GameId) => void; back: () => void;
}) {
  const [loaded] = useState(initial ? { score: initial } : undefined);
  const result = useResults<{ score: PublicScore }>(`${ARCADE_API}?score=${id}`, loaded);
  if (result === undefined) return <div className={styles.skeleton} role="status" aria-label="Getting score" />;
  if (!isPublicScore(result?.score)) return (
    <section className={styles.results} aria-label="High score">
      <p role="status">This score is unavailable.</p>
      <button className={styles.primary} type="button" onClick={back}>Back to game</button>
    </section>
  );
  const { score } = result;
  const game = findArcadeGame(score.game);
  if (!game) return null;
  return (
    <section className={styles.results} aria-label={`${game.name} high score`}>
      <h2>{game.name} high score</h2>
      <div className={styles.scorecard}>
        {/* The endpoint supplies the original PNG for sharing and downloading. */}
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={arcadeImagePath(id, "post", score.score)} width={1080} height={1080} alt={`${score.nickname} scored ${score.score}`} />
        <div>
          <p><strong>{score.nickname}</strong> scored <strong>{score.score}</strong>.</p>
          <div className={styles.share}>
            <button className={styles.primary} type="button" onClick={() => play(game.id)}>Beat this score</button>
            <button className={styles.secondary} type="button" onClick={() => board(game.id)}>Leaderboard</button>
          </div>
          <ArcadeShare game={game.id} target={id} score={score.score} view={{ kind: "score", id }} text={`Think you can beat ${score.score} in ${game.name}?`} />
        </div>
      </div>
    </section>
  );
}
