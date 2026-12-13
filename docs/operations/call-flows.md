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

A ring dials its targets into the caller's LiveKit room. Until a target
passes the answer check, that target hears only the prompt and the caller
hears only ringback. The voicebot does it with LiveKit track permissions
for its own tracks and track subscriptions for the phone lines' tracks:

- The voicebot's own tracks use track permissions
  (`set_track_subscription_permissions`), which the server checks before
  any subscription. LiveKit's phone bridge subscribes each line to every
  new audio track by itself, so an unsubscribe sent after a publish can
  lose that race. While a leg is held or a track is meant for one person,
  each participant may subscribe to its own ringback or prompt, plus the
  shared tracks (the agent's voice) unless it is a held leg. Permissions
  are set before the prompt or ringback is published; when they cannot
  be set, that leg counts `failed`. The end of the ring lets everyone hear
  the voicebot again.

- When a target leg joins the room (the carrier accepted the dial), and on
  every track it publishes, `UpdateSubscriptions(subscribe=False)` takes
  the caller's track and the voicebot's shared tracks away from that leg,
  and that leg's tracks away from everyone else.
- A call to `UpdateSubscriptions` that fails removes that leg: it counts
  `failed` and is never connected.
- The voicebot publishes a ringback track only the caller may subscribe
  to, and a prompt track per leg only that leg may subscribe to.
- `sip_dtmf_received` names the leg that pressed a key; only that leg's
  key counts.
- Connecting is the same call with `subscribe=True`, both ways.

**Method check:** this method was checked by one real call, not by
`flow_leg_probe.py`. Result:

| Checked by    | Date | Result |
| ------------- | ---- | ------ |
| one real call |      |        |

What to check on that call, and write in the table:

- Neither the caller nor the person hears the other before the key press,
  including the first second after the person picks up.
- The caller hears ringback while the phone rings and during the prompt.
- After the first prompt ends, the person has 10 s to press 1.
- After the key press, both hear each other at once.
- On a recorded call: what the recording holds before the key press (the
  recording takes every track in the room, also ringback and the prompt).

The probe can check one carrier without a full call flow. From the repo
root of a checkout whose `.env` holds the LiveKit project and the carrier's
outbound trunk:

```bash
uv run python scripts/ops/flow_leg_probe.py \
  --carrier twilio \
  --from +<a Hail number on that carrier> \
  --phone +<your phone> \
  --i-own-these-phones
```

Answer the phone and follow the prompts. Add a second `--phone` to also
check that 2 phones that pick up at once cannot hear each other. The probe
prints one PASS or FAIL line per check (`destination`, `source_call_id`,
`isolation`, `ringback`, `dtmf`, `join`) and deletes its room. Its report
holds no phone numbers or trunk ids.

If `isolation` or `dtmf` fails on a carrier, rings cannot rely on one room
for that carrier: stop and ask the owner.

## Answer check

- **`press_1`** (the default): the person hears "Call from <the caller's
  number, digit by digit>. Press 1 to take it." in the flow's language, at
  most twice. The recording notice (on a recorded call) and the first
  prompt get up to 15 s (`ANSWER_PROMPT_SECONDS`); then the person has
  10 s more (`ANSWER_KEY_SECONDS`), while the prompt plays once again. A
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
after a `detect` verdict, before they join. The recording takes nothing of
that person until they are joined with the caller: not their greeting or a
voicemail box, not their key press, not the prompt played to them
(`RingPrivacy` in `hailhq.voicebot.recording`). A person who never joins
leaves nothing in the file. The caller's ringback may be in it. Only the
legs a ring dialed or saw are left out, so a ring that ends early never
mutes a later leg. When an agent takes over after a ring, the recording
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
