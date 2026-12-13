# Voice call quality: what was measured, what is parked

Notes from the call quality work of 2026-12-02 to 2026-12-04. Read this
before changing reply speed, interruptions or the reply model.

Compare reply models again (keys from `.env` in the environment):

```bash
PYTHONPATH=core uv run python scripts/ops/reply_model_eval.py out.json \
  bedrock:eu.anthropic.claude-sonnet-5-5 \
  bedrock:eu.anthropic.claude-haiku-5-5 \
  openai:gpt-4.1
```

The script ([`reply_model_eval.py`](../../scripts/ops/reply_model_eval.py))
plays six hard call situations with tools, 4 times each, grades each reply
and times the first word. Six situations are few: one run moves by 2 to 3
right answers, so run a model twice before trusting a difference.

## Where the time of a reply goes

From when the other party stops talking to the agent's first sound:

| Part                | Before       | Now          | Set in                                            |
| ------------------- | ------------ | ------------ | ------------------------------------------------- |
| End-of-turn wait    | 0.3 or 2.5 s | 0.3 or 1.0 s | `MAX_TURN_WAIT_SECONDS`, `pipeline.py`            |
| Reply model's start | about 1.0 s  | about 0.6 s  | `CALL_THINKING`, see [voice-llm.md](voice-llm.md) |
| Voice start         | 0.1 s        | 0.1 s        | not changed                                       |

- The turn detector is unsure on about half of all English turns, also on
  short clear questions, and then the long wait applies. With 2.5 s, people
  said "hello?" into the silence, which dropped the reply being prepared and
  restarted the wait: the agent could stay silent for a whole call.
- On a test call on 2026-12-04 the first sound came 1.1 to 1.5 s after the
  other party stopped. On 2026-12-02 it was 2.7 to 3.9 s.
- Deepgram can hold the last words of a turn as an unfinished (interim)
  text until more audio comes. LiveKit only waits for finished text, so the
  agent stayed silent until the other party spoke again (4 of 499 turns from
  2026-11-28 to 2026-12-11, 3 to 18 s). Every Deepgram STT now declares
  `manual_flush`: when the voice detector hears the end of speech, LiveKit
  flushes it and the plugin sends Deepgram's `Finalize`
  (`_deepgram_stt`, `pipeline.py`). Check after a plugin upgrade:
  `user_turn` spans where `lk.stt.events` has an interim followed by a gap
  of over 2.5 s.
- A worker far from the model's region is not a fair speed test: a worker on
  a laptop on another continent added about 1 s to every reply.

## Where the time of an outbound pickup goes

From the end of the first words of the person who answers to the agent's
first sound, on production calls from 2026-11-26 to 2026-12-09 (18 answers
by a person: p50 1.3 s, p90 5.0 s, max 6.8 s).

| Part                                     | Time                | Set in                                     |
| ---------------------------------------- | ------------------- | ------------------------------------------ |
| One short word, then silence             | 1.0 s               | `SHORT_PICKUP_*`, `amd.py`                 |
| Longer greeting: its transcript arrives  | about 1.2 s         | the AMD transcriber and its voice detector |
| Longer greeting: the check model answers | 0.7 to 1.2 s        | `build_classifier`, `amd.py`               |
| The `amd_result` row write               | 0.05 s, up to 3.7 s | now written in the background              |
| Voice start of the greeting              | 0.1 to 2.4 s        | now synthesized while AMD listens          |

- A greeting longer than 1 s is never released before 1.5 s of silence
  (LiveKit's `machine_silence_threshold`). That is the only wait between a
  recording's sentences, so it stays.
- The check model answers "unsure" on a business welcome ("Good afternoon,
  thank you for calling ..."). AMD then waits for more speech, and the
  person says hello again (2 of 18 answers, about 2.5 s more). Deciding on
  silence instead races the normal verdict, so it is not done.
- No check in this period used `postpone_termination`.

## Reply models compared (2026-12-03)

Right answers of 24 and median time to the first word. Direct keys were
measured against Bedrock eu-central-1, OpenAI and Google; the rest through
OpenRouter, which adds about 0.3 s.

| Model                                                                      | Right    | First word   |
| -------------------------------------------------------------------------- | -------- | ------------ |
| Claude Sonnet 5.5 (in use)                                                 | 20 to 22 | 0.9 s        |
| Claude Haiku 5.5                                                           | 20 to 21 | 0.7 s        |
| GPT-6-sol                                                                  | 20       | 0.8 s        |
| GPT-4.1                                                                    | 16       | 0.6 s        |
| Gemini 3.5 Flash Lite                                                      | 15 to 16 | 0.7 s        |
| GPT-oss 120b, Mistral Small                                                | 20 to 22 | 1.1 to 1.2 s |
| Llama 4 Maverick                                                           | 15       | 0.9 s        |
| Gemini 3.7, 3.8, 4 Hydrogen, Grok 4.3 and 4.7, GPT-6.2-sol, Qwen 3.8 Flash | 17 to 24 | 1.6 to 3.1 s |

- The Claude times above were measured with each model's thinking-off
  value. On a call Sonnet 5.5 sends no thinking value and starts in about
  0.6 s; the script now sends each Bedrock model the value a call sends.
- Request errors and grading errors are counted apart from wrong answers.
- Decision: Sonnet 5.5 stays first. No model was clearly faster and as good.
  Haiku 5.5 is 0.2 s faster and sometimes takes a misheard word as the
  caller's name.
- The larger win was a setting, not a model: no thinking value for Sonnet 5.5
  on a call (0.88 s to 0.64 s, 96 turns per setting).
- Sonnet 5.5 failed one situation in every run: after "that's all, bye" it
  asks if it can help with anything else. Not fixed.

## Parked, with the reason

Each has a closed pull request with the code. Reopen only with a real call
that shows the problem.

- **Repeated short words do not stop the agent.** A sound over the agent
  stops it after 0.8 s of speech ([`short_speech.py`](../../voicebot/hailhq/voicebot/short_speech.py)).
  Three short phrases in a row can stay under that, because the text of a
  phrase arrives before the voice detector reports its end. Three fixes
  failed review: the detector's stretches and the transcripts arrive at
  different times and cannot be matched reliably. Branch
  `fix/insist-with-short-words`.
- **Echo gate.** Stops the agent from answering its own voice on a line that
  returns it. No test call had echo, so it was never seen working, and review
  found ways it could silence a caller. Branch `fix/echo-only-gate`.
- **Unclear line notice.** The agent says when it hears sound but no words.
  It never fired on a test call, and its timing code failed three reviews.
  Branch `feat/unclear-line-notice`.

## Not explained

- One test call (2026-12-02, a local test worker, a video playing next to
  the phone): the voice detector heard only blips for 50 s while the
  recording had clear speech. The noise filter on phone calls
  ([`audio.py`](../../voicebot/hailhq/voicebot/audio.py)) removes other
  voices near the phone and is the likely cause. A second call with the same
  setup worked: the agent heard every line and the video was filtered out.
