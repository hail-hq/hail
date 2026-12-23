# Voice choices in onboarding and Call settings

The backend owns the language options and voice selection. The website displays
at most three choices and the existing Advanced provider controls. It does not
keep a separate onboarding language or voice allowlist.

## Language and model eligibility

`core/hailhq/core/languages.py` declares Hail's pipeline capabilities. Its 39
languages predate onboarding. Coverage requires both speech recognition and
speech synthesis. Provider catalogue growth does not automatically extend the
pipeline or its public API contract.

Cartesia does not provide a model-capability discovery endpoint. The registry
therefore records reviewed Sonic 3.5 and 3.6 model IDs and their intersection
with Hail's pipeline languages. Unknown models get no automatic suggestions.
Operators can declare another model's capabilities through
`CARTESIA_MODEL_LANGUAGES`. With the workspace's own key, Advanced provider
editing can still use other model IDs. Review the model documentation before adding a capability override.

ElevenLabs capabilities come from `GET /v1/models`. A voice must also list the
requested language and the configured model in `verified_languages`.

## Discovery and selection

Both integrations walk every catalogue page before selection. A missing,
repeated or excessive pagination cursor fails that provider's discovery instead
of silently ranking an incomplete page. The catalogue cache lasts 15 minutes
and includes provider, model and a credential fingerprint in its key.

Cartesia discovery includes active public voices. A requested language must
match a supported accent, or the reported primary language for legacy entries
without accents. Additional multilingual accents count as support.
`is_native` identifies the original accent. It does not describe the complete
set of languages a voice can speak.

ElevenLabs discovery lists the voices saved on Hail's ElevenLabs account. It
keeps only Hail's approved voices. Default premade voices, private clones and
other saved voices are excluded.

Selection applies these rules in order:

1. A language with approved voices offers only those, in their listed order.
2. Otherwise, include eligible voices from Hail's existing default voice
   configuration.
3. Fill remaining places with original-language voices first. Prefer a gender,
   provider and accent region not already represented. Break ties by name,
   provider and voice ID for stable results.

These are listening suggestions. The algorithm does not assign quality scores
or infer quality from description keywords. Human listening review is still
needed to call a voice preferred for a language or use case.

Accent flags use the provider's locale for the requested language. Ambiguous
accent metadata uses a neutral icon. Country of origin is never an accent.

One failed provider does not remove choices from another provider. The response
marks partial discovery so the website can offer Retry. All pipeline language
options remain available, including those without house suggestions.

## Approved voices

Charon (Gemini) is Hail's default voice in every language Gemini speaks. The
picker shows it first and calls with no saved voice speak it.

Every language Gemini speaks offers a female and a male voice. When the list
has only one gender, the picker adds Gemini's voice of the other: the first
`PRESET_BACKUP_VOICES` pick in `core/hailhq/core/voice_genders.py` (Charon
male, Kore female). In a full list of three, it replaces the last one.

Each preset voice (Gemini, xAI, AssemblyAI) carries `multilingual: true` in
the catalogue: one voice speaks every language its provider supports. Cartesia
and ElevenLabs choices leave the key out.

`core/hailhq/core/approved_voices.py` lists Hail's approved voices: up to 3 per
language, each listened to at phone quality and approved by the owner. Each
entry has a provider, a voice ID, a gender and a reason.

An approved voice must fit phone calls, have a stated lifetime and not be
named after a real person. Only ElevenLabs' own Infinity voices qualify: they
state a notice period of about 11 years. Library voices recorded and shared by
people are not approved. Cartesia states no lifetime, so no Cartesia voice is
approved yet. ElevenLabs' default voices are not offered: ElevenLabs retires
them on December 31, 2026.

ElevenLabs keeps a voice's notice period only for accounts that saved or used
it. Save a new approved voice on Hail's ElevenLabs account before adding it:
one test request with the voice ID saves it.

Without the workspace's own key, an agent, a call or a workspace voice setting
can use only Hail's voices: the approved voices, the picker's voices and the
configured default voices.

## Backup voices during a call

A call speaks its own voice first, then backups
(`_CallTTSFallbackAdapter` in `voicebot/hailhq/voicebot/pipeline.py`). A
failed voice of Hail's stays out for the rest of the call, and the agent says
nothing about the change. A workspace's voice on its own key comes back once
it works again. When every voice failed with nothing spoken in between, every
voice is tried again, the call's own voice first.

Each backup has the call's voice gender when Hail knows it
(`core/hailhq/core/voice_genders.py`). Per provider, the backup is the first
of:

1. An approved voice of that gender made for the call's language.
2. The default voice (`ELEVENLABS_VOICE_ID`, `CARTESIA_VOICE_ID`, Gemini's
   Charon), when it has that gender.
3. An approved voice of that gender made for another language.
4. For Gemini, `PRESET_BACKUP_VOICES` (Charon male, Kore female).

The Cartesia and ElevenLabs default voices stay as the last backup either
way. On Hail's keys,
backups on another provider come first, since an outage takes down a whole
provider; within each group, same-gender backups come first.

## Regional accents

`ACCENTS` in `core/hailhq/core/approved_voices.py` lists the regional accents
of a language: English (UK), English (Australia), and others. The language
list (`languages[].accents` in `GET /internal/voices`) gives each accent's
region code, name and voice IDs. The console shows each accent as its own
language entry, and finds a saved voice's entry by its voice ID.

`GET /internal/voices?language=en&accent=GB&include_direct=true` returns only
that accent's voices, the first one the default. The call keeps the base
language (`en`, `es`, `pt`, `fr`); the saved voice carries the accent.

Each accent's voices are Gemini voices whose `language_code` in Gemini's
voice list is that locale (`en-GB`), on the same model as Charon. Gemini
lists Latin American Spanish as one `es-419` locale: its accent field
(Mexico Spanish, Argentina Spanish) picks each country's voices, and the
accent's `gemini_locale` records `es-419`. Each accent
has 3 to 6 voices, female and male, from Gemini's agent voices (customer
support, concierge), spread over the regional accents Gemini lists for the
locale (Winchester, Manchester, Glasgow). Each one read a test line word for
word at 8 kHz phone quality in a speech-to-text check.

A failed accent voice falls back like any Gemini voice: a backup of the same
gender on another provider, which may have another accent.

Gemini genders come from `core/hailhq/core/preset_voice_genders.json`, which
the `voices-sync-genders` job rewrites every Monday
(`scripts/ops/sync_voice_genders.py`). The sync refuses a list that drops a
`PRESET_BACKUP_VOICES` pick or an accent's voice, or changes its gender.
