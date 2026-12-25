# First number call test

Place one real call to a customer's number and check that it was answered.
A number can be sold and routed to an agent and still refuse every call:
for example, a carrier account with no inbound call capacity.

## When to run it

- The first number Hail sells for a new carrier, a new country, or a new
  number type (local, mobile, national, toll-free).
- After any change to inbound routing for a carrier: the carrier's SIP or
  trunk settings, its call capacity, the LiveKit inbound trunk, or the code
  in [`inbound_routing.py`](../../core/hailhq/core/inbound_routing.py).

## Before

- The number has a live voice agent and is registered for inbound calls.
  `registered` and `agent_ready` must be `t`. Note the `organization_id`
  for the queries below. If either is `f`, see
  [Routing a number by hand](didww-by-request.md#routing-a-number-by-hand).
  No row: the number is not active in any workspace (still pending,
  released, or a typo). Do not call: Hail would drop the call.

  ```bash
  psql "$DATABASE_URL" <<'SQL'
  \set e164 '+<customer number>'
  SELECT n.organization_id, n.inbound_registered_at IS NOT NULL AS registered,
         COALESCE(a.status = 'live' AND a.voice_enabled, false) AS agent_ready
  FROM phone_numbers n LEFT JOIN agents a ON a.id = n.voice_agent_id
  WHERE n.e164 = :'e164' AND n.provisioning_state = 'active'
    AND NOT n.is_pool;
  SQL
  ```

- The call reaches the customer's agent and shows in their call log. Get
  the customer's OK before you call: the call needs
  `recipient_consent: true`.
- Your own workspace pays for the outbound call. It needs credit.

## Run

Place the call from your own workspace: with an AI client connected to Hail,
or with `POST /v1/calls`. When it ends, read `GET /v1/calls/{id}`. The call
was answered when `answered_at` is set or the status is `completed`.
Otherwise it was not, and `end_reason` says why.

## Read the result

Your outbound call only shows what your side saw. A carrier announcement or
voicemail also picks up. Check the customer's side too: it is the row you
delete afterwards. Pick the row whose `from_e164` is the `from_e164` of your
outbound call and whose time matches the test, so you never pick a real
caller's call. Some carriers change the caller ID's format (for example
`+0044…` instead of `+44…`).

```bash
psql "$DATABASE_URL" <<'SQL'
\set org '<org id>'
\set e164 '+<customer number>'
SELECT id, from_e164, requested_at, status, end_reason, answered_at
FROM calls
WHERE organization_id = :'org' AND direction = 'inbound' AND to_e164 = :'e164'
  AND requested_at > now() - interval '1 day'
ORDER BY requested_at DESC;
SQL
```

- An inbound row that was answered: the number works.
- An inbound row that Hail refused (`status` `failed`). The `end_reason`
  says why ([`inbound_calls.py`](../../core/hailhq/core/inbound_calls.py)):
  - `no_agent`: no live voice agent on the number.
  - `insufficient_funds`: the workspace has no credit.
  - `user_rejected`: voice is suspended for the workspace.
  - `carrier_route_failed`: the call came in on another carrier's LiveKit
    trunk, or the number has no voice capability.
- No inbound row for the test: the carrier or the LiveKit inbound trunk
  refused the call, or Hail dropped it because the number is not an active
  number of a workspace. Check the carrier panel (call capacity, where the
  number points) and the Before query above. Also check the voicebot logs
  for `could not open the call`, `unknown/pool number` and
  `no SIP participant`.

## After

Remove the test call from the customer's workspace:
[call-record-deletion.md](call-record-deletion.md), with the inbound call
`id` from the query above. Your own outbound call stays in your workspace;
delete it the same way if you want.
