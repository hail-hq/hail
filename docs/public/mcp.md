# MCP clients

Hail exposes MCP as a **remote server**. Hail Cloud uses OAuth. Paste the URL into your client. Click Allow in the browser.

Your agent then gets the call, SMS, email, agent, number, call flow and verification tools. There are no keys to manage and no installation.

> For the easy onboarding path, refer to the [client picker on hail.so/mcp](https://hail.so/mcp). It has copy-paste setup for the 8 most common clients (Claude.ai, ChatGPT, Cursor, Gemini, …). This page is the technical reference behind those snippets.

## URL

- **Hail Cloud**: `https://mcp.hail.so`
- **Self-hosted**: `http://<your-host>:8081` — refer to [Self-host](#self-host) below.

Use the root URL for Streamable HTTP. The server also supports `/mcp` for clients that expect that path.

> For web-based clients (Claude.ai, ChatGPT), the URL must be reachable from the client's servers — public DNS + TLS. If you want web clients to reach a self-hosted instance, tunnel it via cloudflared / tailscale funnel.

## Tools

Example. Ask your agent: "Find me a US number that can call and text." It calls `quote_numbers` with:

```json
{ "country_code": "US", "capabilities": ["voice", "sms"] }
```

Use `tools/list` for the current tool descriptions and schemas. The source definitions live in [`tools.py`](https://github.com/hail-hq/hail/blob/main/mcp/hailhq/mcp/tools.py) and [`output_schemas.py`](https://github.com/hail-hq/hail/blob/main/mcp/hailhq/mcp/output_schemas.py).

Every tool sets the MCP hints `readOnlyHint`, `destructiveHint`, `idempotentHint` and `openWorldHint`, so clients can ask for approval before a write. `release_number`, `delete_agent`, `delete_knowledge_document`, `delete_email_domain`, `delete_email_inbox`, `acquire_number` and `cancel_verification` are marked destructive. The first six also need a confirmation argument (`confirm_e164`, `confirm_name`, `confirm_name`, `confirm_domain`, `confirm_name`, `confirm_total_cents`).

No tool takes an identity document, a carrier code, a password or a third-party API key. The user does those steps in the [Hail console](https://hail.so/console): number registrations, HTTP tools for agents, and the workspace's own model key.

MCP does not set or show which tools a saved agent may use on its calls and replies (built-in, integration and HTTP tools). Set them in the console, API, CLI or SDK. An agent saved through MCP gets the tools its channels support, and `update_agent` leaves its tools as they are. Agent results carry `console_url`, the agent's page in the console, where the user chooses its tools.

`route_number`, `set_call_flow`, `delete_call_flow`, `route_email_domain`, `update_email_inbox`, `set_email_domain_sending`, `set_hail_mail_address`, `update_agent`, `set_knowledge_document_tags` and `find_knowledge_document_tags` are also marked destructive because they replace or remove active routing, a call flow, an email address, agent settings or a document's tags. Hosts may ask for approval before these updates; the tools do not require a separate confirmation argument. Phone routing (`route_number`, `set_call_flow` and `delete_call_flow`) has `openWorldHint: true` because registering or unregistering inbound voice can change carrier and call routing. `find_knowledge_document_tags` has `openWorldHint: true` because it sends the whole file to Hail's tagging model.

`place_call` and `send_sms` use a number of the workspace's own. With none, they return an `error` that names the console Numbers page. A new workspace with no number can still place a few free trial calls to its own phone, once that phone is verified with a code. In MCP, numbers come from `quote_numbers`, then `acquire_number`.

`place_call`, `send_sms` and `send_email` need `recipient_consent` set to the JSON boolean `true`. Strings such as `"true"` and numbers such as `1` are refused before any request is sent.

A `place_call` or `send_sms` that reads like a sales or promotional message must set `message_type` to `marketing` and say in `consent_source` how the person agreed. Hail refuses one marked `informational`, and refuses a marketing message whose content shows the person did not agree to hear from you.

| Tool                           | Does                                                                                                                           |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------ |
| `place_call`                   | Originate an outbound phone call.                                                                                              |
| `get_call`                     | Fetch the current state and transcript of one call.                                                                            |
| `list_calls`                   | List recent calls (cursor-paginated).                                                                                          |
| `get_call_settings`            | Read the workspace call settings: caller language, recording, transcripts, time limit, AI line.                                             |
| `update_call_settings`         | Change them (owners and admins). `clear_fields` returns a value to its default.                                                |
| `send_sms`                     | Send an outbound SMS (recipient consent is required).                                                                          |
| `get_sms`                      | Fetch the current state of one SMS.                                                                                            |
| `list_sms`                     | List recent SMS messages (cursor-paginated).                                                                                   |
| `send_email`                   | Send an outbound email (supports `attachment_ids`).                                                                            |
| `upload_email_attachment`      | Upload a small file (under about 50 KB) as base64, get back a reusable id.                                                     |
| `create_file_upload`           | A one-time link to upload a file with `curl`: an email attachment or a knowledge document.                                     |
| `get_email`                    | Fetch one email's full record (body + inbound headers).                                                                        |
| `list_emails`                  | List emails (`direction="inbound"` for replies).                                                                               |
| `get_email_raw`                | Presigned URL for an inbound email's raw MIME.                                                                                 |
| `get_email_attachment`         | Presigned URL for one inbound attachment.                                                                                      |
| `get_email_events`             | Page through one email's event history.                                                                                        |
| `get_email_stats`              | Aggregate email counts for a time window.                                                                                      |
| `get_events`                   | Page through the event stream.                                                                                                 |
| `list_email_domains`           | List sending identities + the default `from` address.                                                                          |
| `whoami`                       | Identify the human behind the session (for `reply_to`).                                                                        |
| `list_contacts`                | List the org's contacts (members + manual contacts).                                                                           |
| `lookup_contact`               | Find one contact by name, email, or phone fragment.                                                                            |
| `create_contact`               | Add a manual contact: phone, email, or an extension on a connected phone system.                                               |
| `list_agents`                  | List saved agents.                                                                                                             |
| `get_agent`                    | Fetch one saved agent.                                                                                                         |
| `create_agent`                 | Save an agent that answers calls, texts and email. It gets its own email inbox ([agents](agents.md#email-inboxes)).            |
| `update_agent`                 | Change an agent. `clear_fields` removes optional values.                                                                       |
| `delete_agent`                 | Delete an agent. Destructive. Needs `confirm_name`.                                                                            |
| `add_knowledge_document`       | Add an uploaded file to the knowledge base agents answer from ([agents](agents.md#answer-from-your-documents-knowledge-base)). |
| `list_knowledge_documents`     | List knowledge documents, their status and tags; filter by one tag (read-only).                                                |
| `get_knowledge_document`       | Fetch one knowledge document and its tags. Poll it for `ready`; `held` true until a plan with the knowledge base (read-only).  |
| `set_knowledge_document_tags`  | Set every brand or every serial ID of a knowledge document, for owners and admins                                              |
| `find_knowledge_document_tags` | Find tags in the whole file of a very large document, in the background, for owners and admins                                 |
| `delete_knowledge_document`    | Delete a knowledge document, its file and pieces. Destructive. Needs `confirm_name`.                                           |
| `search_knowledge`             | Search the knowledge base the way agents do (read-only).                                                                       |
| `route_number`                 | Choose which agent answers a number.                                                                                           |
| `get_call_flow`                | Fetch a number's call flow: what happens when someone calls it (read-only).                                                    |
| `set_call_flow`                | Replace a number's whole call flow: an agent answers, a phone rings, or the agent hands over to a phone.                       |
| `delete_call_flow`             | Remove a number's call flow. The number stops taking calls until it gets an agent or a new flow.                               |
| `route_email_domain`           | Choose which agent answers an email address, and who it answers.                                                               |
| `list_email_inboxes`           | List the email inboxes of an email domain (read-only).                                                                         |
| `create_email_inbox`           | Add a named email inbox (like `support`) to an email domain, answered by its own agent ([agents](agents.md#email-inboxes)).    |
| `update_email_inbox`           | Rename an email inbox, or change its agent or who it answers.                                                                  |
| `delete_email_inbox`           | Delete an email inbox. Destructive. Needs `confirm_name`. Its mail then goes to the domain's agent.                            |
| `check_email_domain`           | Before adding a domain: does it already receive email, and which domain to use (read-only).                                    |
| `add_email_domain`             | Add a custom domain to send and receive email on. Returns the DNS records to publish.                                          |
| `get_email_domain`             | Fetch one email domain (read-only).                                                                                            |
| `check_email_domain_dns`       | Find the domain's DNS host and compare each record with what Hail needs (read-only).                                           |
| `verify_email_domain`          | Re-check a custom domain's DNS records and update its status.                                                                  |
| `set_email_domain_sending`     | Turn sending from a custom domain on or off. Off keeps the domain and its mail.                                                |
| `set_hail_mail_address`        | Change the hail-mail address: the workspace part, the name part, or no name (`<workspace>@<base>`).                            |
| `delete_email_domain`          | Delete a custom domain. Destructive. Needs `confirm_domain`. A domain that has sent email cannot be deleted.                   |
| `quote_numbers`                | Compare live carrier offers for a new number (read-only).                                                                      |
| `find_number_places`           | Turn what a person typed (a city, a nickname like NYC, a borough) into places with local numbers in stock (read-only).         |
| `list_number_regions`          | List the US/CA state codes `quote_numbers` takes as optional `region` (read-only).                                             |
| `acquire_number`               | Buy a quoted number. Spends money. Needs `confirm_total_cents`.                                                                |
| `create_pending_purchase`      | Buy a quoted number once its registration is approved. Spends money then. Needs `confirm_total_cents`.                         |
| `list_pending_purchases`       | List the numbers Hail buys on approval, with their state and the registration that buys each (read-only).                      |
| `update_pending_purchase`      | Change who answers a waiting one: `connect_agent_id`, `call_flow`, `clear_agent` or `clear_call_flow`.                         |
| `cancel_pending_purchase`      | Stop one, so the number is not bought. The registration stays.                                                                 |
| `list_numbers`                 | List the org's numbers (cursor-paginated).                                                                                     |
| `get_number`                   | Fetch one number.                                                                                                              |
| `release_number`               | Release a number. Destructive and permanent. Needs `confirm_e164`.                                                             |
| `list_verifications`           | List the org's verifications and their states (read-only).                                                                     |
| `get_verification`             | Fetch one verification and its `console_url`; poll it for `approved` (read-only).                                              |
| `cancel_verification`          | Cancel an `awaiting_review` one, dismiss a `rejected` one, or end an approved US SMS registration.                             |

### Sending a file

A tool call carries text only, so a file in base64 makes the model write every character into the call. That is slow and fails for most real files. `create_file_upload` returns a one-time link instead, and the agent's shell sends the bytes:

1. `create_file_upload`: `{"purpose": "email_attachment", "filename": "invoice.pdf", "content_type": "application/pdf"}`. The result has `id`, `upload_url`, `expires_at` (15 minutes) and a ready `curl` line.
2. Replace `FILE_PATH` in the `curl` line with the file's absolute path and run it. Keep the single quotes, so a file name cannot run as a command; write any `'` in the path as `'\''`. For `/home/agent/invoice.pdf`:

   ```bash
   curl --silent --show-error --globoff --upload-file '/home/agent/invoice.pdf' \
     'https://api.hail.so/v1/uploads/<id>?token=<token>'
   ```

   The link needs no key and works once. The response has `size_bytes` and `sha256`; compare them with the local file (`wc -c`, `shasum -a 256`).

3. Use the `id`: in `send_email`'s `attachment_ids` (`email_attachment`, 25 MB at most).
   For `knowledge_document` (PDF with text, DOCX, TXT, Markdown, CSV or XLSX, up to the link's `max_bytes`), pass the `id` to `add_knowledge_document`, then poll `get_knowledge_document` until `ready` or `failed`.

This needs a client with a shell (Claude Code, Codex, Cursor). Claude.ai web chat has none: there, only `upload_email_attachment` and base64 `files` work, for small files.

### Getting a number over MCP

1. `quote_numbers`: `{"country_code": "US", "capabilities": ["voice", "sms"]}`. Offers list `monthly_cents`, `setup_cents` and `quote_id`. Money is in cents. Quotes expire in 10 minutes.

   To find a local number in a place, start with what the person typed. `find_number_places`: `{"country_code": "US", "query": "nyc"}` returns places with local numbers in stock, best match first, such as `{"city": "New York", "region": "NY", "label": "New York, NY, USA"}`. Send that `city` and `region` to `quote_numbers` with `"number_type": "local"` and the same `capabilities` (both default to voice and SMS). When the place lookup names the city a borough belongs to, the place has that city (`"city": "New York"` for Brooklyn), with the borough in `label`. `incomplete: true` means the place lookup or a carrier did not answer, so the list may be short: search again in a moment.

   To pick a number by its digits, add `ends_with` or `contains` (2 to 10 digits, one of the two), alone, with `city`, or in the US and Canada with a 3-digit `area_code`: `{"country_code": "US", "number_type": "local", "area_code": "415", "ends_with": "2026"}`. A search returns a longer list. No offers means no free number has those digits now. To quote a number again after its quote expired, send its `e164` with the same `capabilities` and `number_type` as before, for example `{"country_code": "US", "number_type": "local", "capabilities": ["voice", "sms"], "e164": "+14155550123"}`. No offers means it is no longer available.

2. `acquire_number`: copy `quote_id`, `country_code` and `number_type` from the offer. Set `confirm_total_cents` to `monthly_cents + setup_cents`. For an offer with `monthly_cents: 115` and `setup_cents: 50`:

   ```json
   {
     "quote_id": "8b1f0c2e-0000-4000-8000-000000000001",
     "country_code": "US",
     "number_type": "local",
     "confirm_total_cents": 165
   }
   ```

   The server checks the total. If it differs from the quote, the call fails with 409 and nothing is charged. The result is the number plus an `idempotency_key`. To retry after a timeout, pass that key as `idempotency_key`.

3. `route_number`: `{"number_id": "<id>", "voice_agent_id": "<agent-id>"}`. Calls turn on for the agent if they were off.

Numbers from your own phone system show `source: "connected"` in `list_numbers` and `get_number`. Hail's team [connects phone systems](connect-phone-system.md) with you; MCP does not. Once checked, `route_number` routes it like any number, and `release_number` removes it from Hail only.

> **Warning:** `acquire_number` buys a real number. It charges the setup fee and the first month now, then renews monthly. The account balance is the only spending limit. Keep the human approval prompt on for this tool.

### Call flows: an agent, a phone, or both

A [call flow](call-flows.md) says what happens when someone calls a number. `set_call_flow` takes steps (`nodes`) and arrows (`edges`). The four starting flows:

| Flow                    | Arrows (from -> to, kind)                                                                             |
| ----------------------- | ----------------------------------------------------------------------------------------------------- |
| AI agent answers        | `start -> agent` (`next`)                                                                             |
| Ring my phone           | `start -> ring` (`next`), `ring -> end` (`no_answer`)                                                 |
| AI first, then my phone | `start -> agent` (`next`), `agent -> ring` (`handover`)                                               |
| My phone, then AI       | `start -> ring` (`next`), `ring -> agent` (`no_answer`), `ring -> agent` (`failed`, for a busy phone) |

To have the agent hand calls over to Sam Lee:

1. `create_contact`: `{"name": "Sam Lee", "phone_e164": "+12025550142"}`. Keep the `id`. A workspace member from `list_contacts` has an id like `member:<user_id>`.
2. Check Sam's phone with a code. MCP has no tool for this step. Use the [CLI](cli.md) or `POST /v1/phone-checks` in the [API](https://github.com/hail-hq/hail/blob/main/openapi/openapi.yaml):

   ```bash
   hail phone-checks start +12025550142 --method sms
   hail phone-checks confirm <check-id> <code>
   ```

3. `set_call_flow`, for a number with no call flow yet (leave out `version`):

   ```json
   {
     "number_id": "<number-id>",
     "nodes": [
       { "key": "start", "kind": "start" },
       { "key": "agent", "kind": "agent", "agent_id": "<agent-id>" },
       {
         "key": "ring",
         "kind": "ring",
         "targets": ["<contact-id>"],
         "ring_seconds": 25
       }
     ],
     "edges": [
       { "from_key": "start", "to_key": "agent", "kind": "next" },
       { "from_key": "agent", "to_key": "ring", "kind": "handover" }
     ]
   }
   ```

To change a flow, start from `get_call_flow`. A save replaces the whole flow, so send back every field (settings and `layout` too) with the `version` it returned. A stale `version` returns an error: get the flow again. A broken flow returns every broken rule at once, each with its step's key. A person whose phone is not confirmed (step 2) is saved and skipped: the ring step lists them in `skipped_targets`, the rest of the flow works, and Hail rings them once the phone is confirmed.

`delete_call_flow` removes the flow, and the number stops taking calls until it gets an agent or a new flow. To stop ringing a phone but keep the agent answering, save the flow with only `start -> agent` instead.

### Buying a number that needs verification

Some numbers, for example a UK mobile, need a carrier check of the person or company first. `quote_numbers` marks those offers `readiness: "verification_required"`. The check asks for identity documents, so the user files it in the Hail console, not in the chat:

1. `quote_numbers`: `{"country_code": "GB", "number_type": "mobile"}`. The result has `register_url`, the console's number page for that country and type.
2. The user opens `register_url`, picks the offer and fills in the registration form there. The console reads their documents and files the registration with the carrier. Until their plan or credit covers setup and the first month, the papers are saved on hold (`state: "draft"`, `waiting_for_credit: true`). Once the user gets a plan or adds `credit_needed_cents`, they are sent to the carrier by themselves.
3. `list_verifications` or `get_verification`: `{"verification_id": "<id>"}` shows the `state`. Poll every few minutes to hours, not every few seconds. Review takes business days.
4. On `approved`: `quote_numbers` again. The offer is now `ready`. An offer with `reverification: true` needs another registration, so pick a `ready` one. Then `acquire_number` and `route_number` as above. When more than one registration is approved, each entry in the offer's `verifications` has a `subject_name`. Show the user the names and pass the chosen `id` as `verification_id` to `acquire_number`.
5. On `rejected`, or when a registration waits on the user (a carrier code with `confirmation: "code"`, or `step: "needs_information"`), the user fixes it at the registration's `console_url`. `cancel_verification` dismisses a rejected one.

To let Hail buy the number by itself on approval, call `create_pending_purchase` after step 1: `{"quote_id": "<quote_id>", "subject_type": "person", "confirm_total_cents": 1200}`, with the offer's `setup_cents + monthly_cents`. It charges nothing now. Add `connect_agent_id` to name the agent that answers the number's calls and texts once it is bought. To ring a person's phone, first or alone, add `call_flow` with the `nodes` and `edges` of `set_call_flow`: the agent then answers the texts only. `update_pending_purchase` changes either one while the purchase waits. Once the registration is approved, Hail buys the number, or the closest one of the same type at that price or less, and charges the workspace's credits. The user still files the registration at `register_url`. With none filed for this number, an approval the workspace already has buys it after 24 hours. `list_pending_purchases` shows `waiting`, `bought` or `stopped`; `cancel_pending_purchase` stops one.

US texting registrations (`purpose: "sms"`) work the same way: the user files them in the console, and `list_verifications` with `purpose: "sms"` follows them. A registration with `waiting_for_credit: true` files its campaign once the credit covers the review fee. Its `credit_needed_cents` is its own share of the credit still needed, so the user adds the sum of `credit_needed_cents` over those rows.

## Claude.ai (web)

1. **Customize → Connectors → + Add → Add custom connector**
2. Name: `Hail`. Server URL: `https://mcp.hail.so`
3. Click **Add**, then **Connect**. Click **Allow** in the browser tab that opens.

That is all. There is no API key field.

## ChatGPT (web)

ChatGPT adds custom MCP servers from Plugins. You do not need to turn on Developer Mode.

1. **Plugins → + → Add custom MCP server**
2. Name: `Hail`. Under **Connection**, paste `https://mcp.hail.so`. Select **OAuth**.
3. Review the warning, select **I understand and want to continue**, then **Create as a plugin**.
4. Install the plugin. In a new chat, type `@` and select Hail. ChatGPT guides you through the OAuth consent on the first call.

On ChatGPT Business, an admin or owner adds the server.

## Other clients

The [client picker](https://hail.so/mcp) has setup snippets for Cursor, Gemini, Windsurf, Copilot, Zed, Raycast, and Claude Desktop. All follow the same shape: paste the URL, then click Allow.

## Connected apps

Each cloud client that you connect appears as a row at [`hail.so/console/apps`](https://hail.so/signin?next=%2Fconsole%2Fapps). Revoke deletes the consent and every active access and refresh token for that client. The client's next tool call returns 401 and runs OAuth again from the start.

Access tokens last 30 days, and refresh tokens last 180 days. In practice, you authorize each client again approximately every six months. The consent screen opens, you click **Allow**, and the client continues.

## Self-host

Self-hosted deployments do not use OAuth. Set `HAIL_API_KEY` and send it as a bearer token:

```sh
curl -H "Authorization: Bearer ${HAIL_API_KEY}" http://localhost:8081/
```

The MCP service selects its auth mode from env at boot. For the full env-var contract, refer to the [MCP modes table in the operations runbook](./self-host/operations.md#mcp-modes) (`HAIL_AUTH_URL` for cloud, `HAIL_API_KEY` for self-host, mutually exclusive).

## Stdio

For hosts that require stdio, run the entry point in the self-hosted MCP container. From your Hail checkout:

```sh
docker compose run --rm -T mcp python -u -m hailhq.mcp.stdio
```

The container reads `HAIL_API_KEY` from `.env` and calls the API at `http://api:8080`.
`HAIL_AUTH_URL` must be empty in `.env`, not only in your shell: stdio reads `.env` and refuses to start when it is set.
Stdio uses the same tools as the HTTP service.
