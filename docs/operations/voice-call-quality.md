# Voice call quality: settings and how to compare models

Read this before changing reply speed, interruptions or the reply model.
Results of past measurements are kept privately, not in this repo.

Compare reply models (keys from `.env` in the environment):

```bash
PYTHONPATH=core uv run python scripts/ops/reply_model_eval.py out.json \
  bedrock:eu.anthropic.claude-sonnet-5-5 \
  bedrock:eu.anthropic.claude-haiku-5-5 \
  openai:gpt-4.1
```

The script ([`reply_model_eval.py`](../../scripts/ops/reply_model_eval.py))
plays six hard call situations with tools, 4 times each, grades each reply
and times the first word. Six situations are few: run a model twice before
trusting a difference. Send the results to the owner, not into this repo.
Run it from a worker in the model's region: a worker far away adds to every
reply.

## Where the time of a reply is set

From when the other party stops talking to the agent's first sound:

| Part                | Set in                                            |
| ------------------- | ------------------------------------------------- |
| End-of-turn wait    | `MAX_TURN_WAIT_SECONDS`, `pipeline.py`            |
| Reply model's start | `CALL_THINKING`, see [voice-llm.md](voice-llm.md) |
| Voice start         | the TTS plugin                                    |

- When the turn detector is unsure, the long end-of-turn wait applies. Keep
  it short: a caller who says "hello?" into a long silence drops the reply
  being prepared and restarts the wait.
- Deepgram can hold the last words of a turn as an unfinished (interim)
  text until more audio comes, while LiveKit waits for finished text. Every
  Deepgram STT declares `manual_flush`: when the voice detector hears the
  end of speech, LiveKit flushes it and the plugin sends Deepgram's
  `Finalize` (`_deepgram_stt`, `pipeline.py`). Check after a plugin upgrade:
  `user_turn` spans where `lk.stt.events` has an interim followed by a gap
  of over 2.5 s.

## Where the time of an outbound pickup is set

From the end of the first words of the person who answers to the agent's
first sound:

| Part                                     | Set in                                     |
| ---------------------------------------- | ------------------------------------------ |
| One short word, then silence             | `SHORT_PICKUP_*`, `amd.py`                 |
| Longer greeting: its transcript arrives  | the AMD transcriber and its voice detector |
| Longer greeting: the check model answers | `build_classifier`, `amd.py`               |
| The `amd_result` row write               | written in the background                  |
| Voice start of the greeting              | synthesized while AMD listens              |

- A greeting longer than 1 s is never released before 1.5 s of silence
  (LiveKit's `machine_silence_threshold`). That is the only wait between a
  recording's sentences, so it stays.
- Deciding "unsure" greetings on silence instead races the normal verdict,
  so it is not done.
