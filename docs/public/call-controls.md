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
  `extend_call`, `send_dtmf` and `wait_for_other_party`. These stay on
  whatever the list says. Calls Hail places also keep `reached_voicemail`.
  Hail's settings guide is added when a workspace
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
- `leave_voicemail`: leave one short message if the call reaches voicemail
  (default `true`). `false` hangs up without a message. Omitted with
  `agent_id`, the agent's setting applies. See [Voicemail](agents.md#voicemail).
- `follow_caller_language`: answer in the caller's language when they
  switch to another one the call can hear and speak (default `true`;
  omitted, the agent's setting). `false`
  keeps the call in `voice_config.language`. See
  [Calls in more than one language](languages.md#calls-in-more-than-one-language).
- `metadata`: a JSON object that Hail stores with the call. The model does
  not see it, and `GET /v1/calls/{call_id}` does not return it. Keep your
  own record keyed by the call `id`. Put what the agent must know in
  `system_prompt`.
  Keys that start with `recording_`, `pbx_check_` or `phone_check_`, and
  the keys `failure_code`, `caller_hidden_reason`, `help_desk_email` and
  `call_trial`, are reserved and refused with `422`.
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
- **Nobody answers the agent.** When the line goes quiet or no words come
  through, the agent checks on the other person up to three times, then says
  goodbye and hangs up. It does not check while a handover contact's phone
  rings, on hold, or in a phone menu. `end_reason` is `normal_hangup`.
- **The other person hangs up.** `end_reason` is `normal_hangup`.
- **The time limit is reached.** Shortly before the limit, the agent is
  reminded to finish the task, and it can add time with `extend_call`. At
  the limit the agent says goodbye and the call hangs up. `end_reason` is
  `soft_cap_reached`.
- **A voicemail box answers an outbound call.** The agent leaves one short
  message after the tone, unless `leave_voicemail` is off. `end_reason` is
  `voicemail_reached`. `status` is `completed` after a message, or when a
  person spoke with the agent before the call reached voicemail; otherwise
  it is `no_answer`. A machine that takes no message hangs up at once:
  `status` is `no_answer` and `end_reason` is `machine_unavailable`.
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
- **Voicemail.** Outbound calls detect voicemail, also behind a phone menu
  option for leaving a message. The agent leaves one short message after the
  tone: who is calling and why, plus a number to call back when its
  instructions give one, in words its instructions shape. Set `leave_voicemail` to `false` on the agent or the call to hang
  up without a message. See [Voicemail](agents.md#voicemail).
