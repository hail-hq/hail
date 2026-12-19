import {
  HEIGHT, WIDTH, THUNDER_BALL_RADIUS, THUNDER_PADDLE_HALF_WIDTH, THUNDER_PADDLE_Y,
  WIND_GROUND, WIND_PLAYER_X, movingParcel, type Round,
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
// Half the mascot's drawing grid, so its pixels stay whole on the canvas.
const BIRD_WIDTH = 32;
const BIRD_HEIGHT = 28;
const FALL_GRAVITY = 520;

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

// The town's own cloud shape, in the size the hailstone can hit.
function stormCloud(ctx: CanvasRenderingContext2D, x: number, y: number, color: string) {
  box(ctx, color, x - 16, y - 2, 12, 4);
  box(ctx, color, x - 5, y - 6, 15, 8);
  box(ctx, color, x + 10, y - 3, 6, 5);
  box(ctx, color, x - 20, y + 1, 40, 5);
  box(ctx, ICE, x - 16, y - 2, 11, 1);
  box(ctx, ICE, x - 5, y - 6, 15, 1);
  box(ctx, GOLD, x + 1, y - 2, 4, 3);
  box(ctx, GOLD, x - 2, y + 1, 6, 2);
  box(ctx, GOLD, x - 2, y + 3, 3, 3);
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
  let currentFall = 0;
  sprite.onload = () => { if (current) draw(current, currentFall); };
  sprite.src = "data:image/svg+xml," + encodeURIComponent(new XMLSerializer().serializeToString(svg));

  /** `feet` is the ground under the bird. In flight the legs are tucked away. */
  function bird(x: number, feet: number, flying = false) {
    const left = Math.round(x - BIRD_WIDTH / 2);
    const top = Math.round(feet) - BIRD_HEIGHT;
    if (!sprite.complete || !sprite.naturalWidth) {
      box(ctx, BIRD_BLUE, left + 4, top + 4, 20, 20);
      box(ctx, GOLD, left + 24, top + 8, 8, 4);
      return;
    }
    ctx.save();
    ctx.beginPath();
    ctx.rect(left, top, BIRD_WIDTH, flying ? BIRD_HEIGHT - 4 : BIRD_HEIGHT);
    ctx.clip();
    ctx.drawImage(sprite, left, top, BIRD_WIDTH, BIRD_HEIGHT);
    ctx.restore();
  }

  // The wing sits behind the bird: up while it falls, down just after a flap.
  function wing(x: number, y: number, up: boolean) {
    box(ctx, BLUE, x - 15, up ? y - 9 : y + 3, 8, 6);
    box(ctx, BLUE, x - 20, up ? y - 14 : y + 6, 9, 7);
    box(ctx, ICE, x - 20, up ? y - 14 : y + 11, 9, 2);
  }

  function draw(game: Round, fallen = 0) {
    current = game;
    currentFall = fallen;
    const drop = FALL_GRAVITY * fallen * fallen / 2;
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
        parcelBox(ctx, parcel.x, y + drop, parcel.width, GOLD, WHITE);
        bird(parcel.x + parcel.width / 2, y - 1);
        break;
      }
      case "rooftop-hop": {
        const camera = Math.max(0, game.x - 85);
        // The roof just left can still be on screen at the left edge.
        for (const platform of game.roofs.slice(Math.max(0, game.roof - 1), game.roof + 4)) {
          roof(ctx, platform.x - camera, 158, platform.width);
        }
        if (game.charge !== null) {
          const left = game.x - camera - 24;
          box(ctx, BLUE, left, 116, 48, 8);
          box(ctx, EDGE, left + 1, 117, 46, 6);
          box(ctx, GOLD, left + 1, 117, 46 * game.charge, 6);
        }
        // Standing, the round keeps the bird 16 px above the roof line.
        bird(game.x - camera, game.y + 16 + drop, game.flight !== null);
        break;
      }
      case "return-to-thunder": {
        for (const block of game.blocks) {
          if (block.hit) continue;
          stormCloud(ctx, block.x, block.y, block.y === 46 ? BLUE : BIRD_BLUE);
        }
        const paddleLeft = game.paddle - THUNDER_PADDLE_HALF_WIDTH;
        const paddleWidth = 2 * THUNDER_PADDLE_HALF_WIDTH;
        box(ctx, EDGE, paddleLeft - 1, THUNDER_PADDLE_Y - 1, paddleWidth + 2, 11);
        box(ctx, GOLD, paddleLeft, THUNDER_PADDLE_Y, paddleWidth, 9);
        box(ctx, WHITE, paddleLeft, THUNDER_PADDLE_Y, paddleWidth, 2);
        box(ctx, EDGE, game.x - THUNDER_BALL_RADIUS - 2, game.y - THUNDER_BALL_RADIUS - 2, 2 * THUNDER_BALL_RADIUS + 4, 2 * THUNDER_BALL_RADIUS + 4);
        box(ctx, BLUE, game.x - THUNDER_BALL_RADIUS, game.y - THUNDER_BALL_RADIUS, 2 * THUNDER_BALL_RADIUS, 2 * THUNDER_BALL_RADIUS);
        box(ctx, WHITE, game.x - 2, game.y - 2, 4, 4);
        break;
      }
      case "wind-tunnel": {
        // A passed gate stays drawn until it scrolls off the left edge.
        for (const gate of game.gates.slice(Math.max(0, game.score - 1), game.score + 3)) {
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
        // The mascot is a little larger than the space it needs, so a near miss stays a miss.
        const y = Math.min(WIND_GROUND, game.y + drop);
        wing(WIND_PLAYER_X, y, game.vy > 0);
        bird(WIND_PLAYER_X, y + BIRD_HEIGHT / 2 + 2, true);
        break;
      }
    }
  }
  return draw;
}
