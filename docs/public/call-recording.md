# Optional call recording

Workspace owners choose recording in **Phone → Settings** or during onboarding.
Recording is on for every workspace unless an owner turns it off.

Retention is **7 days**, **30 days**, **1 year** or **while your account is
open**; the default is 30 days. A call keeps the retention saved when it
starts, so later changes apply to future calls only. In the API the setting
is `recording_retention_days` (7, 30 or 365, or `null` for while the account
is open), next to `recording_enabled` in
[the workspace call settings](call-controls.md#workspace-call-settings).
A change of period applies to new recordings: a recording already made
keeps the period of its call, also when you change to or from "while your
account is open". A recording kept while the account is open is deleted
with the account's other call data after the account is closed, and when
the call or the person's data is erased.

Agents and individual calls can set `recording_enabled`. `true` records the
call and `false` does not, whatever the workspace setting. Omit it to follow
the agent, then the workspace.

When Hail records a call an agent answers or places, the agent says so right
after the AI line, in the call's language ("This call is recorded."). It
still says it when the AI line is off. If the custom AI line (the agent's or
the workspace's) already says the call is recorded, the agent does not add
it. A call flow that records says it before any phone rings, and the agent
does not say it again.

The recording starts when the call is answered, on calls in, calls out and
calls from the browser, so it holds the first words too. If the call ends
before the notice has played in full, that audio is deleted and never stored:
a short hang-up, a voicemail box, or a notice the voice did not finish (the
agent says it once more before that).
The recording status is then `erased`, and the call's `metadata` has
`recording_told` set to false.

Recording never blocks a call. If capture fails, the call continues and the
recording status is `unavailable` or `failed`.

`GET /calls/{id}/recording` redirects to a short-lived signed playback URL and
returns 404 when no audio is available or it has expired. Call details carry
`recording_enabled`, `recording_status` and `recording_duration_ms`.

## Self-hosting

Set `HAIL_RECORDING_ENABLED=true` and `HAIL_RECORDING_RETENTION_DAYS` (7, 30 or
365; default 30), the period of a workspace that has saved no call settings. Configure `S3_BUCKET`, `S3_REGION`, `S3_ACCESS_KEY` and `S3_SECRET_KEY`;
`S3_ENDPOINT` for an S3-compatible store. `infra/terraform/s3_assets.tf` creates
the bucket with matching lifecycle rules and a recordings-only IAM user.
Each period has its own folder with its own expiry rule (`recordings/7d/`,
`recordings/30d/`, `recordings/365d/`). Recordings kept while the account is
open go to `recordings-kept/`, which has no expiry rule: a bucket you set up
yourself must let the recordings user write there and must not expire it.
The voicebot records each call itself and uploads the file when the call ends,
only when the notice has played. Until then the audio is an open file with no
name on the voicebot's disk: the system deletes it if the process stops.
No LiveKit recording setup is needed.

The file is stereo Ogg/Opus: the agent on the left channel, everyone else on
the right (the caller, a handover contact, hold music, keypad tones). In the
database, the call's `metadata` column keeps `recording_speakers`: for each
person, the stretches of the call (in ms) with sound on their line. It also
keeps `recording_waveform`: per channel, up to 600 points from 0 to 100, the
loudest moment of each equal stretch of the file. The console draws the
waveform from it and streams the audio. Erasing a recording removes both.

Recording never slows a call. The voicebot skips recording a new call when the
host is busy or low on disk (the status is `unavailable`), and stops a
recording that reaches its length limit or fills the disk (`metadata` then
has `recording_partial` set to true). The limits are constants in
[`voicebot/hailhq/voicebot/recording.py`](../../voicebot/hailhq/voicebot/recording.py).
