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
2. The agent's language, when a call with `agent_id` leaves out `language`.
3. The default language in the workspace's active text-to-speech settings.
4. English.

Hail picks the speech-to-text provider and turn detection for each
language. An active speech-to-text provider in your workspace settings wins
when it supports the language (see Auto STT below). The agent's built-in
spoken lines, such as the AI line, are said in the call's language.

An unsupported code is refused with `422`. So is a language that the
active speech-to-text or text-to-speech provider in your workspace
settings cannot handle, unless fallback is on for that provider. With
fallback on, Hail uses its own provider for that call instead. Saving an
agent that answers calls runs the same check.

## Supported languages

| Code | Language   | Auto STT     | Turn detection | Voices                                        |
| ---- | ---------- | ------------ | -------------- | --------------------------------------------- |
| ar   | Arabic     | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI             |
| bg   | Bulgarian  | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| bn   | Bengali    | speechmatics | STT-adaptive   | Gemini, Cartesia, xAI                         |
| cs   | Czech      | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| da   | Danish     | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| de   | German     | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI, AssemblyAI |
| el   | Greek      | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| en   | English    | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI, AssemblyAI |
| es   | Spanish    | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI, AssemblyAI |
| fi   | Finnish    | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| fr   | French     | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI, AssemblyAI |
| gu   | Gujarati   | deepgram     | VAD            | Gemini, Cartesia                              |
| he   | Hebrew     | speechmatics | STT-adaptive   | Gemini, Cartesia                              |
| hi   | Hindi      | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI             |
| hr   | Croatian   | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| hu   | Hungarian  | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| id   | Indonesian | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI             |
| it   | Italian    | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI, AssemblyAI |
| ja   | Japanese   | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI             |
| kn   | Kannada    | deepgram     | VAD            | Gemini, Cartesia                              |
| ko   | Korean     | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI             |
| mr   | Marathi    | speechmatics | STT-adaptive   | Gemini, Cartesia                              |
| ms   | Malay      | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| nl   | Dutch      | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs                  |
| no   | Norwegian  | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| pl   | Polish     | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| pt   | Portuguese | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI, AssemblyAI |
| ro   | Romanian   | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| ru   | Russian    | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs, xAI             |
| sk   | Slovak     | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| sv   | Swedish    | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| ta   | Tamil      | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs                  |
| te   | Telugu     | deepgram     | VAD            | Gemini, Cartesia                              |
| th   | Thai       | speechmatics | STT-adaptive   | Gemini, Cartesia                              |
| tl   | Tagalog    | speechmatics | STT-adaptive   | Cartesia, ElevenLabs                          |
| tr   | Turkish    | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI             |
| uk   | Ukrainian  | speechmatics | STT-adaptive   | Cartesia, ElevenLabs                          |
| vi   | Vietnamese | speechmatics | STT-adaptive   | Gemini, Cartesia, ElevenLabs, xAI             |
| zh   | Chinese    | deepgram     | semantic       | Gemini, Cartesia, ElevenLabs, xAI             |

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
- **Voices**: the providers with voices in this language. Any of them can
  be the active text-to-speech provider in your workspace settings for a
  call in this language.
  English (`en`), Spanish (`es`), Portuguese (`pt`) and French (`fr`) also
  have regional accents with their own Gemini voices. See [Voices](#voices).

## Voices

Hail's default voice is Charon, a Gemini voice, in every language with
Gemini in the Voices column. The other languages start with a Cartesia
voice. On a self-hosted install, Charon needs Gemini set up. To pick a
voice, send `voice_config.voice_id`. `voice_provider` names the provider
of that voice, and Hail fills it in when you save a voice. Use one of Hail's voices, or a voice from the provider of your own
speech key in your workspace settings. Any other voice is refused with
`422`.

A call with `agent_id` merges its `voice_config` over the agent's, key by
key. A call that names no voice keeps the agent's voice in the agent's
`language`, and in a new `language` when Hail's voice list says that voice
speaks it.
Otherwise it uses that language's default voice. An accent voice speaks only
its own base language (`en`, `es`, `pt` or `fr`). A voice from the provider of your own speech key stays,
and Hail checks it with that key.

Regional accents: British, Australian, Canadian, Irish, Indian, New
Zealand and South African English; Spanish from Spain, Mexico and
Argentina; Portuguese from Brazil and Portugal; French from France and
Canada. Each accent has its own Gemini voices. To use one, keep `language`
as the base code (`en`, `es`, `pt`, `fr`) and set `voice_id` to one of that
accent's voices. In the console, each accent is its own entry in the
language list under
[Language and voice](https://hail.so/console/calls/settings).
[Agents](agents.md) shows the same choice in the API.

If a voice stops working during a call, the agent goes on in another voice
from the Voices column, of the same gender when Hail knows it.

## One language per call

The agent speaks the call's language from start to end. Asked to switch,
it says in one sentence that it keeps to this language on this call, then
goes on in it. To use another language, set it on the next call or on the
agent.

Canonical data: [`core/hailhq/core/languages.py`](../../core/hailhq/core/languages.py).
Voice routing: [`voicebot/hailhq/voicebot/pipeline.py`](../../voicebot/hailhq/voicebot/pipeline.py).
More call settings: [Call controls](call-controls.md).
