# Investigate a failed number purchase

Read the order's state and safe carrier references. Replace the UUID with the
affected Hail number ID:

```sql
BEGIN READ ONLY;
SELECT id, organization_id, provisioning_state,
       provisioning_metadata->>'failure_code' AS failure_code,
       provisioning_metadata->>'failure_reason' AS failure_reason,
       provisioning_metadata->'carrier_error' AS carrier_error
FROM phone_numbers
WHERE id = '00000000-0000-0000-0000-000000000000';
ROLLBACK;
```

- `carrier_error` retains the HTTP status, numeric error codes, and a UUID
  request ID when Telnyx supplies them. Raw carrier text is not retained.
- `carrier_account_restricted` means Telnyx rejected the order with code
  `20003` (account/API-key permission). It is an operator issue, not a request
  for the customer's number-verification paperwork.
- Check the account in [Telnyx Mission Control](https://portal.telnyx.com/).
  The owner can follow [Telnyx's account-verification guide](https://support.telnyx.com/en/articles/1130595-account-verification).
  Give carrier support the error code and request ID to identify the exact
  restriction. Do not assume changing an email address alone will resolve it.
- A failed order returns its credit hold once. A timeout, HTTP 408/409, or
  server error can leave an unknown outcome: keep the order pending for
  reconciliation. Never submit another order before resolving that outcome.
- A live, ready quote confirms inventory and number-level readiness. It does
  not guarantee the carrier account has permission to buy.
- An order still pending at its deadline fails with "the carrier did not
  confirm the order in time" and is refunded. The deadline is the carrier's
  `pending_timeout`, or 3 business days for an offer with
  `activation: "business_days"` (a Telnyx toll-free number that is not
  quickship). Before the refund Hail cancels the order at the carrier
  (`cancel_order`), so the carrier never switches the number on later. When
  the cancel fails, Hail asks once more: an order that finished just then is
  activated, not refunded. Neither working logs "Flagged for operator
  review": release the number at the carrier by hand if it turns up there.

The implementation is in [number_orders.py](../../api/hailhq/api/number_orders.py).
Telnyx's [number adapter](../../core/hailhq/core/providers/voice/telnyx.py)
separates the US/Canadian destination code from subscriber digits during
search and checks every returned number against the requested prefix.

## Read number-search outcomes

Inspect the trace for the quote request before counting a carrier HTTP 400 as
an incident. The [number adapter](../../core/hailhq/core/providers/voice/telnyx.py)
emits an INFO log for these handled responses:

- `number_search_outcome: no_coverage`: Telnyx code `10015` with its explicit
  no-coverage message. This applies to the requested filters at that time.
  It does not prove Hail permanently lacks that country or number type.
- `number_search_outcome: no_inventory`: code `10031` with its explicit
  no-numbers message. The requested filters found no stock.
- `number_search_outcome: mixed`: both codes in one response. Do not read it as
  a coverage gap. Check the `carrier_error_codes` field.

The log includes country, number type, requested capabilities and fixed error
codes. It excludes phone numbers, place filters and raw carrier responses.
The HTTP span keeps its original status. A normal empty HTTP 200 needs no
additional log.

Other carrier errors keep the discovery warning. The quote response sets
`incomplete: true` and retains valid offers from other carriers. An empty
result alone does not mean a carrier failed. These outcomes do not change
search filters, prices, or country coverage in the catalog.

## Release at account close

When hail-website deletes an account, the org gets an `org_closures` row.
[`close_org_carrier_items`](../../api/hailhq/api/org_close.py) releases each
of its numbers through `release_org_number`, the same code as
`DELETE /numbers/{id}`. It runs after `POST /internal/org-closures`
answers, and on every verification worker pass.

- A pending order is released on a later pass, once the order reconciler
  has the carrier's answer. SMS setup is skipped for a closed org's number.
- An outage, a timeout, a 401, 408, 425 or 429 is retried on every pass,
  with no limit.
- A 403 or 409 is retried for 7 days from the first one
  (`provisioning_metadata.close_failing_since`; a release that works, or a
  failure of another kind, clears it), then stored as a refusal.
- Any other 4xx, or a carrier Hail cannot release through the API, is
  stored as a refusal at once.
- A refusal is `provisioning_metadata.release_refused` (`status`, `at`).
  That number is not tried again: release it at the carrier by hand. The
  registration that covers it is not cancelled either (`close_refused`
  with its `number_id`, see
  [carrier-verification.md](carrier-verification.md#cancel-rules)).
- No ledger row and no audit row is written. DIDWW ends a number at the end
  of its billing cycle and does not refund.

```sql
BEGIN READ ONLY;
SELECT id, organization_id, provisioning_state,
       provisioning_metadata->'release_refused' AS release_refused
FROM phone_numbers
WHERE organization_id IN (SELECT organization_id FROM org_closures)
  AND provisioning_state <> 'released';
ROLLBACK;
```

## Number emails

hail.so sends two emails about a purchase. The API asks for each one with a
signed POST (`hailhq.core.internal_webhook`); hail.so reads the row and emails
the workspace owners.

- **Number ready.** `finish_order` asks after the commit that makes a number
  `active` (`/api/internal/numbers/ready`). Instant and delayed orders both go
  through it.
- **Top-up reminder.** A Buy click that gets a 402 stamps
  `number_offers.short_of_funds_at` (first click only). The order reconciler
  loop (`remind_short_of_funds`, every minute) picks a quote one hour later,
  if the workspace bought no number since and got no reminder in 7 days. It
  stamps `reminded_at`, commits, then asks hail.so
  (`/api/internal/numbers/top-up-reminder`) with the credits still missing (0
  when the balance covers it now). A failed ask is not retried: at most one
  email per reminder.

Check what was reminded:

```sql
SELECT id, organization_id, short_of_funds_at, reminded_at
  FROM number_offers
 WHERE short_of_funds_at IS NOT NULL OR reminded_at IS NOT NULL
 ORDER BY coalesce(reminded_at, short_of_funds_at) DESC
 LIMIT 20;
```
