# Call controls

What you can set on a voice call, who runs the conversation, how the call
ends, and what your app hears while it runs.

```bash
curl -X POST "$HAIL_API_URL/v1/calls" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' -d '{
    "to": "+14155550100",
    "system_prompt": "Confirm order A1001 ships Friday. Do not offer refunds.",
    "first_message": "Hi, I am calling about your order.",
    "tools": ["send_sms"],
    "voice_config": {"language": "es"},
    "recording_enabled": false,
    "metadata": {"ticket": "T-1001"},
    "recipient_consent": true
  }'
# → {"id": "0d9c...", "status": "queued", ...}
```

Schema: `CallCreate` in [`openapi/openapi.yaml`](../../openapi/openapi.yaml).

## What you set on each call

Every field on `POST /v1/calls` applies to that call only.

- `system_prompt`: the task and the rules for this call. With `agent_id`,
  it replaces the agent's saved instructions for this call. To keep them
  and add details for this call, send `context` instead.
- `first_message`: the opening line, said right after the AI line. On
  Hail's model, a hello the AI line already said is usually left out, and
  so is an opening part right after it that only says again that the agent
  is an AI agent speaking for your business or for you, so the call opens with one greeting
  and one introduction. Omitted on an outbound call, the
  agent's model (Hail's, or yours with `llm`) writes a short opening that
  says why it is calling. When the person answers but says nothing and
  `ai_disclosure` is on, the agent says the AI line, then waits a few
  seconds for an answer before it says why it is calling. Omitted on an
  agent that answers inbound calls, the agent waits for the caller to
  speak.
- `llm`: your own model for this call. See [below](#who-runs-the-conversation).
- `tools`: the built-in tools the agent may use on this call, such as
  `send_sms` or `transfer_call`. Omitted, the agent's list applies, or every
  tool your workspace supports. A tool left out of the list is off for the
  call. `[]` keeps only the tools every call has: `end_call`,
  `extend_call`, `send_dtmf`, `switch_language` and
  `wait_for_other_party`, plus
  `opt_out_of_calls` on calls Hail places. These stay on whatever the list
  says. Hail's settings guide is added when a workspace
  member is on the line, and `search_knowledge` when the agent answers from
  your documents. The agent's [HTTP tools](agents.md#call-your-api-http-tools) and
  [connected tools](agents.md#connect-your-own-tools-integrations) stay on too.
- `voice_config`: `language` (one of the [39 languages](languages.md)),
  `voice_id`, and `voice_provider`. For a regional English accent, keep
  `language` as `en` and set one of that accent's voices as `voice_id`. See
  [Voices](languages.md#voices).
- `recording_enabled`: `true` or `false` for this call. Omitted, the agent
  and then the workspace setting decide. When on, the agent says "This
  call is recorded." right after the AI line, unless your custom AI line
  already says so. A call flow that records says it first, and the agent
  does not repeat it.
- `ai_disclosure`: speak the AI line first (default `true`).
- `follow_caller_language`: answer in the caller's language when they
  switch to another one the call can hear and speak. Omitted, the agent's
  setting decides, then the workspace setting (off unless turned on).
  `false` keeps the call in `voice_config.language`. See
  [Calls in more than one language](languages.md#calls-in-more-than-one-language).
- `metadata`: a JSON object that Hail stores with the call. The model does
  not see it, and `GET /v1/calls/{call_id}` does not return it. Keep your
  own record keyed by the call `id`. Put what the agent must know in
  `system_prompt`.
  Keys that start with `recording_`, `pbx_check_` or `phone_check_`, and
  the keys `failure_code`, `caller_hidden_reason`, `help_desk_email`,
  `call_trial`, `transcript_retention_days` and `transcript_erased_at`, are
  reserved and refused with `422`.
- `message_type`: send `"marketing"` for a sales or promotional call, with
  `consent_source` (where the person agreed to hear from you). A call that
  reads like one and is not marked `"marketing"` is refused with `403`, and
  the answer says what to change. So is a marketing call whose content shows
  the person did not agree to hear from you. Default: `"informational"`.
- `agent_id`: start from a saved [agent](agents.md). A field you send on
  the call wins over the agent's value. `voice_config` merges key by key:
  the call keeps the agent's voice while it keeps the agent's `language` and
  names no voice. See [Voices](languages.md#voices).

These are set on the [agent](agents.md), not per call:

- `max_duration_seconds` (60 to 3600): the call time limit. The workspace
  call settings hold a default for agents without one, so every call has a
  limit. Hail can also shorten it to what the workspace balance covers.
  When the task needs more time, the agent adds it with `extend_call`. See
  [Call time limit](agents.md#call-time-limit).
- `handover_max_duration_seconds` (60 to 3600, default 1800): the limit once
  a person takes the call.
- `handover_contacts`: the people the agent can pass the call to.

A live call keeps the settings it started with. Changing the agent changes
the next call, not the one in progress.

## Workspace call settings

```bash
hail call settings set --follow-caller-language --max-minutes 15
```

The workspace call settings apply to every call whose agent, or the call
itself, sets no value of its own. A workspace owner or admin changes them
with `PATCH /v1/call-settings`, sending only the fields to change.
`GET /v1/call-settings` reads them.

- `follow_caller_language`: calls without an agent answer in the caller's
  language when they switch. Off by default. See
  [Calls in more than one language](languages.md#calls-in-more-than-one-language).
- `recording_enabled` and `recording_retention_days` (7, 30 or 365):
  whether calls are recorded, and for how many days a recording is kept
  after the call ends. `null` days keeps it while the account is open. See
  [Call recording](call-recording.md).
- `transcript_enabled` and `transcript_retention_days` (7, 30 or 365):
  whether a call's transcript and summary are kept after the call ends, and
  for how many days after the call ends. On by default. `null` days keeps
  them while the account is open, which is the default. See
  [Transcripts and summaries](#transcripts-and-summaries).
- `max_duration_seconds` (60 to 3600): the limit for agents without their
  own. `null` returns to the default.
- `ai_disclosure_line`: the workspace AI line. It must tell the person they
  are talking to an AI, or the save is refused with `422`. `null` returns
  to the built-in line.

The same settings are in the console
([Call settings](https://hail.so/console/calls/settings) ↗), in MCP, and
in the SDK (`client.call_settings`).

### Transcripts and summaries

A call keeps the two settings saved when it starts, so a later change
applies to future calls only, as for recordings. The days count only while
`transcript_enabled` is on.

With `transcript_enabled` off, everything you set up still arrives first:
the `call.summarized` webhook with the transcript and summary, and the
summary email. The transcript and summary are cleared after that, within
about a minute of the last delivery. With 7, 30 or 365 the days count from
the end of the call.

What is cleared:

- what was said on the call (`transcript` in `GET /v1/calls/{call_id}` is
  then empty),
- what the agent passed to its tools during the call,
- the transcript and summary in the stored `call.summarized` deliveries, and
  the answer your endpoint gave to each (it can repeat them),
- the text of the call's summary emails in Hail.

A `call.summarized` delivery that still waited when the call was cleared
(its subscription was off) ends and is not sent later, also when you turn
the subscription back on: the event is never sent with an empty transcript.
Asking for a delivery of a cleared call again is refused with `409`, and the
delivery stays as it is.

What stays: the call itself (times, length, status, numbers and charges),
which tools ran and whether they worked, the texts and emails the agent sent
during the call (they are messages of their own), technical error details,
and the recording, which follows `recording_retention_days`. Copies already
delivered to your webhook, email inbox or connected tools are yours to
manage.

Hail writes the call `metadata` keys `transcript_retention_days` and
`transcript_erased_at`, and a call cannot set them, so a call cannot change
how long its own transcript is kept.

Your plan sets how many calls your workspace can have at the same time.
When all of them are in use, `POST /v1/calls` returns `429` without a
`Retry-After` header: place the call again when one ends. An inbound call
then fails with `end_reason` `too_many_calls`.

## Who runs the conversation

Pick one of three setups. Hail runs the phone line, speech to text, text to
speech, and turn taking in all three.

1. **Hail's model with your instructions.** Send `system_prompt`, or an
   `agent_id`. Hail's model decides what to say.
2. **Hail's model plus your API.** Add [HTTP tools](agents.md#call-your-api-http-tools)
   to the agent. During the call, Hail sends a signed POST to your URL with
   the arguments the model chose and the `call_id`. Your answer goes back to
   the model. `timeout_seconds` is 1 to 10 (default 5). `wait_message` is
   said while Hail waits. A timeout, a non-2xx status, or an unreachable
   host gives the model a short error, and the call goes on. Your API keeps
   its own permissions, so it decides what an action may do.
3. **Your own model.** Send an `llm` block, or save an endpoint for the
   workspace. Hail calls your OpenAI-compatible endpoint on every turn with
   the conversation as text. Your model returns text and Hail speaks it.
   See [Bring your own LLM](byo-llm.md).

## How a call ends

- **The agent hangs up.** The `end_call` tool ends the call after the agent
  says goodbye. The agent uses it when the other person is done or asks to
  stop. On outbound task calls it can also end once the task is done.
  `end_reason` is `normal_hangup`.
  When the other person starts talking during the goodbye, the call stays
  open and the agent answers them.
- **The person you called asks not to be called again.** They can say it
  in any language. The agent saves their phone number with the
  `opt_out_of_calls` tool, tells them they will not get calls from you
  again, says goodbye and hangs up. `end_reason` is `normal_hangup`. See
  [Do-not-call requests](#do-not-call-requests).
- **Nobody answers the agent.** When the line goes quiet or no words come
  through, the agent checks on the other person up to three times, then says
  goodbye and hangs up. It does not check while a handover contact's phone
  rings, on hold, or in a phone menu. `end_reason` is `normal_hangup`.
- **The other person hangs up.** `end_reason` is `normal_hangup`.
- **The time limit is reached.** Shortly before the limit, the agent is
  reminded to finish the task, and it can add time with `extend_call`. At
  the limit the agent says goodbye and the call hangs up. `end_reason` is
  `soft_cap_reached`.
- **A machine answers an outbound call.** Hail hangs up without leaving a
  message. `status` is `no_answer` and `end_reason` is `voicemail_reached`
  or `machine_unavailable`.
  See [answering machine detection](architecture.md#answering-machine-detection-and-dtmf).
- **Your own model keeps failing.** After three failed turns in a row on a
  per-call `llm`, Hail says goodbye and ends the call with
  `end_reason=llm_endpoint_failed`. See [failure modes](byo-llm.md#rules-and-failure-modes).
- **The agent cannot go on.** When the model, the voice or speech-to-text
  stops working for good during a call, the agent says it has to end the
  call and hangs up. While a handover contact is on the line, the two people
  stay connected. `status` is `failed` and `end_reason` is `agent_error`.

`end_call` is on every call, so Hail's model can hang up. Your own model
needs tool calling to use it. See
[Bring your own LLM](byo-llm.md#the-contract). While a person from a
handover is on the line, `end_call` does nothing, so the two people stay
connected.

## Do-not-call requests

When a person your agent called asks not to be called again, Hail saves
their phone number on your workspace's do-not-call list. It works on every
call you place, whatever your instructions or `tools` list say. Your
instructions do not need a line for it.

After that, `POST /v1/calls` to that number returns `403` with the reason
`recipient is on the suppression list (the person asked on a call not to be
called again)`. Texts and email to the person still go out: they opt out of
those with STOP or the unsubscribe link.

The agent saves a number only when the person clearly asks not to be
called again, never for "not interested" or "call me later". To fix a
mistake, see the list with `GET /v1/calls/suppressions` (`source` is
`call_request`) and remove a number with
`DELETE /v1/calls/suppressions/{number}`. CLI: `hail call suppressions list`
and `hail call suppressions delete <number>`. SDK:
`calls.list_suppressions()` and `calls.delete_suppression(number)`.
Removing a number is not consent: call the person again only when you have
a lawful reason.

On a call your agent answers, the agent says it will pass the request on.
It shows in the call's transcript. The number is not saved there, since
anyone can fake the number they call from.

Nothing is saved for your own team: a phone that belongs to a member of your
workspace, or a phone your workspace confirmed with a code. Those are the
phones Hail rings for handovers and call flows. Code:
[`opt_out_of_calls.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/agent_tools/opt_out_of_calls.py).

## What your app hears

While the call runs:

- Webhooks: `call.received` (inbound), `call.answered`, `call.transferred`.
- `GET /v1/calls/{call_id}` returns `status` and the transcript turns so far.
  The transcript grows while the call runs.
- `GET /v1/events?id=call:<call_id>` walks the call's events in order. Pass the
  response's `next_cursor` as `cursor` to keep reading.

After the call:

- Webhooks: `call.completed`, `call.failed`, `call.busy`, `call.no_answer`.
- [`call.summarized`](webhooks.md#call-summarized): the full transcript and
  a short summary.
- `GET /v1/calls/{call_id}`: the final `status`, `end_reason`, and transcript.

All event names and payloads: [Webhooks](webhooks.md#event-types).

## Phone menus, handover and voicemail

- **Phone menus.** The agent presses keypad keys with `send_dtmf`, at any
  point in the call. See [answering machine detection and DTMF](architecture.md#answering-machine-detection-and-dtmf).
- **Handover.** With `handover_contacts` set, the agent passes a live call to
  a person with `transfer_call`, when the call's `tools` allow it. See [Hand over to a person](agents.md#hand-over-to-a-person).
- **Holds.** Asked to wait, the agent stays quiet with
  `wait_for_other_party` until the other person speaks again. After every
  two minutes of silence it asks once whether they are still there. See
  [Holds](architecture.md#holds).
- **Voicemail.** Outbound calls detect voicemail and hang up without a message.
