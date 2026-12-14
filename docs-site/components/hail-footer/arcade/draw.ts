import { HEIGHT, WIDTH, THUNDER_BALL_RADIUS, THUNDER_PADDLE_HALF_WIDTH, THUNDER_PADDLE_Y, jumpDistance, movingParcel, type Round } from "./engine";

const BLUE = "#1665ff";
const BIRD_BLUE = "#5284ff";
const GOLD = "#f6b858";
const WHITE = "#fff";
const INK = "#111";

function box(ctx: CanvasRenderingContext2D, color: string, x: number, y: number, w: number, h: number) {
  ctx.fillStyle = color;
  ctx.fillRect(Math.round(x), Math.round(y), Math.max(0, Math.round(w)), Math.max(0, Math.round(h)));
}

function roof(ctx: CanvasRenderingContext2D, x: number, y: number, w: number) {
  box(ctx, BLUE, x - w / 2 + 4, y - 4, w - 8, 4);
  box(ctx, BLUE, x - w / 2, y, w, HEIGHT - y);
  box(ctx, WHITE, x - 9, y + 8, 5, 5);
  box(ctx, WHITE, x + 4, y + 8, 5, 5);
}

export function arcadeDrawing(canvas: HTMLCanvasElement, svg: SVGSVGElement) {
  const context = canvas.getContext("2d");
  if (!context) throw new Error("Canvas unavailable");
  const ctx = context;
  ctx.clearRect(0, 0, WIDTH, HEIGHT);
  ctx.imageSmoothingEnabled = false;
  const sprite = new Image();
  let current: Round | undefined;
  sprite.onload = () => { if (current) draw(current); };
  sprite.src = "data:image/svg+xml," + encodeURIComponent(new XMLSerializer().serializeToString(svg));

  function bird(x: number, y: number, w = 38) {
    if (sprite.complete && sprite.naturalWidth) {
      ctx.drawImage(sprite, Math.round(x - w / 2), Math.round(y - w * .4375), w, w * .875);
    } else {
      box(ctx, BIRD_BLUE, x - w / 3, y - w / 4, w * .66, w / 2);
      box(ctx, GOLD, x + w / 3, y - 2, w / 6, 4);
    }
  }

  function draw(game: Round) {
    current = game;
    ctx.clearRect(0, 0, WIDTH, HEIGHT);
    switch (game.id) {
      case "parcel-stack": {
        const visible = game.boxes.slice(-8);
        const base = 187;
        roof(ctx, WIDTH / 2, base, 128);
        visible.forEach((parcel, index) => {
          const y = base - (index + 1) * 13;
          box(ctx, parcel.exact ? GOLD : index % 2 ? BIRD_BLUE : BLUE, parcel.x, y, parcel.width, 11);
          box(ctx, WHITE, parcel.x + parcel.width / 2 - 2, y + 3, 4, 5);
        });
        const parcel = movingParcel(game);
        const top = base - visible.length * 13;
        const y = top - 29;
        const center = parcel.x + parcel.width / 2;
        for (let guide = y + 13; guide < top; guide += 5) box(ctx, GOLD, center - 1, guide, 2, 2);
        box(ctx, GOLD, parcel.x, y, parcel.width, 11);
        bird(center, y - 15, 26);
        break;
      }
      case "rooftop-hop": {
        const camera = Math.max(0, game.x - 85);
        const next = game.roofs[game.roof + 1];
        for (const platform of game.roofs.slice(game.roof, game.roof + 4)) {
          roof(ctx, platform.x - camera, 158, platform.width);
        }
        if (next) box(ctx, GOLD, next.x - camera - 4, 147, 8, 8);
        if (game.charge !== null) {
          const landing = game.x - camera + jumpDistance(game.charge);
          box(ctx, GOLD, landing - 1, 135, 3, 20);
          box(ctx, BIRD_BLUE, 17, 39, 90, 6);
          box(ctx, GOLD, 17, 39, 90 * game.charge, 6);
        }
        bird(game.x - camera, game.y, 34);
        break;
      }
      case "return-to-thunder": {
        for (const block of game.blocks) {
          if (block.hit) continue;
          box(ctx, block.y === 46 ? BLUE : BIRD_BLUE, block.x - 20, block.y - 6, 40, 12);
          box(ctx, WHITE, block.x - 3, block.y - 1, 6, 2);
        }
        const paddleLeft = game.paddle - THUNDER_PADDLE_HALF_WIDTH;
        const paddleWidth = 2 * THUNDER_PADDLE_HALF_WIDTH;
        box(ctx, INK, paddleLeft, THUNDER_PADDLE_Y, paddleWidth, 5);
        box(ctx, GOLD, paddleLeft + 1, THUNDER_PADDLE_Y + 1, paddleWidth - 2, 4);
        box(ctx, GOLD, game.x - THUNDER_BALL_RADIUS, game.y - THUNDER_BALL_RADIUS, 2 * THUNDER_BALL_RADIUS, 2 * THUNDER_BALL_RADIUS);
        box(ctx, WHITE, game.x - 2, game.y - 2, 4, 4);
        bird(game.paddle, 188, 23);
        break;
      }
      case "wind-tunnel": {
        for (const gate of game.gates.slice(game.score, game.score + 3)) {
          const x = gate.x - game.distance;
          const top = gate.center - gate.gap / 2;
          const bottom = gate.center + gate.gap / 2;
          box(ctx, BIRD_BLUE, x - 9, 28, 18, top - 28);
          box(ctx, BLUE, x - 12, top - 4, 24, 4);
          box(ctx, BIRD_BLUE, x - 9, bottom, 18, 180 - bottom);
          box(ctx, BLUE, x - 12, bottom, 24, 4);
        }
        bird(67, game.y);
        break;
      }
    }
  }
  return draw;
}
