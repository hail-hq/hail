# Call flows in the voicebot

Internal runbook for how the voicebot runs a number's call flow. The public
contract is the call flow route in [openapi/openapi.yaml](../../openapi/openapi.yaml).
The flow rules live in `hailhq.core.call_flows`; the walk in
`hailhq.voicebot.flow_walk`, the forward ring in `hailhq.voicebot.forward_ring`
and the answer check in `hailhq.voicebot.answer_check`.

## How a call walks its flow

1. A call comes in. The API (`hailhq.core.inbound_calls`) copies the number's
   flow into the job metadata (`flow`, `flow_step`, one block per agent step
   in `agents`). The call keeps that copy: a flow saved during the call
   changes the next call only.
2. The first step is an `agent`: the call runs exactly as an agent call did
   before flows.
3. The first step is a `ring` (or `end`): the voicebot builds no agent
   session. For a `ring` it publishes a silent audio track, because LiveKit
   answers the caller's leg only once another participant publishes audio.
   It waits up to 10 s for the answer, takes the track away, then walks. An
   `end` first step hangs up without answering:
   - `ring` dials its person (a forward ring, below). `answered` connects
     the caller and the person until one hangs up. `no_answer` and `failed`
     follow that arrow.
   - `agent` (reached from a ring) re-reads the agent: live, takes calls,
     same workspace. It sets the call's agent, voice, prompt and time limit
     (`start_agent_step`), and the agent answers. An agent that was deleted
     or paused since the save ends the call `no_agent`.
   - `end` hangs up (`normal_hangup`).
   - A ring with no arrow for its outcome hangs up: status `no_answer`,
     end reason `user_unavailable`.
4. Time limit with no agent: the call's `max_duration_seconds` until a
   forward ring connects, then the handover limit
   (`handover_max_duration_seconds`, else 30 min), capped by what the
   balance pays for. At the limit the voicebot says the time-limit line and
   ends the call `soft_cap_reached`.

A forward ring connected the call: the person hanging up ends the call
`normal_hangup`. The caller hanging up while phones ring deletes the room:
every ringing leg is hung up and recorded.

## Forward ring and handover ring

- **Forward ring**: a `ring` step the call reaches from `start` or from
  another ring. It rings one person (the API refuses more). The voicebot
  code dials any number of targets at once and connects the first who
  passes the answer check; the others are hung up.
- **Handover ring**: a `ring` step an agent hands over to. It rings up to 5
  people, one at a time, as the agent picks them with `transfer_call`. The
  agent offers only the ring's people (`handover_ring` in the job
  metadata), and every handover post carries `flow_targets`, so the API
  checks the person against that list. The phone rings for the step's
  `ring_seconds` and the person passes the step's answer check before the
  caller is connected. An agent's own handover contacts (no flow) keep the
  30 s ring and the silence check.

Before each dial, `hailhq.core.forward_dial.approve_forward` checks every
target again: in the workspace, a phone number (never a phone system
extension, see "Forward rings to phone system extensions (parked)"), a
confirmed phone check, the dial checks of a handover, not the caller's own
phone, the loop guards, and the balance (one dial on the call's hold). A refused target is not dialed; its reason is in the audit log.
All targets refused: the ring takes its `failed` arrow at once.

Each person dialed by a forward ring gets a text and an email: "A call to
<Hail number> from <caller> is ringing you now."

## Holding two lines apart

Each ring leg rings in a LiveKit room of its own
(`hailhq.voicebot.ring_room`), never in the caller's room:

- Before each dial the voicebot joins a new room named
  `<caller's room>-<leg identity>`, with a token it signs with the LiveKit
  key. The dial (`CreateSIPParticipant`) puts the phone in that room. A
  room the voicebot cannot join is never dialed; that leg counts `failed`.
- The person who picks up hears the recording notice and the prompt there,
  and presses 1 there (`sip_dtmf_received` in that room). The caller and
  any other target are in other rooms, so nobody hears anybody.
- The caller hears ringback in the caller's room.
- The leg that passes is moved into the caller's room
  (`MoveParticipant`, a LiveKit Cloud feature). Both hear each other from
  then on. A refused move hangs the leg up with its room: it counts
  `failed` and the caller never hears it.
- Every other leg is hung up by deleting its room. A leg whose dial was
  cancelled while it rang is watched for 70 s: a late pickup lands in its
  own room and is hung up there. The call's shutdown closes every ring
  room still open (deleting the caller's room does not end them).
- The ring room reports its legs to the call's leg tracker: a leg that
  picks up and never presses 1 (a voicemail box) is still a carrier leg
  with its answer time. The moved leg keeps one record.

An agent's own handover (`transfer_call`, no answer check) rings the same
way: its leg rings in its own room and is moved into the caller's room at
pickup, then the silence check runs in the call. A contact who picks up
after the caller cancelled lands in that room and is hung up there, so
they never hear the call.

The same design as LiveKit's agent-assisted warm transfer (a consultation
room, then `MoveParticipant`).

**Real call check.** Ring a phone you own from a call flow (`start` → ring,
`press_1`) and write the result here:

| Checked by                                           | Date       | Result                                                                                                                                                                  |
| ---------------------------------------------------- | ---------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| one real call, a test agent as the caller            | 2026-12-15 | The caller heard only ringback (its transcript holds no part of the prompt). The person heard the prompt with the caller's number, pressed 1, and both heard each other |
| one real call, after the prompt waits for the person | 2026-12-15 | The person heard the whole prompt from its first word                                                                                                                   |

Not checked yet: a recorded call, and two phones ringing at once.

What to check:

- Before the key press, the person hears only the notice and the prompt,
  and the caller hears only ringback. Talk on both phones to test it.
- After the first prompt ends, the person has 10 s to press 1.
- The prompt says the caller's number.
- After the key press, both hear each other at once, both ways.
- On a recorded call: the recording starts with the caller and holds the
  person only after the key press.

## Answer check

- **`press_1`** (the default): the person hears "Call from <the caller's
  number, digit by digit>. Press 1 to take it." in the flow's language, at
  most twice. It starts when the person speaks (their hello, or any
  sound) or 2 s after pickup (`ANSWER_PICKUP_SECONDS`), whichever comes
  first, and plays once the person's phone receives the prompt track. The
  recording notice (on a recorded call) and the first prompt, including
  that track wait, get up to 15 s (`ANSWER_PROMPT_SECONDS`); then the
  person has 10 s more (`ANSWER_KEY_SECONDS`), while the prompt plays
  once again. A "1" or a hang-up during the 2 s wait also counts. A
  long caller number or a slow language never shortens the time to
  press. A "1" during the prompts also counts. A "1" from that leg
  connects; no key, another key, or hanging up counts `no_answer`.
- **`detect`**: the voicebot listens to the first 6 s of the greeting and
  classifies it, as outbound calls do. A mailbox or phone menu counts
  `no_answer`; a person is connected (after the recording notice on a
  recorded call). No verdict: the person is connected if someone speaks
  within 15 s, else `no_answer`. It needs the one-shot speech model (the
  Deepgram key); without it every call gives no verdict.

`detect` stays refused by the API (`DETECT_ENABLED = False` in
`hailhq.core.call_flows`) until a measurement meets the bar: at least 40
calls per class, at least 95% of mailboxes caught and at least 98% of people
connected. Measure with phones you own, listed in a local file that is never
committed (format in the script's docstring):

```bash
uv run python scripts/ops/answer_check_eval.py \
  phones.json out.json \
  --carrier twilio \
  --from +<a Hail number on that carrier> \
  --i-own-these-phones
```

It prints, per class: calls, right verdicts, `no_verdict` count, median
seconds to a verdict, and whether the bar is met. Its report holds no phone
numbers. When the bar is met, set `DETECT_ENABLED = True`, change the
`answer_check` description in `hailhq.core.schemas`, regenerate
`openapi/openapi.yaml` and the CLI client, and write the counts in the PR.

## Caller number carriers

A flow's `show_caller_number` (default true) asks that the phones that ring
show the caller's number. At dial time
(`hailhq.core.forward_dial.caller_id`), the leg shows the caller's number
only when:

- the Hail number's carrier is in `CALLER_NUMBER_CARRIERS`
  (`hailhq.core.call_flows`), and
- the caller is a full international number (not hidden).

Otherwise the leg shows the Hail number. The list starts empty: until a
carrier is added, every forwarded leg shows the Hail number.

If a carrier refuses a leg that shows the caller's number (SIP 403,
`CALLER_ID_REFUSED` in `hailhq.voicebot.forward_ring`), the voicebot dials
that person once more showing the Hail number, for what is left of the ring.
The same dial hold covers it. A 603 (Decline) is the person refusing the
call: it is never redialed.

To add a carrier, after one passing test call:

1. On a test workspace, give a Hail number on that carrier a flow
   `start -> ring -> end` that rings a phone you own, with
   `show_caller_number: true`.
2. Call that Hail number from a second phone you own whose number is shown.
3. Pass: the ringing phone shows the second phone's number, and pressing 1
   connects. Fail: it shows the Hail number, or the call never rings.
4. On a pass, add the carrier's name (`PhoneNumber.provider`, for example
   `twilio`) to `CALLER_NUMBER_CARRIERS` in a PR, with the date and result
   in the table below. If the carrier needs a header to pass the number on,
   add it in `caller_id` for that carrier only, with the test that shows it.

| Carrier | Date | Result      |
| ------- | ---- | ----------- |
| twilio  |      | not run yet |
| telnyx  |      | not run yet |
| didww   |      | not run yet |

## Recording

A flow's `recording_enabled` records the whole call, whatever each agent's
own choice. The caller hears "This call is recorded." in the flow's language
before the recording starts:

- A call that starts with a ring: the voicebot says it once the caller's leg
  is answered, then starts the recording and the first ring.
- A call that starts with an agent: the agent says it just before its
  greeting; the recording waits for it.

Each person a ring connects hears it too: inside the `press_1` prompt, or
after a `detect` verdict, before they join. The recording records the
caller's room only, and a ring leg enters it only once it passed (see
"Holding two lines apart"): nothing of a person is in the file before
that, not their greeting or a voicemail box, not their key press, not the
prompt. A person who never joins leaves nothing in the file. The caller's
ringback is in it. When an agent takes over after a ring, the recording
the walk started goes on, and the agent's shutdown stops and saves it. With the switch off, a call that
starts with a ring records nothing until an agent that records takes over.

## Loop guards

- **Guard 1**: the caller is a Hail number whose own flow forwards. The call
  carries `skip_forward`; every forward ring dials nothing and takes its
  `failed` arrow.
- **Guard 2**: a phone already ringing for (or connected to) another call's
  forward ring is not dialed again (`phone_on_live_forward`, reading the open
  `forward` rows of `call_legs`). It catches two workspaces that forward to
  each other's phones. A row of a call that ended is not live, even when a
  worker crashed before it closed the row. It matches phone numbers only: a
  forward ring never rings an extension (next section).

## Forward rings to phone system extensions (parked)

Owner ruling, 2026-12-08: a forward ring rings phone numbers only, never a
phone system extension. An agent's handover to an extension works as
before.

What is refused, and where:

- **Save**: `PUT /v1/numbers/{id}/call-flow` answers 422 for a forward
  `ring` step whose person has only an extension (`EXTENSION_FORWARD` in
  `hailhq.api.routes.call_flows`), naming the step. A handover ring keeps
  extension targets only on a phone system number (the agent's handover
  dials the extension inside it); on any other number it refuses them too
  (`EXTENSION_NO_PHONE_SYSTEM`), since a carrier cannot dial an extension.
  A ring step with nobody it can ring shows `needs_targets`.
- **Dial time**: `approve_forward` dials the person's phone number only. A
  person with only an extension is skipped with the audit reason
  `extension` (`call.forward.blocked`), never dialed.

Why: an extension can forward the call back to the Hail number, and the
call then loops. Guard 1 misses it: the call that comes back shows the
original caller, who is not a Hail number. Guard 2 matches phone numbers
across workspaces and does not see extensions.

Loop rules tried, and the case each one broke:

- **Match the extension in every workspace**: two workspaces with
  extension 101 block each other.
- **Match the extension inside the workspace**: a reception or ring group
  extension takes one caller at a time, and two phone systems in one
  workspace that both have extension 101 block each other.
- **Match the same caller on the same phone system**: misses the loop when
  the phone system shows the extension's own number instead of the caller,
  and blocks a second caller when a company shows one main number for all
  its staff.
- **With a hidden caller, any live forward to the extension blocks**: a
  phone system that sends every caller as anonymous by default (3CX does)
  makes a ring group take one caller at a time.

To lift it, Hail needs a loop rule tested on a real phone system: for
example a hop marker that the phone system passes back on the call that
returns, or treating calls from the phone system's own numbers as unknown.
Test it with 3CX (anonymous callers, ring groups) before turning extension
targets back on. Then remove the save refusal and the dial-time skip in the
same PR.

## Reading a forward

- **Call event** `forward`, one per target: `node_key`, `contact_id`,
  `name`, `outcome` (`answered`, `no_answer`, `busy`, `failed`),
  `sip_status`, `ring_ms`. A target refused before the dial has `failed`
  and no `sip_status`.
- **Webhook** `call.forwarded`, once per call, when a target is connected.
- **Audit** `call.forward.blocked`, one per refused target, with the reason
  (`insufficient_funds`, `carrier_route_failed`, `no_contact`, `no_phone`,
  `extension` (the person has only a phone system extension, which a forward
  ring never rings), `contact_is_on_call`, `unchecked_phone`, `on_live_forward`, or a dial
  check reason).
- **Call legs**: each dial writes a `call_legs` row with role `forward` at
  dial time (loop guard 2). Its SIP ids and cost are filled in when the call
  ends. A dial nobody answered keeps `answered_at` empty.

## Deploy order

The API and the voicebot ship together. The API swaps first and the new
voicebot registers up to about 2 minutes later. A flow that starts with a
ring, saved in that window, reaches an old voicebot, which reads only the
number's agent: those calls end `no_agent` until the new voicebot runs.
