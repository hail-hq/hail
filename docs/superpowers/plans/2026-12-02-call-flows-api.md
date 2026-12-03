# Call flows API (PR 2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Store a call flow per number, check the phones a flow or a handover may ring, and keep today's calls working by mirroring every flow to `voice_agent_id`.

**Architecture:** 5 new tables in `core/hailhq/core/models.py` plus one migration. Graph rules are pure functions in `core/hailhq/core/call_flows.py`; database reads and writes for flows sit next to them. Phone checks reuse the SMS trial code pattern (`core/hailhq/core/sms_trial.py`) in `core/hailhq/core/phone_checks.py`. Routes live in `api/hailhq/api/routes/call_flows.py` and `api/hailhq/api/routes/phone_checks.py`. The voicebot gains one job kind: a call that reads a code twice.

**Tech Stack:** FastAPI, SQLAlchemy 2 async, Alembic (raw SQL), Pydantic v2, pytest with Postgres, LiveKit Agents.

**Spec:** `docs/superpowers/specs/2026-12-01-call-routing-design.md` (sections Flow model, Schema, API, Tests: PR 2).

## Global Constraints

- The code never reaches anything the workspace can read: no `Sms` row body, no `Call` metadata, transcript, event or webhook. Only its hash is stored.
- `HANDOVER_PHONE_CHECK_ENABLED = False` (owner decision, 2026-12-02): the handover code rule is built and tested but off until the console has a code step.
- `show_caller_number: true` and `recording_enabled: true` are refused with 422 "not available yet" until PR 3 runs them.
- A flow's agent "can answer" when the agent row exists (deleted agents are the only change hail re-checks; pause and `voice_enabled` are checked at call time, as today).
- `ring` nodes are refused with 422 "not available yet" (constant `RING_NODES_ENABLED = False`). `answer_check: detect` is refused the same way (`DETECT_ENABLED = False`).
- Graph limits: at most 10 nodes; 1 to 5 targets per `ring`; `ring_seconds` 10 to 60; no cycles; every node reachable from `start`.
- Phone check: 6-digit code; HMAC keyed from `HAIL_PROVIDER_SECRET_KEY` with its own label; expires 10 minutes after sending; 5 wrong codes end the code.
- Send limits per 24 hours: 5 codes per phone per workspace; 10 per phone across all workspaces (from every row's `send_log`); 20 different phones per workspace.
- Code text sender (owner decision, 2026-12-02): the `HAIL` sender name where `resolve_sender` allows it (`settings.sender_id_sms_carrier`), else Hail's shared US texting number (`sms_trial.trial_sender`) for US and CA phones, else 422 that says to use a call. Code call: a Hail pool voice number.
- Code texts and calls are free (owner, 2026-12-04): no usage event. The funds check stays, so only a paying workspace can send a code.
- Every flow write sets `phone_numbers.voice_agent_id` to the agent of a `start → agent` edge, else null.
- Customer-facing errors name no carrier or vendor, state no limit numbers except in the message shown when the limit is hit, and say the next step.
- No real names, numbers or customers in code, tests or docs: use 555 or Ofcom test numbers.
- Every spoken line is a field of `SpokenLines` in `voicebot/hailhq/voicebot/spoken_lines.py`, in all supported languages.
- After route changes: regenerate `openapi/openapi.yaml` (prettier-formatted) and run `cd cli && make codegen`.

## Review Focus

1. Two saves of the same flow at once: the second gets 409, never a mixed graph. Lock the flow row (`SELECT … FOR UPDATE` on `call_flows`, or `org_lock`) before the version compare. Test in Task 6.
2. LiveKit or carrier registration fails during a save: the database write rolls back and the response is 502/503, as `route_number` does today. Test in Task 6.
3. A resend of a code does not reset the daily budget, and a wrong code after a resend still counts toward the 5 tries of the new code only. Test in Task 4.
4. `PATCH /v1/numbers/{id}` with the same agent twice, or null on a number with no flow, succeeds and changes nothing. Test in Task 7.
5. An agent edit that keeps an existing handover contact whose phone has no check still saves (only new contacts need a check). Test in Task 8.
6. `PATCH /v1/numbers/{id}` with only `sms_agent_id` leaves the flow untouched. Test in Task 7.

---

### Task 1: Tables, migration and data move

**Files:**
- Modify: `core/hailhq/core/models.py` (new models after `AgentHandoverContact`; `CallLeg` role CHECK)
- Create: `api/migrations/versions/<next>_call_flows.py` (next 4-digit revision after the current head)
- Test: `api/tests/test_call_flows_migration.py`

**Interfaces:**
- Produces models `CallFlow`, `CallFlowNode`, `CallFlowEdge`, `CallFlowTarget`, `PhoneCheck` with the columns, CHECKs, unique and partial unique indexes and FKs of the spec's Schema section. Constraint names: `call_flow_nodes_kind_check`, `call_flow_nodes_settings_check`, `call_flow_nodes_one_start`, `call_flow_edges_kind_check`, `call_flow_targets_one_target`, `phone_checks_method_check`, `phone_checks_e164_check`, `call_legs_role_check` (now `IN ('call','handover','forward')`).
- `CallFlowEdge` composite FKs `(flow_id, from_id)` and `(flow_id, to_id)` → `call_flow_nodes(flow_id, id)`, which needs `UNIQUE (flow_id, id)` on nodes.
- `PhoneCheck.send_log` gets a GIN `jsonb_path_ops` index, as `SmsTrialPhone.code_send_log`.

- [ ] **Step 1: Write the failing migration test** (pattern: `api/tests/test_sip_connections_migration.py`, `recreate_schema`)
  - `test_upgrade_moves_routed_numbers`: a number with `voice_agent_id` gets one flow with nodes `start` and `agent` (key `start`, `agent`), one `next` edge, `version = 1`; a number without one gets no flow.
  - `test_upgrade_marks_existing_handover_phones`: a handover contact's phone and a member's phone get a `phone_checks` row with `method = 'existing'` and `verified_at` set; a contact with only an extension gets none; 2 agents with the same contact give one row.
  - `test_edge_to_other_flow_refused`: inserting an edge whose `to_id` is a node of another flow raises `IntegrityError`.
  - `test_downgrade_then_upgrade` round trip, and `call_legs` accepts `role = 'forward'` after upgrade.
- [ ] **Step 2: Run** `cd api && uv run --frozen pytest tests/test_call_flows_migration.py -v`. Expected: FAIL (module or tables missing).
- [ ] **Step 3: Write the models and the migration.** Raw SQL with `op.execute`, as `0092_sip_connections.py`. The docstring names the tables checked first (copy the spec's list). The data move is `INSERT … SELECT` and must run on an empty database (`test_migrations.py::test_fresh_db_upgrade_head`). The `existing` rows read `users` and `members`, which a self-host may lack: guard each read with `to_regclass(...) IS NOT NULL` in a `DO` block.
- [ ] **Step 4: Run** the test file and `uv run --frozen pytest tests/test_migrations.py -v`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(db): call flow and phone check tables`.

### Task 2: Graph rules (pure)

**Files:**
- Create: `core/hailhq/core/call_flows.py`
- Test: `core/tests/test_call_flows_rules.py`

**Interfaces:**
- Produces:
  - `FlowNodeIn(key: str, kind: Literal["start","agent","ring","end"], agent_id: UUID | None = None, ring_seconds: int | None = None, answer_check: Literal["press_1","detect"] | None = None, targets: list[str] = [])` (targets are wire ids: a contact UUID or `member:<uuid>`), `FlowEdgeIn(from_key: str, to_key: str, kind: Literal["next","handover","no_answer","failed"])`, `FlowIn(nodes, edges, layout: dict, show_caller_number: bool = False, recording_enabled: bool = False, language: Language = "en", version: int | None)`. Pydantic models, in `core/hailhq/core/schemas.py`.
  - `FlowError(key: str | None, msg: str)`.
  - `check_graph(flow: FlowIn) -> list[FlowError]`: every rule of the spec's Flow model, plus the 2 "not available yet" refusals. Returns all errors, not the first.
  - `ring_kind(flow, key) -> Literal["handover","forward"]`.
  - `start_agent(flow) -> UUID | None`: the agent of the `start → agent` edge.
  - `is_plain_agent_flow(flow) -> bool`: exactly nodes `start` and one `agent`, one `next` edge, no other edge, default settings.
  - `can_answer(flow, live_agents: set[UUID], dialable_rings: set[str]) -> bool`: the spec's "can answer" walk.
- Constants: `MAX_NODES = 10`, `MAX_RING_TARGETS = 5`, `RING_SECONDS = (10, 60)`, `RING_NODES_ENABLED = False`, `DETECT_ENABLED = False`, `NOT_AVAILABLE_YET = "This step is not available yet."`.

- [ ] **Step 1: Write failing tests**, one per rule, each asserting the `FlowError.key` and that the message is plain words: no start, 2 starts, start with 0 or 2 edges, start with a `handover` edge, agent with a `next` edge, 2 handover edges from one node (impossible by PK, still checked), end with an edge, a cycle (`agent → ring → agent` built with forward edges), an unreachable node, 11 nodes, a ring with 0 and with 6 targets, `ring_seconds` 9 and 61, a handover ring with an outgoing edge, a ring with both a handover parent and a forward parent, a ring node refused while `RING_NODES_ENABLED` is false, `detect` refused, an edge to an unknown key, duplicate keys. `check_graph` on the 3 templates (with the ring switch patched on) returns `[]`.
  - `can_answer`: `start → agent` live true, deleted false; `start → end` false; `start → ring` with a dialable target true, none false; `start → agent(deleted) → …` false.
  - `is_plain_agent_flow` true for the template 1, false with any setting changed or a handover edge.
- [ ] **Step 2: Run** `cd core && uv run --frozen pytest tests/test_call_flows_rules.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the functions. Cycle check: depth-first search over `edges`; reachability from the `start` key.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(core): call flow graph rules`.

### Task 3: Flow storage and registration

**Files:**
- Modify: `core/hailhq/core/call_flows.py`
- Test: `api/tests/test_call_flows_store.py`

**Interfaces:**
- Consumes: Task 1 models, Task 2 `FlowIn`, `start_agent`, `can_answer`; `inbound_routing.register/unregister`; `phone_checks.verified_phones` (Task 4; until it exists, take it as a parameter in tests).
- Produces:
  - `load_flow(db, number_id: UUID) -> FlowOut | None` (`FlowOut` = `FlowIn` plus `version` and, per ring node, `needs_targets: bool`).
  - `replace_flow(db, number: PhoneNumber, flow: FlowIn) -> CallFlow`: deletes and re-inserts nodes, edges and targets, bumps `version`, writes `number.voice_agent_id = start_agent(flow)`. Caller holds the lock and compares the version.
  - `delete_flow(db, number) -> bool`: removes it, sets `voice_agent_id = None`.
  - `agent_flow(agent_id: UUID) -> FlowIn`: template 1.
  - `refresh_registration(db, lk: LiveKitClient | None, number) -> None`: registers when `can_answer`, else unregisters; an agent node can answer when its agent row exists; a dialable ring has a target that `dialable_targets` keeps.
  - `refresh_numbers(db, lk, *, agent_id=None, contact_id=None, user_id=None, phone_e164=None, organization_id: UUID) -> None`: finds the flows that use the agent or target, or whose targets have that phone, and calls `refresh_registration` for each number.
  - `dialable_targets(db, organization_id, wire_ids: list[str]) -> list[str]`: keeps targets whose person is in the workspace and whose current phone has a verified, not stopped check.

- [ ] **Step 1: Write failing tests:** `replace_flow` round trip with `load_flow`; `version` +1; `voice_agent_id` set then cleared by a `start → end` flow; `delete_flow` clears it; `refresh_registration` calls `register` for an agent node and `unregister` after the agent row is deleted (use `livekit_mock`); a ring flow inserted directly (bypassing the refusal) with a stopped check gets `needs_targets: true` and unregisters.
- [ ] **Step 2: Run** `cd api && uv run --frozen pytest tests/test_call_flows_store.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(core): store call flows and keep inbound registration in step`.

### Task 4: Phone check state

**Files:**
- Create: `core/hailhq/core/phone_checks.py`
- Test: `api/tests/test_phone_checks_core.py`

**Interfaces:**
- Produces:
  - Errors: `PhoneIsHailNumber`, `TooManyCodes(retry_after: int)`, `CodeWrong(tries_left: int)`, `CodeExpired`, `CheckNotFound`.
  - `is_hail_number(db, e164) -> bool`: a live number of any workspace (state not `released`/`failed`). Replace the inline query in `sms_trial.start_phone_proof` with it.
  - `issue_code(db, org_id, phone_e164, method: Literal["sms","call"]) -> tuple[PhoneCheck, str]`: upsert the row, check the 3 budgets under `org_lock` and `key_lock(db, f"phone_check:{phone}")`, append `now` to `send_log`, set `code_hash`, `code_expires_at = now + 10 min`, `code_attempts = 0`, `method`. Returns the plain code for the sender. A stopped row is restarted (`stopped_at = None`, `verified_at = None`).
  - `confirm_code(db, org_id, check_id, code) -> PhoneCheck`: `hmac.compare_digest`; wrong code increments `code_attempts` (caller commits before raising); the 5th wrong ends the code; sets `verified_at`, clears the code.
  - `stop_check(db, org_id, check_id) -> PhoneCheck`.
  - `verified_phones(db, org_id, phones: Iterable[str]) -> set[str]`.
  - `hash_code(check_id: UUID, code: str) -> str`: HMAC-SHA256 keyed from `HAIL_PROVIDER_SECRET_KEY` with the label `b"hail phone check code v1"`, over `f"{check_id}:{code}"`.
- Constants: `CODE_TTL = timedelta(minutes=10)`, `MAX_CODE_TRIES = 5`, `MAX_SENDS_PER_PHONE = 5`, `MAX_SENDS_PER_PHONE_ALL = 10`, `MAX_PHONES_PER_DAY = 20`, `CODE_WINDOW = timedelta(hours=24)`.

- [ ] **Step 1: Write failing tests:** each budget (5th send ok, 6th `TooManyCodes`; 10 across 3 workspaces; 21st phone); code expiry; 5 wrong codes end it; a resend resets tries, not the budget; confirm sets `verified_at`; a code from another row never matches; stop then `verified_phones` excludes it; a Hail number refused.
- [ ] **Step 2: Run** `cd api && uv run --frozen pytest tests/test_phone_checks_core.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement**, following `sms_trial.start_phone_proof` and `confirm_phone`.
- [ ] **Step 4: Run.** Expected: PASS, and `tests/test_sms_trial*.py` still pass.
- [ ] **Step 5: Commit** `feat(core): phone code checks`.

### Task 5: Phone check routes and the code call

**Files:**
- Create: `api/hailhq/api/routes/phone_checks.py`; register the router in `api/hailhq/api/main.py`
- Modify: `core/hailhq/core/schemas.py` (request and response models; reserve the call metadata prefix `phone_check_` next to `PBX_CHECK_METADATA_PREFIX`)
- Modify: `voicebot/hailhq/voicebot/spoken_lines.py` (new field `phone_check_code`, all languages), `voicebot/hailhq/voicebot/agent.py` (branch in `_run_call`)
- Test: `api/tests/test_phone_checks_api.py`, `voicebot/tests/test_spoken_lines.py`, `voicebot/tests/test_agent.py`

**Interfaces:**
- Consumes: Task 4; `resolve_sender`, `sms_trial.trial_sender`, `deliver_sms`; the code call follows `connected_numbers.check_connected_number` and `_finish_check_call` (pool number, `Call` row with `voice_config={}`, `CALL_META_BILLED`, `CALL_META_FROM_POOL`, voice `UsageEvent` at the end).
- Produces routes (signed in, `numbers:write` scope or the scope numbers routes use):
  - `POST /v1/phone-checks` body `{phone_e164, method: "sms"|"call", language: Language = "en"}` → 201 `PhoneCheckResponse {id, phone_e164, method, status: "pending"|"verified"|"stopped", verified_at, created_at}`.
  - `POST /v1/phone-checks/{id}/confirm` body `{code}` → 200 `PhoneCheckResponse`; wrong code 422 with tries left; expired 422.
  - `GET /v1/phone-checks` → list. `DELETE /v1/phone-checks/{id}` → 200 stopped.
- Gates before a send (the call gate has no suspension check, so add `check_channel_suspended(db, org_id, "voice")` for `call`): `has_funds`, `sells_in(country_of(phone))`, not a Hail number; `sms`: `check_sms_allowed`; `call`: `check_channel_suspended(…, "voice")` then `check_call_allowed`. A denial is 403 with the gate's reason in plain words.
- Sender for `sms`: `resolve_sender(phone, None, settings.sender_id_sms_carrier)` alphanumeric → `HAIL`; else US or CA → `trial_sender`; else 422 "Texts to this country cannot carry a code. Use a call instead." Send with the carrier adapter directly, as `routes/sms_trial.py` `start_sms_trial_phone` does: no `Sms` row. Bill it with one `UsageEvent` of channel `sms`, shaped like the one `deliver_sms` writes for one text, `ref = f"phone_check:{check.id}:{len(send_log)}"`.
- The call: the `Call` row metadata holds only `phone_check_call: str(check.id)` plus the billing keys; it is hidden from call lists and webhooks the same way the pbx check call is (find how `CHECK_CALL_META` calls are excluded). The code travels only in the dispatch metadata to the voicebot: `{"call_id", "phone_check_code": code, "phone_check_language": language}`. The voicebot branch writes no transcript and no events. The voicebot reads `spoken_lines(language).phone_check_code.format(code=" ".join(code))` twice with `session.say`, as `play_check_line`, then hangs up. English line: `"Your Hail code is {code}. Again: {code}. Goodbye."`.
- Audit: `phone_check.verify` on confirm, `phone_check.stop` on delete (`write_audit_log`, `actor_of`).

- [ ] **Step 1: Write failing tests:** sms to a sender-name country uses `HAIL`; to a US phone uses the trial number; to a country with neither gives 422; call places one SIP participant with the code metadata; each gate denial; 429 with `Retry-After` on a budget; confirm happy path writes the audit row; wrong code 422 commits the try count; delete stops; another workspace's check gives 404; every language has `phone_check_code` with `{code}`; the code appears in no `Sms` row, `Call` row, call event or webhook payload; the voicebot branch says the line twice and never starts an agent session.
- [ ] **Step 2: Run** `cd api && uv run --frozen pytest tests/test_phone_checks_api.py -v` and `cd voicebot && uv run --frozen pytest tests/test_spoken_lines.py tests/test_agent.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(api): phone code checks by text or call`.

### Task 6: Call flow routes

**Files:**
- Create: `api/hailhq/api/routes/call_flows.py` (router mounted under the numbers prefix)
- Test: `api/tests/test_call_flows_api.py`

**Interfaces:**
- Consumes: Tasks 2 to 4.
- Produces:
  - `GET /v1/numbers/{id}/call-flow` → `FlowOut`, 404 when none.
  - `PUT /v1/numbers/{id}/call-flow` body `FlowIn` → `FlowOut`. Order: `org_lock`; load number (`_get_org_number_or_404`, `_reject_if_released`); `version` compare (409 "The call flow changed since you opened it. Reload it and try again."); `check_graph`; save checks; `replace_flow`; `refresh_registration`; audit `number.call_flow.update`.
  - `DELETE /v1/numbers/{id}/call-flow` → 204; `delete_flow`, `refresh_registration`, audit `number.call_flow.delete`.
  - 422 body: `detail=[{"loc": ["body","nodes", key], "msg": …, "type": "value_error"}, …]`, every error at once.
- Save checks: per agent node, the agent is in the workspace and `voice_enabled` (as `route_number`); the number has the `voice` capability; a `pbx` number (`sip_connection_id` set) accepts only nodes `start` and `agent` with one `next` edge; per target (unreachable while rings are refused, but coded): person in the workspace, `sells_in`, `check_handover_allowed`, verified check, not a Hail number; an extension skips the phone checks.
- Declare 404, 409, 422, 502, 503 in `responses=`.

- [ ] **Step 1: Write failing tests:** GET 404; PUT template 1 then GET; `show_caller_number: true` or `recording_enabled: true` 422 "not available yet"; PUT `start → end` unregisters and clears `voice_agent_id`; a ring node 422 "not available yet"; several broken rules give several `detail` items; stale version 409; 2 concurrent PUTs with the same version (`asyncio.gather` on 2 sessions) give one 200 and one 409; registration failure rolls back (flow unchanged) with 502; a paused agent saves and registers (pause is checked at call time); an agent of another workspace 404/422; DELETE unregisters; audit rows written.
- [ ] **Step 2: Run** `cd api && uv run --frozen pytest tests/test_call_flows_api.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(api): call flow routes`.

### Task 7: `voice_agent_id` readers move to the flow

**Files:**
- Modify: `api/hailhq/api/routes/numbers.py` (`route_number`, `release_org_number`), `api/hailhq/api/connected_numbers.py` (`remove_connected_number`), `api/hailhq/api/routes/agents.py` (`delete_agent`), `core/hailhq/core/sms_trial_pool.py` (`move`), `core/hailhq/core/schemas.py` (`PhoneNumberResponse.inbound_registered` description)
- Test: `api/tests/test_numbers_routing_flow.py`, existing `test_numbers*.py`, `test_agents_api.py`, sms trial pool tests

**Interfaces:**
- `route_number`: an agent id writes `agent_flow(agent_id)` with `replace_flow`; null calls `delete_flow`; both return 409 "This number has a call flow. Change it with the call flow settings." when the current flow exists and is not `is_plain_agent_flow`. Only a plain agent flow is ever replaced or deleted by this route. Registration through `refresh_registration`. Audit `number.route` unchanged.
- `release_org_number` and `remove_connected_number`: `delete_flow` before the release.
- `delete_agent`: after the FK sets `agent_id` null, `refresh_numbers(agent_id=…)` for the numbers whose flows used it (find them before the delete).
- `sms_trial_pool.move`: refuse a number with a call flow (`TrialPoolError`), and delete its flow when it moves.

- [ ] **Step 1: Write failing tests:** PATCH with only `sms_agent_id` leaves the flow untouched; PATCH with an agent creates template 1; PATCH null deletes it; PATCH on a `start → end` flow, or on a flow with a handover ring inserted directly, gives 409 and changes nothing; same agent twice is a no-op; release deletes the flow; deleting the agent of a flow unregisters the number; pool move refuses a number with a flow.
- [ ] **Step 2: Run** the new and existing test files. Expected: new FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `cd api && uv run --frozen pytest tests/test_numbers_routing_flow.py tests/test_agents_api.py -k "route or delete or flow" -v` and the full numbers tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(api): number routing writes call flows`.

### Task 8: Handover contacts need a phone check; re-check registration on phone changes

**Files:**
- Modify: `core/hailhq/core/handover.py` (`validate_handover`), `api/hailhq/api/routes/contacts.py` (patch, delete, member phone put and delete), `core/hailhq/core/dsar.py`, `core/hailhq/core/retention.py`, `api/hailhq/api/routes/phone_checks.py` (delete)
- Test: `api/tests/test_agents_api.py`, `api/tests/test_contacts_api.py`, `api/tests/test_call_flows_store.py`

**Interfaces:**
- `validate_handover`: when `HANDOVER_PHONE_CHECK_ENABLED` (constant in `core/hailhq/core/handover.py`, `False`), for each item not in `unchanged` whose person has a phone (not an extension only), `verified_phones` must contain it, else `HandoverInvalid("Confirm this phone with a code first.", index=i)`. Same message as the flow save check. Tests patch the constant to `True`; one test checks that with `False` a new contact with no check saves.
- Each phone or membership change point calls `refresh_numbers(..., contact_id=… | user_id=… | phone_e164=…)`. A member leaving the workspace has no hook in hail (the website owns membership): it is caught at call time, and the PR body says so.

- [ ] **Step 1: Write failing tests:** a new handover contact without a check 422 at its index; with a verified check 200; an existing contact without a check kept on PATCH 200; an extension-only contact 200; a contact phone change and a check stop unregister a number whose only ring target used it (flow inserted directly).
- [ ] **Step 2: Run** the test files. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(api): handover contacts need a confirmed phone`.

### Task 9: OpenAPI, CLI client, follow-up issue, local CI

**Files:**
- Modify: `openapi/openapi.yaml`, `cli/internal/client/client.gen.go`

- [ ] **Step 1: Regenerate** `openapi/openapi.yaml` from `app.openapi()` (`docs/public/contributing.md`), then `pnpm exec prettier --write openapi/openapi.yaml`, then `cd cli && make codegen`.
- [ ] **Step 2: Run CI locally** as `.github/workflows/ci.yml` does, with a Postgres reachable at `DATABASE_URL`: ruff, black, pytest for core, api, voicebot, mcp, sdk; `go build ./...` and `go test ./...` in `cli`; the openapi check of `.github/workflows/openapi-check.yml`. Expected: all pass. Record commands and results in the PR body.
- [ ] **Step 3: Open the GitHub issue** "Drop `phone_numbers.voice_agent_id`" listing every remaining reader (MCP `route_number`, CLI, the billing site, `email_agent.py` `answered_by`, `inbound_calls._answer_or_refuse`).
- [ ] **Step 4: Commit** `chore(openapi): call flows and phone checks`.
