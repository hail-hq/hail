# Call routing: an AI agent, a phone, or both

Each phone number gets a call flow. The flow says what happens when the
number rings: an AI agent answers, one or more phones ring, or both in an
order the customer picks ("AI first, then my phone", "my phone first, then
AI if nobody answers").

This spec covers the hail side: the data model and API (PR 2), the
voicebot running the flow (PR 3), and the docs and tools (PR 4). The
billing site prices forwarded minutes and draws the flow editor in its own
PRs.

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

## Flow model

A flow is a small directed graph with no cycles.

Node kinds:

| Kind    | Settings                                              | Outgoing edges                       |
| ------- | ----------------------------------------------------- | ------------------------------------ |
| `start` | none; exactly one per flow                            | exactly one, kind `next`             |
| `agent` | `agent_id` (a voice agent of the workspace)           | at most one, kind `handover`         |
| `ring`  | 1 to 5 targets, rung at once; `ring_seconds` 10 to 60 | `no_answer`, `failed`, each optional |
| `end`   | none (hang up)                                        | none                                 |

Rules:

- Every node is reachable from `start`. At most 10 nodes.
- A missing `no_answer` or `failed` edge means hang up.
- A `ring` node reached by a `handover` edge has no outgoing edges: when
  nobody answers, the caller goes back to the agent, as today.
- An `agent` node with no `handover` edge uses the agent's own handover
  contacts, as today. With one, the agent's `transfer_call` tool rings
  that node's targets instead.
- `no_answer` covers no pickup within `ring_seconds` and a pickup that
  stays silent for `HANDOVER_SILENCE_SECONDS` (a mailbox). `failed`
  covers busy, a carrier refusal, and a blocked target.

The 3 starting templates in the console map to:

1. "AI agent answers": `start → agent`.
2. "Ring my phone": `start → ring`, `no_answer → end`.
3. "AI first, then my phone": `start → agent`, `handover → ring`.

## Schema

Tables checked before adding new ones:

- `phone_numbers`: holds `voice_agent_id`, one agent per number. A graph
  does not fit in columns, and the routing state stays out of the entity
  table.
- `agent_handover_contacts`: an ordered list of phones per agent. It has
  no node or edge, and its owner is an agent, not a number.
- `sms_trial_phones`: one phone per workspace for trial texts, with
  consent fields. Forward targets are many per workspace and need no
  texting consent.
- `sip_connections`: holds the ownership check of a connected phone
  system, per connection, not per phone.

### `call_flows`: one per number

| Column                     | Type                        | Rule                                                                    |
| -------------------------- | --------------------------- | ----------------------------------------------------------------------- |
| `id`                       | uuid PK                     |                                                                         |
| `organization_id`          | uuid NOT NULL               |                                                                         |
| `phone_number_id`          | uuid NOT NULL UNIQUE        | FK `phone_numbers(id) ON DELETE CASCADE`                                |
| `layout`                   | jsonb NOT NULL default `{}` | node positions for the editor; hail does not read it                    |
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

- CHECK: `agent_id` only on `agent`; `ring_seconds` NOT NULL exactly on `ring`.
- Partial unique index on `(flow_id) WHERE kind = 'start'`.
- An `agent` node whose agent was deleted refuses the call with `no_agent`,
  as a number with no agent does today.

### `call_flow_edges`

| Column    | Type          | Rule                                                |
| --------- | ------------- | --------------------------------------------------- |
| `flow_id` | uuid NOT NULL | FK `call_flows(id) ON DELETE CASCADE`               |
| `from_id` | uuid NOT NULL | FK `call_flow_nodes(id) ON DELETE CASCADE`          |
| `to_id`   | uuid NOT NULL | FK `call_flow_nodes(id) ON DELETE CASCADE`          |
| `kind`    | text NOT NULL | CHECK `IN ('next','handover','no_answer','failed')` |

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
- The phone is read from the contact or the member at call time, as for
  handover contacts.

### `phone_ownership_checks`

Proof that the workspace can answer a phone before Hail forwards calls to
it.

| Column                     | Type                        | Rule                                   |
| -------------------------- | --------------------------- | -------------------------------------- |
| `id`                       | uuid PK                     |                                        |
| `organization_id`          | uuid NOT NULL               |                                        |
| `phone_e164`               | text NOT NULL               | UNIQUE `(organization_id, phone_e164)` |
| `method`                   | text NOT NULL               | CHECK `IN ('sms','call')`              |
| `code_hash`                | text NULL                   |                                        |
| `code_expires_at`          | timestamptz NULL            | 10 minutes after sending               |
| `code_attempts`            | smallint NOT NULL default 0 | 5 wrong codes end the code             |
| `code_send_log`            | jsonb NOT NULL default `[]` | at most 5 sends per phone per 24 hours |
| `verified_at`              | timestamptz NULL            |                                        |
| `created_at`, `updated_at` | timestamptz                 |                                        |

- The check is per phone number, not per contact. A contact whose phone
  changes needs a new check; the old row stays for the old phone.
- `sms` sends a 6-digit code by text. `call` places a short call that
  reads the code twice, for phones that cannot get texts. Both use the
  workspace's language.
- The code text and call are charged like any other text and call.

### `phone_numbers.voice_agent_id`

- PR 2 moves every routed number to a 1-node flow (`start → agent`), so
  nothing changes for callers.
- After that, the flow is the only source of truth for voice. The
  `voice_agent_id` API field stays, read from the flow: the agent of the
  `start → agent` edge, else null.
- Setting `voice_agent_id` through `PATCH /v1/numbers/{id}` writes the
  1-node flow, so the MCP `route_number` tool, the CLI and the console
  keep working.
- The column is dropped in a later PR, once the billing site no longer
  reads it. PR 2 opens the issue that names it.
- `sms_agent_id` does not change.

### Other column changes

- `call_legs.role`: CHECK becomes `IN ('call','handover','forward')`.
  `forward` is a leg dialed by a `ring` node that no agent started.
- `calls.agent_id` is set when an `agent` node starts, and stays null on a
  call that never reached one. The billing site tells "no agent" calls
  apart with it.
- `calls.voice_config` stays NOT NULL. A call with no agent stores `{}`,
  as a refused call does today.

## API

- `GET /v1/numbers/{id}/call-flow`: the flow with its nodes, edges,
  targets, layout and version. A number with no flow returns 404.
- `PUT /v1/numbers/{id}/call-flow`: replaces the whole flow. Body: nodes
  (by `key`), edges, targets, layout, and the `version` read last.
  - 422 lists every broken rule with the node `key`.
  - 409 when the version changed since it was read.
- `DELETE /v1/numbers/{id}/call-flow`: calls ring out, as with no agent
  today.
- Save checks, per target:
  - The workspace sells calls to its country (`sells_in`).
  - The phone passes the compliance gate (`check_handover_allowed`:
    suppression, DNC, premium rate).
  - The phone has a verified `phone_ownership_checks` row.
  - The phone is not a Hail number (any workspace). This stops a loop
    between 2 forwarding numbers.
- Save checks, per agent node: the agent is in the workspace and
  `voice_enabled`, the same as `route_number` today.
- `POST /v1/phone-checks` (`phone_e164`, `method`) sends a code.
  `POST /v1/phone-checks/{id}/confirm` (`code`) verifies it.
  `GET /v1/phone-checks` lists them.
- Connected phone system numbers: v1 allows only `start → agent`. Their
  outbound path belongs to the customer's system.
- Regenerate `openapi/openapi.yaml` and the CLI client in the same PR.
- Audit actions: `number.call_flow.update`, `number.call_flow.delete`,
  `phone_check.verify`.

## Running the flow (voicebot, PR 3)

- Dispatch does not change: every inbound call reaches the voicebot. It
  reads the flow in `open_inbound_call` and walks it from `start`.
- **`agent` node**: today's path. The agent session starts when the walk
  reaches the node, so `ring → agent` starts it after the ring fails.
- **`ring` node**: the voicebot dials every target at once with the
  handover bridge. The first to answer (after the silence check) is
  connected; the others are removed. No STT, LLM or TTS runs while it
  rings. The caller hears ringback (`play_dialtone`).
- **Caller ID** on a forward leg is the Hail number. The person gets the
  caller's number by text and email while it rings, as with a handover.
- **Destination country**: every forward and handover leg sets the
  LiveKit `destination` country of the target. The leg then starts in the
  region nearest the target, not where the voicebot runs.
- **Loop guard**: a call from one of the workspace's own numbers skips
  `ring` nodes. It goes to the node's `failed` edge, else it hangs up.
  This stops a phone that forwards back to Hail from looping.
- **Limits**: the inbound call counts once toward the workspace's live
  call limit, whatever it rings. Max duration: the agent's while an agent
  runs; otherwise the workspace setting, then the default.
- **Money**: each forward leg is held and capped like a handover leg
  (`_handover_cap`: dials, plan minutes, balance). That logic moves from
  the internal API route into `core/hailhq/core/call_allowance.py`, so the
  agent handover and the flow use one copy.
- **The inbound leg is answered at once**, so the workspace pays for the
  ringing time on it.
- **Legs**: the inbound leg is `call`. Each dialed target is `forward`
  when a `ring` node reached from `start` or `no_answer`/`failed` dialed
  it, and `handover` when an agent started it.
- **End reasons**: when a `ring` node ends the call (no `no_answer` edge),
  the call ends `user_unavailable`. A target that hangs up after it was
  connected ends the call `normal_hangup`, as a connected handover does.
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
  - every graph rule, one test each, with the 422 message
  - version conflict (409)
  - a deleted agent and a deleted contact
  - a Hail number as target
  - an unverified target
  - the `voice_agent_id` migration both ways
  - `route_number` writes the 1-node flow
- PR 3:
  - `ring` first: answered, no answer then agent, busy then `end`, silent mailbox
  - 2 targets at once: first answer wins, the other leg is removed
  - loop guard
  - leg roles
  - `call.forwarded`
  - holds and the plan minutes of forward legs
  - the destination country on each dial

## Order of work

1. PR 2 (hail): schema, API, phone checks, `voice_agent_id` move.
2. PR 3 (hail): voicebot runs the flow. Needs PR 2 deployed.
3. PR 4 (hail): docs, MCP, CLI, SDK. Needs PR 3 deployed.
4. Billing site: the rater prices `forward` legs, after PR 3 is deployed.
5. Billing site: the flow editor, after PR 2 is deployed. Onboarding
   after the editor.

## Out of scope for v1

- Time of day and caller country edges.
- Answering in a browser.
- Showing the caller's own number on the forwarded phone.
- Ringing targets one after another inside one node (use 2 `ring` nodes).
