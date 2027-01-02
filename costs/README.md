# Model Costs

Public, validated cost and capability data for AI model providers — LLMs, speech-to-text, text-to-speech, and telephony (phone-number prices and A2P 10DLC fees).

The JSON files in this directory are the source of truth. Each row is validated against a JSON Schema in [`schema/`](./schema/) on every pull request. Schema version is `2`.

## Canonical URLs

Programmatic consumers (agents, scripts, dashboards) should fetch directly:

- LLMs: <https://raw.githubusercontent.com/hail-hq/hail/main/costs/llm.json>
- STT: <https://raw.githubusercontent.com/hail-hq/hail/main/costs/stt.json>
- TTS: <https://raw.githubusercontent.com/hail-hq/hail/main/costs/tts.json>
- Phone numbers, one file per carrier: <https://raw.githubusercontent.com/hail-hq/hail/main/costs/twilio.json>, <https://raw.githubusercontent.com/hail-hq/hail/main/costs/telnyx.json>, <https://raw.githubusercontent.com/hail-hq/hail/main/costs/didww.json>
- SMS base rates: <https://raw.githubusercontent.com/hail-hq/hail/main/costs/sms.json>
- Call rates per minute: <https://raw.githubusercontent.com/hail-hq/hail/main/costs/voice.json>

Schemas are served at their `$id` URLs:

- <https://hail.so/costs/schema/llm.json>
- <https://hail.so/costs/schema/stt.json>
- <https://hail.so/costs/schema/tts.json>
- <https://hail.so/costs/schema/sms.json>
- <https://hail.so/costs/schema/numbers.json> (shared by the three number catalogs)
- <https://hail.so/costs/schema/voice.json>

**Note:** The interactive `web/` compare view and `costs.md` markdown export do not yet include telephony or SMS data (out of scope; a later PR).

## How AI agents should use this

Model files (llm/stt/tts) share a common envelope: `{ version, license, models[] }`. Every model row has `provider`, `model_id`, `display_name`, primary price fields (as decimal strings, e.g. `"5.0"`), `last_verified`, `last_changed_at`, `verification_method`, `verified_by`, and `source_url`. The number catalogs (`twilio.json`, `telnyx.json`, `didww.json`) instead carry `provider` and `numbers[]` (Twilio's also `a2p_10dlc[]`), since a phone number is not a model. Each number row has `verification_required`: the buyer must be verified (ID, address or regulatory bundle) before purchase. `in_stock` and `stock_checked_at` say whether the carrier had a number of that type for sale at the last weekly check. Refresh: `uv run python scripts/costs/sync_numbers.py --env-file .env`; the weekly workflow, secrets, merge rules and PR review steps are in [docs/operations/number-catalog-sync.md](../docs/operations/number-catalog-sync.md). See the JSON Schemas above for the exact shape per category.

`voice.json` holds carrier call rates in `rates[]`, one row per carrier rate, with `usd_per_minute`. An `outbound` row covers the numbers in `destination_prefixes`, for calls whose caller ID starts with one of `origination_prefixes` (`ALL`: any caller ID; `ROW`: caller IDs no other row of that destination lists; `LOCAL`: the caller ID's country, read from the number, equals the row's `country_code`). An outbound row can add a fixed `usd_per_call` fee. `exact_match: true` means the row applies only when the dialed number equals a listed prefix. To pick a row: take the longest matching destination prefix. Among those rows, the most specific caller ID wins: `LOCAL`, then a list with the longest matching caller prefix, then `ROW`, then `ALL`. If two rows still tie, the higher price wins. An `inbound` row prices calls to a number of that `number_type`. Refresh: `uv run python scripts/costs/sync_voice.py --env-file .env`; see [docs/operations/voice-rate-sync.md](../docs/operations/voice-rate-sync.md).

Number catalog `usd_per_month` is the base rental. Optional provider-level `capability_monthly_fees` are additional monthly costs for selected capabilities. Each entry applies once when any listed capability is selected; SMS and MMS can share one fee. Keep source and verification fields with the fee. `effective_from` is Hail's prospective start for existing calendar billing periods, not a claimed carrier price-change date. New purchases include the fee immediately. The sync preserves this separately sourced block and never folds it into base rental.

Canonical fetch pattern:

```bash
curl -s https://raw.githubusercontent.com/hail-hq/hail/main/costs/llm.json | jq '.models[] | select(.model_id == "claude-opus-4-7")'
```

Resolving an alias (e.g. a Bedrock model ID):

```bash
curl -s https://raw.githubusercontent.com/hail-hq/hail/main/costs/llm.json | jq '.models[] | select(.aliases // [] | index("anthropic.claude-opus-4-7"))'
```

Price history for a row (changelog):

```bash
git log -p costs/llm.json | grep -A 5 '"model_id": "claude-opus-4-7"'
```

## Currency and units

- Prices are in USD. A vendor that publishes no USD price uses the matching EUR fields instead: `_usd` becomes `_eur` (for example `price_per_minute_eur`), and `usd_per_segment` becomes `eur_per_segment`. A row uses one currency only, and prices are never converted.
- LLM prices are per 1M tokens (`*_per_mtok_usd`).
- STT prices are per minute of audio (`price_per_minute_usd`, or `price_per_minute_eur`).
- TTS prices are per 1M characters of input (`price_per_1m_chars_usd`).
- Prices are stored as decimal strings — `"0.0048"`, not `0.0048` — to avoid float roundtrip errors. Parse with `Decimal` (Python), `decimal.js` or `big.js` (JS), or any fixed-point library — do not use native `Number` or `parseFloat`.

## License

This dataset is licensed [CC-BY-4.0](./LICENSE) — reuse it freely with attribution. Source code in the rest of the repository is AGPLv3; this carve-out applies only to `costs/`.

## Citation

Cite the dataset when you reuse it. Pin to a tagged release if you depend on a stable shape; otherwise cite the commit SHA.

**Prose:**

```
Hail Costs Dataset, v0.2.0, https://hail.so/costs, accessed 2026-05-19.
```

**BibTeX:**

```bibtex
@misc{hail-costs,
  title  = {Hail Costs Dataset},
  author = {Hail HQ},
  year   = {2026},
  url    = {https://hail.so/costs},
  note   = {Version v0.2.0, accessed 2026-05-19},
  license = {CC-BY-4.0}
}
```

**Markdown:**

```markdown
Pricing data: [Hail Costs Dataset v0.2.0](https://hail.so/costs) (CC-BY-4.0).
```

**Per-row attribution** when you quote a specific price: include the row's `model_id` and `last_verified` date so readers can replay your lookup against the same dataset state.

```
Anthropic Claude Opus 4.7 input pricing per Hail Costs (claude-opus-4-7, last_verified 2026-05-17).
```

Release tags follow `costs-v0.X.Y`. The latest release is what `git tag --list 'costs-v*' --sort=-v:refname | head -1` returns; pin to the SHA on `main` if you need a state newer than the latest tag.

## How to contribute a cost update

1. Fork the repo or use GitHub's web editor.
2. Edit the relevant file in this directory (e.g. `llm.json`).
3. Update `last_verified` to today's date (ISO `YYYY-MM-DD`) — when you last _checked_ the price.
4. If the price actually changed, also update `last_changed_at` to today's date. Otherwise leave it alone.
   If the price is promotional, set `promo_ends_at` to its last day. When the promotion ends, record the list price and remove the field.
5. Set `verified_by` to your GitHub handle.
6. Set `verification_method` to `community-pr` for PR-driven updates (or `manual-confirmed` if you cross-checked the price against the vendor's pricing page yourself with a second source). Number catalogs (`twilio.json`, `telnyx.json`, `didww.json`): use `community-pr` for a price you saw. `manual-confirmed` pins the row: the weekly sync keeps its price and other fields, even when the carrier changes them, and refreshes only its `requirements` block (with `last_changed_at` when that block changes) ([docs](../docs/operations/number-catalog-sync.md)).
7. Update `source_url` if it has changed.
8. **Two-source rule**: any price change must include two independent links in the PR description (vendor pricing page + a secondary source — vendor announcement, third-party aggregator, doc page). If a second source is genuinely unavailable, set `confidence: medium` on the affected row and call it out in the PR.
9. Open a pull request. CI validates the schema and runs alias-uniqueness + `replaced_by_model_id` resolution checks.

## Weekly jobs, in order

Every Monday these jobs run in this order (UTC). Each one writes its own files, so two jobs never edit the same file.

| Time  | Workflow              | Writes                                         | Output                                      |
| ----- | --------------------- | ---------------------------------------------- | ------------------------------------------- |
| 05:00 | `costs-refresh`       | `llm.json`, `stt.json`, `tts.json`, `sms.json` | PR `costs/weekly-refresh`                   |
| 08:00 | `costs-sync-numbers`  | `twilio.json`, `telnyx.json`, `didww.json`     | PR `costs/numbers-sync`                     |
| 08:30 | `costs-sync-voice`    | `voice.json`                                   | PR `costs/voice-sync`                       |
| 09:00 | `costs-stale`         | nothing (reads `main`)                         | issue "Model costs: stale rows"             |
| 09:30 | `sip-allowlist-check` | nothing (reads `main`)                         | issue "SIP allow-list: carrier IPs changed" |
| 10:00 | `voices-sync-genders` | `core/hailhq/core/preset_voice_genders.json`   | PR `voices/genders-sync`                    |

Rules:

1. The stale check runs after the syncs. It reads `main` only, so a row refreshed in a sync PR that is not merged yet still shows as stale. Merge the Monday sync PRs, then rerun **Actions → costs-stale → Run workflow** if the issue lists rows those PRs fixed.
2. A new job gets its own time slot and its own files. Never let two jobs write the same file: their PRs would conflict.
3. `sip-allowlist-check` compares the carriers' published SIP signaling IPs with `infra/livekit/inbound-trunks.json` ([runbook](../docs/operations/inbound-trunk-lockdown.md#when-the-weekly-check-fails)). It is its own job: when it fails, the cost jobs still run.
4. Moving a job's time? Update this table and the `cron` comment in each workflow file in the same PR.

## Refresh cadence

A scheduled GitHub Action runs every Monday and opens an issue listing rows whose `last_verified` is more than 30 days old, and rows whose `promo_ends_at` has passed. Anyone can pick a row off that list, verify the price against the provider's published pricing page, and PR the update.

## Adding a new provider or model

Add a new object to the `models` array of the relevant data file. The schema rejects unknown fields, missing required fields, and prices below zero. Run validation locally before pushing:

```bash
pnpm costs:validate
```

## Adding a new category

If you need a category beyond LLM/STT/TTS (e.g. embedding models, image generation), open an issue first to agree on the shape — once a schema ships and consumers depend on it, breaking changes are expensive.

Recording provider costs: `recording.json`, validated by `schema/recording.schema.json`. Rates are normalized to two-sided call minutes. Build allowances are hard caps; a paid LiveKit plan is required for overages.
