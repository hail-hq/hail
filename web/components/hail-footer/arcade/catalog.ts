import { getStoredCookieConsent } from "./cookie-consent";

export const ARCADE_GAMES = [
  {
    id: "parcel-stack", name: "Parcel Stack", goal: "Stack the moving parcels. Line up the edges for a perfect drop.",
    keyboard: "Press Space or click the play area to drop", touch: "Tap the play area to drop", scoreLabel: "parcels",
  },
  {
    id: "rooftop-hop", name: "Rooftop Hop", goal: "Land on the next roof. The longer you hold, the farther you jump.",
    keyboard: "Hold Space or the left mouse button. Release to jump", touch: "Touch and hold. Release to jump", scoreLabel: "roofs",
  },
  {
    id: "return-to-thunder", name: "Return to Thunder", goal: "Bounce the hailstone off your paddle to break the storm clouds.",
    keyboard: "Move left or right with the mouse or arrow keys", touch: "Drag left or right to move the paddle", scoreLabel: "blocks",
  },
  {
    id: "wind-tunnel", name: "Wind Tunnel", goal: "Fly through the gaps. Hold to climb and release to glide down.",
    keyboard: "Hold Space or the left mouse button to climb", touch: "Touch and hold to climb", scoreLabel: "gates",
  },
] as const;

export type ArcadeGame = (typeof ARCADE_GAMES)[number];
export type GameId = ArcadeGame["id"];
export type PublicScore = { id: string; game: GameId; nickname: string; score: number };
export const DEFAULT_GAME = "parcel-stack" satisfies GameId;
// Bump when clients and the server replay a round differently.
export const GAMES_VERSION = 3;
export const ARCADE_ANCHOR = "footer-arcade";
// The Turnstile action the browser signs and the server expects on a finished round.
export const ARCADE_CHALLENGE_ACTION = "arcade_finish";
export const ARCADE_API = "/api/arcade";
export const ARCADE_TELEMETRY = `${ARCADE_API}?telemetry`;

export function findArcadeGame(id: unknown) {
  return ARCADE_GAMES.find((game) => game.id === id);
}

export type ArcadeView = { game: GameId; kind: "game" } | { game: GameId; kind: "leaderboard" } | { id: string; kind: "score" };

export function arcadeView(value: unknown): ArcadeView | null {
  if (typeof value !== "string") return null;
  const [kind, target] = value.split(".");
  if (kind === "score" && validScoreId(target ?? "")) return { kind, id: target };
  const game = findArcadeGame(target);
  return game && (kind === "game" || kind === "leaderboard") ? { kind, game: game.id } : null;
}

export function validScoreId(value: string) {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value);
}

export function isPublicScore(value: unknown): value is PublicScore {
  if (!value || typeof value !== "object") return false;
  const score = value as Partial<PublicScore>;
  return typeof score.id === "string" && validScoreId(score.id) &&
    Boolean(findArcadeGame(score.game)) && typeof score.nickname === "string" &&
    typeof score.score === "number" && Number.isSafeInteger(score.score) && score.score >= 0;
}

export function arcadeSharePath(view: ArcadeView) {
  const target = view.kind === "score" ? view.id : view.game;
  return `/?footer-game=${view.kind}.${target}#${ARCADE_ANCHOR}`;
}

export function arcadeImagePath(target: string, format: "og" | "post" | "story" = "og", score?: number) {
  const version = score === undefined ? "" : `&score=${score}`;
  return `${ARCADE_API}/image/${target}?format=${format}${version}`;
}

export function arcadeScoreUnit(game: ArcadeGame, score: number) {
  return score === 1 ? game.scoreLabel.slice(0, -1) : game.scoreLabel;
}

export function getArcadeSource() {
  const path = window.location.pathname;
  return /^\/docs(?:\/|$)/.test(path) ? "docs" : /^\/costs(?:\/|$)/.test(path) ? "costs" : "website";
}

export function getArcadeContext() {
  const source = getArcadeSource();
  try {
    return { source, analytics: getStoredCookieConsent() !== "declined" };
  } catch {
    return { source, analytics: false };
  }
}
