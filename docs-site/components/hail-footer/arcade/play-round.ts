import type { GameId } from "./catalog";
import { applyInput, createRound, stepRound, TICKS_PER_SECOND, type Command, type Round } from "./engine";

export type ControlSource = "keyboard" | "mouse" | "touch" | "pen";
type Control = { value: number; source: ControlSource; tick: number };
type RoundHandlers = {
  render: (round: Round) => void;
  firstControl: (source: ControlSource) => void;
  finish: (round: Round, inputs: Command[]) => void;
};

const FRAME_MS = 1000 / TICKS_PER_SECOND;
const MAX_PENDING_CONTROLS = 4;

export function playArcadeRound(game: GameId, { render, firstControl, finish }: RoundHandlers) {
  let round = createRound(game);
  const inputs: Command[] = [];
  const controls: Control[] = [];
  const waitsForInput = game === "wind-tunnel" || game === "return-to-thunder";
  let firstBufferedAt: number | null = null;
  let prepared = false;
  let running = false;
  let handle = 0;
  let last = 0;
  let elapsed = 0;

  function update(time: number) {
    handle = 0;
    if (last) elapsed += Math.min(time - last, FRAME_MS * 4);
    last = time;
    while (elapsed >= FRAME_MS && !round.result) {
      const idle = waitsForInput && !inputs.length;
      const control = idle || controls[0]?.tick <= round.tick ? controls.shift() : undefined;
      if (control && applyInput(round, control.value)) {
        if (!inputs.length) {
          if (idle) for (const pending of controls) pending.tick = Math.max(0, pending.tick - control.tick);
          firstControl(control.source);
        }
        inputs.push([round.tick, control.value]);
      }
      if (!waitsForInput || inputs.length) stepRound(round);
      elapsed -= FRAME_MS;
    }
    render(round);
    if (round.result) finish(round, inputs);
    else if (waitsForInput && !inputs.length && !controls.length) {
      last = 0;
      elapsed = 0;
    } else schedule();
  }

  function schedule() {
    if (running && prepared && !handle && !round.result &&
      (!waitsForInput || inputs.length || controls.length)) handle = requestAnimationFrame(update);
  }

  return {
    preview() {
      render(round);
    },
    prepare(seed?: number) {
      round = createRound(game, seed);
      prepared = true;
      render(round);
      schedule();
    },
    input(value: number, source: ControlSource) {
      // Keep the duration of a hold made while the ranked course is loading.
      const now = performance.now();
      if (!prepared) firstBufferedAt ??= now;
      const tick = prepared ? round.tick : Math.round((now - (firstBufferedAt ?? now)) / FRAME_MS);
      const control = { value, source, tick };
      const full = controls.length === MAX_PENDING_CONTROLS;
      // Preserve the final release when input arrives faster than frames can run.
      if (controls.length && (game === "return-to-thunder" || (full && game !== "parcel-stack"))) {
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
    },
    resume() {
      running = true;
      schedule();
    },
  };
}
