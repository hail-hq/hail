# Call flows in the voicebot (PR 3) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The voicebot runs each inbound call through its number's call flow (agent steps, forward rings, handover rings, end), and the API allows `ring` steps.

**Architecture:** `open_inbound_call` reads the flow, takes a snapshot of it into the job metadata, and opens the call with or without an agent. In the voicebot a small walker runs the steps before an agent starts: a forward ring dials every target at once into the call's room, runs the answer check on each leg that picks up, and bridges the first that passes. An agent step falls through to today's agent path. A handover ring feeds its targets to the agent's `transfer_call` tool. Dial approval, dial-time checks and holds move into `core`, so the agent handover route and the forward ring use one copy.

**Tech Stack:** LiveKit Agents 1.8 and the LiveKit server API (SIP participants, track subscriptions, `sip_dtmf_received`), FastAPI, SQLAlchemy 2 async, pytest with Postgres.

**Spec:** `docs/superpowers/specs/2026-12-01-call-routing-design.md` (Flow model, Running the flow, Price, Tests: PR 3, Order of work). PR 2 plan: `docs/superpowers/plans/2026-12-02-call-flows-api.md`.

## Global Constraints

- Order: the website rater counts `forward` legs (live), PR 2 is deployed, the website reads flows (live 2026-12-07). PR 4 (docs, MCP, CLI, SDK) and the website flow editor need this PR deployed.
- `answer_check` default `press_1`. `ANSWER_KEY_SECONDS = 10`, counted from pickup. Prompt said at most twice.
- `detect` stays refused (`DETECT_ENABLED = False`) until Task 15's measurement passes the bar the owner sets.
- `show_caller_number` defaults to true (owner, 2026-12-07; see Rulings). A carrier without a passing test call shows the Hail number on its own, with no error.
- `recording_enabled` is a switch: on records the whole call whatever the agent says; off leaves today's agent rule.
- Price: each leg uses its own country price group, as a handover leg. No cheaper rate for a call with no agent. A forward ring of N targets counts N dials in the hold.
- Phone check codes stay free (PR 2). Nothing here changes `phone_checks` sending.
- A target is dialed only after the dial-time checks: in the workspace, verified not stopped phone check, not a Hail number, `sells_in`, `check_handover_allowed`. A phone system extension (`via_pbx`) skips them. An agent's own handover contacts keep `HANDOVER_PHONE_CHECK_ENABLED` (False); see Open decisions 1.
- Every sentence the voicebot speaks is a field of `SpokenLines` in `voicebot/hailhq/voicebot/spoken_lines.py`, in every language of `SUPPORTED_LANGUAGES`. A tool result stays short plain text for the model.
- Customer-facing errors name no carrier or vendor, state no limit unless it was hit, and say the next step.
- No real names or numbers in code, tests, docs, commits or PR body: 555 numbers (`+15555550100`) and Ofcom drama numbers (`+447700900123`). Probe and test-call results go in the PR body as counts and pass/fail per carrier, never trunk ids, hosts or phone numbers.
- Schema: no new table. The live forward leg record reuses `call_legs` (Task 6).
- After the schema change in Task 14: regenerate `openapi/openapi.yaml` (prettier-formatted) and `cd cli && make codegen`.
- Every new API field or value listed in "Fields PR 4 must cover" at the end gets an MCP, CLI and SDK path in PR 4.

## Review Focus

1. The caller hangs up while targets ring or during a `press_1` prompt: every target leg is removed, no phone keeps ringing, the call ends `normal_hangup` and every leg is recorded. Test in Task 10.
2. Two targets press 1 within the same second: exactly one is bridged, the other is removed and gets no audio from the caller, and one `call.forwarded` is sent. Test in Task 9.
3. A target picks up and hangs up before pressing 1: that target counts `no_answer`, the others keep ringing; when it was the last, the `no_answer` edge runs. Test in Task 9.
4. Every target of a forward ring fails its dial-time check (phone edited after the save, check stopped): the `failed` edge runs at once, nothing is dialed, nothing is held. Test in Task 9.
5. A worker crashes during a forward: its live leg row stays open. Loop guard 2 must stop matching it once the call is closed by the sweeper. Test in Task 6.

---

### Task 1: LiveKit probe (gate)

**Files:**

- Create: `scripts/ops/flow_leg_probe.py`, `scripts/ops/test_flow_leg_probe.py`
- Create: `docs/operations/call-flows.md` (internal runbook; link it from the runbook list in `CLAUDE.md`)

**Interfaces:**

- Produces: the leg isolation method Task 8 uses, written in `docs/operations/call-flows.md` section "Holding two lines apart".

- [ ] **Step 1: Write the probe.** Run from a laptop against the project, like `place_test_call.py`. It dials 2 phones the operator owns (numbers from argv, never committed) into one room as `fwd-<id>-1` and `fwd-<id>-2`, plus a stand-in caller leg. It checks, and prints PASS or FAIL for each:
  - `UpdateSubscriptions` (room service) with `subscribe=False` stops the target leg hearing the caller's track and the caller hearing the target's track, while both still hear a track the probe publishes.
  - A probe-published tone track heard only by the caller (track permissions or subscriptions) works as ringback after a target picks up. `play_dialtone` stops at pickup, so this is the only ringback during the key wait.
  - `sip_dtmf_received` gives `SipDTMF.participant.identity` of the leg that pressed.
  - Re-subscribing joins the 2 lines within 1 second.
  - `CreateSIPParticipantRequest.destination = Destination(country="gb")` is accepted (no error) for a GB target.
  - `CreateSIPParticipantRequest.sip_source_call_id` set to the inbound leg's call id is accepted (used by Task 13).
- [ ] **Step 2: Unit-test the probe's argument parsing and its PASS/FAIL report** (`scripts/ops/test_flow_leg_probe.py`, as `test_place_test_call.py`). Run `uv run --frozen pytest scripts/ops/test_flow_leg_probe.py -v`. Expected: PASS.
- [ ] **Step 3: Run the probe** on each carrier Hail dials out with. Write the method and the PASS/FAIL list in the runbook and PR body. **Gate:** if isolation or DTMF attribution fails, stop and ask the owner (Open decisions 5). Tasks 8 to 11 depend on it.
- [ ] **Step 4: Commit** `chore(ops): probe for holding two call legs apart`.

### Task 2: Spoken lines

**Files:**

- Modify: `voicebot/hailhq/voicebot/spoken_lines.py`
- Test: `voicebot/tests/test_spoken_lines.py`

**Interfaces:**

- Produces new `SpokenLines` fields:
  - `answer_check_prompt`: English `"Call from {caller}. Press 1 to take it."`, formatted with `caller`.
  - `hidden_caller`: English `"a hidden number"`, said in place of `{caller}`.
  - `recording_notice`: English `"This call is recorded."`.
- `say_caller(e164: str | None, lines: SpokenLines) -> str` in the same module: the digits spaced (`"1 5 5 5 …"`) for a `+` number or a phone system extension (1 to 6 digits, a colleague calling), else `lines.hidden_caller`.

- [ ] **Step 1: Write failing tests:** `test_every_supported_language_has_every_line` allows `{caller}` only in `answer_check_prompt` (exactly once, formats with no `{` left); `test_say_caller_spaces_digits` (`"+15555550100"` gives `"1 5 5 5 5 5 5 0 1 0 0"`); `test_say_caller_hidden` (`None`, `"anonymous"`) gives `hidden_caller` in that language; an extension (`"201"`) gives `"2 0 1"` (review fix, 2026-12-08).
- [ ] **Step 2: Run** `cd voicebot && uv run --frozen pytest tests/test_spoken_lines.py -v`. Expected: FAIL.
- [ ] **Step 3: Add the 3 lines in every language** (gender-neutral, as the module docstring says) and `say_caller`.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(voicebot): answer check and recording notice lines`.

### Task 3: Flow snapshot and walk (core, pure where possible)

**Files:**

- Create: `core/hailhq/core/flow_runtime.py`
- Test: `core/tests/test_flow_runtime.py`, `api/tests/test_flow_snapshot.py`

**Interfaces:**

- Consumes: `call_flows.load_flow`, `ring_kind`.
- Produces:
  - `@dataclass(frozen=True) SnapNode(key: str, kind: Literal["start","agent","ring","end"], agent_id: UUID | None, ring_kind: Literal["handover","forward"] | None, ring_seconds: int | None, answer_check: str | None, targets: tuple[str, ...])` (targets are wire ids in saved order).
  - `@dataclass(frozen=True) FlowSnapshot(version: int, language: str, show_caller_number: bool, recording_enabled: bool, nodes: dict[str, SnapNode], edges: dict[tuple[str, str], str])` (`(from_key, edge_kind) -> to_key`).
  - `FlowSnapshot.to_meta() -> dict` and `FlowSnapshot.from_meta(d: dict) -> FlowSnapshot` (JSON-safe, round trip).
  - `async snapshot_flow(db, number: PhoneNumber) -> FlowSnapshot | None`: from `load_flow`. No flow and a `voice_agent_id`: a snapshot of `agent_flow(voice_agent_id)` (a row written by an older API).
  - `first_step(snap) -> SnapNode`: the node after `start`'s `next` edge.
  - `next_step(snap, key: str, outcome: Literal["no_answer","failed"]) -> SnapNode | None`: the edge's target, None for hang up.
  - `handover_ring(snap, agent_key: str) -> SnapNode | None`: the ring of the agent node's `handover` edge.
  - `async caller_forwards(db, caller_e164: str) -> bool`: loop guard 1. True when the caller is a live Hail number whose own flow has a forward ring.

- [ ] **Step 1: Write failing tests:** `test_snapshot_round_trip`; `test_first_step_each_template` (the 3 console templates of the spec); `test_next_step_missing_edge_is_hang_up`; `test_handover_ring_of_agent`; `test_snapshot_from_voice_agent_id_without_flow` (api, DB); `test_caller_forwards_true_for_hail_number_with_forward_ring`, `..._false_for_handover_ring_only`, `..._false_for_released_number` (api, DB).
- [ ] **Step 2: Run** `cd core && uv run --frozen pytest tests/test_flow_runtime.py -v` and `cd api && uv run --frozen pytest tests/test_flow_snapshot.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(core): call flow snapshot for a live call`.

### Task 4: Dial-time checks and flow targets in the handover routes

**Files:**

- Modify: `core/hailhq/core/handover.py`
- Modify: `api/hailhq/api/routes/internal/agent.py` (`_linked_person`, `_link_row_exists`, `agent_handover`, `_notice_start`, `agent_handover_result`, `AgentHandoverRequest`, `AgentHandoverNoticeRequest`, `AgentHandoverResultRequest`)
- Test: `core/tests/test_handover.py`, `api/tests/test_internal_agent_handover.py`

**Interfaces:**

- Produces:
  - `async dial_check(db, org_id: UUID, person: HandoverPerson, *, via_pbx: bool, need_phone_check: bool) -> str | None`: None when Hail may dial; else a reason code (`no_phone`, `country_not_sold`, `gate`, `hail_number`, `unchecked_phone`). `hail_number` and `unchecked_phone` run only when `need_phone_check` (flow targets), so an agent's own contacts keep today's checks. An extension on a `via_pbx` call returns None at once.
  - `handover_targets(db, agent_id, on_call_e164=None, *, via_pbx=False, flow_targets: list[str] | None = None) -> list[dict]`: with `flow_targets`, the people come from `resolve_people(db, org_id, flow_targets)` in that order (the agent's org), not from `agent_handover_contacts`; notes are `""`. Same labels and `on_call` flags.
  - The 3 request models gain `flow_targets: list[HandoverWireId] | None = Field(default=None, max_length=5)`. `_linked_person(db, call, wire_id, flow_targets=None)` and `_link_row_exists(db, call, wire_id, flow_targets=None)`: with a list, the wire id must be in it and resolve in the call's org (the result route accepts a member who has since left, as today).
  - `agent_handover` calls `dial_check` with `need_phone_check = body.flow_targets is not None or HANDOVER_PHONE_CHECK_ENABLED`; a refusal goes through `_deny_handover` with the reason code.
- Deploy note: the API swaps before the voicebot rolls (`deploy.yml`), so old voicebots never send the new field and new ones meet a new API. `AgentHandoverResultRequest` ignores unknown fields; keep it so.

- [ ] **Step 1: Write failing tests:** `test_dial_check_each_reason` (one case per code, `+447700900123` as an unchecked phone); `test_dial_check_extension_skips_on_pbx`; `test_handover_targets_from_flow_targets_not_agent_rows`; `test_handover_route_dials_flow_target_not_linked_to_agent`; `test_handover_route_refuses_flow_target_without_phone_check`; `test_handover_route_agent_contact_without_check_still_dials` (flag off); `test_handover_sms_and_email_reach_flow_target`; `test_handover_result_records_flow_target`; `test_flow_target_of_other_workspace_refused`.
- [ ] **Step 2: Run** `cd core && uv run --frozen pytest tests/test_handover.py -v` and `cd api && uv run --frozen pytest tests/test_internal_agent_handover.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** `agent_handover` keeps its own order of checks; `dial_check` replaces the inline `sells_in` and gate block.
- [ ] **Step 4: Run.** Expected: PASS, and the rest of `test_internal_agent_handover.py` unchanged.
- [ ] **Step 5: Commit** `feat(handover): dial-time checks and flow targets`.

### Task 5: One copy of the dial hold

**Files:**

- Modify: `core/hailhq/core/call_allowance.py`, `api/hailhq/api/routes/internal/agent.py` (remove `_handover_cap`)
- Test: `core/tests/test_call_allowance.py` (or the file that tests `hold`), `api/tests/test_internal_agent_handover.py`, `voicebot/tests/test_handover_pickup_window.py`

**Interfaces:**

- Produces `async dial_cap(db, call: Call, to_e164: str, hail_number: str | None, *, limit: int) -> int | None`: the body of today's `_handover_cap`, with `limit` passed in (the route passes `handover_limit(agent)`; a forward ring passes `handover_limit(None)`). Each call counts one dial (`hold(..., dial=True)`), so N calls hold N dials. Commits, as today.
- Re-check the constants for a 60 s ring: `HANDOVER_RING_MINUTES * 60 >= RING_SECONDS[1] + ANSWER_KEY_SECONDS` and `ANSWER_KEY_SECONDS + HANDOVER_SETTLE_SECONDS <= HANDOVER_PICKUP_SECONDS`. Raise a constant only if a test fails, and say why in its comment.

- [ ] **Step 1: Write failing tests:** `test_dial_cap_counts_each_dial` (3 calls give `dials = 3` and a hold covering 3 dial fees); `test_dial_cap_unknown_price_uses_limit`; `test_pickup_window_fits_press_1` and `test_ring_window_fits_longest_ring` in `test_handover_pickup_window.py`.
- [ ] **Step 2: Run** the 3 test files. Expected: FAIL (function missing).
- [ ] **Step 3: Move the code.** The route calls `dial_cap`. No behavior change for agent handovers.
- [ ] **Step 4: Run.** Expected: PASS, and every `_handover_cap` test in `test_internal_agent_handover.py` still passes against `dial_cap`.
- [ ] **Step 5: Commit** `refactor(billing): one dial hold for handover and forward`.

### Task 6: Live forward legs, loop guard 2, answered forwards, `call.forwarded`

**Files:**

- Modify: `core/hailhq/core/call_legs.py`, `core/hailhq/core/handover.py` (`ANSWERED_HANDOVER_SQL`, `answered_handover_exists`), `core/hailhq/core/webhook_events.py`
- Create: `core/hailhq/core/forwards.py`
- Test: `core/tests/test_call_legs.py`, `api/tests/test_forwards.py`, the existing tests of `pool.py`, `reconcile.py`, `plans.py`, `threads.py`

**Interfaces:**

- `call_legs`:
  - `LegRecord.role: Literal["call","handover","forward"]`; new `row_id: UUID | None = None`.
  - `async open_live_leg(call_id: UUID, to_e164: str) -> UUID | None`: inserts a `forward` leg row at dial time (`joined_at = now`, `left_at` NULL, `cost_status = 'missing'`), returns its id; fails open (None).
  - `async close_live_leg(row_id: UUID) -> None`: sets `left_at = now` on that row; fails open. The ring calls it the moment each dial ends (lost the race, rang out, refused, never joined the room), not only at shutdown, so a later call can ring that phone while this call goes on.
  - `record_call_legs` updates a record that has `row_id` (sets the SIP ids, times, and `cost_status` by `_priceable`) and inserts the others as today.
  - `async phone_on_live_forward(db, phone_e164: str) -> bool`: a `forward` row with that `to_e164`, `left_at` NULL, whose call is not in `TERMINAL_CALL_STATUSES`, any workspace.
- `ANSWERED_HANDOVER_SQL` and `answered_handover_exists` match `kind IN ('handover','forward')` with outcome `answered`, so the sweepers, the live call count and threads treat a bridged forward like a bridged handover. New constant `FORWARD_EVENT_KIND = "forward"`.
- `WebhookEventType.CALL_FORWARDED = ("call.forwarded", "Call forwarded", "Calls")`.
- `forwards.py`: `async record_forward(db, call_id: UUID, *, node_key: str, contact_id: str, outcome: str, sip_status: int | None, ring_ms: int) -> None`: one `CallEvent(kind="forward", payload={node_key, contact_id, name, outcome, sip_status, ring_ms})`; on `answered`, `fanout_call_event(..., "call.forwarded", data=call_event_data(call, forward={"node_key", "contact_id", "ring_ms"}))`. Commits. Once per answered leg per call.

- [ ] **Step 1: Write failing tests:** `test_open_live_leg_then_record_updates_same_row`; `test_live_leg_never_priced_while_open`; `test_phone_on_live_forward_any_workspace`; `test_phone_on_live_forward_ignores_closed_call` (Review Focus 5); `test_phone_on_live_forward_false_after_close_live_leg_while_call_in_progress`; `test_answered_forward_lifts_time_limit_in_sweeps` (pool and reconcile); `test_record_forward_sends_call_forwarded_once`; `test_event_types_catalog_lists_call_forwarded`.
- [ ] **Step 2: Run** `cd core && uv run --frozen pytest tests/test_call_legs.py -v` and `cd api && uv run --frozen pytest tests/test_forwards.py tests/test_webhooks*.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run**, plus the pool, reconcile, plans and threads tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(calls): live forward legs and the call.forwarded event`.

### Task 7: `open_inbound_call` reads the flow

**Files:**

- Modify: `core/hailhq/core/inbound_calls.py`
- Test: `core/tests/test_inbound_calls.py` (and its api counterpart if the DB cases live there)

**Interfaces:**

- Consumes: Task 3, Task 4 `handover_targets(flow_targets=...)`, Task 6.
- `_answer_or_refuse` starts from `snapshot_flow(db, number)` and `first_step(snap)`:
  - `agent`: today's checks and metadata; `handover_targets` uses the snapshot's handover ring targets when the node has one (`flow_targets`), else the agent's rows.
  - `ring`: no agent check. Suspension, `has_funds`, the plan cap (`_plan_cap` with `max_duration` from workspace setting, then default) and `call_limit_reached` run as today. `Call(agent_id=None, voice_config={}, initial_prompt=None)`.
  - `end`, no flow, or an `agent` node with no live agent: refused `no_agent`, as today.
- `Accepted.metadata` gains `"flow": snap.to_meta()`, `"flow_step": first_step.key`, `"agents": {node_key: <today's agent metadata block>}` for every agent node (built by a new `_agent_metadata(agent, workspace, org_name, targets) -> dict`, the dict `_answer_or_refuse` returns today), and `"skip_forward": await caller_forwards(db, caller)` (loop guard 1).
- Recording snapshot: `override=True` when `snap.recording_enabled`; else the first step's agent's `recording_enabled` unchanged (`bool | None`: None follows the workspace, as today); else `False` when the first step is not an agent.

- [ ] **Step 1: Write failing tests:** `test_agent_first_flow_unchanged_metadata` (keys of today kept); `test_ring_first_flow_opens_call_without_agent`; `test_ring_first_flow_refused_without_funds`; `test_ring_first_flow_counts_toward_call_limit`; `test_flow_snapshot_in_metadata_matches_saved_version`; `test_handover_ring_targets_replace_agent_contacts`; `test_skip_forward_when_caller_is_forwarding_hail_number`; `test_recording_on_flow_overrides_agent_off`; `test_agent_first_recording_none_follows_workspace` (pins today's snapshot).
- [ ] **Step 2: Run** `cd core && uv run --frozen pytest tests/test_inbound_calls.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(inbound): open calls from the call flow`.

### Task 8: Answer check

**Files:**

- Create: `voicebot/hailhq/voicebot/answer_check.py`
- Modify: `voicebot/hailhq/voicebot/amd.py` (a leg classifier that needs no `AgentSession`)
- Test: `voicebot/tests/test_answer_check.py`

**Interfaces:**

- Consumes: Task 1 method, Task 2 lines, `pickup.PickupAudio`, `pickup.transcribe_and_classify`, `amd.GREETING_CLASSIFICATION_PROMPT`.
- Produces:
  - `ANSWER_KEY_SECONDS = 10`.
  - `async hold_apart(ctx, call_id, caller_identity: str, leg_identity: str) -> None` and `async join(ctx, caller_identity, leg_identity) -> None`: the Task 1 subscription controls.
  - `async press_1(ctx, call_id, leg_identity: str, *, caller_e164: str | None, language: str, recording: bool) -> bool`: says `recording_notice` (when `recording`) then `answer_check_prompt`, at most twice, only to that leg; True on a `"1"` from that leg's `SipDTMF.participant` within `ANSWER_KEY_SECONDS` of pickup. The silence check does not run.
  - `async detect(ctx, call_id, leg_identity: str, *, org_cfgs, language: str) -> Literal["person","machine","no_verdict"]`: `PickupAudio(room, leg_identity, ...)` plus `transcribe_and_classify` with the outbound prompt. Machine categories of `MACHINE_HANGUP_CATEGORIES` and IVR give `machine`.
  - `amd.build_leg_classifier(org_cfgs, language) -> tuple[STT, LLM] | None`: the same models `build_amd_models` picks, without a session.
- Speech for one leg: `say_fixed_line` publishes to the whole room, so add `say_to_leg(ctx, leg_identity, line, language, seconds)` that publishes on a track only that leg subscribes to (per Task 1).

- [ ] **Step 1: Write failing tests** with `voicebot/tests/_fakes.py` (`FakeRoom`, `FakeLKApi`): `test_press_1_connects_on_1_from_that_leg`; `test_press_1_ignores_1_from_another_leg`; `test_press_1_no_key_in_time_is_false`; `test_press_1_says_prompt_twice_at_most`; `test_press_1_says_recording_notice_first_when_recording`; `test_caller_not_joined_before_key` (subscriptions stay off until `join`); `test_hidden_caller_said_as_hidden_number`; `test_detect_machine`, `test_detect_person`, `test_detect_no_verdict_on_error`.
- [ ] **Step 2: Run** `cd voicebot && uv run --frozen pytest tests/test_answer_check.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(voicebot): press 1 and detect answer checks`.

### Task 9: Forward ring

**Files:**

- Create: `core/hailhq/core/forward_dial.py`, `voicebot/hailhq/voicebot/forward_ring.py`
- Modify: `api/hailhq/api/routes/internal/agent.py` (`_notice_text`, `handover_sms_text` caller)
- Modify: `core/hailhq/core/handover.py` (`forward_sms_text`)
- Test: `api/tests/test_forward_dial.py`, `voicebot/tests/test_forward_ring.py`

**Interfaces:**

- `forward_dial.py` (voicebot calls it in `session_scope`, as it calls `open_inbound_call`):
  - `@dataclass(frozen=True) ForwardRoute(contact_id: str, name: str, to_e164: str, from_e164: str, trunk_id: str, headers: dict[str, str] | None, max_seconds: int | None, country: str | None, live_leg_id: UUID | None)`.
  - `async approve_forward(db, call_id: UUID, node: SnapNode, *, show_caller_number: bool, skip_forward: bool) -> list[ForwardRoute]`: empty when `skip_forward`. First the route gates `/handover` has: call `in_progress`, and `has_funds(db, org, "call")` when `CALL_META_BILLED` (else empty). Per target in order: `resolve_people`, `dial_check(need_phone_check=True)`, `phone_on_live_forward` (counts `failed`), `voice_route(db, number)`, caller ID (Task 13; Hail number until then), `dial_cap(..., limit=handover_limit(None))` only when `CALL_META_BILLED and quotes_enabled()` (else `max_seconds=None`; 0 skips the target), `open_live_leg`. Each refusal writes `agent.handover.blocked`-style audit `call.forward.blocked` with the reason code.
- `forward_ring.py`:
  - `forward_identity(call_id: UUID, n: int) -> str` (`fwd-{call_id}-{n}`) and `is_forward_leg(identity, call_id) -> bool`.
  - `@dataclass RingResult(outcome: Literal["answered","no_answer","failed"], identity: str | None, route: ForwardRoute | None, ring_ms: int, max_seconds: int | None)`.
  - `async run_forward_ring(ctx, call_id, snap: FlowSnapshot, node: SnapNode, state: dict, *, caller_identity: str, caller_e164: str | None, skip_forward: bool) -> RingResult`: dials every approved route at once with `create_sip_participant(..., wait_until_answered=True, ringing_timeout=node.ring_seconds, play_dialtone=False, destination=Destination(country=route.country.upper()))` (upper case: LiveKit refuses lower case with `invalid_argument`); publishes the caller-only ringback track (Task 1); `hold_apart` each leg at pickup; runs `press_1` or `detect` (`machine` counts `no_answer`; `person` joins; `no_verdict` joins and the silence check `contact_speaks(..., HANDOVER_SILENCE_SECONDS)` still runs); the first to pass is joined, every other leg is cancelled and removed (`_remove_handover_leg` pattern); posts `/internal/agent/handover-sms` and `/handover-email` per target with `flow_targets=list(node.targets)` and `kind="forward"`; calls `record_forward` per target outcome. No routes: `failed`. All refused, busy or carrier failures: `failed`. Any no-pickup or failed check with none answered: `no_answer`.
- Notice words: `forward_sms_text(hail_number: str, caller: str | None) -> str`, English `"A call to {hail_number} from {caller} is ringing you now."`, hidden caller: `"from a hidden number"`. `AgentHandoverNoticeRequest` gains `kind: Literal["handover","forward"] = "handover"`; `_notice_text` uses it. The owner reviews this copy in the PR body.

- [ ] **Step 1: Write failing tests:** api: `test_approve_forward_quotes_off_dials_without_cap` (self-host: no quote, no cap, target dialed); `test_approve_forward_no_funds_dials_nothing`; `test_approve_forward_skips_unchecked_and_hail_number`; `..._skips_phone_on_live_forward`; `..._holds_one_dial_per_target`; `..._empty_when_skip_forward`; `..._zero_cap_skips_target`. voicebot: `test_forward_answered_first_wins_other_removed` (Review Focus 2); `test_forward_no_answer_when_nobody_picks_up`; `test_forward_busy_is_failed`; `test_forward_silent_mailbox_fails_press_1`; `test_forward_pickup_then_hangup_before_key` (Review Focus 3); `test_forward_all_targets_refused_dials_nothing` (Review Focus 4); `test_forward_sets_destination_country`; `test_forward_caller_hears_ringback_not_target`; `test_forward_notices_use_forward_words`; `test_every_ended_dial_closes_its_live_leg`; `test_detect_voicemail_is_no_answer`, `test_detect_person_connects`, `test_detect_no_verdict_connects_and_silence_check_runs`.
- [ ] **Step 2: Run** `cd api && uv run --frozen pytest tests/test_forward_dial.py -v` and `cd voicebot && uv run --frozen pytest tests/test_forward_ring.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(voicebot): forward rings`.

### Task 10: The flow walk in the voicebot

**Files:**

- Create: `voicebot/hailhq/voicebot/flow_walk.py`
- Modify: `voicebot/hailhq/voicebot/agent.py` (`_run_call`, `handle_sip_disconnect`), `voicebot/hailhq/voicebot/leg_tracker.py`, `core/hailhq/core/inbound_calls.py` (`start_agent_step`)
- Test: `voicebot/tests/test_flow_walk.py`, `voicebot/tests/test_agent.py`, `voicebot/tests/test_leg_tracker.py`

**Interfaces:**

- `LegTracker(inbound, is_handover, is_forward)`: role `forward` for `fwd-*` legs; `seen` keeps `row_id` from `state["live_legs"][identity]` so `record_call_legs` updates the live row.
- `handle_sip_disconnect`: a `fwd-*` leg is handled like a `human-*` leg (`state["forward"]`: ringing or settling legs are reported by the ring; the bridged leg hanging up ends the call `normal_hangup`). The caller leaving while legs ring deletes the room (Review Focus 1).
- `async start_agent_step(db, call_id: UUID, agent_id: UUID) -> dict | None` (core): re-reads the agent (live, `voice_enabled`, same org), sets `calls.agent_id`, `voice_config`, `initial_prompt`, `max_duration_seconds` (the agent's, else workspace, else default), turns recording on when the agent records and the call does not yet. Returns the agent's metadata block, or None (call ends `no_agent`).
- `async walk_until_agent(ctx, metadata: dict, state: dict, *, captured: dict) -> dict | None` in `flow_walk.py`: from `metadata["flow_step"]`: `ring` (forward) runs `run_forward_ring`; `answered` arms the soft cap with `handover_limit(None)` capped by the route's `max_seconds` and returns None (bridged until someone hangs up); `no_answer`/`failed` follows `next_step`; a missing edge ends the call `user_unavailable` (status `no_answer`); `end` hangs up `normal_hangup`; `agent` returns that agent's metadata merged into the call metadata (and `start_agent_step` when the agent is not the first step).
- `_run_call`: after the disconnect and answer handlers are set and before the session is built, an inbound call whose first step is not `agent` runs `walk_until_agent`. While no agent runs, the call has its own shutdown callback (legs, `on_call_end`, recording stop, cap cancel) that does nothing once `state["agent_started"]` is True. When an agent step is reached, the rest of `_run_call` runs unchanged with the returned metadata.
- Time limits with no agent: `soft_cap_announce_and_hangup` needs an `AgentSession`, so the walk uses `flow_cap_hangup(ctx, call_id, seconds, *, captured, state, language)`: waits, says `soft_cap` to the room with `say_fixed_line`, sets `end_reason = soft_cap_reached`, deletes the room, shuts down. Before anyone answers it runs on the call's `max_duration_seconds` (Task 7); once a forward is bridged it is replaced by `handover_limit(None)`, capped by the route's `max_seconds`. When the walk reaches an agent it is cancelled and today's cap takes over.

- [ ] **Step 1: Write failing tests:** `test_ring_no_answer_then_agent_starts_session`; `test_ring_failed_then_end_hangs_up`; `test_ring_without_edges_ends_user_unavailable`; `test_answered_forward_arms_handover_limit`; `test_no_agent_call_cut_at_max_duration`; `test_bridged_forward_cut_at_route_max_seconds`; `test_bridged_target_hangup_ends_normal_hangup`; `test_caller_hangup_while_ringing_removes_all_legs` (Review Focus 1); `test_save_during_call_does_not_change_walk` (snapshot from metadata, DB flow changed); `test_agent_deleted_after_save_ends_no_agent`; `test_leg_roles_call_and_forward`; `test_skip_forward_takes_failed_edge` (loop guard 1); `test_loop_across_two_workspaces_stops` (2 fake rooms; the second ring finds the phone on a live forward leg).
- [ ] **Step 2: Run** `cd voicebot && uv run --frozen pytest tests/test_flow_walk.py tests/test_agent.py tests/test_leg_tracker.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the whole voicebot suite. Expected: PASS.
- [ ] **Step 5: Commit** `feat(voicebot): run the call flow before the agent`.

### Task 11: Handover ring

**Files:**

- Modify: `voicebot/hailhq/voicebot/agent.py` (`make_agent_bridge`, `LATE_LEG_WATCH_SECONDS`), `core/hailhq/core/agent_tools/transfer_call.py`, `core/hailhq/core/agent_tools/spec.py` (`BridgeRoute`)
- Test: `voicebot/tests/test_agent.py`, `voicebot/tests/test_tools.py`

**Interfaces:**

- Metadata: an agent step with a handover ring carries `"handover_ring": {"key", "ring_seconds", "answer_check", "targets"}` (Task 7).
- `transfer_call.bind` reads it and sends `flow_targets=targets` on `/handover`, `/handover-sms`, `/handover-email`, `/handover-result`.
- `BridgeRoute` gains `ring_seconds: int | None = None` and `answer_check: Literal["press_1","detect"] | None = None`. `make_agent_bridge` uses `route.ring_seconds or HANDOVER_RING_SECONDS` for `ringing_timeout`; with `answer_check` it runs Task 8's check (with `hold_apart`, the caller hears ringback) instead of the silence watch; without it, today's silence watch. `LATE_LEG_WATCH_SECONDS` becomes `RING_SECONDS[1] + 10`.
- Destination country on every handover dial too (`Destination(country=...)` from the dialed phone).

- [ ] **Step 1: Write failing tests:** `test_transfer_call_offers_snapshot_targets_not_agent_contacts`; `test_handover_ring_uses_node_ring_seconds`; `test_handover_ring_press_1_connects`; `test_handover_ring_no_key_gives_caller_back`; `test_agent_own_contacts_keep_silence_check`; `test_pbx_agent_still_hands_over_to_extension`; `test_handover_dial_sets_destination_country`.
- [ ] **Step 2: Run** `cd voicebot && uv run --frozen pytest tests/test_agent.py tests/test_tools.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(voicebot): handover rings from the call flow`.

### Task 12: Recording switch

**Files:**

- Modify: `voicebot/hailhq/voicebot/agent.py` (`record_answered_call`), `voicebot/hailhq/voicebot/flow_walk.py`, `core/hailhq/core/call_flows.py` (`FLOW_RECORDING_ENABLED = True`), `core/hailhq/core/schemas.py` (`recording_enabled` description)
- Test: `voicebot/tests/test_flow_walk.py`, `voicebot/tests/test_recording.py`, `api/tests/test_call_flows_api.py`

**Interfaces:**

- With the flow switch on, the voicebot says `recording_notice` in the flow's `language` to the caller (`say_fixed_line`) before the recording starts, then `start_recording` as today. The forward walk starts the recording after the notice even with no agent. Each person who picks up hears the notice inside `press_1` (Task 8), or after a `detect` verdict of a person, before `join`.
- Switch off: today's agent rule; no agent recording means nothing is recorded.

- [ ] **Step 1: Write failing tests:** `test_recording_notice_before_recording_starts`; `test_flow_recording_records_agent_with_recording_off`; `test_switch_off_no_agent_records_nothing`; `test_target_hears_notice_before_join`; api: `test_recording_enabled_flow_saves` (the 422 is gone).
- [ ] **Step 2: Run** those files. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(voicebot): call flow recording switch`.

### Task 13: Caller number on forwarded legs

**Files:**

- Modify: `core/hailhq/core/forward_dial.py`, `core/hailhq/core/call_flows.py`, `api/hailhq/api/routes/call_flows.py`, `voicebot/hailhq/voicebot/forward_ring.py`, `core/hailhq/core/schemas.py` (`show_caller_number` description)
- Test: `api/tests/test_forward_dial.py`, `api/tests/test_call_flows_api.py`, `voicebot/tests/test_forward_ring.py`

**Interfaces:**

- `CALLER_NUMBER_CARRIERS: frozenset[str]` in `call_flows.py` replaces `SHOW_CALLER_NUMBER_ENABLED`. It lists the carriers whose test call passed (Step 3), starting empty.
- `caller_id(number: PhoneNumber, caller_e164: str | None, show: bool) -> tuple[str, dict[str, str]]` in `forward_dial.py`: the caller's number and any carrier setup (headers, `sip_source_call_id`) when `show`, the carrier is listed and the caller is a `+` number; else the Hail number.
- No save check (Rulings, decision 2): `show_caller_number: true` is accepted on every number. At dial time, a number whose carrier is not on the passed list presents the Hail number. Flip the column default and the schema default to true in a migration (existing flows keep their saved value).
- Redial: when a leg that showed the caller's number is refused by the carrier (SIP 403 or the codes the test call shows; never 603 Decline, which is the person refusing), redial that target once with the Hail number, no new `dial_cap` call, `ringing_timeout` = what is left of `ring_seconds`.

- [ ] **Step 1: Write failing tests:** `test_show_caller_number_presents_caller`; `test_carrier_refusal_redials_with_hail_number_same_hold` (dials count unchanged); `test_redial_rings_only_remaining_time`; `test_hidden_caller_gets_hail_number`; `test_unlisted_carrier_presents_hail_number`; `test_default_is_true`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: One test call per carrier** (Twilio, Telnyx, DIDWW) to an operator's phone with the setting on. Add each carrier that showed the caller's number to `CALLER_NUMBER_CARRIERS`. Record pass or fail per carrier in the PR body and the runbook.
- [ ] **Step 4: Implement and run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(flows): show the caller's number on forwarded legs`.

### Task 14: Allow `ring` steps in the API

**Files:**

- Modify: `core/hailhq/core/call_flows.py` (`RING_NODES_ENABLED = True`), `api/hailhq/api/routes/call_flows.py` (`_save_errors` runs `check_targets` always; drop the flag branch), `core/hailhq/core/schemas.py` (remove "not available yet" from `kind` and keep it on `detect` only)
- Modify: `openapi/openapi.yaml`, `cli/` generated client
- Test: `api/tests/test_call_flows_api.py`, `core/tests/test_call_flows_rules.py`

- [ ] **Step 1: Turn the PR 2 refusal tests into acceptance tests** (plus: a forward ring with 2 targets is a 422 naming the node; a handover ring with 2 targets saves): each of the 3 templates saves and returns; a ring flow registers the number (`livekit_mock`); every per-target save check of the spec, one test each (in workspace, `sells_in`, gate, verified check, not a Hail number); `detect` still 422 "not available yet".
- [ ] **Step 2: Run** `cd api && uv run --frozen pytest tests/test_call_flows_api.py tests/test_call_flows_store.py -v` and `cd core && uv run --frozen pytest tests/test_call_flows_rules.py -v`. Expected: FAIL.
- [ ] **Step 3: Flip the flag, fix descriptions, regenerate** `openapi/openapi.yaml` (then `pnpm exec prettier --write openapi/openapi.yaml`) and `cd cli && make codegen`.
- [ ] **Step 4: Run** the tests and the openapi check workflow's command locally. Expected: PASS, no diff after regeneration.
- [ ] **Step 5: Commit** `feat(api): allow ring steps in call flows`.

### Task 15: Measure `detect`, runbook, local CI, PR

**Files:**

- Create: `scripts/ops/answer_check_eval.py`, `scripts/ops/test_answer_check_eval.py`
- Modify: `docs/operations/call-flows.md`, `CLAUDE.md` (runbook list line), `core/hailhq/core/call_flows.py` (`DETECT_ENABLED`, only if the bar is met)

**Interfaces:**

- `answer_check_eval.py`: places test forward calls through a test flow (`answer_check: detect` set directly in the database of a non-production stack or with the flag on locally) to phones the operator lists in a local file (never committed), each marked `person` or `mailbox`. Prints per class: calls, right verdicts, `no_verdict` count, median time to verdict. Run with `PYTHONPATH=core uv run python scripts/ops/answer_check_eval.py <phones.json> <out.json>`.

- [ ] **Step 1: Unit-test the scoring** (`test_answer_check_eval.py`): a list of verdicts gives the right counts and rates. Run `uv run --frozen pytest scripts/ops/test_answer_check_eval.py -v`. Expected: PASS.
- [ ] **Step 2: Run the measurement** against the bar from Open decisions 3. Write counts and rates (no numbers, no carriers' internals) in the PR body. Flip `DETECT_ENABLED` and its schema description only when the bar is met; else leave it False and say so in the PR body.
- [ ] **Step 3: Runbook** `docs/operations/call-flows.md`: how the walk runs, the probe method, the answer check, caller number carriers and how to add one, loop guards, how to read a `forward` call event and leg, the measurement command. Add the runbook to the list in `CLAUDE.md`.
- [ ] **Step 4: Local CI:** run the `ci.yml` steps on the branch merged with `origin/main`: ruff, black, pytest for core, api, voicebot, scripts; `go test` in `cli`; the openapi check. Put the commands and results in the PR body.
- [ ] **Step 5: PR body** lists: the probe result, the per-carrier caller number result, the `detect` measurement, every copy line (old and new), the deploy order note (API swaps before the voicebot rolls), and "Fields PR 4 must cover" below.
- [ ] **Step 6: Commit** `docs(ops): call flow runbook and detect measurement`.

---

## Fields PR 4 must cover (MCP, CLI, SDK, public docs)

- `PUT/GET /v1/numbers/{id}/call-flow`: node `kind: "ring"`, `ring_seconds`, `answer_check` (`press_1`; `detect` once enabled), `targets`; read-only `needs_targets`.
- Edge kinds `handover`, `no_answer`, `failed`.
- Flow settings `show_caller_number` (default true), `recording_enabled`, `language`, `layout`, `version` (409).
- Webhook `call.forwarded` (`call_id`, `forward.node_key`, `forward.contact_id`, `forward.ring_ms`) and the call event kind `forward` in `GET /v1/events`.
- Phone checks from PR 2: `POST /v1/phone-checks`, `POST /v1/phone-checks/{id}/confirm`, `GET /v1/phone-checks`, `DELETE /v1/phone-checks/{id}`.
- `VOICE_CONFIGURATION_HELP`: how a flow's handover ring replaces an agent's own handover contacts for that number.
- A forward ring rings phone numbers only: a person with only a phone system extension is refused on a forward `ring` step (422), and reached through an agent's handover instead.

## Open decisions

Ruling (owner, 2026-12-08): a forward ring rings phone numbers only, never a phone system extension, for now. The API refuses a forward `ring` step whose person has only an extension (422 that names the step); at dial time such a person is skipped with the audit reason `extension`. An agent's handover to an extension stays as before. Reason: an extension that forwards back to the Hail number makes a call loop, and every loop rule tried either missed a loop or blocked a real second caller. The rules tried and what is needed to lift it: `docs/operations/call-flows.md`, "Forward rings to phone system extensions (parked)".

Ruling (owner, 2026-12-08): a forward ring rings 1 phone for now. The API refuses a forward `ring` node with more than 1 target (422 that names the node). Handover rings keep 1 to 5 targets, since the agent dials one person at a time (2 contacts for emergencies). The probe gate runs with 1 phone; ringing 2 or more phones at once waits for a 2-phone probe pass.

Rulings (2026-12-07): 1a, 5a and 6a (decided in session, recommended options). 3b (owner): at least 20 test calls per class, at least 90% of mailboxes caught and at least 95% of people connected. 4a (owner): send the text and email to every target, through the same US registration gate as handover notices (workspace registration, else Hail's shared number only when its carrier approval is current, else email only). 2 (owner, replaces the 2026-12-02 default): `show_caller_number` defaults to true. Hail keeps a code list of carriers whose test call passed (no "Spam likely", not refused). On a carrier not on the list, the ringing phone shows the Hail number on its own, with no 422 and no error. Customers can still turn the setting off. New flows and the migration default flip to true; the API stops refusing true.

1. **Phone check at dial time for an agent's own handover contacts.** The spec asks for a verified check before every handover dial; the deployed `HANDOVER_PHONE_CHECK_ENABLED` is False, so contacts added after PR 2 may have none.
   - a. (Recommended) Flow targets always need a check; an agent's own contacts follow the flag. Cost: none now; those contacts get checked once the console has a code step.
   - b. Every handover dial needs a check now. Cost: handovers to contacts added since PR 2 stop working until someone sends a code, and the console has no way to send one.
2. **Showing the caller's number while a carrier has no passing test.**
   - a. (Recommended) Accept the setting only on numbers whose carrier passed; 422 on others. Cost: some numbers cannot use it until their carrier passes.
   - b. Accept it everywhere and use the Hail number when the carrier is not listed. Cost: the setting says one thing and the phone shows another.
   - c. Keep it refused for everyone in this PR. Cost: the setting waits for a later PR.
3. **The bar `detect` must pass before it is allowed.**
   - a. (Recommended) At least 40 test calls per class; at least 95% of mailboxes caught and at least 98% of people connected. Cost: about 80 short test calls, a few dollars of minutes, half a day.
   - b. At least 20 calls per class, 90% and 95%. Cost: half the calls; more people may be dropped as mailboxes.
   - c. Leave `detect` off in this PR and measure later. Cost: none now; the advanced option ships later.
4. **Text and email to each target on every forward ring.** The spec says yes, "as with a handover"; each text is billed to the workspace.
   - a. (Recommended) Send them, as the spec says. Cost: up to 5 texts and 5 emails per forwarded call.
   - b. Send them only when `show_caller_number` is off. Cost: none extra when the phone already shows the caller.
   - c. Never on forward rings. Cost: a person who misses the call has no number to call back.
5. **If the probe cannot hold 2 lines apart in one room.**
   - a. (Recommended) Dial each target into its own side room and move the winner into the call's room (`MoveParticipant`). Cost: more code, one more room per target.
   - b. Drop `press_1` isolation: the person and the caller hear each other during the prompt. Cost: the caller hears the prompt; it breaks the spec.
6. **When ring steps are allowed.** The API swaps before the new voicebot registers (up to 2 minutes), and old voicebots read only `voice_agent_id`.
   - a. (Recommended) Flip `RING_NODES_ENABLED` in this PR. Cost: an API user who saves a ring-first flow in that window gets `no_agent` on calls for up to 2 minutes; the console editor is not live yet.
   - b. Ship with the flag off and flip it in a 1-line PR after deploy. Cost: one more PR and deploy.
