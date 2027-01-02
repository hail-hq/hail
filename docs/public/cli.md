# CLI reference

`hail` is the Go CLI. It codegens its client from [`openapi/openapi.yaml`](../../openapi/openapi.yaml) — that spec is the canonical contract.

This page is a brief summary of each command group. Run `hail <cmd> --help` for the full, authoritative flag list.

## Install

Homebrew is the recommended install path on macOS and Linux:

```bash
brew install hail-hq/tap/hail
hail version
```

The fully qualified formula makes Homebrew add the `hail-hq/tap` tap
automatically. Upgrade or remove the CLI with:

```bash
brew upgrade hail-hq/tap/hail
brew uninstall hail
```

Alternatively, download the `darwin` or `linux` archive for your architecture
from [GitHub Releases](https://github.com/hail-hq/hail/releases), extract it,
and move the `hail` binary to a directory on your `PATH`. Release builds support
Intel (`amd64`) and ARM64.

After installation, choose the authentication mode:

```bash
# Hail Cloud: opens the device authorization flow and saves credentials.
hail login

# Self-host: point the CLI at your deployment; do not run hail login.
export HAIL_API_URL=http://localhost:8080
export HAIL_API_KEY='<the HAIL_API_KEY value from your server .env>'
```

Global flags (any command): `--api-url`, `--api-key`, `--json`. Auth resolves `--api-key > $HAIL_API_KEY > ~/.hail/credentials.json` (run `hail login`).

## Calls

Outbound phone calls only.

```bash
# Calls go out from a number of your own. With none, you can place a few
# free trial calls to your own phone, once it is verified with a code.
# To call anyone else, get a number first:
hail numbers quotes --country US
hail numbers acquire --country US

# Place an outbound call (consent attestation required)
hail call +15551234567 --prompt "You are a scheduling assistant." --recipient-consent

hail call status <id>     # one call and its transcript (full UUID or 4+ char prefix)
hail call list
hail call tail <id>       # follow the event stream for one call
hail call suppressions list                 # numbers that asked not to be called
hail call suppressions delete +15555550142  # call this number again (fix a mistake)
hail call settings                          # the workspace call settings
hail call settings set --follow-caller-language --max-minutes 15
```

`hail call settings set` flags (only the flags you pass change): `--follow-caller-language`, `--recording`, `--recording-days` (7, 30 or 365, or `keep` to hold recordings while the account is open), `--transcript` (`--transcript=false` clears each call's transcript and summary when it ends), `--transcript-days` (7, 30 or 365, or `keep` to hold them while the account is open), `--max-minutes` (1 to 60, `0` returns to the default) and `--ai-line` (`''` returns to the built-in line). See [Workspace call settings](call-controls.md#workspace-call-settings).

`hail call` flags: `--prompt` (mode A), `--agent` (a saved agent) and/or `--llm-url`/`--llm-key`/`--llm-model` (mode B) — at least one is required, and passing a prompt with `--llm-*` runs your prompt on your own endpoint — `--context` (details for this call only, such as a lead's name and request), `--from`, `--first-message`, `--ai-disclosure`, `--tools`, `--idempotency-key`, plus the consent flags.

To point a call at your own OpenAI-compatible endpoint, see [Bring your own LLM](./byo-llm.md) — it has the wire contract and an endpoint you can run in five minutes.

Language support:

- `--language`: one of 39 lowercase ISO 639-1 codes (for example `en`, `da`, `hi`). Hail picks STT and turn detection per language (see [Languages](languages.md) for the full table). To choose your own STT provider, save it with [`hail providers set stt`](#providers) or in the console.

## SMS

```bash
# Send an outbound SMS (consent attestation required)
hail sms +15551234567 --body "Hello" --recipient-consent

hail sms status <id>
hail sms list --status delivered

hail sms suppressions list     # the opt-out list
hail sms sender-id get         # the org's custom sender ID
```

`hail sms` flags: `--body` (required), `--from`, `--idempotency-key`, plus the consent flags. `list` takes `--status` (`queued|sent|delivered|failed|undelivered|received`), `--to`, `--limit`, `--cursor`.

## Numbers

Dedicated phone numbers for voice and SMS.

```bash
hail numbers acquire --country US --type local          # buys the cheapest ready live offer
hail numbers acquire --country US --quote-id <quote-id>  # buys one exact offer from POST /numbers/quotes
hail numbers quotes --country GB --type mobile           # lists live offers and the verifications that can buy each one
hail numbers quotes --country US --area-code 415 --ends-with 2026  # numbers in 415 that end with 2026
hail numbers places nyc --country US                     # places with local numbers in stock: city, region, place
hail numbers acquire --country US --e164 +14155550123   # buys one exact number again after its quote expired
hail numbers acquire --country GB --quote-id <quote-id> --verification-id <id>  # buys with one approved verification
hail numbers pending create --quote-id <quote-id> --subject-type person  # Hail buys it once your documents are approved
hail numbers pending create --quote-id <quote-id> --subject-type person --agent-id <agent-id>  # that agent answers it from then on
hail numbers pending create --quote-id <quote-id> --subject-type person --flow-file flow.json  # its calls follow this flow, e.g. your phone rings first
hail numbers pending update <purchase-id> --agent-id <agent-id>  # change who answers it while it waits
hail numbers pending list                                # numbers Hail buys on approval, with their state and where their documents stand
hail numbers pending cancel <purchase-id>                # stop one: Hail does not buy the number
hail numbers list
hail numbers get <id>
hail numbers enable-sms <id>   # repair SMS setup; Hail does this itself when a number becomes active
hail numbers register-sms --subject-type business --field legal_name="Acme Inc" ...  # US SMS registration
hail numbers flow get <id>                               # what happens when someone calls the number
hail numbers flow get <id> --json > flow.json            # save the flow to edit it
hail numbers flow set <id> --file flow.json              # replace the whole flow (--file - reads stdin)
hail numbers flow delete <id>                            # the number takes no calls until it gets an agent or a new flow
```

`acquire` requests live quotes ([`POST /numbers/quotes`](../../openapi/openapi.yaml)), then buys the cheapest ready offer (monthly plus setup) with its `quote_id`. Flags: `--country` (required), `--type` (`local|mobile|toll_free|national`), `--area-code` (area code or first digits as dialed in the country, e.g. `020`, `480`), `--city` (e.g. `London`), `--region` (optional with `--city`: US/CA state code, e.g. `AZ`), `--contains` or `--ends-with` (2 to 10 digits the number has after the country code, or ends with, e.g. `777`, `2026`; one of the two, alone, with `--city`, or in the US and Canada with a 3-digit `--area-code`), `--e164` (one exact number to quote again, e.g. `+14155550123`, with the same `--type` and capability flags as before; use it alone), `--quote-id` (skip the quote and buy that offer), `--voice-only`, `--sms-only` (default: voice and SMS), `--expected-total-cents` (refuse with 409 if the quoted monthly plus setup differs), `--subject-type` (`person` or `business`: which approved verification buys a number that needs one; needed only when you are verified as both), `--verification-id` (which approved verification buys the number; needed only when more than one is approved), `--idempotency-key`.

`quotes` takes the same `--country`, `--type`, `--area-code`, `--city`, `--region`, `--contains`, `--ends-with`, `--e164`, `--voice-only` and `--sms-only` flags and buys nothing. A digit search returns a longer list; `(no offers)` means no free number has those digits now, or that the `--e164` number is no longer available. Each offer prints its number, type, monthly and setup price, readiness and `quote_id`. `(requires re-verification)` means you are already approved for this kind of number, but this one needs another check. Under it are the verifications that can buy it: id, name (or `(no name)`), person or company, and state. Pass an approved one's id as `--verification-id`. `--json` prints the raw [`POST /numbers/quotes`](../../openapi/openapi.yaml) response.

`pending create` is for an offer that needs documents first (`verification_required` in `quotes`). Hail buys the number once a verification of `--subject-type` (`person` or `business`) for its country and type is approved, or the closest one of the same type at the quoted price or less ([`POST /numbers/pending-purchases`](../../openapi/openapi.yaml)). `--expected-total-cents` refuses with 409 if the quoted monthly plus setup differs. `--agent-id` names the agent that answers the number's calls and texts once it is bought. `--flow-file` says what happens when someone calls it, in the file format of `flow set` below: the agent then answers its texts only. While the purchase waits, `pending update <purchase-id>` changes either one ([`PATCH /numbers/pending-purchases/{purchase_id}`](../../openapi/openapi.yaml)): `--agent-id none` removes the agent, and `--no-flow` the call flow. File the verification in the console. With none sent for this number, an approval you already have buys it after 24 hours.

`places <query>` turns what you typed (2 to 64 characters: a city, a nickname like `nyc`, a borough) into up to 5 places with local numbers in stock, best match first ([`GET /numbers/places`](../../openapi/openapi.yaml)). Each line shows the city, the region (a US state or Canadian province, or empty) and the place in words. Send them to `quotes` or `acquire` as `--type local --city <city> --region <region>`, and leave out `--region` when it is empty. Ask `quotes` for the same channels: both by default, `--voice-only` for `--capability voice`, `--sms-only` for `--capability sms`. When the place lookup names the city a borough belongs to, the line shows that city (New York for Brooklyn) and names the borough in the place column. A last line says when the place lookup or a carrier did not answer and the list may be short: search again in a moment. Flags: `--country` (required), `--capability` (`voice` or `sms`, repeat for both; default both), `--json`.

`flow get` and `flow set` read and replace a number's call flow ([`GET` and `PUT /numbers/{number_id}/call-flow`](../../openapi/openapi.yaml)). The file is a `FlowIn` JSON object: the steps (`start`, `agent`, `ring`, `end`) and the arrows between them. The `flow get --json` file works as is. Keep its `version`, and leave `version` out only for a number's first flow. When the flow changed since you read it, `set` refuses the save: read it again and redo your change. When a flow breaks a rule, `set` lists each one with the step's key. A `ring` step rings contacts by id, and each phone needs a [phone check](#phone-checks): Hail skips a person whose phone is not confirmed, keeps the rest of the flow, and lists them in `skipped_targets`. Starting flows and every rule: [Call flows](call-flows.md).

`register-sms` files a US SMS registration (`purpose=sms` on [`POST /verifications`](../../openapi/openapi.yaml)). `--subject-type` (`person` or `business`) is required. Hail picks the carrier from your US numbers. Pass `--number-id <id>` when your US numbers are with more than one carrier.

## Phone system (PBX)

Connect your own phone system: it sends the calls you choose to a Hail agent over a SIP trunk. Setup: [Connect your phone system](connect-phone-system.md).

```bash
hail sip-connections create --label "Main office"   # SIP server, username and password (shown once)
hail sip-connections list
hail sip-connections get <connection_id>
hail sip-connections update <connection_id> --label "Front desk"
hail sip-connections update <connection_id> --region GB        # the phone system's country, read first for callers on every number; --clear-region undoes it
hail sip-connections rotate-password <connection_id>
hail sip-connections add-number <connection_id> +14155550100   # unverified until the check passes
hail sip-connections verify <connection_id> <number_id>        # Hail calls the number (up to 2 minutes)
hail numbers route <number_id> --calls <agent_id>             # the agent that answers
hail sip-connections remove-number <connection_id> <number_id>
hail sip-connections delete <connection_id>
```

If you don't see the full SIP server address, please contact support. Hail reads each caller with the country of the number that was called, so most connections need no `--region`. A phone system whose numbers come from several countries should set its own country with `--region`: it is then read first for callers on every number.

## Email

```bash
# List inbound mail (cursor-paginated)
hail email list --direction inbound

# List outbound mail, only failures
hail email list --direction outbound --status failed

# Fetch one email (full UUID or 4+ char prefix)
hail email get 1a2b

# Suppressions
hail email suppressions list                       # addresses Hail will not send to
hail email suppressions delete alice@example.com   # allow sends to this address again

# Send (subject + at least one body flag required)
hail email send --to alice@example.com --subject "Hi" --body "Hello" --recipient-consent
```

`hail email list` flags: `--direction` (`inbound|outbound`), `--status` (`queued|sent|failed|bounced|complained|received`), `--limit` (default 50), `--cursor`, `--all` (walk every page). Alias: `hail email ls`.

`hail email get <id>` prints headers, auth verdicts (SPF/DKIM/DMARC/spam/virus), the raw-MIME URL, and attachment metadata for inbound rows.

`hail email send` flags: `--to` (repeatable / comma-separated), `--cc`, `--bcc`, `--from`, `--from-name`, `--reply-to`, `--subject` (required), `--body`, `--body-html`, `--body-file`, `--body-html-file` (`-` reads stdin), `--idempotency-key`.

`hail email suppressions list` takes `--limit` (default 50) and `--cursor`. Each row shows the address, reason, and source. `delete <address>` ignores case and returns not found for an address that is not on your list. Only use it when the person has agreed to get mail again.

More email subcommands: `tail <id>`, `raw <id>`, `events <id>`, `stats`, `suppressions`, `attachment`, `attachment-upload`. Run `hail email --help` for the list.

### Email domains

The identities that send and receive email. There are two kinds: `hail_mail` (operator-managed parent domain, verified immediately) and `custom` (your DNS). For `custom`, the register call returns DKIM CNAMEs. Publish them, then run `verify`.

```bash
# Register a hail-mail identity (uses server prefix defaults)
hail email domain register --kind hail_mail

# Register a custom domain (prints DKIM CNAMEs to publish)
hail email domain register --kind custom --domain acme.com

hail email domain list
hail email domain get <id>
hail email domain verify <id>      # re-poll the provider for DKIM status
hail email domain dns-check <id>   # detect the DNS host, confirm records + DMARC are published
hail email domain delete <id>      # also drops the SES identity for custom rows
hail email domain route <id> --agent <agent-id>   # the agent answers mail to this address
hail email domain route <id> --scope anyone       # answer every sender, not only members
hail email domain route <id> --clear              # stop agent replies
hail email domain sending <id> off                # stop sending from a custom domain; on turns it back
hail email domain address <id> --local-prefix-name ""   # change the hail-mail address; "" removes the name
```

`register` flags: `--kind` (`hail_mail|custom`, required), `--domain` (required for `custom`), `--local-prefix-workspace`, `--local-prefix-name` (for `hail_mail`; `--local-prefix-name ""` gives an address with no name, `<workspace>@<base>`; the old `--local-prefix-user` and `--local-prefix-org` still work), `--idempotency-key`. `address` takes `--local-prefix-workspace` and `--local-prefix-name` (`""` removes the name); a flag left out keeps its part. `list` takes `--limit` / `--cursor`. Aliases: `list`→`ls`, `delete`→`rm`.

`dns-check <id>` is read-only: it detects the tenant's DNS host and checks whether DKIM/MX/SPF and DMARC are live in public DNS. It never changes `verification_status` (run `verify` for that). `kind='hail_mail'` rows do no lookups, so the host line reads `not recognised`, and there's no table or DMARC line — that zone is Hail's, not the customer's. Otherwise, output is a `DNS host: <name> — <url>` line, a TYPE/NAME/VALUE/SEEN table (`SEEN` = seen in public DNS, not verified; `?` = that record's lookup failed, so it could not be checked), and a `DMARC: found` or `DMARC: not found — add TXT <name> "<value>"` line. If the zone or DMARC lookup fails, or the check times out, it prints one line — `DNS check could not be completed. Try again in a minute.` — instead of guessing at missing records.

`hail email domain list` closes with the address a send without `--from` goes out as. A verified custom domain wins over the hail-mail address. Own two or more verified custom domains and there is no default: the line reads `No default sender — a send without --from is rejected.`, and a `--from`-less `hail email send` fails with a 422 listing them. A custom domain turned off with `hail email domain sending <id> off` (`sends_enabled: false`) is skipped for that pick and refuses an explicit `--from`.

> Renamed: `hail sender-domain ...` is now `hail email domain ...`. The old name no longer exists.

### Email inboxes

Named addresses on one email domain, each answered by its own agent. On the hail-mail address an email inbox is `<workspace>+<name>@<base>`; on a custom domain it is `<name>@<domain>`. Without `--agent`, the domain's own agent answers it ([agents](agents.md#email-inboxes)).

```bash
hail email inbox list <domain-id>
hail email inbox create <domain-id> --name sales --agent <agent-id>   # --scope members|anyone
hail email inbox update <email-inbox-id> --name support      # rename; the address changes with it
hail email inbox update <email-inbox-id> --clear-agent       # the domain's own agent answers again
hail email inbox delete <email-inbox-id>                     # cannot be undone
```

`update` needs at least one of `--name`, `--agent`, `--clear-agent`, `--scope`; `--agent` and `--clear-agent` cannot be used together. `hail email get` shows the email inbox an inbound email came to. Aliases: `list`→`ls`, `delete`→`rm`.

## Whoami

```bash
hail whoami          # human-readable
hail whoami --json   # for scripts
```

Prints the organization and the user the API key belongs to, plus how the
request authenticated (`apikey`, `jwt`, or `shared`). A shared operator key
carries no user, so the email and name come back empty. Use the email as
`hail email send --reply-to` so replies reach the person rather than the
sending domain.

## Contacts

The org's contact directory (members + manual contacts).

```bash
hail contacts list --q alice
hail contacts create "Alice" --phone +15551234567
hail contacts update <id> --email alice@example.com
hail contacts delete <id>
hail contacts set-phone me --phone +15551234567
hail contacts clear-phone me
```

`create` requires one of `--phone` / `--email` / `--extension` (an extension on your connected phone system, 1 to 6 digits, `*` or `#`, for handover). `list` takes `--q`, `--limit`, `--cursor`, `--all`.

## Phone checks

A call flow rings a phone only after the phone is checked with a 6-digit code ([`POST /phone-checks`](../../openapi/openapi.yaml)).

```bash
hail phone-checks start +12025550142 --method sms                 # texts a 6-digit code
hail phone-checks start +12025550143 --method call --language de  # a short call reads the code
hail phone-checks get <check_id>                                  # how the code call ended, how to send the next code
hail phone-checks confirm <check_id> 123456                       # the phone is checked
hail phone-checks list                                            # every checked phone and its status
hail phone-checks stop <check_id>                                 # call flows stop ringing the phone
```

`start` prints the check id and the `confirm` command to run. The code works for 10 minutes, and a new code replaces the old one. `stop` keeps call flows from ringing the phone until a new code is confirmed; a number whose flow cannot answer without it stops taking calls. `list` takes `--limit`, `--cursor`, `--all`.

## Knowledge base

Documents agents answer calls, texts and email from ([agents](agents.md#answer-from-your-documents-knowledge-base)). Comes with the Pro, Business and Enterprise plans on Hail's cloud; on a self-hosted Hail, the operator turns it on. Files added before that are `held` and read once it is on. Documents can always be listed, opened, tagged and deleted.

```bash
hail knowledge add manual.pdf --name "NS-5000 manual"   # upload + add; .pdf .docx .txt .md .csv .xlsx
hail knowledge list
hail knowledge get <id>                                  # held, pending, processing, ready or failed
hail knowledge search "error E-204" --limit 3
hail knowledge tag <id> --brand "Northgate Solar" --serial-id NX-3600   # replaces the brands and the serial IDs; each type is saved separately
hail knowledge tag <id> --clear-serial-ids
hail knowledge list --serial-id "nx 3600"                # documents with one tag, any spelling
hail knowledge find-tags <id>                            # read the whole file for tags
hail knowledge delete <id>
hail agents update <agent_id> --knowledge=false          # agents answer from documents unless turned off
```

## Providers

Standing BYO provider config for the org's `llm`, `tts`, and `stt` layers — the same rows the console's Providers page writes. Applies to every call unless that call carries its own `--llm-*` block. See [byo-llm.md](./byo-llm.md).

```bash
# Save a provider and make it active ('--key -' reads the key from stdin,
# keeping it out of shell history)
printf '%s' "$MY_KEY" | hail providers set llm \
  --provider openai-compatible --base-url https://you.example.com/v1 \
  --model demo --key -

hail providers list                          # all layers; keys show as …ABCD
hail providers test llm                      # probe the stored key, live
hail providers activate llm --provider anthropic
hail providers delete llm anthropic
```

`set` requires only `--provider`. Params are per layer: `--model` (required by the `llm` layer, optional for `tts`/`stt`), `--base-url` (required by the `openai-compatible` LLM provider, rejected by the others), `--voice-id` (`tts` only). `--fallback` lets a failure of your provider fall through to Hail's own keys; `--fallback=false` turns it back off.

`set` is a partial write — it changes only the flags you pass and preserves everything else on the row, so `hail providers set tts --provider cartesia --model sonic-3` keeps the saved `voice_id` and the saved fallback setting. Omitting `--key` likewise keeps the stored key. Config is per provider, so a different `--provider` for the same layer starts a fresh row instead of inheriting the previous one's params. `test` takes `--provider` to probe a saved-but-inactive provider instead of the active one. Aliases: `list`→`ls`, `delete`→`rm`.

Keys are write-only: no command can print one back, only the last four characters and when it was set. The org comes from your API key — it is never an argument.

## Events

```bash
hail tail                      # stream events from across the org
hail tail --id call:1a2b       # narrow to one resource
```

`hail tail` flags: `--id`, `--kind`, `--interval`, `--from-start`, `--no-follow`.

## Webhooks

Org-wide outbound subscriptions. Each subscription fires an HMAC-signed POST for each matching event. Hail retries failed deliveries on a fixed ladder. Refer to [setup/webhooks.md](./webhooks.md) for the payload shape, the event-type list, and signature verification.

The CLI has no `webhooks` command group. Manage subscriptions through the HTTP API:

```bash
# Register a subscription (the response shows the signing secret ONCE — store it)
curl -X POST "$HAIL_API_URL/v1/webhooks" \
  -H "Authorization: Bearer $HAIL_API_KEY" \
  -d '{"target_url":"https://example.com/hooks/hail","event_types":["email.received","sms.received"]}'

# List subscriptions
curl "$HAIL_API_URL/v1/webhooks" -H "Authorization: Bearer $HAIL_API_KEY"

# Delivery attempts for one subscription
curl "$HAIL_API_URL/v1/webhooks/<sub-id>/deliveries" -H "Authorization: Bearer $HAIL_API_KEY"

# Replay one delivery
curl -X POST "$HAIL_API_URL/v1/webhooks/<sub-id>/deliveries/<delivery-id>/redeliver" \
  -H "Authorization: Bearer $HAIL_API_KEY"
```

Other endpoints: `PATCH /webhooks/{id}` (update URL, events, or status), `DELETE /webhooks/{id}`, `POST /webhooks/{id}/rotate-secret`, and `POST /webhooks/test` (send one test event and see your receiver's answer). Event types cover email, SMS, and call events — the canonical list is `WebhookEventType` in [`core/hailhq/core/schemas.py`](../../core/hailhq/core/schemas.py).

## Auth and utilities

```bash
hail login             # browser auth; saves an API key to ~/.hail/credentials.json
hail auth token        # print the bare API key (for scripting)
hail auth logout       # remove the local credentials file
hail mcp endpoint      # print the MCP server's Streamable HTTP URL
hail completion zsh    # shell completion script
hail version
```
