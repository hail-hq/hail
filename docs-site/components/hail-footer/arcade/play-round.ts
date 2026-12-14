import type { GameId } from "./catalog";
import { applyInput, createRound, stepRound, TICKS_PER_SECOND, type Command, type Round } from "./engine";

export type ControlSource = "keyboard" | "mouse" | "touch" | "pen";
type Control = { value: number; source: ControlSource };
type RoundHandlers = {
  render: (round: Round) => void;
  firstControl: (source: ControlSource) => void;
  finish: (round: Round, inputs: Command[]) => void;
};

const FRAME_MS = 1000 / TICKS_PER_SECOND;
const MAX_PENDING_CONTROLS = 4;

export function playArcadeRound(game: GameId, { render, firstControl, finish }: RoundHandlers, seed?: number) {
  const round = createRound(game, seed);
  const inputs: Command[] = [];
  const controls: Control[] = [];
  let handle = 0;
  let last = 0;
  let elapsed = 0;

  function update(time: number) {
    handle = 0;
    if (last) elapsed += Math.min(time - last, FRAME_MS * 4);
    last = time;
    while (elapsed >= FRAME_MS && !round.result) {
      const control = controls.shift();
      if (control && applyInput(round, control.value)) {
        if (!inputs.length) firstControl(control.source);
        inputs.push([round.tick, control.value]);
      }
      stepRound(round);
      elapsed -= FRAME_MS;
    }
    render(round);
    if (round.result) finish(round, inputs);
    else handle = requestAnimationFrame(update);
  }

  return {
    input(value: number, source: ControlSource) {
      const control = { value, source };
      const full = controls.length === MAX_PENDING_CONTROLS;
      // Preserve the final release when input arrives faster than frames can run.
      if (controls.length && (game === "return-to-thunder" || (full && game !== "parcel-stack"))) {
        controls[controls.length - 1] = control;
      } else if (!full) controls.push(control);
    },
    pause() {
      cancelAnimationFrame(handle);
      handle = 0;
      last = 0;
      elapsed = 0;
      controls.length = 0;
    },
    resume() {
      if (!handle && !round.result) handle = requestAnimationFrame(update);
    },
  };
}
