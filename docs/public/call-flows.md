# Call flows

Forward calls from your Hail number to your own phone. Ring it right away, or let your AI agent answer first and hand the caller to you.

A call flow is a number's steps and arrows: `start`, then an `agent`, a
`ring` (your phone), or both. Read the number's flow first:

```bash
curl "$HAIL_API_URL/v1/numbers/$NUMBER_ID/call-flow" \
  -H "Authorization: Bearer $HAIL_API_KEY"
# → {"version": 1, "nodes": [...], "edges": [...], ...}
# A 404 means the number has no flow yet.
```

A number that already answers with an agent has a flow. Send its `version`
with your next save.

## 1. Check the phone

Hail rings a phone only after it is confirmed with a code. Use the API or
the CLI (`hail phone-checks start`, then `hail phone-checks confirm`). Send
the code by text (`sms`) or by a short call that reads it out (`call`):

```bash
curl -X POST "$HAIL_API_URL/v1/phone-checks" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"phone_e164": "+12025550142", "method": "sms"}'
# → {"id": "7c9e...", "status": "pending", ...}

curl -X POST "$HAIL_API_URL/v1/phone-checks/$CHECK_ID/confirm" \
  -H "Authorization: Bearer $HAIL_API_KEY" -H 'Content-Type: application/json' \
  -d '{"code": "123456"}'
# → {"id": "7c9e...", "status": "verified", ...}
```

After a code by `call`, read the check with `GET /v1/phone-checks/$CHECK_ID`:
`last_call` goes from `ringing` to `answered`, `not_answered` or `failed`, and
`methods` lists how to offer a new code.

Then save the person as a contact with the same phone, and use the contact's
`id` in the flow. A team member works too: `member:<user id>` with the phone
on their profile. The check belongs to the phone, so you can add the contact
before or after it. A contact whose phone changes needs a new check: until
then Hail skips them and keeps the rest of the flow.

```bash
curl -X POST "$HAIL_API_URL/v1/contacts" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"name": "Sam Lee", "phone_e164": "+12025550142"}'
# → {"id": "3f2a...", ...}
```

## 2. Pick a starting flow

`PUT` replaces the whole flow. Each example sets `version` to 1: use the
version your `GET` returned, or leave it out when the number has no flow.

**AI agent answers.** Your AI agent takes every call.

```bash
curl -X PUT "$HAIL_API_URL/v1/numbers/$NUMBER_ID/call-flow" \
  -H "Authorization: Bearer $HAIL_API_KEY" -H 'Content-Type: application/json' -d '{
    "version": 1,
    "nodes": [
      {"key": "start", "kind": "start"},
      {"key": "agent", "kind": "agent", "agent_id": "'"$AGENT_ID"'"}
    ],
    "edges": [{"from_key": "start", "to_key": "agent", "kind": "next"}]
  }'
```

**Ring my phone.** Your phone rings for `ring_seconds`. If nobody takes the
call, it ends.

```bash
curl -X PUT "$HAIL_API_URL/v1/numbers/$NUMBER_ID/call-flow" \
  -H "Authorization: Bearer $HAIL_API_KEY" -H 'Content-Type: application/json' -d '{
    "version": 1,
    "nodes": [
      {"key": "start", "kind": "start"},
      {"key": "ring", "kind": "ring", "targets": ["'"$CONTACT_ID"'"], "ring_seconds": 25},
      {"key": "end", "kind": "end"}
    ],
    "edges": [
      {"from_key": "start", "to_key": "ring", "kind": "next"},
      {"from_key": "ring", "to_key": "end", "kind": "no_answer"}
    ]
  }'
```

A ring step that forwards the call can also have a `failed` arrow (the phone
is busy, or the call could not go through). A missing arrow hangs up.

**AI first, then my phone.** Your AI agent answers. When the caller asks for
you, it hands the call over to your phone. If you do not take it, the caller
is back with your AI agent.

```bash
curl -X PUT "$HAIL_API_URL/v1/numbers/$NUMBER_ID/call-flow" \
  -H "Authorization: Bearer $HAIL_API_KEY" -H 'Content-Type: application/json' -d '{
    "version": 1,
    "nodes": [
      {"key": "start", "kind": "start"},
      {"key": "agent", "kind": "agent", "agent_id": "'"$AGENT_ID"'"},
      {"key": "ring", "kind": "ring", "targets": ["'"$CONTACT_ID"'"], "ring_seconds": 25}
    ],
    "edges": [
      {"from_key": "start", "to_key": "agent", "kind": "next"},
      {"from_key": "agent", "to_key": "ring", "kind": "handover"}
    ]
  }'
```

The people in this ring step are the ones your AI agent hands calls to on
this number, in place of the agent's own
[handover contacts](agents.md#hand-over-to-a-person). List several, and the
agent calls the one the caller asks for. An agent step with no `handover`
arrow uses the agent's own handover contacts.

**My phone, then AI.** Your phone rings first. If you do not take the call,
or your phone is busy, your AI agent answers it.

```bash
curl -X PUT "$HAIL_API_URL/v1/numbers/$NUMBER_ID/call-flow" \
  -H "Authorization: Bearer $HAIL_API_KEY" -H 'Content-Type: application/json' -d '{
    "version": 1,
    "nodes": [
      {"key": "start", "kind": "start"},
      {"key": "ring", "kind": "ring", "targets": ["'"$CONTACT_ID"'"], "ring_seconds": 25},
      {"key": "agent", "kind": "agent", "agent_id": "'"$AGENT_ID"'"}
    ],
    "edges": [
      {"from_key": "start", "to_key": "ring", "kind": "next"},
      {"from_key": "ring", "to_key": "agent", "kind": "no_answer"},
      {"from_key": "ring", "to_key": "agent", "kind": "failed"}
    ]
  }'
```

## 3. Flow settings

Set these next to `nodes` and `edges`. Each applies to the whole flow.

- `show_caller_number` (on by default): on a ring step that forwards the
  call, the phone that rings shows the caller's number where your number's
  carrier passes it on. Otherwise it shows your Hail number.
- `recording_enabled` (off by default): record the whole call, also the
  parts where no agent is on. The caller and each person who picks up hear
  "This call is recorded." first.
- `language` (default `en`): the language of the lines the flow speaks
  itself, such as the recording notice and the press 1 prompt below. Any of
  the [supported languages](languages.md). Once your AI agent is on the
  call, it speaks the agent's language.

## 4. Versions and errors

Each save adds 1 to `version`. A save with an old version gets a 409:
someone changed the flow since you read it. Read it again and send the new
version. `GET` returns a body you can send back as is.

A 422 lists every broken rule at once. `loc` names the step by its `key`,
then the field when the rule is about one field of that step:

```json
{
  "detail": [
    {
      "loc": ["body", "nodes", "ring", "ring_seconds"],
      "msg": "A ring step needs a ring time. Set one.",
      "type": "value_error"
    }
  ]
}
```

A rule about the step as a whole (its arrows, or no way in) stops at the
step's key. A rule about the whole flow has `loc` `["body"]`. Fix each step
and field the errors name, then save again.

An `agent` step takes any agent in the workspace: a save turns calls on for
one that had them off. A paused agent stays paused. Its step has
`agent_paused: true`, and it answers once its `status` is `live`.

A person whose phone is not confirmed does not stop a save, and neither does
a phone that changes later. Hail skips only that person and keeps the rest of
the flow. The ring step lists them in `skipped_targets`, and Hail rings them
once their phone is confirmed. A ring step with nobody Hail can ring has
`needs_targets: true`: add a person, or confirm a phone. The caller then
follows the step's `failed` arrow, or `no_answer` when it has no `failed`
arrow.

`PATCH /v1/numbers/{id}` with `voice_agent_id` still sets a flow where one
agent answers, and `null` deletes that flow. On a number with any other
flow, a `voice_agent_id` equal to the flow's first agent (`null` for a flow
that rings your phone first) keeps the flow, and any other value returns
409: change that flow here.

## 5. A number Hail buys for you later

Some numbers need documents before you can buy them. Save the flow with the
purchase, and it works from the moment Hail buys the number: send the same
JSON as `call_flow` in `POST /v1/numbers/pending-purchases`, next to the
`quote_id`. Add `connect_agent_id` for the agent that answers the number's
texts.

```bash
curl -X POST "$HAIL_API_URL/v1/numbers/pending-purchases" \
  -H "Authorization: Bearer $HAIL_API_KEY" -H 'Content-Type: application/json' -d '{
    "quote_id": "'"$QUOTE_ID"'",
    "subject_type": "business",
    "connect_agent_id": "'"$AGENT_ID"'",
    "call_flow": {
      "nodes": [
        {"key": "start", "kind": "start"},
        {"key": "ring", "kind": "ring", "targets": ["'"$CONTACT_ID"'"], "ring_seconds": 25},
        {"key": "agent", "kind": "agent", "agent_id": "'"$AGENT_ID"'"}
      ],
      "edges": [
        {"from_key": "start", "to_key": "ring", "kind": "next"},
        {"from_key": "ring", "to_key": "agent", "kind": "no_answer"},
        {"from_key": "ring", "to_key": "agent", "kind": "failed"}
      ]
    }
  }'
```

While the purchase waits, `PATCH /v1/numbers/pending-purchases/{id}` changes
the flow or the agent, and `null` removes one. An agent you delete or a person
who leaves the workspace drops out of the saved flow, and the rest of it
stays. Once Hail bought the number, change its flow as above.

## 6. What the person who picks up hears

The caller hears ringing. The person who picks up hears "Call from", the
caller's number, then "Press 1 to take it." It plays in the flow's `language`, or in
your AI agent's language when the agent hands the call over. Pressing 1
connects them to the caller. With no key press the call counts as not
answered, so a voicemail box never takes it: a forward ring follows its
`no_answer` arrow, and a handover ring sends the caller back to your AI
agent.

While the phone rings, the person also gets a text and an email with the
caller's number, as for an [agent handover](agents.md#hand-over-to-a-person).

## 7. Reference

- API: `GET`, `PUT` and `DELETE /v1/numbers/{number_id}/call-flow`,
  `POST /v1/phone-checks`, `POST /v1/phone-checks/{check_id}/confirm`,
  `GET /v1/phone-checks`, `GET /v1/phone-checks/{check_id}` and `DELETE /v1/phone-checks/{check_id}`. Schemas
  `FlowIn`, `FlowOut` and `PhoneCheckCreate` in the
  [OpenAPI spec](../../openapi/openapi.yaml) and the
  [API reference](https://hail.so/docs/api).
- [MCP](mcp.md): `get_call_flow`, `set_call_flow` and `delete_call_flow`, and
  `call_flow` in `create_pending_purchase` and `update_pending_purchase`.
  Check phones through the API or the CLI.
- [CLI](cli.md): `hail numbers flow get|set|delete`,
  `hail numbers pending create|update --flow-file` and
  `hail phone-checks start|get|confirm|list|stop`.
