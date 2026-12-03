# Languages

Your agent talks in any of 39 languages. Set `voice_config.language` to a
lowercase ISO 639-1 code, on a call or on an [agent](agents.md):

```bash
hail call +14155550100 --language es \
  --prompt "Confirm the delivery window for order A1001." \
  --recipient-consent
```

Set it as `voice_config.language` on `POST /v1/calls` or on an agent, with
`hail call --language`, or with the `language` argument of the MCP
`place_call` tool. Hail uses the first language it finds:

1. The call's `voice_config.language`.
2. The agent's language, when the call sends no `voice_config`.
3. The default language in the workspace's active text-to-speech settings.
4. English.

Hail picks the speech-to-text provider and turn detection for each
language. An active speech-to-text provider in your workspace settings wins
when it supports the language (see Auto STT below). The agent's built-in
spoken lines, such as the AI line, are said in the call's language.

A call's `voice_config` replaces the agent's as one object. So a call that
sets its own language does not use the agent's saved voice. To keep that
voice, set the language on the agent. Or send the agent's `voice_id` with
the language on `POST /v1/calls`.

An unsupported code is refused with `422`. So is a language that the
active speech-to-text or text-to-speech provider in your workspace
settings cannot handle, unless fallback is on for that provider. With
fallback on, Hail uses its own provider for that call instead.

| Code | Language   | Auto STT     | Turn detection | TTS fallback |
| ---- | ---------- | ------------ | -------------- | ------------ |
| ar   | Arabic     | deepgram     | semantic       | yes          |
| bg   | Bulgarian  | speechmatics | STT-adaptive   | yes          |
| bn   | Bengali    | speechmatics | STT-adaptive   | no           |
| cs   | Czech      | speechmatics | STT-adaptive   | yes          |
| da   | Danish     | speechmatics | STT-adaptive   | yes          |
| de   | German     | deepgram     | semantic       | yes          |
| el   | Greek      | speechmatics | STT-adaptive   | yes          |
| en   | English    | deepgram     | semantic       | yes          |
| es   | Spanish    | deepgram     | semantic       | yes          |
| fi   | Finnish    | speechmatics | STT-adaptive   | yes          |
| fr   | French     | deepgram     | semantic       | yes          |
| gu   | Gujarati   | deepgram     | VAD            | no           |
| he   | Hebrew     | speechmatics | STT-adaptive   | no           |
| hi   | Hindi      | deepgram     | semantic       | yes          |
| hr   | Croatian   | speechmatics | STT-adaptive   | yes          |
| hu   | Hungarian  | speechmatics | STT-adaptive   | yes          |
| id   | Indonesian | deepgram     | semantic       | yes          |
| it   | Italian    | deepgram     | semantic       | yes          |
| ja   | Japanese   | deepgram     | semantic       | yes          |
| kn   | Kannada    | deepgram     | VAD            | no           |
| ko   | Korean     | deepgram     | semantic       | yes          |
| mr   | Marathi    | speechmatics | STT-adaptive   | no           |
| ms   | Malay      | speechmatics | STT-adaptive   | yes          |
| nl   | Dutch      | deepgram     | semantic       | yes          |
| no   | Norwegian  | speechmatics | STT-adaptive   | yes          |
| pl   | Polish     | speechmatics | STT-adaptive   | yes          |
| pt   | Portuguese | deepgram     | semantic       | yes          |
| ro   | Romanian   | speechmatics | STT-adaptive   | yes          |
| ru   | Russian    | speechmatics | STT-adaptive   | yes          |
| sk   | Slovak     | speechmatics | STT-adaptive   | yes          |
| sv   | Swedish    | speechmatics | STT-adaptive   | yes          |
| ta   | Tamil      | speechmatics | STT-adaptive   | yes          |
| te   | Telugu     | deepgram     | VAD            | no           |
| th   | Thai       | speechmatics | STT-adaptive   | no           |
| tl   | Tagalog    | speechmatics | STT-adaptive   | yes          |
| tr   | Turkish    | deepgram     | semantic       | yes          |
| uk   | Ukrainian  | speechmatics | STT-adaptive   | yes          |
| vi   | Vietnamese | speechmatics | STT-adaptive   | yes          |
| zh   | Chinese    | deepgram     | semantic       | yes          |

What the columns mean:

- **Auto STT**: the speech-to-text provider Hail picks for the language. The
  active speech-to-text provider in your workspace settings wins when it
  supports the language. Turn detection then follows that provider: a
  language without `semantic` gets `STT-adaptive` on `speechmatics` and
  `VAD` on any other provider. On a self-hosted install, `speechmatics`
  needs `SPEECHMATICS_API_KEY`; without it, the call uses Deepgram with VAD
  turn detection.
- **Turn detection**: how the agent knows the other person finished
  speaking. `semantic` is LiveKit's audio turn detector. `STT-adaptive` is
  Speechmatics' end-of-speech detection. `VAD` waits for a gap of silence.
- **TTS fallback**: `no` means only Cartesia speaks this language, so there
  is no ElevenLabs backup voice. A call in this language is refused when
  ElevenLabs is the active text-to-speech provider in your workspace
  settings, unless fallback is on for that provider.

Canonical data: [`core/hailhq/core/languages.py`](../../core/hailhq/core/languages.py).
Voice routing: [`voicebot/hailhq/voicebot/pipeline.py`](../../voicebot/hailhq/voicebot/pipeline.py).
More call settings: [Call controls](call-controls.md).
