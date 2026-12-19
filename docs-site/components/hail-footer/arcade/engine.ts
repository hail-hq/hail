import type { GameId } from "./catalog";

export const WIDTH = 360;
export const HEIGHT = 200;
export const TICKS_PER_SECOND = 60;
// Rounds run until the player fails. This stop only bounds the server replay and the upload.
export const MAX_TICKS = TICKS_PER_SECOND * 600;
export const PADDLE_LEFT = -1;
export const PADDLE_RIGHT = -2;
export const PADDLE_STOP = -3;
export const THUNDER_PADDLE_Y = 175;
export const THUNDER_PADDLE_HALF_WIDTH = 27;
export const THUNDER_BALL_RADIUS = 4;
export const WIND_PLAYER_X = 67;
export const WIND_CONTACT_WIDTH = 18;
export const WIND_PLAYER_HALF_HEIGHT = 9;
export const WIND_GROUND = 188;
export type Command = [tick: number, input: number];

const DT = 1 / TICKS_PER_SECOND;

export function clamp(value: number, min: number, max: number) {
  return Math.max(min, Math.min(value, max));
}

type Base = { score: number; tick: number; result: string | null; course: number };

// The browser and score replay use the same signed course seed. The course grows as the
// player advances, always in the same order, so both sides draw the same values.
function nextCourse(game: { course: number }) {
  game.course = (Math.imul(game.course, 1664525) + 1013904223) >>> 0;
  return game.course / 2 ** 32;
}

type Parcel = { x: number; width: number; exact?: boolean };
type Stack = Base & { id: "parcel-stack"; boxes: Parcel[]; elapsed: number };
type Roof = { x: number; width: number };
type Hop = Base & {
  id: "rooftop-hop"; roofs: Roof[]; roof: number; x: number; y: number; charge: number | null;
  flight: { elapsed: number; from: number; distance: number } | null;
};
type Thunder = Base & {
  id: "return-to-thunder"; blocks: { x: number; y: number; hit: boolean }[]; wave: number; lives: number;
  paddle: number; target: number; direction: number; serve: number;
  x: number; y: number; vx: number; vy: number;
};
type Gate = { x: number; center: number; gap: number };
type Wind = Base & { id: "wind-tunnel"; gates: Gate[]; distance: number; y: number; vy: number };
export type Round = Stack | Hop | Thunder | Wind;

// Courses stay this far ahead of the player, enough for every visible roof and gate.
const AHEAD = 4;
// One flap lifts the bird about 23 px, a third of the narrowest gap.
const WIND_FLAP = -170;
const WIND_GRAVITY = 640;
const WIND_FALL_SPEED = 240;
// Above this speed the next gap can be out of reach.
const WIND_TOP_SPEED = 205;

function thunderBlocks() {
  return Array.from({ length: 18 }, (_, index) => ({
    x: 50 + (index % 6) * 52,
    y: 46 + Math.floor(index / 6) * 19,
    hit: false,
  }));
}

function approach(game: Stack) {
  return (nextCourse(game) - .5) * .9;
}

function extendRoofs(game: Hop) {
  while (game.roofs.length <= game.roof + AHEAD) {
    const count = game.roofs.length;
    game.roofs.push({ x: game.roofs[count - 1].x + 94 + nextCourse(game) * 55, width: Math.max(26, 48 - count * 1.1) });
  }
}

function extendGates(game: Wind) {
  while (game.gates.length <= game.score + AHEAD) {
    const index = game.gates.length;
    game.gates.push({
      x: 217 + index * 122,
      center: index === 0 ? 100 : 100 + (nextCourse(game) - .5) * 80,
      gap: Math.max(66, 96 - index * 1.5),
    });
  }
}

export function createRound(id: GameId, seed = 28467): Round {
  const base = { score: 0, tick: 0, result: null, course: seed };
  switch (id) {
    case "parcel-stack": {
      const game: Stack = { ...base, id, boxes: [{ x: 127, width: 106 }], elapsed: 0 };
      game.elapsed = approach(game);
      return game;
    }
    case "rooftop-hop": {
      const game: Hop = { ...base, id, roofs: [{ x: 60, width: 58 }], roof: 0, x: 60, y: 142, charge: null, flight: null };
      extendRoofs(game);
      return game;
    }
    case "return-to-thunder": {
      const side = nextCourse(base) < .5 ? -1 : 1;
      const speed = 64 + nextCourse(base) * 24;
      return {
        ...base, id, blocks: thunderBlocks(), wave: 1, lives: 3, paddle: 180, target: 180, direction: 0,
        serve: 36, x: 180, y: 154, vx: side * speed, vy: -119,
      };
    }
    case "wind-tunnel": {
      const game: Wind = { ...base, id, gates: [], distance: 0, y: 100, vy: 0 };
      extendGates(game);
      return game;
    }
  }
}

// The built-in sine may round differently in each browser engine, and the server replay must match
// the browser bit for bit. This uses only + and *, which every engine rounds the same way.
export function courseSine(angle: number) {
  const turn = 2 * Math.PI;
  let x = angle - turn * Math.round(angle / turn);
  if (x > Math.PI / 2) x = Math.PI - x;
  else if (x < -Math.PI / 2) x = -Math.PI - x;
  const x2 = x * x;
  let sum = 1;
  for (let n = 15; n > 1; n -= 2) sum = 1 - x2 / (n * (n - 1)) * sum;
  return x * sum;
}

export function topParcel(game: Stack) {
  return game.boxes[game.boxes.length - 1];
}

export function movingParcel(game: Stack) {
  const { width } = topParcel(game);
  const swing = .5 + courseSine((game.elapsed - .52) * (2.48 + game.score * .12)) * .5;
  return { x: 16 + swing * (WIDTH - 32 - width), width };
}

export function jumpDistance(charge: number) {
  return 72 + charge * 114;
}

export function applyInput(game: Round, value: number): boolean {
  if (game.result) return false;
  switch (game.id) {
    case "parcel-stack": {
      if (value !== 1) return false;
      const next = movingParcel(game);
      const top = topParcel(game);
      const left = Math.max(next.x, top.x);
      const width = Math.min(next.x + next.width, top.x + top.width) - left;
      const exact = Math.abs(next.x - top.x) < 6;
      if (width < 5) game.result = "Parcel missed the stack";
      else {
        game.boxes.push(exact ? { ...top, exact } : { x: left, width, exact });
        game.score++;
        game.elapsed = approach(game);
      }
      return true;
    }
    case "rooftop-hop":
      if (game.flight) return false;
      if (value === 2 && game.charge !== null) {
        game.charge = null;
        return true;
      }
      if (value === 1 && game.charge === null) {
        game.charge = 0;
        return true;
      }
      if (value === 0 && game.charge !== null) {
        game.flight = { elapsed: 0, from: game.x, distance: jumpDistance(game.charge) };
        game.charge = null;
        return true;
      }
      return false;
    case "return-to-thunder":
      if (value >= 0 && value <= WIDTH) {
        game.direction = 0;
        game.target = clamp(value, 26, WIDTH - 26);
      } else if (value === PADDLE_STOP) {
        if (!game.direction) return false;
        game.direction = 0;
        game.target = game.paddle;
      } else if (value === PADDLE_LEFT || value === PADDLE_RIGHT) {
        game.direction = value === PADDLE_LEFT ? -1 : 1;
      } else return false;
      return true;
    case "wind-tunnel":
      if (value !== 1) return false;
      game.vy = WIND_FLAP;
      return true;
  }
}

function advanceHop(game: Hop) {
  if (game.charge !== null) game.charge = Math.min(1, game.charge + DT / .8);
  const flight = game.flight;
  if (!flight) return;
  flight.elapsed += DT;
  const progress = Math.min(1, flight.elapsed / .75);
  game.x = flight.from + flight.distance * progress;
  game.y = 142 - 65 * 4 * progress * (1 - progress);
  if (progress < 1) return;
  const target = game.roofs[game.roof + 1];
  game.flight = null;
  if (Math.abs(game.x - target.x) > target.width / 2 + 3) {
    game.result = "Missed the roof";
    return;
  }
  game.x = target.x;
  game.roof++;
  game.score++;
  extendRoofs(game);
}

// Each new storm hits faster, up to a speed the collision checks still catch.
function thunderTopSpeed(wave: number) {
  return Math.min(320, 190 + wave * 15);
}

function resetServe(game: Thunder) {
  game.serve = 36;
  game.vx = game.lives % 2 ? 77 : -77;
  game.vy = -Math.min(thunderTopSpeed(game.wave), 119 + game.wave * 9);
}

function advanceThunder(game: Thunder) {
  if (game.direction) game.target = game.direction < 0 ? 26 : WIDTH - 26;
  const maxMove = 290 * DT;
  game.paddle += clamp(game.target - game.paddle, -maxMove, maxMove);
  if (game.serve > 0) {
    game.serve--;
    game.x = game.paddle;
    game.y = 153;
    return;
  }

  const oldX = game.x;
  const oldY = game.y;
  game.x += game.vx * DT;
  game.y += game.vy * DT;
  if (game.x <= 9 || game.x >= WIDTH - 9) {
    game.x = clamp(game.x, 9, WIDTH - 9);
    game.vx *= -1;
  }
  if (game.y < 25) {
    game.y = 25;
    game.vy = Math.abs(game.vy);
  }
  const hit = game.blocks.find((block) => !block.hit && Math.abs(game.x - block.x) < 24 && Math.abs(game.y - block.y) < 11);
  if (hit) {
    hit.hit = true;
    game.score++;
    if (Math.abs(oldY - hit.y) >= 11) game.vy *= -1;
    else if (Math.abs(oldX - hit.x) >= 24) game.vx *= -1;
    else game.vy *= -1;
    if (game.blocks.every((block) => block.hit)) {
      game.wave++;
      game.blocks = thunderBlocks();
      resetServe(game);
      return;
    }
  }
  const contactY = THUNDER_PADDLE_Y - THUNDER_BALL_RADIUS;
  const contactWidth = THUNDER_PADDLE_HALF_WIDTH + THUNDER_BALL_RADIUS;
  if (oldY < contactY && game.y >= contactY) {
    const crossing = (contactY - oldY) / (game.y - oldY);
    const contactX = oldX + (game.x - oldX) * crossing;
    if (Math.abs(game.paddle - contactX) <= contactWidth) {
      game.x = contactX;
      game.y = contactY - 1;
      game.vy = -Math.min(thunderTopSpeed(game.wave), Math.abs(game.vy) + 8);
      const redirect = (contactX - game.paddle) * 5.6;
      game.vx = Math.abs(redirect) < 35 ? (redirect < 0 ? -35 : 35) : redirect;
    }
  }
  if (game.y > HEIGHT) {
    if (--game.lives === 0) game.result = "Storm got through";
    else resetServe(game);
  }
}

function advanceWind(game: Wind) {
  game.distance += Math.min(WIND_TOP_SPEED, 130 + game.score * 2) * DT;
  game.vy = Math.min(WIND_FALL_SPEED, game.vy + WIND_GRAVITY * DT);
  game.y = clamp(game.y + game.vy * DT, 12, WIND_GROUND);
  if (game.y === 12) game.vy = 0;

  const gate = game.gates[game.score];
  const x = gate.x - game.distance;
  if (Math.abs(x - WIND_PLAYER_X) < WIND_CONTACT_WIDTH &&
    Math.abs(game.y - gate.center) > gate.gap / 2 - WIND_PLAYER_HALF_HEIGHT) {
    game.result = "Caught a gust";
  } else if (game.y === WIND_GROUND) {
    game.result = "Hit the ground";
  } else if (x < WIND_PLAYER_X - WIND_CONTACT_WIDTH) {
    game.score++;
    extendGates(game);
  }
}

export function stepRound(game: Round) {
  game.tick++;
  if (game.result) return;
  switch (game.id) {
    case "parcel-stack": game.elapsed += DT; break;
    case "rooftop-hop": advanceHop(game); break;
    case "return-to-thunder": advanceThunder(game); break;
    case "wind-tunnel": advanceWind(game); break;
  }
  if (!game.result && game.tick >= MAX_TICKS) game.result = "Time up";
}

export function replayRound(id: GameId, ticks: number, inputs: unknown, seed?: number) {
  if (!Number.isInteger(ticks) || ticks < 1 || ticks > MAX_TICKS || !Array.isArray(inputs) || !inputs.length || inputs.length > ticks) return null;
  const game = createRound(id, seed);
  let cursor = 0;
  for (let tick = 0; tick < ticks; tick++) {
    if (game.result) return null;
    if (cursor < inputs.length) {
      const command: unknown = inputs[cursor];
      if (!Array.isArray(command) || command.length !== 2 ||
        !Number.isInteger(command[0]) || !Number.isInteger(command[1]) || command[0] < tick || command[0] >= ticks) return null;
      if (command[0] === tick) {
        if (!applyInput(game, command[1])) return null;
        cursor++;
      }
    }
    stepRound(game);
  }
  return game.result && cursor === inputs.length ? game.score : null;
}
