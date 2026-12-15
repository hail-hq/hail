import {
  HEIGHT, WIDTH, THUNDER_BALL_RADIUS, THUNDER_PADDLE_HALF_WIDTH, THUNDER_PADDLE_Y,
  WIND_CONTACT_WIDTH, WIND_PLAYER_HALF_HEIGHT, WIND_PLAYER_X, jumpDistance, movingParcel, topParcel, type Round,
} from "./engine";

// Mascot tints. They read on the accent blue in both themes.
const BIRD_BLUE = "#5284ff";
const ICE = "#91b8ff";
const WHITE = "#f4f4f0";
// Theme colors come from the footer tokens, so pieces match the pixel town in light and dark.
let BLUE = "#1665ff";
let GOLD = "#f6b858";
let EDGE = "#e8efff";
let themeKey = "";
let darkScheme: MediaQueryList | undefined;

function readTheme(canvas: HTMLCanvasElement) {
  const root = document.documentElement;
  darkScheme ??= window.matchMedia?.("(prefers-color-scheme: dark)");
  const key = `${root.className}|${root.dataset.theme ?? ""}|${darkScheme?.matches ?? false}`;
  if (key === themeKey) return;
  themeKey = key;
  const style = getComputedStyle(canvas);
  const token = (name: string, fallback: string) => style.getPropertyValue(name).trim() || fallback;
  BLUE = token("--public-accent", BLUE);
  GOLD = token("--hf-play-fill", GOLD);
  EDGE = token("--hf-bg", EDGE);
}
const WIND_GATE_HALF_WIDTH = 8;
const WIND_BIRD_WIDTH = 2 * (WIND_CONTACT_WIDTH - WIND_GATE_HALF_WIDTH);

function box(ctx: CanvasRenderingContext2D, color: string, x: number, y: number, w: number, h: number) {
  ctx.fillStyle = color;
  ctx.fillRect(Math.round(x), Math.round(y), Math.max(0, Math.round(w)), Math.max(0, Math.round(h)));
}

// A solid accent building with footer-colored windows, like the town's front row.
function roof(ctx: CanvasRenderingContext2D, x: number, y: number, w: number) {
  const left = x - w / 2;
  box(ctx, BLUE, left, y, w, HEIGHT - y);
  box(ctx, ICE, left, y, w, 3);
  box(ctx, EDGE, x - 9, y + 11, 5, 5);
  box(ctx, EDGE, x + 4, y + 11, 5, 5);
}

function parcelBox(ctx: CanvasRenderingContext2D, x: number, y: number, width: number, fill: string, edge: string) {
  box(ctx, EDGE, x - 1, y - 1, width + 2, 13);
  box(ctx, fill, x, y, width, 11);
  box(ctx, edge, x, y, width, 2);
  if (width >= 16) box(ctx, WHITE, x + width / 2 - 2, y + 4, 4, 5);
}

// The same canvas is reused when the game changes or a round ends.
const sprites = new WeakMap<HTMLCanvasElement, HTMLImageElement>();

export function arcadeDrawing(canvas: HTMLCanvasElement, svg: SVGSVGElement) {
  const context = canvas.getContext("2d");
  if (!context) throw new Error("Canvas unavailable");
  const ctx = context;
  ctx.clearRect(0, 0, WIDTH, HEIGHT);
  ctx.imageSmoothingEnabled = false;
  const previous = sprites.get(canvas);
  if (previous) previous.onload = null;
  const sprite = new Image();
  sprites.set(canvas, sprite);
  let current: Round | undefined;
  sprite.onload = () => { if (current) draw(current); };
  sprite.src = "data:image/svg+xml," + encodeURIComponent(new XMLSerializer().serializeToString(svg));

  function bird(x: number, y: number, w = 38, h = w * .875) {
    if (sprite.complete && sprite.naturalWidth) {
      ctx.drawImage(sprite, Math.round(x - w / 2), Math.round(y - h / 2), w, h);
    } else {
      box(ctx, BIRD_BLUE, x - w / 3, y - h / 4, w * .66, h / 2);
      box(ctx, GOLD, x + w / 3, y - 2, w / 6, 4);
    }
  }

  function draw(game: Round) {
    current = game;
    readTheme(canvas);
    ctx.clearRect(0, 0, WIDTH, HEIGHT);
    switch (game.id) {
      case "parcel-stack": {
        const visible = game.boxes.slice(-7);
        const base = 164;
        roof(ctx, WIDTH / 2, base, 128);
        visible.forEach((parcel, index) => {
          const y = base - (index + 1) * 13;
          parcelBox(ctx, parcel.x, y, parcel.width, index % 2 ? BIRD_BLUE : BLUE, parcel.exact ? WHITE : ICE);
        });
        const parcel = movingParcel(game);
        const top = base - visible.length * 13;
        const y = top - 29;
        const center = parcel.x + parcel.width / 2;
        for (let guide = y + 14; guide < top; guide += 5) box(ctx, GOLD, center - 1, guide, 2, 2);
        const target = topParcel(game);
        const overlapStart = Math.max(parcel.x, target.x);
        const overlapEnd = Math.min(parcel.x + parcel.width, target.x + target.width);
        if (overlapEnd - overlapStart >= 5) box(ctx, GOLD, overlapStart, top - 3, overlapEnd - overlapStart, 3);
        parcelBox(ctx, parcel.x, y, parcel.width, GOLD, WHITE);
        bird(center, y - 17, 34);
        break;
      }
      case "rooftop-hop": {
        const camera = Math.max(0, game.x - 85);
        const next = game.roofs[game.roof + 1];
        for (const platform of game.roofs.slice(game.roof, game.roof + 4)) {
          roof(ctx, platform.x - camera, 158, platform.width);
        }
        if (next) {
          const center = next.x - camera;
          box(ctx, GOLD, center - next.width / 2, 158, next.width, 3);
          box(ctx, GOLD, center - 5, 146, 11, 3);
          box(ctx, GOLD, center - 2, 149, 5, 4);
        }
        if (game.charge !== null) {
          const landing = game.x - camera + jumpDistance(game.charge);
          box(ctx, GOLD, landing - 1, 135, 3, 20);
          box(ctx, BLUE, 16, 35, 100, 11);
          box(ctx, EDGE, 17, 36, 98, 9);
          box(ctx, GOLD, 17, 36, 98 * game.charge, 9);
        }
        bird(game.x - camera, game.y, 34);
        break;
      }
      case "return-to-thunder": {
        for (const block of game.blocks) {
          if (block.hit) continue;
          box(ctx, block.y === 46 ? BLUE : BIRD_BLUE, block.x - 20, block.y - 6, 40, 12);
          box(ctx, ICE, block.x - 20, block.y - 6, 40, 2);
          box(ctx, WHITE, block.x - 3, block.y - 1, 6, 2);
        }
        const paddleLeft = game.paddle - THUNDER_PADDLE_HALF_WIDTH;
        const paddleWidth = 2 * THUNDER_PADDLE_HALF_WIDTH;
        box(ctx, EDGE, paddleLeft - 1, THUNDER_PADDLE_Y - 1, paddleWidth + 2, 11);
        box(ctx, GOLD, paddleLeft, THUNDER_PADDLE_Y, paddleWidth, 9);
        box(ctx, WHITE, paddleLeft, THUNDER_PADDLE_Y, paddleWidth, 2);
        box(ctx, EDGE, game.x - THUNDER_BALL_RADIUS - 2, game.y - THUNDER_BALL_RADIUS - 2, 2 * THUNDER_BALL_RADIUS + 4, 2 * THUNDER_BALL_RADIUS + 4);
        box(ctx, GOLD, game.x - THUNDER_BALL_RADIUS, game.y - THUNDER_BALL_RADIUS, 2 * THUNDER_BALL_RADIUS, 2 * THUNDER_BALL_RADIUS);
        box(ctx, WHITE, game.x - 2, game.y - 2, 5, 5);
        break;
      }
      case "wind-tunnel": {
        for (const gate of game.gates.slice(game.score, game.score + 3)) {
          const x = gate.x - game.distance;
          const top = gate.center - gate.gap / 2;
          const bottom = gate.center + gate.gap / 2;
          const left = x - WIND_GATE_HALF_WIDTH;
          const width = 2 * WIND_GATE_HALF_WIDTH;
          box(ctx, BLUE, left, 0, width, top);
          box(ctx, BIRD_BLUE, left + 3, 0, 4, top);
          box(ctx, ICE, left, top - 5, width, 5);
          box(ctx, BLUE, left, bottom, width, HEIGHT - bottom);
          box(ctx, BIRD_BLUE, left + 3, bottom, 4, HEIGHT - bottom);
          box(ctx, ICE, left, bottom, width, 5);
        }
        // The bright rim marks the same clearances as the ranked collision check.
        box(ctx, GOLD, WIND_PLAYER_X - WIND_BIRD_WIDTH / 2, game.y - WIND_PLAYER_HALF_HEIGHT, WIND_BIRD_WIDTH, 2 * WIND_PLAYER_HALF_HEIGHT);
        box(ctx, BIRD_BLUE, WIND_PLAYER_X - WIND_BIRD_WIDTH / 2 + 1, game.y - WIND_PLAYER_HALF_HEIGHT + 1, WIND_BIRD_WIDTH - 2, 2 * WIND_PLAYER_HALF_HEIGHT - 2);
        bird(WIND_PLAYER_X, game.y, WIND_BIRD_WIDTH - 2, 2 * WIND_PLAYER_HALF_HEIGHT - 2);
        break;
      }
    }
  }
  return draw;
}
