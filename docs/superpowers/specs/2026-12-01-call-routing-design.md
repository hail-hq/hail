# Call routing: an AI agent, a phone, or both

Each phone number gets a call flow. The flow says what happens when the
number rings: an AI agent answers, one or more phones ring, or both in an
order the customer picks ("AI first, then my phone", "my phone first, then
AI if nobody answers").

This spec covers the hail side: the data model and API (PR 2), the
voicebot running the flow (PR 3), and the docs and tools (PR 4). The
billing site prices the calls and draws the flow editor in its own PRs.

## How the 2 phone lines are joined

The voicebot bridges them in LiveKit, as the agent handover does today:
it dials each target with `create_sip_participant` into the call's room.
This keeps "if nobody answers, go to the agent", the recording, and one
row per leg in `call_legs` with its carrier cost.

Two other ways were tested and not picked for v1:

- A SIP transfer (REFER) hands the call to the carrier, so the agent
  cannot take it back, and carrier support differs.
- Forwarding at the carrier needs a new path per carrier and has no agent
  in the call at all.

## Price (owner decision, 2026-12-01)

A forwarded minute is priced like any other call minute: each leg uses a
plan minute of its country price group, or the same group price on pay as
you go. A call with 2 legs counts each leg by its own group, as a handover
does. There is no cheaper "no AI" rate.

## Flow model

A flow is a small directed graph.

Node kinds:

| Kind    | Settings                                    | Outgoing edges               |
| ------- | ------------------------------------------- | ---------------------------- |
| `start` | none; exactly one per flow                  | exactly one, kind `next`     |
| `agent` | `agent_id` (a voice agent of the workspace) | at most one, kind `handover` |
| `ring`  | 1 to 5 targets; `ring_seconds` 10 to 60; `answer_check` | see below |
| `end`   | none (hang up)                              | none                         |

A `ring` node is one of 2 kinds, set by its parent edges:

- **Handover ring**: exactly one parent edge, of kind `handover`, and no
  outgoing edges. Its targets are the people the agent may hand over to.
  The agent dials the one the caller asks for. When nobody answers, the
  caller goes back to the agent, as today.
- **Forward ring**: no `handover` parent edge. All its targets ring at
  once. Optional outgoing edges `no_answer` and `failed`; a missing one
  means hang up.

Rules (the API refuses a flow that breaks one, with a 422 that names the
node `key`):

- The graph has no cycles.
- Every node is reachable from `start`. At most 10 nodes.
- A `ring` node is a handover ring or a forward ring, never both.
- An `agent` node with no `handover` edge uses the agent's own handover
  contacts, as today.
- `no_answer` covers no pickup within `ring_seconds`, a pickup that
  stays silent for `HANDOVER_SILENCE_SECONDS` (a mailbox), and a pickup
  that fails the node's answer check (below). `failed`
  covers busy, a carrier refusal, a target that fails a dial-time check,
  and a node with no targets left.

Settings (owner decisions, 2026-12-02): `answer_check` is set on each
`ring` node; the others are one value per flow.

- `answer_check` on each `ring` node: how Hail knows a person, not a
  voicemail box, picked up.
  - `press_1` (default): the person hears "Call from <caller number>.
    Press 1 to take it." No 1 within `ANSWER_KEY_SECONDS` (10) means
    voicemail or a missed call: that target counts as `no_answer`.
    The 10 seconds start at pickup, after `ring_seconds` stopped.
  - `detect` (advanced): Hail listens to the greeting and decides,
    without a key press. The API refuses it (422, "not available yet")
    until PR 3 has measured it (below).
- `show_caller_number` (default off): the ringing phone shows the
  caller's number instead of the Hail number. The console shows a
  warning with a small diagram: carriers may refuse a number the
  workspace does not own, or mark it as less trusted ("Spam likely").
- `recording_enabled` (default off): record the whole call, also the
  parts no agent is on. The caller and each person who picks up hear a
  recording notice first.
- `language`: the language of the lines the flow speaks itself (the
  answer check prompt, the recording notice). One of the supported
  languages, default `en`.

The 3 starting templates in the console map to:

1. "AI agent answers": `start → agent`.
2. "Ring my phone": `start → ring`, `no_answer → end`.
3. "AI first, then my phone": `start → agent`, `handover → ring`.

## Schema

Tables checked before adding new ones:

- `phone_numbers`: holds `voice_agent_id`, one agent per number. A graph
  does not fit in columns, and routing state stays out of the entity
  table.
- `agent_handover_contacts`: an ordered list of phones per agent. It has
  no node or edge, and its owner is an agent, not a number.
- `email_forward_targets`: verified email forward destinations. It proves
  ownership with a link: a public confirm route finds a row by its token
  alone, and a global unique index covers that token. Its routes (resend,
  list, stop, member promotion) read every row of a workspace. A 6-digit
  phone code must never pass through that public route, so phone checks
  need their own table rather than a `channel` column and a filter in
  each of those routes.
- `sms_trial_phones`: one phone per workspace for trial texts, with
  texting consent fields. Forward targets need no texting consent.
- `sip_connections`: holds the ownership check of a connected phone
  system, per connection, not per phone.

### `call_flows`: one per number

| Column                     | Type                        | Rule                                                                    |
| -------------------------- | --------------------------- | ----------------------------------------------------------------------- |
| `id`                       | uuid PK                     |                                                                         |
| `organization_id`          | uuid NOT NULL               |                                                                         |
| `phone_number_id`          | uuid NOT NULL UNIQUE        | FK `phone_numbers(id) ON DELETE CASCADE`                                |
| `layout`                   | jsonb NOT NULL default `{}` | node positions for the editor; hail does not read it                    |
| `show_caller_number`       | bool NOT NULL default false | see Flow settings                                                       |
| `recording_enabled`        | bool NOT NULL default false | see Flow settings                                                       |
| `language`                 | text NOT NULL default `en`  | a supported language                                                    |
| `version`                  | int NOT NULL default 1      | +1 on each save; a save sends the version it read (409 when it changed) |
| `created_at`, `updated_at` | timestamptz                 |                                                                         |

### `call_flow_nodes`

| Column         | Type          | Rule                                          |
| -------------- | ------------- | --------------------------------------------- |
| `id`           | uuid PK       |                                               |
| `flow_id`      | uuid NOT NULL | FK `call_flows(id) ON DELETE CASCADE`         |
| `key`          | text NOT NULL | the editor's node id; UNIQUE `(flow_id, key)` |
| `kind`         | text NOT NULL | CHECK `IN ('start','agent','ring','end')`     |
| `agent_id`     | uuid NULL     | FK `agents(id) ON DELETE SET NULL`            |
| `ring_seconds` | smallint NULL | CHECK 10 to 60                                |
| `answer_check` | text NULL     | CHECK `IN ('press_1','detect')`               |

- CHECK: `agent_id` only on `agent`; `ring_seconds` and `answer_check`
  NOT NULL exactly on `ring`. The API fills `press_1` when it is left out.
- Partial unique index on `(flow_id) WHERE kind = 'start'`.
- UNIQUE `(flow_id, id)`, so edges can point at a node of their own flow
  only (below).
- An `agent` node whose agent was deleted refuses the call with `no_agent`,
  as a number with no agent does today.

### `call_flow_edges`

| Column    | Type          | Rule                                                                       |
| --------- | ------------- | -------------------------------------------------------------------------- |
| `flow_id` | uuid NOT NULL | FK `call_flows(id) ON DELETE CASCADE`                                      |
| `from_id` | uuid NOT NULL | FK `(flow_id, from_id)` → `call_flow_nodes(flow_id, id)` ON DELETE CASCADE |
| `to_id`   | uuid NOT NULL | FK `(flow_id, to_id)` → `call_flow_nodes(flow_id, id)` ON DELETE CASCADE   |
| `kind`    | text NOT NULL | CHECK `IN ('next','handover','no_answer','failed')`                        |

- PK `(from_id, kind)`: one edge of each kind per node.
- The API checks the graph rules above. The database checks only what a
  constraint can hold.

### `call_flow_targets`

| Column       | Type              | Rule                                                |
| ------------ | ----------------- | --------------------------------------------------- |
| `id`         | uuid PK           |                                                     |
| `node_id`    | uuid NOT NULL     | FK `call_flow_nodes(id) ON DELETE CASCADE`          |
| `contact_id` | uuid NULL         | FK `contacts(id) ON DELETE CASCADE`                 |
| `user_id`    | uuid NULL         | a member; same as `agent_handover_contacts.user_id` |
| `position`   | smallint NOT NULL |                                                     |

- CHECK: exactly one of `contact_id`, `user_id`.
- The contact must be in the flow's workspace and the user a member of
  it, checked on save and at each dial.
- The phone is read from the contact or the member at call time, as for
  handover contacts.
- A target is **dialable** when its contact or member is still in the
  workspace and its current phone has a verified, not stopped
  `phone_checks` row.
- Deleting a contact removes its targets. A member who leaves the
  workspace is skipped at call time (`user_id` has no FK, as for handover
  contacts). A `ring` node with no dialable target acts as a failed ring.
  `GET` marks such a node `needs_targets: true`, so the console can ask
  for a fix.

### `phone_checks`: proof the workspace can answer a phone

Every phone Hail forwards or hands a call to needs a verified check once,
a contact's or a member's (owner decisions, 2026-12-01 and 2026-12-02):

- every call flow target;
- every agent handover contact added after PR 2 is deployed;
- not the handover contacts that exist when PR 2 is deployed: the PR 2
  migration writes a verified row with `method = 'existing'` for each of
  their phones;
- not a phone system extension: Hail dials it through the customer's own
  system, whose connection passed its own check (`sip_connections`).

| Column                     | Type                        | Rule                                                       |
| -------------------------- | --------------------------- | ---------------------------------------------------------- |
| `id`                       | uuid PK                     |                                                            |
| `organization_id`          | uuid NOT NULL               |                                                            |
| `phone_e164`               | text NOT NULL               | E.164 CHECK; UNIQUE `(organization_id, phone_e164)`        |
| `method`                   | text NOT NULL               | CHECK `IN ('sms','call','existing')`; the last method used |
| `code_hash`                | text NULL                   | HMAC of the code, the row id and a server secret           |
| `code_expires_at`          | timestamptz NULL            | 10 minutes after sending                                   |
| `code_attempts`            | smallint NOT NULL default 0 | 5 wrong codes end the code                                 |
| `send_log`                 | jsonb NOT NULL default `[]` | code send times                                            |
| `verified_at`              | timestamptz NULL            |                                                            |
| `stopped_at`               | timestamptz NULL            | a stopped phone is never dialed                            |
| `created_at`, `updated_at` | timestamptz                 |                                                            |

- No unique index on `code_hash`, and no route finds a row by its code.
  A code is checked only on its own row, by the signed-in confirm route.
- `sms` sends a 6-digit code by text. `call` places a short call that
  reads the code twice, for phones that cannot get texts. The spoken line
  is one of the voicebot's translated spoken lines; the request names the
  language.
- The code text and call are free: no credits and no plan texts or minutes are used (owner, 2026-12-04). Only a workspace with credits or a plan can send one, so free signups cannot make Hail send codes. The phone system ownership check call stays billed.
- The check is per phone, not per contact. A contact whose phone changes
  needs a new check, also a contact that existed before PR 2.
- Adding a handover contact (`PUT` of an agent's handover contacts)
  refuses a phone with no verified row, with the same 422 as a flow
  target.

### `phone_numbers.voice_agent_id`

- PR 2 moves every routed number to a 1-node flow (`start → agent`), so
  nothing changes for callers.
- Until the voicebot (PR 3) and the billing site (order step 3) stop
  reading the column, every flow write also writes `voice_agent_id`: the
  agent of the `start → agent` edge, else null.
- `PATCH /v1/numbers/{id}` with `voice_agent_id` (the MCP `route_number`
  tool, the CLI, the console today):
  - an agent id writes the 1-node flow `start → agent`;
  - null deletes the flow;
  - either way, it returns 409 when the number has a flow that is not a
    plain `start → agent`, so it never overwrites a flow the customer
    drew. The error says to use the call flow route.
- PR 2 lists every hail reader of `voice_agent_id` and moves each guard
  that means "this number is in use" to "this number has a call flow".
  Known ones:
  - the SMS trial pool move refuses a number with a call flow;
  - releasing a number, and moving it into the pool, delete its flow.
- The column is dropped in a later PR, once nothing reads it. PR 2 opens
  the issue that names it.
- `sms_agent_id` does not change.

### Inbound registration

Today a number is registered for inbound calls (`inbound_routing.register`,
`inbound_registered_at`) only while it has a voice agent, and deleting the
agent unregisters it. With flows, a number is registered while its flow
**can answer**: some path from `start` reaches an `agent` node that has a
live agent, or a forward ring with at least one dialable target, without
first passing an `agent` node with no agent.

- Saving a flow registers or unregisters the number by that rule.
- Deleting the flow unregisters it.
- These re-check the rule for every flow they touch: deleting an agent,
  deleting a contact, a member leaving the workspace, a contact's or
  member's phone changing, and a phone check being stopped.

### Other column changes

- `call_legs.role`: CHECK becomes `IN ('call','handover','forward')`.
  `forward` is a leg dialed by a forward ring.
- `calls.agent_id` is set when an `agent` node starts, and stays null on a
  call that never reached one.
- `calls.voice_config` stays NOT NULL. A call with no agent stores `{}`,
  as a refused call does today.

## API

- `GET /v1/numbers/{id}/call-flow`: the flow with its nodes, edges,
  targets, layout, settings (`show_caller_number`, `recording_enabled`,
  `language`) and version. A number with no flow returns 404.
- `PUT /v1/numbers/{id}/call-flow`: replaces the whole flow. Body: nodes
  (by `key`), edges, targets, layout, the flow settings
  (`show_caller_number`, `recording_enabled`, `language`), and the
  `version` read last.
  - 422 lists every broken rule with the node `key`.
  - 409 when the version changed since it was read.
  - Until PR 3 is deployed, PR 2 refuses `ring` nodes (422, "not
    available yet"). PR 3 lifts it, so a flow can only be saved when the
    voicebot can run it.
- `DELETE /v1/numbers/{id}/call-flow`: the number is unregistered, as a
  number with no agent is today.
- Save checks, per target:
  - The contact is in the workspace, or the user is a member of it.
  - The workspace sells calls to its country (`sells_in`).
  - The phone passes the compliance gate (`check_handover_allowed`:
    suppression, DNC, premium rate).
  - The phone has a verified, not stopped, `phone_checks` row.
  - The phone is not a Hail number of any workspace.
- Save checks, per agent node: the agent is in the workspace and
  `voice_enabled`, the same as `route_number` today.
- Phone checks (signed in):
  - `POST /v1/phone-checks` (`phone_e164`, `method`, `language`) sends a
    code. A code is a new outbound text or call, so it passes the same
    gates as one: `check_sms_allowed` for `sms`, the outbound call gate
    of `POST /v1/calls` for `call` (both include a suspended channel and
    the velocity cap), `has_funds`, `sells_in`, and the phone is not a
    Hail number.
  - Send limits: 5 codes per phone per workspace per 24 hours, and 10
    codes per phone across all workspaces per 24 hours (counted from the
    `send_log` of every row with that `phone_e164`). A workspace sends
    codes to at most 20 different phones per 24 hours.
  - `POST /v1/phone-checks/{id}/confirm` (`code`) verifies it. 5 wrong
    codes end the code.
  - `GET /v1/phone-checks` lists them. `DELETE /v1/phone-checks/{id}`
    stops one.
- Connected phone system numbers: v1 allows only `start → agent`. Their
  outbound path belongs to the customer's system.
- Regenerate `openapi/openapi.yaml` and the CLI client in the same PR.
- Audit actions: `number.call_flow.update`, `number.call_flow.delete`,
  `phone_check.verify`, `phone_check.stop`.

## Running the flow (voicebot, PR 3)

- Dispatch does not change: every inbound call to a registered number
  reaches the voicebot. It reads the flow in `open_inbound_call` and walks
  it from `start`.
- **The call keeps the flow it started with.** The voicebot loads the flow
  (nodes, edges, target contact and member ids, version) into the call's
  job metadata at the start, as it does with the agent's settings today.
  A save during the call changes only later calls. Phones are still read
  live and checked at each dial (below).
- **`agent` node**: today's path. The agent session starts when the walk
  reaches the node, so `ring → agent` starts it after the ring fails.
- **Forward ring**: the voicebot dials every target at once with the
  handover bridge. The first to pass the answer check (below) is
  connected; the others are removed. No STT, LLM or TTS runs for the
  caller while it rings; the caller hears ringback (`play_dialtone`).
  Each answered target leg plays the `press_1` prompt (a spoken line) or
  runs the `detect` classifier (speech to text and a model). Their cost
  is in the call price: a forwarded minute is priced like any call
  minute, with no cheaper "no AI" rate.
- **Handover ring**: the node's targets from the snapshot replace the
  agent's handover contacts for this call.
  - Today `handover_targets`, `_linked_person` and `_link_row_exists`
    read the agent's `agent_handover_contacts` rows. Each gains a keyword
    `flow_targets` (the snapshot's contact and member ids). When it is
    set, they resolve people from that list instead of the agent's rows,
    with the same workspace check. `handover_targets` keeps
    `on_call_e164` and `via_pbx`.
  - The internal `/handover` request carries that list from the job
    metadata.
  - The tool dials the one target the caller asked for, as today, with
    the node's `ring_seconds` in place of `HANDOVER_RING_SECONDS`.
- **Dial-time checks**: before each forward or handover dial, the
  voicebot repeats the save checks on the target's current phone:
  verified `phone_checks` row, not a Hail number, `sells_in`, compliance
  gate, and the workspace check. A target that fails is skipped and
  logged. A contact or member phone edited after the save is therefore
  never dialed unchecked. A phone system extension (`via_pbx`) skips
  these checks, at save and at dial, as it skips the compliance gate
  today.
- **Answer check**: applies to every leg a `ring` node dials, forward
  and handover rings alike. An agent's own handover contacts (no
  handover ring drawn) keep today's behavior; moving them to the same
  check is a follow-up.
  - `press_1`: after pickup the person hears the prompt, twice at most,
    in the flow's `language`. A hidden caller is said as "a hidden
    number". Until the key press, the person hears only the prompt and
    the caller hears only ringback: the 2 lines are not joined. The
    first target to press 1 is connected; the others are removed. PR 3
    first proves with a probe that LiveKit can hold the 2 lines apart
    (track subscription controls) and reads the key (`sip_dtmf_received`).
    The silence check does not run on a `press_1` leg: the person is
    quiet while listening, and the key press replaces it.
  - `detect`: the target's leg runs the answering machine classifier
    that outbound AI calls use today (`hailhq.voicebot.amd`). A person:
    connected. Voicemail or unavailable: that target counts as
    `no_answer`. No verdict in time: connected, and the silence check
    still applies.
  - One classifier for every kind of call (outbound AI calls, forward,
    handover). The owner wants it accurate: PR 3 measures it on test
    calls to real mailboxes and to people, writes the result in its PR,
    and only then lifts the API's refusal of `detect`.
- **Caller ID** on a forward or handover leg the flow dials:
  - `show_caller_number` off (default): the Hail number. The person
    hears the caller's number in the `press_1` prompt, and gets it by text
    and email while it rings, as with a handover.
  - On: the leg presents the caller's number. Each carrier needs its own
    setup (one carrier needs a header that ties the leg to the inbound
    call; another needs caller number pass-through on the outbound
    trunk). When the carrier refuses the leg, Hail redials it once with
    the Hail number. A refused dial is never billed, so the redial uses
    its hold and adds no dial; it rings for what is left of the node's
    `ring_seconds`. A hidden caller always gets the Hail number. PR 3
    makes one test call per carrier; a carrier with no passing test
    always uses the Hail number.
- **Recording**: the whole call is recorded when the flow's
  `recording_enabled` is on, whatever the agent's own setting. With the
  switch off, an agent with recording on records its call, as today.
  With the switch on, the voicebot answers, plays the recording notice
  (a new translated spoken line, in the flow's `language`), then starts
  the recording. Each person who picks up hears the notice too before
  the 2 lines are joined: inside the `press_1` prompt, or after a
  `detect` verdict of a person. Recording is included in the call
  price (since 2026-12-02), so the switch is a privacy choice only.
- **Destination country**: every forward and handover leg sets the
  LiveKit `destination` country of the target. The leg then starts in the
  region nearest the target, not where the voicebot runs.
- **Loop guards**: a phone that forwards back into Hail must not loop.
  2 guards, because a carrier that forwards a call may show either the
  Hail number or the forwarding phone's own number:
  - When the caller is a Hail number whose own flow has a forward ring,
    forward rings are skipped: the node takes its `failed` edge, else the
    call hangs up. A call placed by an agent from such a number is
    skipped too; that is the cost of this guard.
  - A phone that is already on a live forward leg, from any workspace,
    is not dialed by another forward ring: that target counts as
    `failed`. Each pass of a loop keeps its legs bridged, so the second
    pass finds the phone still on the first and stops there, whatever
    caller ID the carriers show and however many workspaces the loop
    crosses.
- **Limits**: the inbound call counts once toward the workspace's live
  call limit, whatever it rings. Before anyone answers, the call's max
  duration is the agent's when an agent runs, else the workspace setting,
  then the default. Once a forward or handover leg is connected, the
  handover limit applies (`handover_limit`), as today.
- **Money**: each dialed leg is held and capped like a handover leg
  (`_handover_cap`). A forward ring of N targets counts N dials. That
  logic moves from the internal API route into
  `core/hailhq/core/call_allowance.py`, so the agent handover and the flow
  use one copy.
- **The inbound leg is answered at once**, so the workspace pays for the
  ringing time on it.
- **Legs**: the inbound leg is `call`. A leg dialed by a forward ring is
  `forward`; a leg dialed by an agent is `handover`.
- **End reasons**: when a forward ring ends the call (no `no_answer` or
  `failed` edge), the call ends `user_unavailable`. A target that hangs up
  after it was connected ends the call `normal_hangup`, as a connected
  handover does.
- **Webhook**: a new `call.forwarded` event in
  `core/hailhq/core/webhook_events.py`, sent when a `forward` leg is
  connected. Payload: `call_id`, the node `key`, the target's contact or
  member id, `ring_ms`. A `handover` leg keeps `call.transferred`.

## Docs and tools (PR 4)

- Public docs: a "Call flows" page with the 3 templates as runnable
  `curl` examples, and the phone check.
- MCP: `get_call_flow`, `set_call_flow`, `start_phone_check`,
  `confirm_phone_check`, following the MCP docs checklist.
- CLI: `hail numbers flow get|set`, `hail phone-checks start|confirm`.
- SDK: the same calls.
- `VOICE_CONFIGURATION_HELP` in `core/hailhq/core/prompts.py`: how a call
  flow and an agent's handover contacts work together.

## Tests

- PR 2:
  - every graph rule, one test each, with the 422 message, a cycle
    included
  - a `ring` node is refused until PR 3
  - version conflict (409)
  - a deleted agent, a deleted contact (`needs_targets`), a member who left
  - a Hail number as target, an unverified or stopped target, a contact
    or member of another workspace
  - an edge to a node of another flow is refused by the database
  - phone check sends: a suspended channel, no funds, the 20-phone cap
  - SMS trial pool move refused with a flow; release deletes the flow
  - registration re-checked when a phone check stops or a phone changes
  - handover contacts: a new one needs a verified phone; one that existed
    at the migration keeps working; an extension needs none
  - phone check: both send limits, wrong code limit, expiry, the gates
    before a send
  - the `voice_agent_id` migration both ways, and the column kept in sync
  - `route_number`: writes the 1-node flow, null deletes it, 409 on a
    drawn flow
  - registration: each case of the "can answer" rule, including a ring
    node that lost its last target
  - flow settings saved and returned; an unknown language is refused
- PR 3:
  - `answer_check` defaults to `press_1`; `detect` refused until the
    measurement is in
  - forward ring first: answered, no answer then agent, busy then `end`,
    silent mailbox
  - `press_1`: 1 pressed connects; no key in time is `no_answer`; the
    caller does not hear the person before the key press; 2 targets, the
    first to press wins
  - `detect`: voicemail is `no_answer`, a person is connected, no
    verdict connects
  - caller number: on presents the caller's number; a carrier refusal
    redials with the Hail number; a hidden caller gets the Hail number
  - recording switch: notice to the caller and to the person who picks
    up, then the recording; on records an agent whose own setting is
    off; off records nothing when no agent records
  - a caller number redial keeps one hold and the node's ring time
  - 2 targets at once: first answer wins, the other leg is removed
  - handover ring: `transfer_call` offers and dials the snapshot's
    targets, also those that are not the agent's handover contacts
  - a connected phone system agent still hands over to an extension
  - a save during a live call does not change that call
  - a target whose phone changed after the save is skipped
  - both loop guards, including a loop across 2 workspaces where the
    carriers show the forwarding phone's number
  - leg roles, `call.forwarded`
  - holds and plan minutes for N dials
  - the destination country on each dial

## Order of work

1. Billing site: the rater and the price quote count a `forward` leg like
   a `handover` leg. It changes nothing while no `forward` leg exists, so
   it ships first.
2. PR 2 (hail): schema, API, phone checks, registration, `voice_agent_id`
   kept in sync. `ring` nodes refused.
3. Billing site: every page that reads `voice_agent_id` reads the call
   flow instead. Needs PR 2 deployed.
4. PR 3 (hail): voicebot runs the flow; `ring` nodes allowed. Needs step
   1 live, PR 2 deployed and step 3 live.
5. PR 4 (hail): docs, MCP, CLI, SDK. Needs PR 3 deployed.
6. Billing site: the flow editor, then onboarding. Needs PR 3 deployed.
   The editor shows the 3 flow settings. The caller number switch has a
   plain warning and a small diagram: the caller, the Hail number, the
   ringing phone, which number that phone shows in each setting, and why
   a carrier may mark the caller's number as spam.

## Out of scope for v1

- Time of day and caller country edges.
- Answering in a browser.
- Ringing targets one after another inside one node (use 2 `ring` nodes).
