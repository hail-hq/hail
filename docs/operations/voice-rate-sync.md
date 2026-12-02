# Call rate sync runbook

> **For developers and coding agents:** this page says what `costs/voice.json` holds, where each carrier's rates come from, how the weekly sync runs, and how to review its pull request.

## What this is

[`costs/voice.json`](../../costs/voice.json) lists what each carrier charges Hail per minute of call. Schema: [`costs/schema/voice.schema.json`](../../costs/schema/voice.schema.json). Public data, CC-BY-4.0.

Billing reads this file from `main`. The hail-website rater estimates each call from it when the call ends, then charges the carrier's real cost of each leg once it arrives ([call-leg-costs.md](call-leg-costs.md)). A leg with no real cost keeps its rate from this file.

- `outbound` row: a call Hail places through the carrier. It covers the numbers in `destination_prefixes`. It applies when the caller ID starts with one of `origination_prefixes`: `ALL` means any caller ID, `ROW` means caller IDs that no other row of that destination lists, `LOCAL` means the caller ID's country (read from the number) equals the row's `country_code`. A US caller ID calling a Dominican Republic number is not `LOCAL`, though both use +1. Example: Twilio charges less for a call to a Spanish mobile from an EEA caller ID (the "From Eea" row) than from any other caller ID.
- `usd_per_call` (optional, outbound only): a fixed fee per call, charged on top of `usd_per_minute`.
- `exact_match` (optional, outbound only, always `true`): the row applies only when the dialed number equals a listed prefix, not when it starts with one.
- `inbound` row: a call the carrier delivers to Hail, by the `number_type` of the number that was called.
- `line_type` (`landline`, `mobile`, `toll_free`, `special`, `other`) comes from the carrier's label. `other` is a named zone such as a city. The prefixes decide which row a number matches: take the longest matching destination prefix. Among those rows, the most specific caller ID wins (`LOCAL`, then the longest matching caller prefix in a list, then `ROW`, then `ALL`). If two rows still tie, the higher price wins. Example: Telnyx lists Israel (972) and 8 other caller countries in both "France - High Surcharged" ($0.25) and "France - Non Surcharged" ($0.0072); the $0.25 row wins.

Example: what Twilio charges to call a Spanish mobile, by caller ID.

```bash
jq '.rates[] | select(.provider=="twilio" and .country_code=="ES" and .line_type=="mobile") | {name, origination_prefixes, usd_per_minute}' costs/voice.json
```

## Where the rates come from

| Carrier | Source                                                                                                   | Synced                                 |
| ------- | -------------------------------------------------------------------------------------------------------- | -------------------------------------- |
| Twilio  | Elastic SIP Trunking rates from the Pricing API: `https://pricing.twilio.com/v2/Trunking/Countries/{CC}` | Yes                                    |
| Telnyx  | No rate API is known yet. The rate deck is a file in Mission Control, under the Outbound Voice Profile.  | No: added by hand (see below)          |
| DIDWW   | Public rate files: `https://www.didww.com/coverage-and-prices/sip-trunking-pricing/{CC}.json`             | No: added by hand (see below)          |

A carrier that is not synced keeps any rows it already has.

**Telnyx rows** come from the "Global Voice Conversational" rate file (CSV), added by hand when Telnyx publishes a new one. One row per description, caller ID group, price and per-call fee; `destination_prefixes` lists every prefix of that group. Rows use `verification_method: manual-confirmed`. As for Twilio, `last_changed_at` is the day Hail saw the price (2026-12-02 for the current file, which takes effect 2026-11-30). `source_url` is Telnyx's public SIP pricing page; the per-prefix prices are only in the Mission Control file. In the file, an empty caller ID is `ALL`, `local` is `LOCAL`, and a list is kept as digit prefixes. A prefix with an `X` (Canada N11, `1XXX311`, $0.75/min) is skipped, because the schema holds digits only. Known gap: calls to those short codes match a general Canada row ($0.005 to $0.121/min) and cost less than Telnyx charges. Billing settles from the real leg cost, so the gap stays only on a leg with no real cost. A row with `Exact Match` gets `exact_match: true`. One label can have two prices, so `row_key` in `sync_voice.py` also holds the exact-match flag and the lowest destination prefix.

**DIDWW rows** come from DIDWW's public rate files, one JSON file per country, listed in `https://www.didww.com/coverage-and-prices/sip-trunking-pricing/index.json`. Each prefix has up to three prices: `int-rate` (any caller ID, `ALL`), `local-rate` (a caller ID from the destination country, `LOCAL`) and `eea-rate` (a caller ID from a European Economic Area country: the 30 EEA country codes, the same list as Telnyx's "From EEA" rows). One row per country, network label, caller ID group and price; `name` is DIDWW's network label (for example "AE Fixed"). `line_type`: Freephone is `toll_free`, Mobile is `mobile`, service, premium, paging and satellite labels are `special`, Fixed and named regions are `landline`, and the rest is `other`. A price of 0 is skipped: in these files it often means the route is not offered. Rows use `verification_method: manual-confirmed`, and `source_url` is the country's public file. Use only these public files for DIDWW rows. Known gaps: some routes bill the first 90 seconds, then per minute, and the schema has no field for it. A `LOCAL` row assumes DIDWW local termination is on for the account; without it, DIDWW charges the `ALL` rate. Billing settles DIDWW outbound legs from the real cost ([call-leg-costs.md](call-leg-costs.md)).

## Build order

This file is step 1 of per-destination call pricing. The steps after it ship in a fixed order: see "Order of work" in [CLAUDE.md](../../CLAUDE.md#order-of-work).

## Weekly refresh

[`.github/workflows/costs-sync-voice.yml`](../../.github/workflows/costs-sync-voice.yml) runs every Monday 08:30 UTC, after the number sync and before the stale check ([order of the Monday jobs](../../costs/README.md#weekly-jobs-in-order)) (and on **Actions → costs-sync-voice → Run workflow**). It runs the sync, validates the file against the schema, and opens a pull request on branch `costs/voice-sync` labelled `costs-sync`. The PR body is the sync summary. No change, no PR.

It uses the `TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN` repository secrets, the same ones as the number sync ([number-catalog-sync.md](number-catalog-sync.md)). The "Allow GitHub Actions to create and approve pull requests" setting described there applies here too.

Run it by hand:

```bash
uv run python scripts/costs/sync_voice.py --env-file .env
```

Rules the sync follows:

- A synced carrier's rows are replaced by what the carrier returns. A row with the same price and prefixes keeps its `last_changed_at`.
- A fetch with fewer than 80% of the countries the file already holds for that carrier is refused. The file is left unchanged and the summary says why.
- The other carriers' rows are not touched.

## Reviewing the PR

1. Read "Carriers not synced" first. Telnyx and DIDWW are always there until their rates are synced.
2. Check the price changes. A large jump on a destination Hail calls often (US, Canada, the EU) is worth a look on the carrier's pricing page, linked in each row's `source_url`.
3. Merge. Nothing deploys, but billing reads the new rates within minutes: they set the estimate of the next calls, and the price of any leg with no real cost.
