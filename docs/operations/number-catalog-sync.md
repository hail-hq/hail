# Number catalog sync runbook

> **For developers and coding agents:** this page is self-contained. It says what the three carrier catalogs are, who reads them, how they are refreshed every week, which secrets that needs, how to run it by hand, and how to review the pull request it opens.

## What this is

One JSON file per carrier, each row one (country, number type): monthly price, what the number can do (calls, texts, MMS), whether the buyer must be verified first, and whether the carrier still sells it.

- [`costs/twilio.json`](../../costs/twilio.json), [`costs/telnyx.json`](../../costs/telnyx.json), [`costs/didww.json`](../../costs/didww.json). Schema: [`costs/schema/numbers.schema.json`](../../costs/schema/numbers.schema.json).
- Public data, CC-BY-4.0. Canonical URL: `https://raw.githubusercontent.com/hail-hq/hail/main/costs/<carrier>.json`.

Who reads them:

| Reader            | How                                                                                                                                                                                                                                                                                                                                   | Notes                                                                                                                                                                                                                 |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| API purchase gate | [`core/hailhq/core/telephony_catalog.py`](../../core/hailhq/core/telephony_catalog.py) reads `costs/<provider>.json` from disk. `provider="auto"` tries Twilio, then Telnyx, then DIDWW (calls only: DIDWW rows never count for SMS) (`PROVIDERS` in [`core/hailhq/core/number_offers.py`](../../core/hailhq/core/number_offers.py)). | `POST /numbers/quotes` and `POST /numbers` answer 422 `we don't offer a <type> number in <CC> yet` for a pair the carrier's file does not list. A DIDWW purchase is checked against `didww.json`, like the other two. |
| hail-website      | Fetches `costs/twilio.json` by URL: the monthly-fee rater bills held numbers from it, the console picker and marketing "from $X" price read it.                                                                                                                                                                                       | Rows with `available: false` are hidden from the picker and the minimum, but still price held numbers.                                                                                                                |
| `/costs` page     | Renders all three files.                                                                                                                                                                                                                                                                                                              |                                                                                                                                                                                                                       |

`HAIL_TELEPHONY_CATALOG_DIR` points the API at the directory holding the files. Default: the repo's `costs/`. The Docker image sets `/app/costs` ([`api/Dockerfile`](../../api/Dockerfile)). Only override it for tests.

## Weekly refresh

[`.github/workflows/costs-sync-numbers.yml`](../../.github/workflows/costs-sync-numbers.yml) runs every Monday 08:00 UTC (and on **Actions → costs-sync-numbers → Run workflow**). It runs the sync for all three carriers, validates the files against the schema, and opens a pull request on branch `costs/numbers-sync` labelled `costs-sync`. The PR body is the sync summary. No change → no PR.

It needs four repository secrets on `hail-hq/hail` (**Settings → Secrets and variables → Actions**). Set on 2026-09-26. A missing secret skips that carrier with a line in the summary, not an error. It also needs "Allow GitHub Actions to create and approve pull requests" ticked in two places, organization first: <https://github.com/organizations/hail-hq/settings/actions> → Workflow permissions, then the repository's **Settings → Actions → General → Workflow permissions**. The setting only lets a workflow open a pull request; nothing in this repo approves or merges one. Without it the sync step succeeds, the branch is pushed, and "Open PR on change" fails with `GitHub Actions is not permitted to create or approve pull requests`; open the PR by hand with `gh pr create --repo hail-hq/hail --base main --head costs/numbers-sync --title "chore(costs): number catalog sync"`.

The PR requests review from `r13i`. That review request is what triggers GitHub's email; a bot's new PR alone notifies nobody. CI checks do not run on a bot-opened PR, so the workflow validates the files itself before it opens one.

| Secret                                    | Carrier | Where the value comes from                                                                            |
| ----------------------------------------- | ------- | ----------------------------------------------------------------------------------------------------- |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | Twilio  | Twilio Console → Account Info. Same values as the API's `.env`.                                       |
| `TELNYX_API_KEY`                          | Telnyx  | Telnyx Mission Control → API Keys. Same value as the API's `.env`.                                    |
| `DIDWW_API_KEY`                           | DIDWW   | my.didww.com → API → DIDWW API 3. Same value as the API's `.env`: the API buys DIDWW numbers with it. |

To set or rotate one from a local `.env`:

```bash
grep -E '^DIDWW_API_KEY=' .env | cut -d= -f2- | gh secret set DIDWW_API_KEY --repo hail-hq/hail
gh secret list --repo hail-hq/hail
gh workflow run costs-sync-numbers.yml --repo hail-hq/hail   # prove it works
```

Related workflows: [`costs-validate.yml`](../../.github/workflows/costs-validate.yml) checks every `costs/*.json` against its schema and runs the sync's tests on each PR; [`costs-stale.yml`](../../.github/workflows/costs-stale.yml) opens a `costs-stale` issue on Mondays 09:00 UTC listing rows whose `last_verified` is older than 30 days.

## Run it by hand

```bash
uv run python scripts/costs/sync_numbers.py --provider all --env-file .env --summary-file /tmp/sync.md
pnpm run costs:validate
git diff --stat costs/
```

Flags: `--provider {didww,telnyx,twilio,all}`, `--env-file` (reads the keys from a dotenv file instead of the shell), `--costs-dir` (default `costs/`), `--summary-file` (Markdown, the same text the workflow puts in the PR body). The script only sends GET requests: no purchases, no account changes.

## Merge rules

[`scripts/costs/sync_numbers.py`](../../scripts/costs/sync_numbers.py), function `merge()`, applies these in order:

1. A row a person verified by hand (`verification_method: "manual-confirmed"`) keeps every field except `requirements`, and is never marked unavailable. Its `requirements` block is refreshed from the carrier when the fetch succeeds and returns a block; otherwise the old block stays. A block change is listed under **changed**. Other differences, and a carrier that no longer lists it, are reported under **kept** in the summary for a person to decide.
2. A row the carrier no longer lists is kept with `available: false` and a dated note (`not offered by the carrier as of YYYY-MM-DD; kept so held numbers stay billable`). A hand-written `notes` value is kept in front of that note. Listed under **vanished**.
3. A row the carrier lists again is rebuilt from the carrier: `available: true`, and its notes are only the ones the sync writes. Older notes, hand-written ones included, are dropped.
4. A row is marked gone only when the carrier's list covered that country and number type and the row was missing from it. When the carrier lists the type but has no numbers for sale, rule 4a applies. In every other case the row is left exactly as it was and listed under **unobserved**: no price, no dial code, Twilio stock the account cannot see (`no numbers offered to this account`), or a country the sync account cannot see. Not seeing stock is not the same as the carrier dropping the type.
   4a. DIDWW out of stock. DIDWW still shows the price and features of its empty areas, so the type is read from them, as rule 7 reads areas with stock. The row is merged like any synced row (rule 6), with these differences. Listed under **Listed with no numbers in stock**.
      - Its notes are rebuilt as for any synced row (rule 3), plus the note `carrier lists this type but had no numbers in stock at the last check`.
      - A type new to the catalog is not added until it is in stock.
      - These rows do not count toward the 40-country floor (rule 5).
      - A row that had vanished stays exactly as it vanished. Only `last_verified` moves, and its papers are not fetched.
      - The next run that sees stock rebuilds the row without the note.
      - A type with no price on any group (`listed, no price on any group`), or with areas on sale that all lack a price (`listed, an area on sale has no price`), stays **unobserved**.
   4b. Telnyx out of stock (`no numbers in stock`): Telnyx shows a price only on a number for sale, so the API cannot price the row. The sync then reads https://telnyx.com/pricing.md. The page only confirms a price: Hail pays what the API shows, and the page is not tied to billing.
      - Same monthly and one-time price on the page: the row gets `last_verified` = today, `verification_method: "carrier-sync"`, `verified_by: "telnyx-pricing-page"` and `source_url: "https://telnyx.com/pricing.md"`. It also gets the note `carrier lists this type but had no numbers in stock at the last check`, in place of an older `Re-verified` note. A row that had vanished stays exactly as it vanished: only `last_verified` moves. Listed under **No numbers in stock, price confirmed on telnyx.com/pricing.md**, not under **Not observed this run**.
      - US and Canada local prices come from the page's `Direct Inward Dial` line. Their `Local number` line is another product. Everywhere else the `Local` line is used.
      - Another price on the page: the row is left as it was. A row that had vanished stays under **Not observed this run**. Any other is listed under **No numbers in stock, telnyx.com/pricing.md shows another price (catalog kept)**.
      - Not on the page, a hand-verified row, or a page that could not be read (one line under **Skipped by the sync**): the row is left as it was. The page is read only when a row could be confirmed.
      - A type new to the catalog is not added.

      A row left as it was goes stale after 30 days. To check it by hand:
      1. Read its monthly and one-time price on https://telnyx.com/pricing.md.
      2. Same price: set `last_verified` to that day, `source_url` to `https://telnyx.com/pricing.md`, `verification_method` to `community-pr` and `verified_by` to `telnyx-pricing-page`. Set the note `Re-verified YYYY-MM-DD: price read on telnyx.com/pricing.md, because the sync has no stock to observe for this row.`
      3. Another price: keep the catalog price, because the page is not tied to billing. The account price shows only on numbers in stock (API or the Telnyx portal number search), so usually there is nothing to check until stock returns. If you do see the account price in a number search, set `usd_per_month`, `setup_usd`, `last_verified` and `last_changed_at` (that day), `verification_method: "community-pr"` (never `manual-confirmed`: the sync would keep that price when the API shows a new one), `verified_by` to your GitHub handle, `source_url: "https://developers.telnyx.com/api/numbers/list-available-phone-numbers"`, and the note `Price changed YYYY-MM-DD: <new monthly> a month and <new setup> setup, confirmed by hand in a Telnyx number search. Was <old monthly> a month and <old setup> setup; carrier lists this type but had no numbers in stock at the last check`.
5. A run that returns fewer than 40 countries for a carrier that already has a catalog does not write that file (`CatalogShrunk`). The summary says so; the other carriers still run.
6. Every synced row gets `last_verified` = today, `verification_method: "carrier-sync"`, `verified_by: "<carrier>-api-sync"` (a row confirmed on the Telnyx page: `verified_by: "telnyx-pricing-page"`, rule 4b). `last_changed_at` moves only when a watched field changed (`usd_per_month`, `voice`, `sms`, `mms`, `verification_required`, `setup_usd`, `available`, `receive_only`, `by_request`).
7. DIDWW only: `by_request: true` when every area of the type that can place calls has `available_dids_enabled: false` (DIDWW picks the number at order time). `receive_only: true` when no area of the type can place calls (`voice_out` missing). Both are written only when true, and both are watched fields. The row price comes from the areas Hail can sell. The API and the console never offer a marked row; see [didww.md](../public/self-host/didww.md#numbers-hail-cannot-sell).
8. `voice`, `sms` and `mms`: a feature one of the sampled numbers has is a yes. For a feature none of them has, the carrier is asked directly: Twilio with a filtered search (`VoiceEnabled` / `SmsEnabled` / `MmsEnabled`), Telnyx through the `features` its `country_coverage` list declares for the number type. A `false` is never read off the sample, which changes from run to run. DIDWW flags come from its number-group attributes.
9. Stock: every row the carrier answered about this run gets `in_stock` and `stock_checked_at` (today). `in_stock: true`: the carrier had at least one number of the type for sale. `in_stock: false`: it lists the type but had none (Twilio and Telnyx: a type skipped for having no number; DIDWW: a row read from empty areas). A row still on sale that the fetch did not answer about (Twilio's account listing leaves some countries and types out) gets one number search: an answer with or without numbers sets `in_stock`; an error (often a 404: the account cannot see that country or type) leaves the last values and is listed under **Stock not checked**. After 3 outages in a row (timeouts, 5xx, 429 after retries) the rest are not asked. A row off sale (`available: false`) has no stock fields. Stock never changes `available`, the price or `last_changed_at`. hail.so leaves a row with `in_stock: false` out of its public prices and comparisons until a later check finds stock. A country left with no priced row keeps its number page with no price; the page sends people to the console number search and to support. The console still offers what the carrier has when someone searches. The summary lists the rows on sale with no stock under **Listed with no numbers in stock**.

## Requirements block

Each row has an optional `requirements` block: who may buy the number and which paper categories each kind of buyer needs. The API reads it from the file and makes no carrier call. Schema: `costs/schema/numbers.schema.json`.

```json
"requirements": {
  "person":   {"accepted": false, "items": []},
  "business": {"accepted": true,  "items": ["company_registration", "proof_of_address"]}
}
```

- `accepted: false`: this kind of buyer may not buy the number. `items` is empty.
- hail.so prices each country and number type from rows a person may buy (`person.accepted` not `false`) first. A row only a company may buy sets the price only when that country and type has no row a person may buy that is on sale and in stock (`in_stock` not `false`); the page then marks it as needing company registration. A country's "from" price is a company-only price only when every type is.
- `items`: category keys in a fixed order (`hailhq.core.requirement_categories`). A paper no category fits is `{"other": "<carrier label>"}`.
- `null` when the row needs no verification (`verification_required: false`), or when no block was ever read for it.
- The sync reads it once per carrier, country and type, for rows with `verification_required: true`. Read: `telephony_catalog.requirements(country, type, carrier)`.
- On a carrier error the row keeps the block from the last sync (or `null` if it never had one). The failure is listed under "Requirements not refreshed" in the PR summary as `ClassName (HTTP n)`, or as our own message for a case the script names (for example DIDWW listing no requirement group). The carrier's own error text is never printed: the PR body is public.
- DIDWW lists one requirement per DID group. The block is the union of the items of all groups of that country and type, with one exception: `address_any_country` (DIDWW's `address_area_level: world_wide`, the address can be in any country) stays only when every group that asks for an address says so.
- If a carrier has rows that need verification but no verification plug-in starts (credentials missing), the sync skips that carrier. Its catalog file stays as it was, and the PR summary lists one bullet under `## Carriers not synced` at the top: `- <carrier>: failed, verification is not configured (check the carrier credentials) (catalog left unchanged)`. A request error or a shrunk catalog is listed there too. The other carriers run normally and the run still succeeds. It never writes empty blocks.
- Rows the carrier still sells but the sync did not see this run (listed under "Not observed" with a skip reason) with `verification_required: true` get a fresh block too, since papers do not depend on stock. Rows the carrier dropped and countries the sync could not look at are not fetched. Nothing else on a kept row changes, and a changed block is listed under **changed**.
- Hand-verified rows (`manual-confirmed`) keep every other field. Their block is refreshed when the fetch succeeds and returns a block; otherwise the old block stays. A block change is listed under **changed** as `CC:type (hand-verified row, only requirements refreshed): person <papers> | business <papers> -> person <papers> | business <papers>`. If the carrier no longer lists verification for the row, the **kept** line ends with `(hand-verified requirements block kept)`.

## Rules the sync cannot hold

Some carrier rows are listed but not sold, or sold to companies only. The sync rewrites `costs/*.json` from the carriers' APIs, so these rules are in code: `_NOT_SOLD` and `_BUSINESS_ONLY` in [`core/hailhq/core/telephony_catalog.py`](../../core/hailhq/core/telephony_catalog.py). The cost files keep the carrier's real rows and prices. The API drops `_NOT_SOLD` rows when it reads the file, so no quote, option or purchase sees them.

| Carrier, country, type | Rule | Why |
| --- | --- | --- |
| Telnyx GB `local`, `mobile`, `toll_free` | Not sold: no quote, option, purchase or new verification. Twilio sells them. | Every Telnyx GB order asks for "Company Website URL (Business Use Only)", a live site that names the business, and Telnyx declines the "N/A" Hail sends for a private individual. Twilio asks an individual for no website or use-case text. |
| Telnyx GB `national` (03) | Companies only: offers list `subject_types: ["business"]`, a person verification is a 422 (`UnsupportedSubjectType`). | Same Telnyx rule. Twilio has no GB national numbers. |

- Numbers already bought keep their carrier, calls, routing, renewal and release. Renewal prices still come from the owning carrier's file.
- A quote stored before a rule cannot buy (`POST /numbers` 409) or start a verification (409). Both say to quote again.
- DIDWW by-request GB offers are not changed.
- hail-website and the `/costs` pages read the cost files directly, so they still list the Telnyx GB rows.

## Reviewing the sync PR

1. Read the summary sections per carrier: **added**, **changed**, **vanished**, **kept**, **unobserved**, **Skipped by the sync**.
2. **changed** prices: spot-check one against the carrier's pricing page (`source_url` on the row).
3. **vanished** rows: confirm on the carrier's site. A vanished row means the listing enumerated that country and type and it was gone. If the carrier's site still sells it, hand-verify the row (below) so the sync leaves it alone. If it is truly gone, merge; held numbers keep billing.
4. **kept** rows: the carrier now disagrees with a hand-verified value. Decide which is right. To hand over to the sync, delete the row's `verification_method: "manual-confirmed"` line; the next run rewrites the row.
5. Merge. The [`costs-revalidate.yml`](../../.github/workflows/costs-revalidate.yml) workflow waits out GitHub's 5-minute raw-file CDN cache, then tells hail-website to drop its cached copy of the cost files, so the console and the marketing prices show the change about 6 minutes after the merge (fallback without the workflow: its 24-hour fetch cache). The API image picks it up on the next deploy. The same workflow then asks hail.so to post what the merge added (number types Hail did not sell before, texting on a number type, AI models new to the price tracker) on Hail's social accounts, once per addition.

To hand-verify a row, set `verification_method: "manual-confirmed"`, `verified_by: "<your GitHub handle>"`, `last_verified: <today>`, and say why in `notes`.

## Where to look

- Sync script and tests: [`scripts/costs/sync_numbers.py`](../../scripts/costs/sync_numbers.py), [`scripts/costs/test_sync_numbers.py`](../../scripts/costs/test_sync_numbers.py). Run: `pip install pytest requests && pytest -q scripts/costs/test_sync_numbers.py`.
- Purchase gate and tests: [`core/hailhq/core/telephony_catalog.py`](../../core/hailhq/core/telephony_catalog.py), [`core/tests/test_telephony_catalog.py`](../../core/tests/test_telephony_catalog.py).
- Dataset conventions (decimal strings, field order, licence): [`costs/README.md`](../../costs/README.md). The weekly LLM/STT/TTS refresh is a different, hand-run procedure: [`refresh-costs.md`](./refresh-costs.md).
