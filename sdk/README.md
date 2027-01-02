# hail-sdk

Python SDK for [Hail](https://hail.so) — give your AI agent a voice, a real phone number, and an inbox.

## Install

```bash
pip install hail-sdk
```

Requires Python 3.11+.

## Quickstart

```python
import asyncio
from hail import Client

async def main():
    async with Client(api_key="sk-...") as client:
        # Place an outbound call.
        call = await client.calls.create(
            to="+15551234567",
            system_prompt="You are calling to confirm a reschedule.",
        )
        print("queued", call.id)

        async for event in client.events.tail(id=f"call:{call.id}"):
            print(event.kind, event.payload)

        # Send an outbound email.
        email = await client.emails.create(
            to=["alice@example.com"],
            subject="Welcome",
            body_text="Thanks for signing up.",
        )
        print(email.status, email.from_address)

asyncio.run(main())
```

`api_key` defaults to `$HAIL_API_KEY`; `base_url` defaults to `$HAIL_API_URL`
(falling back to `https://api.hail.so`).

## API surface

### Calls

- `client.calls.create(*, to, system_prompt=None, llm=None, from_=None, first_message=None, metadata=None, idempotency_key=None)` — originate an outbound call. Pass either `system_prompt` (mode A) or a full `llm` block (mode B). `idempotency_key` defaults to a fresh UUIDv4.
- `client.calls.get(call_id)` — fetch a single call.
- `client.calls.list(*, cursor=None, limit=50, status=None, to=None)` — cursor-paginated org list.
- `client.call_settings.get()` / `client.call_settings.update(**fields)`: the workspace call settings (`follow_caller_language`, `recording_enabled`, `recording_retention_days`, `transcript_enabled`, `transcript_retention_days`, `max_duration_seconds`, `ai_disclosure_line`). `update` sends only the fields you pass; `None` returns `max_duration_seconds` or `ai_disclosure_line` to the default, and `None` for `recording_retention_days` or `transcript_retention_days` keeps them while the account is open.

### Emails

- `client.emails.create(*, to, subject, body_text=None, body_html=None, from_=None, cc=None, bcc=None, reply_to=None, metadata=None, idempotency_key=None)`: send an outbound email. At least one of `body_text` / `body_html` is required. `from_` is optional while the org has one verified sender; with several the server returns 422 and you must name one (read `default_from` from `client.email_domains.list()`). With none it auto-mints a hail-mail address (operator-configured). `idempotency_key` defaults to a fresh UUIDv4.
- `client.emails.get(email_id)` — fetch a single email.
- `client.emails.list(*, cursor=None, limit=50, status=None)` — cursor-paginated org list.

### Numbers bought on approval

- `client.numbers.create_pending_purchase(*, quote_id, subject_type, expected_total_cents=None, connect_agent_id=None, call_flow=None)`: for an offer that needs documents first. Hail buys the number once a verification of `subject_type` (`"person"` or `"business"`) is approved, or the closest one of the same type at the quoted price or less. With no documents sent for this number, an approval you already have buys it after 24 hours. `connect_agent_id` is the agent that answers its calls and texts from then on. `call_flow` is what happens when someone calls it, such as ringing a phone first (a dict with the fields of `set_call_flow`): the agent then answers the texts only.
- `client.numbers.update_pending_purchase(purchase_id, *, connect_agent_id=..., call_flow=...)`: change either while the purchase waits. `None` removes one, and an argument you leave out keeps what is saved.
- `client.numbers.list_pending_purchases()`: each purchase's `state` (`waiting`, `bought` or `stopped`), waiting ones first.
- `client.numbers.cancel_pending_purchase(purchase_id)`: stop one, so Hail does not buy the number.

### Call flows and phone checks

- `client.numbers.get_call_flow(number_id)`: the number's call flow (steps, arrows, settings, `version`).
- `client.numbers.set_call_flow(number_id, *, nodes, edges, version=None, layout=None, show_caller_number=True, recording_enabled=False, language="en")`: replace the whole flow. Pass `version` as you last read it; leave it out for the first flow. A setting left out goes back to its default, so an edit of a read flow passes its `layout`, `show_caller_number`, `recording_enabled` and `language` back too. A stale `version` raises `HailVersionConflict` (409). Broken rules raise `HailValidationError` (422), with every error in `detail`.
- `client.numbers.delete_call_flow(number_id)`: remove the flow.
- `client.phone_checks.start(*, phone_e164, method, language="en")`: send a 6-digit code by `"sms"` or `"call"`. A ring step only calls a phone that passed a check.
- `client.phone_checks.confirm(check_id, *, code)`, `.list(*, cursor=None, limit=None)`, `.stop(check_id)`.

```python
await client.numbers.set_call_flow(
    number_id,
    nodes=[
        {"key": "start", "kind": "start"},
        {"key": "agent", "kind": "agent", "agent_id": agent_id},
    ],
    edges=[{"from_key": "start", "to_key": "agent", "kind": "next"}],
)
```

### Identity

- `client.whoami()` — who the API key belongs to: `auth_kind`, `organization_id`, `user_id`, `email`, `name`. The user fields are `None` for a shared operator key. Use `email` as `reply_to` so replies reach the person, not the sending domain.

### Events

- `client.events.list(*, id=None, kind=None, cursor=None, limit=100)` — one-shot fetch of `GET /events`. `id` is a typed `<type>:<uuid>` string (v1 only supports `call:`).
- `client.events.tail(*, id=None, kind=None, interval_seconds=0.5, follow=True)` — async-iterator tail; auto-exits on terminal call status when narrowed to `id=call:<uuid>`.

## Errors

All SDK errors derive from `hail.HailError`. HTTP-status-coded errors carry `.status_code`, `.detail`, and `.response_text`:

- `HailAuthError` (401)
- `HailNotFoundError` (404)
- `HailConflictError` (409): the request conflicts with the current state, for example a paused agent. `detail` says why. Two subclasses:
  - `HailIdempotencyConflict`: the `Idempotency-Key` was reused with a different body, or its first request is still running.
  - `HailVersionConflict`: a call flow save sent a stale `version`.
- `HailValidationError` (422)
- `HailServerError` (5xx, after retry budget)
- `HailClientError` (other 4xx)
- `HailMalformedResourceId` — local validation of `<type>:<uuid>` strings
- `HailConfigError` — no API key supplied or discoverable

## Retries

GET/HEAD/PUT/DELETE — and any POST/PATCH carrying an `Idempotency-Key` — are retried up to 3 times on 5xx with exponential backoff (0.5s, 1.0s, 2.0s) plus jitter, honoring `Retry-After` when present. Mutating verbs without an idempotency key fail fast on 5xx so a duplicate side effect can't be silently introduced.

## License

[AGPL-3.0-or-later](https://github.com/hail-hq/hail/blob/main/LICENSE).
