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

A call's speech chain has the call's voice first, then backup voices. When a
voice fails, the call moves to the next one and keeps it for the rest of the
call (`_CallTTSFallbackAdapter` in `voicebot/hailhq/voicebot/pipeline.py`).
The agent says nothing about it.

Each backup has the gender of the call's voice when Hail knows that backup's
gender (`core/hailhq/core/voice_genders.py`). For each provider, the backup is, in
order:

1. An approved voice of that gender made for the call's language. Its
   default voice goes first when it is one of them.
2. Its default voice, when it has that gender.
3. An approved voice of that gender made for another language.
4. For Gemini, its set backup voice of that gender (`PRESET_BACKUP_VOICES`).
5. Its default voice.

On Hail's keys, backups on another provider come first: a quota or an outage
takes down every voice on one provider. Within each group, backups of the same
gender come first, then those of unknown gender, then the others. So a backup of unknown gender on another provider (Cartesia's default voice, xAI, AssemblyAI) comes before a same-gender backup on the call's own provider: when that provider fails, the caller may hear another gender. A call whose
voice has no known gender keeps the default order. A workspace speaking on its
own key keeps the default order of Hail's backups. Their voices have the
gender of the call's chosen voice when Hail's chain starts with it, else of
the workspace's own voice.

When every voice has failed with nothing spoken in between (one sentence
every voice rejects, or a short outage before the call's first words), every
voice is tried again, the call's first voice first. When only the backups
failed since a voice last spoke, the backups are tried again first, and the
call's first voice comes back if they all fail once more with nothing spoken
in between.

An approved voice's gender is in its entry. A Gemini voice's gender comes from
`core/hailhq/core/preset_voice_genders.json`: the `voices-sync-genders` job
writes it every Monday from Gemini's voice list and opens a pull request when
it changes (`scripts/ops/sync_voice_genders.py`, which also runs by hand with
`--env-file .env`). xAI and AssemblyAI voices have no known gender.

The Gemini voice that backs up each gender is set in `PRESET_BACKUP_VOICES`
(Charon for male, Kore for female). The weekly file never changes that pick:
the sync refuses a list that drops a pick or changes its gender, and leaves
the file as it is. Change `PRESET_BACKUP_VOICES` first.

`ELEVENLABS_VOICE_ID` and `CARTESIA_VOICE_ID` are each provider's default
voice. A backup uses it when it has the call's gender and Hail has no voice
of that gender made for the call's language (step 2), or when Hail has no
approved voice of that gender for the provider (step 5). Since every
approved voice is an ElevenLabs voice, an ElevenLabs backup is nearly always
an approved voice: the caller keeps hearing the same gender.
