# Call echo gate

On a line that returns the agent's voice (echo), the agent does not listen
while that voice is on the line. Every other call is untouched.

```sql
-- Calls where the worker measured echo, newest first.
SELECT call_id, kind, occurred_at, payload
FROM call_events
WHERE kind IN ('audio_echo_detected', 'audio_echo_gone')
ORDER BY occurred_at DESC
LIMIT 20;
```

## What it does

| Call                                            | The agent's input                                                                               |
| ----------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| No echo measured                                | Live all the time. The other party can interrupt                                                |
| Echo measured, agent audio is playing           | Silent. The other party cannot interrupt this reply                                             |
| Echo measured, agent just stopped or was paused | Silent for the measured delay plus 0.3 s, then live                                             |
| Echo measured, someone already talking          | Live into a reply until its own return can arrive (1.5 s at most), so they are not cut mid-word |
| Echo stopped coming back                        | Live all the time again                                                                         |
| Phone menu being followed                       | Live all the time                                                                               |
| A transferred call is connected                 | Live all the time (the agent is muted)                                                          |

Code: [`echo_gate.py`](../../voicebot/hailhq/voicebot/echo_gate.py), wired in
`entrypoint` in [`agent.py`](../../voicebot/hailhq/voicebot/agent.py). Browser
test calls do not use it.

## Echo detection

The worker compares the raw caller track with the audio it really played
(waveform, not transcript: returned speech is distorted and transcribes as
other words). Three 0.5 s windows that match at the same delay confirm echo.

- Confirmed: one `audio_echo_detected` call event with `delay_ms`,
  `correlation` and `matched_windows`. The gate closes from then on.
- The delay is updated when measured again.
- After 24 compared half-second windows of agent speech with no match, the
  echo is dropped: one `audio_echo_gone` call event. That is 12 s of agent
  speech at least, and more with long replies: only the last 6 s of a reply
  are compared. The gate stays open until echo is confirmed again.

Checked on recordings: one call with echo (delay about 1.0 s) was confirmed
3.8 s after the agent first spoke; nine calls without echo, six of them with
a radio playing, gave no confirmation.

## Known limits

- The first agent sentences on an echo call can still return before the echo
  is confirmed, so the agent can answer itself once.
- Echo is confirmed by three matching windows within 4 s. An agent that only
  gives replies shorter than 1.5 s, more than 4 s apart, never confirms it.
- While the gate is closed, the other party cannot stop a reply
  mid-sentence. They are heard once it and its return have ended.
- A false confirmation would make one call hard to interrupt until the echo
  is dropped again. The `audio_echo_detected` events show how often echo is
  confirmed.
- Detection runs on the worker's event loop, a few 0.5 s windows per half
  second, on every call.

## Phone test before a release that changes it

1. Clean line: talk over the agent for 2 seconds. It stops. The call has no
   `audio_echo_detected` event.
2. Speakerphone at high volume next to a second phone on the same call: the
   agent stops answering itself after its first sentences, and the call has
   an `audio_echo_detected` event.
3. Turn the speakerphone off and keep talking: the call gets an
   `audio_echo_gone` event, and talking over the agent stops it again.
4. Call a number with a phone menu: the agent still follows the menu.
