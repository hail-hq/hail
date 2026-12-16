import { DEFAULT_GAME, type GameId } from "./catalog";
import { applyInput, createRound, MAX_TICKS, PADDLE_LEFT, PADDLE_RIGHT, stepRound, TICKS_PER_SECOND, WIDTH,
  type Command, type Round } from "./engine";

export type ControlSource = "keyboard" | "mouse" | "touch" | "pen";
type Control = { value: number; source: ControlSource; tick: number };
type RoundHandlers = {
  /** After a miss, `fallen` counts the seconds of the closing fall. The round itself no longer changes. */
  render: (round: Round, fallen?: number) => void;
  firstControl: (source: ControlSource) => void;
  finish: (round: Round, inputs: Command[]) => void;
};

const FRAME_MS = 1000 / TICKS_PER_SECOND;
const FALL_SECONDS = .7;

export function playArcadeRound(game: GameId, { render, firstControl, finish }: RoundHandlers) {
  let round: Round | null = null;
  const inputs: Command[] = [];
  const controls: Control[] = [];
  const waitsForInput = game === "wind-tunnel" || game === "return-to-thunder";
  let firstBufferedAt: number | null = null;
  let bufferedHold = false;
  let running = false;
  let handle = 0;
  let last = 0;
  let elapsed = 0;

  function update(time: number) {
    handle = 0;
    if (!round) return;
    if (last) elapsed += Math.min(time - last, FRAME_MS * 4);
    last = time;
    while (elapsed >= FRAME_MS && !round.result) {
      const idle = waitsForInput && !inputs.length;
      const control = idle || controls[0]?.tick <= round.tick ? controls.shift() : undefined;
      if (control && applyInput(round, control.value)) {
        if (!inputs.length) {
          if (idle && control.tick) {
            for (const pending of controls) pending.tick = Math.max(0, pending.tick - control.tick);
            if (firstBufferedAt !== null) firstBufferedAt += control.tick * FRAME_MS;
          }
          firstControl(control.source);
        }
        inputs.push([round.tick, control.value]);
      }
      if (!waitsForInput || inputs.length) stepRound(round);
      elapsed -= FRAME_MS;
    }
    if (!controls.length && !bufferedHold) firstBufferedAt = null;
    render(round);
    if (round.result) {
      finish(round, inputs);
      fall(round, time);
    } else if (waitsForInput && !inputs.length && !controls.length) {
      last = 0;
      elapsed = 0;
    } else schedule();
  }

  function fall(ended: Round, from: number) {
    if (globalThis.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
      render(ended, FALL_SECONDS);
      return;
    }
    function frame(time: number) {
      const fallen = Math.min(FALL_SECONDS, (time - from) / 1000);
      render(ended, fallen);
      if (fallen < FALL_SECONDS) requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  }

  function schedule() {
    if (running && round && !handle && !round.result &&
      (!waitsForInput || inputs.length || controls.length)) handle = requestAnimationFrame(update);
  }

  function holdsControl(value: number) {
    if (game === "rooftop-hop") return value === 1;
    return game === "return-to-thunder" && (value === PADDLE_LEFT || value === PADDLE_RIGHT);
  }

  return {
    preview() {
      if (round) render(round);
    },
    prepare(seed?: number) {
      round = createRound(game, seed);
      render(round);
      schedule();
    },
    input(value: number, source: ControlSource) {
      // A timed drop needs the visible parcel position from the signed course.
      if (!round && game === DEFAULT_GAME) return;
      // Before the course is visible, one flap starts the flight. More would replay blind.
      if (!round && game === "wind-tunnel" && controls.length) return;
      const absolutePaddle = game === "return-to-thunder" && value >= 0 && value <= WIDTH;
      if (round && absolutePaddle) {
        // Once the court is visible, the pointer takes over from queued movement.
        controls.length = 0;
        controls.push({ value, source, tick: round.tick });
        firstBufferedAt = null;
        bufferedHold = false;
        schedule();
        return;
      }
      // Keep the duration of a hold made while the ranked course is loading.
      const now = performance.now();
      if (!round) firstBufferedAt ??= now;
      // A flap has no length, so the wait for the course must not delay the next one.
      else if (game === "wind-tunnel") firstBufferedAt = null;
      const lastControl = controls.at(-1);
      const replacesPaddle = absolutePaddle && lastControl && lastControl.value >= 0 && lastControl.value <= WIDTH;
      const preceding = replacesPaddle ? controls.at(-2) : lastControl;
      const nextTick = Math.max(round?.tick ?? 0, preceding?.tick ?? 0);
      const held = holdsControl(value);
      // A fresh hold can follow buffered controls without replaying the wait for the ticket.
      if (round && firstBufferedAt !== null && !bufferedHold && held) firstBufferedAt = now - nextTick * FRAME_MS;
      const bufferedTick = firstBufferedAt === null ? 0 : Math.round((now - firstBufferedAt) / FRAME_MS);
      const inputTick = absolutePaddle && !bufferedHold ? (replacesPaddle ? lastControl.tick : nextTick) : bufferedTick;
      const tick = Math.max(nextTick, inputTick);
      bufferedHold = firstBufferedAt !== null && held;
      const control = { value, source, tick };
      const full = controls.length === MAX_TICKS;
      // Preserve the final release when input arrives faster than frames can run.
      if (replacesPaddle || (full && game !== "parcel-stack")) {
        controls[controls.length - 1] = control;
      } else if (!full) controls.push(control);
      schedule();
    },
    pause() {
      running = false;
      cancelAnimationFrame(handle);
      handle = 0;
      last = 0;
      elapsed = 0;
      controls.length = 0;
      firstBufferedAt = null;
      bufferedHold = false;
    },
    resume() {
      running = true;
      schedule();
    },
  };
}
