# Architecture

Hail v1 is three Python services plus a Go CLI, built around LiveKit Cloud.

```
 AI agent                                     Hail                                LiveKit Cloud         PSTN
(caller)  ─────MCP URL──►  Hail MCP ─HTTP─►  Hail API  ◄────►  SIP+WebRTC  ◄────► carrier ◄────► 📞
                          (HTTP :8081)     (FastAPI :8080)
                                                 │
                                                 └─dispatch──►  Hail voicebot  (LiveKit Agents worker)
                                                                     │
                                                                     ├─ VAD:   Silero
                                                                     ├─ STT:   Deepgram
                                                                     ├─ LLM:   fallback(Anthropic → OpenAI → Gemini)
                                                                     │        or caller-provided endpoint
                                                                     └─ TTS:   Cartesia (→ ElevenLabs fallback)
```

## Services

- **api** (`:8080`, FastAPI) — the REST surface; it accepts `POST /calls` and the other routes. It is the source of truth for OpenAPI.
- **mcp** (`:8081`, Streamable HTTP; legacy SSE during the transition) — the MCP server that wraps the API. Agent clients (Claude.ai, ChatGPT, Claude Code, Cursor) connect to it. Refer to [MCP setup](./mcp.md).
- **voicebot** (LiveKit Agents worker) — registers with LiveKit Cloud. Hail dispatches it into a room for each call.
- **postgres** — call records, phone numbers, API keys.

LiveKit Cloud is external. The `hail` Go CLI is a scriptable tool for humans, not a service.

## Outbound call flow

1. The caller (an agent via MCP, the CLI, or direct HTTP) sends `POST /calls` with `{to, from, first_message?, …llm}` or with `agent_id` ([Agents](./agents.md)).
2. The Hail API creates a LiveKit room and dispatches the voicebot into it.
3. The voicebot joins the room. LiveKit places an outbound SIP call to `to` through the trunk of the carrier that owns `from` (Twilio, Telnyx or DIDWW; [`carrier_routing.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/carrier_routing.py)).
4. On pickup, the voicebot classifies who answered before it speaks (refer to the section below). Then it speaks the AI disclosure and the `first_message` (if set) as one turn. A start of the `first_message` that only repeats the disclosure (a hello, or that an AI assistant for the business is speaking) is usually left out; every other word is said as written. Then it runs the STT → LLM → TTS loop. If the call set `ai_disclosure: false`, the voicebot skips the disclosure; Hail audit-logs the opt-out, and the opt-out is the caller's responsibility.
5. On hangup, the voicebot writes the call record and the text transcript to Postgres. Call audio is not recorded or stored.

### Answering machine detection and DTMF

Every outbound call runs LiveKit's AMD ([`voicebot/hailhq/voicebot/amd.py`](https://github.com/hail-hq/hail/blob/main/voicebot/hailhq/voicebot/amd.py)) against the greeting. The house pipeline uses independent greeting transcription and its own classifiers, in order: `ANTHROPIC_BACKUP_MODEL`, `OPENAI_MODEL`, then `GOOGLE_AMD_MODEL`. `ANTHROPIC_MODEL` is used only when none of these can be built. A classifier without its model id or key is skipped. With none left, AMD and the yes/no checks are skipped and the call proceeds normally. Each gets one try with a three-second timeout, and the next one runs after a failure. A check stops after five seconds in total, AMD's included. The failed provider is not retried. A one-word pickup (up to 1 second of speech, then 1 second of silence, and no greeting transcript yet) counts as a person without the classifier. Detection releases speech as soon as a person's greeting is classified, after three seconds of no speech, or at the latest 20 seconds after SIP answer (`POST_ANSWER_TIMEOUT_SECONDS`), even when classification fails or speech continues. Two rechecks can follow, one after the other, each capped at five seconds, so up to 10 seconds in total. The pickup recheck runs only when detection timed out after at least one second of speech (`MIN_SPEECH_SECONDS`) and the recheck transcription is set up; the unavailable recheck runs on a `machine-unavailable` verdict. Automatic replies remain blocked until the explicit introduction finishes, so a pickup hello cannot queue a second greeting ahead of it. Words said while replies are blocked are kept in the chat and the transcript, and later replies answer them. Right before the outbound introduction, the voicebot drops a pickup turn that has not ended yet (LiveKit `clear_user_turn`). The turn detector can wait 2.5 s on a bare "Hello?", and that late end of turn would cut the introduction off. Those words are not added to the chat or the call transcript. The generated opening hears them if AMD transcribed them before its verdict, or, after a one-word pickup, from what the session heard so far. A `first_message` opening does not answer them. A customer's own LLM classifies alone; its AMD check has no timeout of its own, and detection still ends 20 seconds after SIP answer. With fallback on, every usable house classifier backs it up; org STT selections are respected. Providers use direct house or customer keys, not LiveKit Inference. On `machine-unavailable`, the voicebot hangs up without a word and records `status=no_answer` with `end_reason=machine_unavailable`. On `machine-vm`, at pickup or later on a phone menu, the call's `leave_voicemail` setting decides (the agent's, or the one call's; on by default). Off, the voicebot hangs up without a word and records `end_reason=voicemail_reached`, with `status=no_answer` (or `completed` when a person verdict showed a person spoke with the agent first: the pickup verdict, the phone menu's person check, or, after an unsure pickup verdict, the same check on the turns the agent answers, with the earlier turns as context, run in the background for at most three turns: a person verdict, or three unsure verdicts with no machine verdict among them, counts as a person; a box greeting in several parts is no person). On, the agent's own model gets one turn and reports the box with `reached_voicemail` ([`core/hailhq/core/agent_tools/reached_voicemail.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/agent_tools/reached_voicemail.py)), with the key the greeting names for leaving a message, if any. A turn that ends without the tool still leaves the message, with no key; a turn that fails hangs up. A message turn that says nothing leaves no message, unless the AI notice already went on the recording. A phone menu option for leaving a message goes through the same tool, with the key the menu names. To leave a message, the voicebot presses that key and listens to the callee's audio for the tone ([`voicebot/hailhq/voicebot/voicemail.py`](https://github.com/hail-hq/hail/blob/main/voicebot/hailhq/voicebot/voicemail.py)): a tone is never transcribed and voice activity detection ignores it, so no turn follows it. Once the tone ends (or after a few quiet seconds with no tone), it says the AI notice (an opening said before the tone is not on the recording), asks the agent for the message in a turn without tools, and hangs up after it. The call ends as `completed` with `end_reason=voicemail_reached`. A voicemail box reached after the agent has spoken follows the same setting. Once the agent reports the box, the voicebot ignores every other tool, so an `end_call` in the same reply cannot hang up before the message. On `human` and `uncertain`, the call proceeds normally. One exception: after a `machine-unavailable` verdict, the voicebot checks the greeting again. If that check is unsure, it hangs up. If the check fails, it keeps listening as a phone menu.

On `machine-ivr`, the voicebot does **not** speak the greeting. A menu cannot hear it, and `session.say` is TTS-only, so the LLM would get no turn in which to press a key. Instead, the agent takes a real LLM turn (`generate_reply`) with the captured menu text and the `send_dtmf` tool. Hail defers the disclosure until the first person speaks. While the menu plays, LiveKit's phone-menu helper prompts the agent after a few seconds of silence; once a person answers, the voicebot stops it, so a person who stops to look something up is not prompted. It stays stopped for the rest of the call: when that person transfers the call to a second menu, the agent can still press keys there, but it gets no prompts on that menu's silence. Then the call opens as any outbound call does: the greeting, then the generated opening, which answers what the person said. With a `first_message`, the greeting is the whole opening and the agent waits for the person. Hail writes the verdict to `call_events` as an `amd_result` row on every call. A detection failure is non-fatal: the call proceeds as if a human answered.

Billing no longer requires a `completed` status. Hail bills a call when `answered_at` is set (the SIP leg went active) **or** when the call completed normally. The first clause bills a machine-answered call and a call that failed mid-conversation. The second clause keeps billing for a completed call whose answer signal never arrived.

The agent can press keypad digits at any point with the `send_dtmf` tool ([`core/hailhq/core/agent_tools/send_dtmf.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/agent_tools/send_dtmf.py)) — not only after an IVR verdict. Thus the agent can navigate phone trees that it reaches mid-call.

### Holds

When the other person asks the agent to wait, the agent says one short line and calls `wait_for_other_party` ([`core/hailhq/core/agent_tools/wait_for_other_party.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/agent_tools/wait_for_other_party.py)). It then stays quiet, and the silence prompts pause ([`voicebot/hailhq/voicebot/hold.py`](https://github.com/hail-hq/hail/blob/main/voicebot/hailhq/voicebot/hold.py)). Words for the agent (a greeting, a question, news about the call) end the hold, whether a person, a virtual assistant or a phone menu says them. Only a recorded announcement that asks nothing (a queue message, a recording notice) keeps it. Sound without words (a cough, a door, a voice too far off to transcribe) keeps it. Hold music keeps it, and so do words that speech-to-text heard inside the music. Music on the line starts a hold by itself once a person has answered and the agent has finished its greeting, so the agent does not talk over it. After two minutes without words the agent checks in once and that hold ends; music that goes on starts a new one; words end that hold, except a word or two heard inside the music that the hold check finds is part of an announcement. In a hold the other person asked for, the agent asks whether they are still there after every two minutes of silence and keeps waiting, until they speak or the call's time limit is reached.

### Do-not-call requests

When the person called asks not to be called again, in any language, the agent calls `opt_out_of_calls` ([`core/hailhq/core/agent_tools/opt_out_of_calls.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/agent_tools/opt_out_of_calls.py)) on every outbound call, whatever the `tools` list says. The tool posts the call id to `POST /internal/agent/opt-out` ([`call_opt_out.py`](https://github.com/hail-hq/hail/blob/main/api/hailhq/api/routes/internal/call_opt_out.py)), which reads the dialed phone from the call and adds a `voice` row to the org's suppression list with `source = call_request`. The call compliance gate then refuses the next call to that phone. A member's profile phone and a phone the org confirmed with a code get no row. The agent then confirms in the call's language and ends the call. Hail's welcome call does not have the tool. Inbound calls do not have it either, because a caller ID can be faked. There the prompt tells the agent to say it will pass the request on.

## Inbound call flow

1. The carrier sends the INVITE to LiveKit (Twilio origination URI, Telnyx FQDN connection, DIDWW voice IN trunk; [LiveKit Cloud §4](./self-host/livekit-cloud.md#4-inbound-calls)). LiveKit matches it to the carrier's inbound trunk, which lists the numbers Hail registered ([`inbound_routing.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/inbound_routing.py)), creates a room and dispatches the voicebot with the dispatch rule's static metadata `{"direction": "inbound"}`.
2. The voicebot reads the SIP participant's attributes (`sip.trunkPhoneNumber`, `sip.phoneNumber`, `sip.trunkID`) and calls [`inbound_calls.open_inbound_call`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/inbound_calls.py): it resolves the number and its voice agent, checks suspension and funds, writes the `ringing` call and fires `call.received`. A refused call gets a `failed` row (`no_agent`, `insufficient_funds`, `too_many_calls`, `too_many_calls_from_caller`) and `call.failed`; an unknown number is dropped and the room deleted.
3. The rest is the outbound path without AMD: AI line, `first_message`, the STT → LLM → TTS loop with the agent's tools, `call.answered` on `sip.callStatus = active`, `call.completed` and billing on hangup.

## Inbound texts answered by an agent

A text to a number with `sms_agent_id` set is stored and `sms.received` fires as before; then the row is marked `agent_reply_state = pending` (never for `STOP`/`START`/`HELP`). The text worker in the voicebot service ([`textbot.py`](https://github.com/hail-hq/hail/blob/main/voicebot/hailhq/voicebot/textbot.py)) claims it, builds the chat from the agent's instructions and the last 20 texts of the last 24 hours ([`text_agent.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/text_agent.py)), runs the same LLM chain calls use with the `thread_history` tool for older texts and calls (no history goes in any prompt), and sends the reply through `POST /internal/agent/reply-sms` (thread cap, funds, suppression, velocity, billing, delivery). A text that arrives during an active call (`dialing`, `ringing` or `in_progress`) is marked `skipped` instead and the voice agent gets it; if the voice agent did not get it, it is set back to `pending` when the call ends or the stale-call sweep closes the call.

## LLM modes

**A — system prompt (default).** The caller supplies `system_prompt`. The voicebot uses LiveKit's `FallbackAdapter`, which chains `ANTHROPIC_MODEL` → `ANTHROPIC_BACKUP_MODEL` → `OPENAI_MODEL` → `GOOGLE_MODEL`. Each model gets one try per run, and a model without its id or key is skipped. On a call, a model that fails mid-reply hands over to the next one, except after a tool call. See [`pipeline.py`](https://github.com/hail-hq/hail/blob/main/voicebot/hailhq/voicebot/pipeline.py).

**B — BYO endpoint.** The caller supplies `llm: { base_url, api_key, model }`. The voicebot points `openai.LLM` at that endpoint. There is no fallback.

**C — standing BYO endpoint.** The organization saves an endpoint once on the console Providers page. Every call uses it, with opt-in fallback to Hail's models. A per-call mode B block overrides it.

Precedence is B, then C, then A. See [Bring your own LLM](./byo-llm.md) for the wire contract and a runnable endpoint.

## Data

- **Postgres** — call, SMS, and email records; phone numbers; email domains; contacts; webhook subscriptions; API keys.
- **S3** — email content (MIME) and attachments. No call audio.
- **LiveKit Cloud** — transient media (ephemeral).

## SMS

The `SmsProvider` adapter in [`core/hailhq/core/providers/sms/`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/providers/sms) sends SMS through the carrier that owns the sending number (Twilio or Telnyx).

**Outbound.** A workspace's text goes out from a number of its own or under its own sender ID. `POST /sms` with no `from` sends from the org's own custom sender ID, when it set one, wherever the carrier that sends sender-ID SMS (`sender_id_sms_carrier`, Twilio by default) delivers a dynamic alphanumeric sender ID unchanged — about 110 countries; one table per carrier (Twilio, Telnyx) in [`core/hailhq/core/sender_id_corridors.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/sender_id_corridors.py), generated from each carrier's per-country documentation by `scripts/sender_id_corridors.py`; every other destination (Australia, the US and Canada included), and every destination when no sender ID is set, uses the org's oldest active SMS-capable number that can text that country and 422s when there is none. The platform sender name `HAIL` is only for Hail's own phone check codes (see [`core/hailhq/core/sender_id.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/sender_id.py)). Which countries a number can text comes from [`core/hailhq/core/sms_reach.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/sms_reach.py), with one table per carrier generated by the same script; every place that picks a number for a text (the API, agent texts and replies, handover notices) uses it, so a text no number can deliver is refused before the carrier is called. There is no pool fallback — refer to `hail numbers` for number acquisition. Twilio posts delivery-status callbacks. These callbacks move `Sms.status` and fan out the `sms.delivered` / `sms.undelivered` / `sms.failed` webhook events.

**Inbound.** Twilio posts each incoming message to `POST /sms/inbound` (Hail verifies the `X-Twilio-Signature` header); Telnyx posts to `POST /sms/telnyx` (Ed25519 signature). It matches the destination number to an org, stores the message, and fires the `sms.received` webhook event. Messages to unknown or pool numbers are dropped. An opt-out reply (`STOP`) adds the sender to the org's suppression list; `START` removes it.

## Outbound email

The `EmailProvider` adapter in `core/hailhq/core/providers/email/` sends outbound mail through AWS SES. Hail stores two kinds of sender identity in `email_domains`:

- **`kind='custom'`** — tenant-controlled DNS (for example `acme.com`). `POST /email-domains` registers the identity with SES and auto-configures a custom MAIL FROM on `send.<domain>`. The response surfaces three DKIM CNAMEs **plus** the MAIL FROM MX/SPF records (each with an optional `priority`). The tenant publishes them, then calls `POST /email-domains/{id}/verify` to re-poll SES for the DKIM and MAIL FROM status. Verified custom domains can also **receive** — inbound matches by identity, with one row and one webhook per matched domain.
- **`kind='hail_mail'`** — a per-org address under an operator-managed parent domain. The full sender is `<workspace>+<name>@<HAIL_MAIL_BASE_DOMAIN>` (for example `acme+amber@mail.hail.so`), or `<workspace>@<HAIL_MAIL_BASE_DOMAIN>` when the optional name is left out. The operator pre-verifies the parent domain once, out of band. Thus Hail creates per-org rows as already verified, without a call to SES.

### Self-hosted vs managed

The two surfaces differ in the source of the prefixes and in the place where you edit them:

|                       | Self-hosted Hail                                                                                                               | Managed Hail (hail.so)                                                                                                         |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------ |
| Auth                  | Shared `HAIL_API_KEY`; one sentinel "Self-hosted" org                                                                          | Per-user `hl_live_*` keys via the website's auth backend                                                                       |
| Org concept           | None — single sentinel org                                                                                                     | Real orgs with members                                                                                                         |
| Hail-mail base domain | `HAIL_MAIL_BASE_DOMAIN` (operator's `.env`)                                                                                    | `HAIL_MAIL_BASE_DOMAIN` (operator's deploy env)                                                                                |
| Hail-mail prefixes    | Workspace prefix from `HAIL_MAIL_FROM` / `HAIL_MAIL_DEFAULT_USER_PREFIX` (`.env`); name prefix derived per-org from the org id | Same: workspace prefix from env plus a per-org token, name prefix derived per-org; org admins override per-org via the console |
| Where edits land      | Restart with new `.env` values                                                                                                 | `PATCH /email-domains/{id}` (console writes this)                                                                              |
| SES production access | Operator's AWS account                                                                                                         | Operator's AWS account                                                                                                         |
| Billing               | Off — `usage_events` accumulates as raw analytics                                                                              | Cloud rater applies cents/unit, debits `account_credits`                                                                       |

Hail validates both prefixes against `^[a-z0-9]([a-z0-9-]{0,18}[a-z0-9])?$` (1–20 chars, lowercase alphanumeric + hyphen, no leading or trailing hyphen). Thus the full local part stays well under the RFC-5321 64-char budget.

### Send-time resolution

`POST /emails` picks a sender in this order:

1. An explicit `from` — it must match a `verified` row that the caller's org owns. A custom domain switched off for sending (`sends_enabled: false`) is refused with `422`.
2. The org's single verified custom domain, which wins over the hail-mail address. With two or more, there is no default: the request returns `422` listing them, and the caller must pass `from`.
3. The org's hail-mail address, auto-minted with the configured prefixes if the org has none and `HAIL_MAIL_BASE_DOMAIN` is set.

If none of those resolve, the request returns `503` with instructions on how to register a domain.

A `custom` row can be blocked from sending with `PATCH /email-domains/{id}` (`sends_enabled: false`): it is skipped by the pick above and refuses an explicit `from`. Hail-mail rows cannot be blocked.

`GET /email-domains` answers the same question ahead of a send: its `default_from` field holds the address a `from`-less send would use, and is `null` when the caller must choose.

Refer to [AWS SES setup](./self-host/aws-ses.md) for the operator-side setup. Refer to [`docs/superpowers/plans/2026-05-17-hail-mail-addressing.md`](https://github.com/hail-hq/hail/blob/main/docs/superpowers/plans/2026-05-17-hail-mail-addressing.md) for the addressing/configurability plan.

### Bounces and complaints

A hard bounce or a spam complaint adds the recipient to the org's suppression list (`reason`: `hard_bounce` or `spam_complaint`). The next `POST /emails` to that address returns `403`. Only addresses the event names and the email was sent to are added. A soft bounce adds nothing. Neither does a bounce from the shared SES account suppression list (`OnAccountSuppressionList`), since SES never tried to deliver. Forwards and Hail's own system mail are left out; a complaint on a forward stops the forward address instead (see below). Code: [`core/hailhq/core/email_delivery_events.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/email_delivery_events.py).

## Inbound email

Operators on AWS enable inbound email when they apply `infra/terraform/`.
The Terraform provisions an S3 bucket, an SES Receipt Rule + Rule Set,
and a small Lambda. The Lambda signs SES events and forwards them to
Hail's `POST /internal/ses-events` endpoint. The API parses the raw MIME
from S3 and routes the message to the owning org by the hail-mail
local-part: `<user>` before the plus names the mailbox, and any `+<alias>` is ignored. It persists an `Email` row
with `direction='inbound'`. The background delivery worker fans out
events to per-domain webhooks and org-wide subscriptions.

```
inbound SMTP ──► SES Receipt Rule
                 ├─ Action: S3       → s3://hail-inbound/raw/<msgid>
                 └─ Action: Lambda   → POST /internal/ses-events (HMAC-signed)
                                          │
                                          ▼
                                    Hail API:
                                      • verify HMAC
                                      • fetch raw MIME from S3
                                      • parse MIME, route to org
                                      • write Email row (direction='inbound')
                                      • enqueue email_attachments to S3
                                      • fan out webhook deliveries
                                      • enqueue forwarding sends (header rewrite)
```

The cloud-agnostic SMTP path is a stub
([`SmtpInboundProvider`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/providers/email/inbound/smtp.py)).
[SMTP inbound](./self-host/smtp-inbound.md) tracks it.

### Per-domain routing — forward and/or webhook

Each `email_domains` row carries `inbound_enabled`, `forward_to`, and `webhook_url`. When `inbound_enabled` is true:

- `forward_to` (a list of addresses) triggers one outbound `Email` row per target through the existing send loop. The forward rewrites headers: envelope `From:` = `noreply+<name>@mail.hail.so`, `Reply-To:` = the original sender, `References:` preserved for threading, and `X-Hail-Forward-Hops` plus `Auto-Submitted: auto-forwarded` for loop suppression.
- `noreply` and `forwarder` are reserved workspace prefixes: no tenant can mint `noreply+<name>@mail.hail.so` and receive another org's bounces.
- Every forward address must prove it wants the mail (`email_forward_targets`, one row per org + address). A verified member's login email is verified on save. A member's login email whose account is not verified yet waits (no confirm mail) and goes live on the account verify click. Any other address gets one confirm mail from `noreply+<name>@mail.hail.so` with a link to `GET /v1/forward-targets/confirm?token=…`; the page has one button that POSTs, so link scanners cannot confirm. Caps: 10 unconfirmed addresses with a live link per org, 20 confirm mails per org per day, and 3 confirm mails per recipient address per day across all orgs (an org's first mail to an address always goes through; the website caps orgs per account at 5). Until the click the inbound row carries `suppressed_reasons: ["forward_target_pending"]` and nothing is forwarded. A spam complaint on a forward sets the address to `stopped` (`forward_target_stopped`), queues a notice to the org's verified owners, and only a new link (`POST /v1/forward-targets/{address}/resend`) restarts it. `GET /v1/forward-targets` lists every address with its status. Code: [`core/hailhq/core/forward_targets.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/forward_targets.py).
- `webhook_url` triggers a signed POST through the webhook delivery worker.

A separate `inbound_routes` table, for per-mailbox routing in custom domains, is deferred to a future milestone (when tenants point their own MX at SES).

### Org-wide subscriptions

The `/webhooks` CRUD surface is the firehose pattern — one subscription covers multiple event types (`email.received`, `email.bounced`, `email.complained`). Signatures are Stripe-style: `X-Hail-Signature: t=<unix>,v1=<hex>`. Hail retries deliveries on a fixed `0/30s/2m/10m/1h/6h/24h` ladder. After the last retry, Hail marks the delivery `dead`. After 50 consecutive dead deliveries, the subscription auto-disables.

An address with `email_agent_id` set is answered by that agent: see [Agents](./agents.md#answer-email-with-an-agent). The voicebot's text worker claims the row, and the reply goes out through `POST /internal/agent/reply-email`.

Refer to [AWS SES setup](./self-host/aws-ses.md) §10 for the operator runbook. Refer to [`docs/superpowers/specs/2026-06-06-inbound-email-design.md`](https://github.com/hail-hq/hail/blob/main/docs/superpowers/specs/2026-06-06-inbound-email-design.md) for the full spec.
