# Agents

An agent is a saved brain: instructions, greeting, AI line, voice, tools and
limits.

A number routes its incoming calls to one agent and its incoming texts
to one agent. `POST /calls` can place outbound calls with the same agent.

```bash
# 1. Save an agent.
curl -X POST "$HAIL_API_URL/v1/agents" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' -d '{
    "name": "Front desk",
    "system_prompt": "You are the front desk of Acme Dental. Book, change or cancel appointments.",
    "first_message": "Thanks for calling. Are you booking, changing, or cancelling an appointment?",
    "voice_config": {"language": "en"}
  }'
# → {"id": "a1b2...", ...}

# 2. Point a number at it. Calls and texts to the number are now answered.
curl -X PATCH "$HAIL_API_URL/v1/numbers/$NUMBER_ID" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"voice_agent_id": "a1b2...", "sms_agent_id": "a1b2..."}'

# 3. Or place an outbound call with it.
curl -X POST "$HAIL_API_URL/v1/calls" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"to": "+14155550100", "agent_id": "a1b2...", "recipient_consent": true}'
```

CLI: `hail agents create "Front desk" --prompt-file ./front-desk.md`, then
`hail numbers route <number-id> --calls <agent-id> --texts <agent-id>`.
Restrict tools with `hail agents update <id> --tools send_sms`; allow
all again with `hail agents update <id> --all-tools`. Some tools stay on
every call, whatever the list says: `end_call` (hang up), `extend_call`
(add time to the call), `send_dtmf` (keypad presses),
`wait_for_other_party` (stay quiet while the other person checks
something), plus `opt_out_of_calls` on calls Hail places (save that the
person does not want calls again; see [do-not-call requests](call-controls.md#do-not-call-requests)). `search_knowledge` (search your documents again) is on
whenever the agent answers from the knowledge base. Hail's settings guide is added when a workspace member is on
the line (their profile phone number matches); other callers get a short
apology instead of setup steps. The agent's
[HTTP tools](#call-your-api-http-tools) and
[connected tools](#connect-your-own-tools-integrations) stay on with any list too.

A call with `agent_id` takes the agent's settings for every field the
request leaves out. `voice_config` merges key by key: a request that keeps
the agent's `language` and names no voice keeps the agent's voice. A new
`language` uses that language's default voice.

### Call new leads with one agent

Save one agent for lead calls, then place each call with `agent_id` and
the lead's details in `context`. The agent keeps its own instructions and
reads `context` as facts about this call: who it calls and why.

```bash
curl -X POST "$HAIL_API_URL/v1/calls" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "to": "+14155550100",
    "agent_id": "a1b2...",
    "context": "Sam Lee filled in the quote form on the website: a kitchen remodel, budget about $20k, wants to start in March.",
    "message_type": "marketing",
    "consent_source": "Quote form on the website",
    "recipient_consent": true
  }'
```

Any tool that can send an HTTP request runs this when a lead comes in:
the server behind your web form, your CRM, or an automation in Zapier, Make
or n8n. Send it from a server, never from code in a web page: anyone who
opens the page can read the API key in it. The same call
works over MCP (`place_call` with `agent_id` and `context`), the CLI
(`hail call +14155550100 --agent <agent-id> --context "..."`) and the SDK
(`client.calls.create(..., agent_id=..., context=...)`).

A call to someone who asked about your offer reads as sales, so send
`message_type: "marketing"` and say where they agreed to hear from you in
`consent_source`. Hail checks the instructions and `context` before it
dials, and refuses a sales call marked informational.

For a regional accent (British, Australian, Canadian, Irish, Indian, New
Zealand or South African English; Spanish from Spain, Mexico or Argentina;
Portuguese from Brazil or Portugal; French from France or Canada), keep
`language` as the base code (`en`, `es`, `pt`, `fr`) and pick one of that
accent's voices from `ACCENTS` in
[`approved_voices.py`](https://github.com/hail-hq/hail/blob/main/core/hailhq/core/approved_voices.py):

```json
{
  "voice_config": {
    "language": "en",
    "voice_id": "en-gb-csagent-10",
    "voice_provider": "gemini"
  }
}
```

MCP: `list_agents`, `get_agent`, `create_agent`, `update_agent`, `delete_agent`, `route_number`, and `place_call(agent_id=...)`.
SDK: `client.agents.create(...)`, `client.numbers.route(...)`.

Schemas: `AgentCreate`, `AgentUpdate`, `AgentResponse`, `PhoneNumberRoutingUpdate`
in [`openapi/openapi.yaml`](../../openapi/openapi.yaml).

Fields you can set per call, how a call ends, and the events your app gets:
[Call controls](call-controls.md).

## Who the agent can email

`send_email` reaches addresses you have on file, by name: your team members and
your saved contacts (`POST /v1/contacts`, MCP `create_contact`). A name shared by
two people, or not on file, sends nothing, and both get the same answer.

When a caller says "email me", the agent sends to the email saved for the caller's
number: in your contacts, else in your connected help desk. It never falls
back to a name. With no email on file, the agent asks the caller to spell their
address, reads it back, and sends there after a yes. Caller ID picks a saved
address, and caller ID can be faked, so:

- Each email to the caller has a fixed subject start, first line and footer that
  say it was sent because of a phone call with your organization. They are in
  the call's language.
- If the agent uses the caller's saved name and it would reach someone else,
  nothing is sent.
- One call sends at most 3 emails.
- An address the caller says gets a footer that says someone gave it on a call.
  It never replaces an address you have on file for the caller.

When the agent also answers an email address (see [Answer email with an agent](#answer-email-with-an-agent)),
the email to the caller comes from that address, so the caller's reply reaches
the agent and it answers from the same instructions and documents. This works
under `members` too. A text works the same way when the number that sends it
routes texts to the agent.

The words `me` and `caller` (in email also `sender` and `you`) always mean the
person the agent talks to, never a contact with that name. In an email conversation, "email me"
goes to the sender, whose address is proven by DMARC. Apart from the caller's own address on a
call, the agent never emails an address someone says or types. It answers that it can only
email addresses on file, to prevent spam.

## Email a summary after each call

Hail emails the people you list a short summary after each call the agent
takes or places. The summary says what the other person asked for or agreed to,
any message or booking, and the next step. The email also has the number,
the time, the length and a link to the call in the console. List team members
(`member:<user id>`) or saved contacts with an email address, as `GET /contacts`
shows them. The emails are off until you list someone.

In the console, open the agent, find **After each call** and turn on **Email me a
summary** to put yourself on the list, then press **Save**. To email other people
too, use the API, CLI or MCP. They replace the whole list, so send everyone on it,
yourself included.

You can also get call results another way:

- **In your own app:** the [`call.summarized` webhook](webhooks.md#call-summarized)
  sends the transcript and a short summary.
- **In your CRM or help desk:** your agent adds notes there during the call, with
  its [connected tools](#connect-your-own-tools-integrations) or an
  [HTTP tool](#call-your-api-http-tools) for any system with an API.

```bash
curl -X PATCH "$HAIL_API_URL/v1/agents/$AGENT_ID" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' -d '{
    "call_summary_to": ["member:6f1c2a9e-3b7d-4c51-9a8e-2d4f6b1e0c37"]
  }'
```

CLI: `hail agents update <id> --summary-to "member:<user-id>"` (repeat the flag
for more people; `--no-summary` stops the emails). MCP:
`update_agent(agent_id, call_summary_to=[...])` replaces the list, and `[]`
stops the emails.

- Each person gets one email per call, from your sender (see
  [Who the agent can email](#who-the-agent-can-email)), billed like any email.
- Calls that ended before you turned the emails on get no email.
- A member who left the workspace, or a contact without an email address, gets
  nothing.

## Hand over to a person

Let the agent pass a live call to a person you picked: a team member with a
phone number, or a contact. Use the `id` that `GET /contacts` (or
`hail contacts list`) shows: a contact's uuid, or `member:<user id>` for a
team member.

```bash
curl -X PATCH "$HAIL_API_URL/v1/agents/$AGENT_ID" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' -d '{
    "handover_contacts": [
      {"contact_id": "member:6f1c2a9e-3b7d-4c51-9a8e-2d4f6b1e0c37", "note": "sales questions"},
      {"contact_id": "'"$CONTACT_ID"'", "note": "billing questions or an angry caller"}
    ]
  }'
```

CLI: `hail agents update <id> --handover "member:<user-id>=sales questions"`
(repeat the flag for more people; `--no-handover` clears the list).
MCP: `create_agent(handover_contacts=[{"contact_id": "...", "note": "..."}])` sets the list;
`update_agent(agent_id, handover_contacts=[...])` replaces it, and `[]` removes every contact.

To ring your phone on calls to a number, with or without your AI agent first, use a [call flow](call-flows.md).

- Each person needs a phone number in a country Hail sells
  numbers in. A team member must belong to the organization; one who leaves
  it is skipped and cannot be dialed. It must pass the do-not-call and premium-rate checks, on save
  and again before dialing. `note` is 1-200 characters and tells the agent
  when to hand over.
- The agent gets the `transfer_call` tool. If `tools` is a list, saving
  contacts adds `transfer_call` to it and clearing them removes it; `null`
  (all tools) stays `null`. The agent never sees a phone number.
- The contact sees your Hail number as caller ID.
- On a call to a [connected phone system](connect-phone-system.md), a contact
  can be an extension (`extension` on [`POST /contacts`](../../openapi/openapi.yaml)).
  Hail dials it through your phone system, and the person sees the caller's own number.
- The contact has 30 seconds to answer. If not, the agent comes back and
  offers to take a message. While it rings the agent keeps listening: the
  caller can say stop, or ask for someone else, and the agent hangs up the
  ringing phone (`cancel_transfer`, which comes with `transfer_call`).
- While the phone rings, the contact gets a text from your Hail number and
  an email with the caller's number and the reason (links, emails and phone
  numbers removed), once per call. A text from a US number to a US number
  needs an approved US SMS registration; without one the call still rings,
  with no text. The email needs a verified email domain and an email on the
  contact (a team member's login email); without one, no email.
- A plain forward: when the phone picks up, the two people are connected
  and the agent stops listening and speaking. It says nothing to the
  contact. If voicemail answers, the caller hears it and can leave a
  message. If nobody on the contact's side makes a sound for 15 seconds
  (some mailboxes answer in silence), or the line hangs up within 10
  seconds of its first sound (a carrier message), the agent hangs up that
  line and comes back to the caller. Code: [`handover_watch.py`](../../voicebot/hailhq/voicebot/handover_watch.py).
  Once connected, if either side hangs up, the call ends.
- `max_duration_seconds` stops applying once the contact answers.
  `handover_max_duration_seconds` (60..3600, default 1800 = 30 minutes;
  CLI `--handover-max-minutes`) counts from the answer. When it is reached
  the agent says goodbye and the call ends for both people. Either person
  can hang up sooner. On Hail's cloud the limit is also cut to the minutes
  your credits pay for. A handover is refused when your credits leave less
  than one minute of talk, after about 40 seconds for the pickup check and
  10 seconds for the goodbye.
- Billed as one call at the normal voice rate. The text and the email to the
  contact are billed as a normal SMS and email.
- Sends a [`call.transferred`](webhooks.md) webhook once someone on the
  contact's side has spoken and stayed on the line for 10 seconds.
- `PATCH` with `[]` clears the list; omit the field (or send `null`) to leave it.

## Answer in the caller's language

Your agent speaks each call in its `voice_config.language`. Turn on
`follow_caller_language` for an agent whose callers switch languages: when
the caller speaks a whole turn in another language the call can hear and
speak, your agent answers in that language, spoken by a voice for it.

```bash
hail agents update <agent_id> --follow-caller-language
```

API: `PATCH /v1/agents/{id}` with `{"follow_caller_language": true}`. It is
off by default, because speech recognition hears one language best.
`follow_caller_language` on `POST /calls` sets it for one call (CLI:
`hail call --follow-caller-language`). Calls without an agent use the
[workspace call setting](call-controls.md#workspace-call-settings) (CLI:
`hail call settings set --follow-caller-language`).
[Languages](languages.md#calls-in-more-than-one-language) lists the call
languages it covers.

## Call time limit

`max_duration_seconds` (60..3600, CLI `--max-minutes`) limits each call.
Shortly before the limit, your agent is reminded to finish the task and
confirm the details it still needs, such as a reference number, an amount
or a date. When the task needs more time, your agent adds it with the
`extend_call` tool, after asking the other person how long they need or
on its own judgment. At the limit your agent says goodbye and the call
ends.

- Added time is billed like the rest of the call. On Hail's cloud it is
  added only when your credits or plan minutes pay for it.
- Time cannot be added once the call was transferred to a person. When a
  handover contact answers, the handover limit applies.

## Call your API (HTTP tools)

Let the agent call any API in the middle of a call, text or email: one you write
for Hail, for example to look up an order, or [any other](#call-any-api), for
example to book a time in a calendar. Hail sends the arguments the model
chose, signed, and gives the answer back to the model.

```bash
curl -X PATCH "$HAIL_API_URL/v1/agents/$AGENT_ID" -H "Authorization: Bearer $HAIL_API_KEY" \
  -H 'Content-Type: application/json' -d '{
    "http_tools": [{
      "name": "lookup_order",
      "description": "Look up an order by its number. Use it when the caller asks where an order is.",
      "url": "https://api.example.com/hail/orders",
      "parameters": {
        "type": "object",
        "properties": {"order_number": {"type": "string", "description": "The order number."}},
        "required": ["order_number"]
      },
      "headers": {"Authorization": "Bearer sk_live_example"},
      "timeout_seconds": 5,
      "wait_message": "One moment, let me check."
    }]
  }'
# → {..., "http_tools": [...], "http_tool_secret": "hts_..."}  (store the secret now)
```

CLI: `hail agents update <id> --http-tools-file ./tools.json` (a JSON array;
`--no-http-tools` clears it), `hail agents rotate-tool-secret <id>`.
To edit HTTP tools, open the agent in the console and choose **HTTP tools**.
MCP does not set or show them; its agent results link to the agent's console page (`console_url`).
SDK: `client.agents.create(..., http_tools=[...])`, `client.agents.rotate_tool_secret(id)`.
Schema: `HttpToolIn` in [`openapi/openapi.yaml`](../../openapi/openapi.yaml).

Your endpoint receives:

```json
{
  "id": "6b0e…",
  "type": "tool.call",
  "created_at": "2026-11-18T10:00:00+00:00",
  "tool": "lookup_order",
  "arguments": { "order_number": "A1001" },
  "agent_id": "a1b2…",
  "organization_id": "…",
  "channel": "call",
  "call_id": "0d9c…",
  "sms_id": null,
  "email_id": null
}
```

`channel` is `call`, `sms` or `email`; the matching id is the call, or the
inbound text or email the agent is answering. Headers: `X-Hail-Signature`,
`X-Hail-Tool` (the tool name), `X-Hail-Request` (the `id`), and your own
static headers. Verify the signature exactly like a
[webhook](webhooks.md#verify-the-signature-python), with the agent's
`http_tool_secret`:

```python
import hashlib, hmac, time

def verify(secret: str, signature_header: str, raw_body: bytes) -> bool:
    parts = dict(p.split("=", 1) for p in signature_header.split(","))
    if abs(time.time() - int(parts["t"])) > 300:  # refuse old requests
        return False
    mac = hmac.new(secret.encode(), f"{parts['t']}.".encode() + raw_body, hashlib.sha256)
    return hmac.compare_digest(mac.hexdigest(), parts["v1"])
```

### Call any API

Set `"body_mode": "arguments"`. Hail then sends the model's arguments alone,
without its own object around them. `method` is `GET`, `POST` (the default),
`PUT` or `PATCH`.

| `method`               | `body_mode`                     | What Hail sends                                | What `X-Hail-Signature` signs |
| ---------------------- | ------------------------------- | ---------------------------------------------- | ----------------------------- |
| `POST`, `PUT`, `PATCH` | `envelope` (default)            | the object above, as JSON                      | the body                      |
| `POST`, `PUT`, `PATCH` | `arguments`                     | the arguments, as JSON                         | method, url, body             |
| `GET`                  | `arguments` (default, and only) | the arguments, added to the url's query string | method, url                   |

With `arguments`, the signed text starts with a line that holds the method and
the full url, query string included, so a signature made for one url is refused
at another. An API you did not write ignores `X-Hail-Signature`. To check it on your own
API, pass that line and the body to the same `verify`. `url` is the address your
server receives, so one without a path ends in `/`:

```python
verify(secret, signature_header, f"{method} {url}\n".encode() + raw_body)
```

Example: Northgate Dental's agent books visits in a Cal.com calendar. One tool
finds free times, the other books one.

```json
{
  "http_tools": [
    {
      "name": "find_times",
      "description": "Find free times for a visit. Ask for 1 or 2 days at a time. Times are in UTC: say them in the caller's time zone.",
      "method": "GET",
      "url": "https://api.cal.com/v2/slots?username=northgate-dental&eventTypeSlug=checkup",
      "parameters": {
        "type": "object",
        "properties": {
          "start": {
            "type": "string",
            "description": "First day, like 2027-03-01."
          },
          "end": {
            "type": "string",
            "description": "Last day, like 2027-03-02. At most 1 day after start."
          }
        },
        "required": ["start", "end"]
      },
      "headers": { "cal-api-version": "2024-09-04" },
      "wait_message": "One moment, let me check the calendar."
    },
    {
      "name": "book_visit",
      "description": "Book a time that find_times returned, after the caller agrees to it.",
      "method": "POST",
      "url": "https://api.cal.com/v2/bookings",
      "body_mode": "arguments",
      "parameters": {
        "type": "object",
        "properties": {
          "start": {
            "type": "string",
            "description": "The start value from find_times, copied exactly. Do not change the time zone."
          },
          "username": { "type": "string", "enum": ["northgate-dental"] },
          "eventTypeSlug": { "type": "string", "enum": ["checkup"] },
          "attendee": {
            "type": "object",
            "properties": {
              "name": { "type": "string" },
              "email": {
                "type": "string",
                "description": "Their email. If your instructions or this conversation already give it, use it without asking."
              },
              "timeZone": {
                "type": "string",
                "description": "Their time zone, like America/New_York."
              }
            },
            "required": ["name", "email", "timeZone"]
          }
        },
        "required": ["start", "username", "eventTypeSlug", "attendee"]
      },
      "headers": { "cal-api-version": "2026-02-25" },
      "timeout_seconds": 10
    }
  ]
}
```

The calendar sends the invitation to `attendee.email`. When you place the call,
put what you already know (name, email, time zone) in its instructions, and the
agent books without asking for it.

With `arguments`, Hail helps the model send a request the API accepts:

- **Fixed values.** A property whose `enum` has one choice (`username` above) is
  filled in by Hail, and the model never sees it. For a `GET`, you can also put
  it in the `url`'s query string.
- **Only what you declared.** A value that is not in `parameters` is left out.
- **Checked first.** When a required value is missing, has the wrong type or
  breaks a limit (`maximum`, `maxLength`),
  Hail sends nothing and tells the model which one, so it can ask and try again.
- A `GET` takes text, numbers, booleans and lists of them. A list repeats its
  name (`tag=a&tag=b`), and an empty text is left out.

There is no `DELETE`: a tool's `url` is fixed, and APIs name the thing to delete
in the path.

### Rules and limits

- `name`: a letter, then letters, digits or `_`;
  built-in tool names are refused. `parameters`: a JSON Schema of type
  `object` (the supported keywords are listed on `HttpToolIn`).
- `url` must be `https` and resolve to public addresses. Private, loopback,
  link-local and carrier-NAT addresses are refused on save and checked again
  on every request, at connect time. Redirects are not followed.
  A `url` whose host is private or does not resolve gets a 422 on save with
  the same text either way: `URL host is private or could not be resolved`.
- `headers` are stored encrypted; responses show only `header_names`. A
  `PATCH` replaces the whole list; a tool sent without `headers` keeps the
  saved headers of the tool with the same name, and `{}` removes them.
  `method` and `body_mode` left out keep their saved values too.
  Saved headers are kept only while the `url` keeps its scheme, host and
  port; a `url` on a new host needs `headers` again (422 otherwise).
  A renamed tool is a new tool: send its `headers` again.
- Answer with JSON or text. The model gets up to 4,000 characters. A longer
  answer is cut, with a note that tells the model the rest is missing and, for a
  lookup, to ask for less: say in `description` how much to ask for (a calendar with a time
  every 15 minutes fills about 2 days). A non-2xx
  status, a timeout (`timeout_seconds`, 1..10, default 5) or an unreachable
  host gives the model a short error; the call goes on.
- `wait_message` is said on calls while Hail waits, not in texts or email.
- HTTP tools are on whatever `tools` says; `tools` lists built-in tools only.
- A request can repeat when a text or email reply is retried, with a new
  `id`, and the arguments can differ the second time. Make lookups safe to
  run twice. For a tool that changes something, check on your side whether
  that change (for example, the same order number) was already made for that
  `sms_id` or `email_id`. With `body_mode: "arguments"` nothing in the request
  names the text or email, so Hail does this for you: a `POST`, `PUT` or `PATCH`
  that may have gone through is not sent again when the reply is retried.
- `http_tool_secret` is returned once: on the first save with HTTP tools, and
  by `POST /v1/agents/{id}/rotate-tool-secret`. Live calls keep the secret
  they started with.
- The server needs `HAIL_PROVIDER_SECRET_KEY` (self-host); without it, saving
  HTTP tools returns 503.
- Code: [`http_tool.py`](../../core/hailhq/core/agent_tools/http_tool.py).

## Connect your own tools (integrations)

Your agent works in the tools your business already uses, like your help desk
or your calendar, on calls, texts and email. Connect a tool once, then turn its
tools on for each agent. Not in the list? Ask for it on the Integrations page
and we connect it for you, or call any system with an API through an
[HTTP tool](#call-your-api-http-tools).

```bash
# 1. Connect: in the console, open Integrations, type the tool's name, click
#    Connect and sign in. The API steps, with the id from the catalog:
curl "$HAIL_API/v1/integrations/catalog?q=<name>" -H "Authorization: Bearer $HAIL_KEY"
curl -X POST "$HAIL_API/v1/integrations/<id>/connect-session" -H "Authorization: Bearer $HAIL_KEY"
# → {"token": "...", "expires_at": "..."}
#    The console opens the sign-in window with the token, then saves the
#    connection from its connect event:
curl -X POST "$HAIL_API/v1/integrations/<id>/connections" -H "Authorization: Bearer $HAIL_KEY" \
  -H "Content-Type: application/json" \
  -d '{"connection_id": "<connectionId>", "integration_key": "<providerConfigKey>"}'

# 2. Turn its tools on for an agent (console: the agent's Tools section). Each
#    connection lists its tool names in "tools":
curl "$HAIL_API/v1/integrations/connections" -H "Authorization: Bearer $HAIL_KEY"
curl -X PATCH "$HAIL_API/v1/agents/<id>" -H "Authorization: Bearer $HAIL_KEY" \
  -H "Content-Type: application/json" -d '{"integration_tools": ["<tool name>"]}'
```

- They live in `integration_tools`, apart from `tools`: an agent with every
  built-in tool (`tools: null`) keeps getting new built-in tools.
  MCP does not set them: use the console, API, CLI or SDK.
- Integrations come with the Pro, Business and Enterprise plans.
- Disconnect with `DELETE /v1/integrations/connections/{id}`. Agents stop
  using the tools at once.
- Code: [routes](../../api/hailhq/api/routes/integrations.py),
  [catalog](../../core/hailhq/core/integrations/catalog.py).

## Use your help desk (Zendesk)

Connect your Zendesk once, then let each agent find the caller's tickets,
open tickets and add notes, on calls, texts and email.

```bash
# Connect it (id "zendesk") as above, with a sign-in or an API token. Then:
curl -X PATCH "$HAIL_API/v1/agents/<id>" -H "Authorization: Bearer $HAIL_KEY" \
  -H "Content-Type: application/json" \
  -d '{"integration_tools": ["zendesk_find_tickets", "zendesk_create_ticket", "zendesk_update_ticket"]}'
```

- `zendesk_find_tickets`: the person's newest tickets (number, subject, status).
- `zendesk_create_ticket`: a new ticket with the person as requester. Hail
  creates the Zendesk user when there is none.
- `zendesk_update_ticket`: an internal note on one of the person's tickets.
- The person is the caller (or who the agent called), the sender of the text,
  or the sender of the email. Hail reads their number or address from the
  conversation; the model never chooses whose tickets to read.
- Anyone on your Contacts list with both a phone number and an email (a
  saved contact or a team member) has their tickets from both found and
  updated, on calls, texts and email. A caller's new ticket goes to their
  email's Zendesk user, so replies reach their email inbox.
- With the tools on, the agent already knows when to use them: it checks the
  person's tickets before asking them to repeat a problem, adds to an open
  ticket instead of opening another, asks only what the team still needs
  before filing a new request (never how to reach them, since their number or
  email is linked), and speaks of their request, not of tickets or your help
  desk.
  Write your own rules in the agent's instructions (for example which
  requests need a ticket); they win when they differ.
- Code: [`zendesk.py`](../../core/hailhq/core/agent_tools/zendesk.py).

## Book appointments in your calendar (Google, Outlook)

Connect your Google Calendar or Outlook Calendar once, then let an agent see
when you are busy and book the time a caller agrees to, on calls, texts and
email.

```bash
# Connect it (id "google_calendar" or "outlook_calendar") as above. Then turn
# the tools on, and say when you take bookings in the instructions.
curl -X PATCH "$HAIL_API/v1/agents/<id>" -H "Authorization: Bearer $HAIL_KEY" \
  -H "Content-Type: application/json" \
  -d '{"integration_tools": ["google_calendar_find_times", "google_calendar_book"],
       "system_prompt": "You book appointments for Northgate Dental. Book Monday to Friday, 9:00 to 17:00, 30 minutes each."}'
```

- `<calendar>_find_times`: the busy times on your main calendar for one or
  more days (up to 14), in your time zone. Every other time is free.
- `<calendar>_book`: books a free time on your main calendar. The event has
  what the appointment is for, the person's name when they gave it, and their
  phone number or email address from the conversation. Nobody is invited, so
  your calendar sends no email.
- Your time zone is the one of your number in the conversation (for email,
  the agent's first number). For a number with no single zone (a US
  toll-free number) it is your Google calendar's own zone. The agent books
  in that local time, so a day the clocks change books the hour it offered.
  With no zone from either, the agent asks which time zone the caller means
  and books with that offset.
- Before it books, Hail checks the time is still free, one booking at a time
  per calendar. A retried booking in the same call, text or email finds the
  event it made and never books twice, and a text or email reply that is
  retried knows what it already booked.
- A booking needs the person's phone number or a verified email address, so
  your team can reach them. Without one (a withheld caller ID), the agent
  takes the request instead.
- With the tools on, the agent checks the calendar before it offers a time,
  offers only free times inside the hours your instructions give, and says a
  time is booked only after the calendar confirms it. Write your booking
  hours and the appointment length in the agent's instructions.
- Code: [`calendar.py`](../../core/hailhq/core/agent_tools/calendar.py),
  [calendar requests](../../core/hailhq/core/integrations/calendar.py).

## Save leads and book in your CRM (GoHighLevel)

Connect your GoHighLevel account once, then let each agent know returning
customers, save new leads and book appointments, on calls, texts and email.

```bash
# Connect it (id "highlevel") as above. Then:
curl -X PATCH "$HAIL_API/v1/agents/<id>" -H "Authorization: Bearer $HAIL_KEY" \
  -H "Content-Type: application/json" \
  -d '{"integration_tools": ["highlevel_find_contact", "highlevel_add_note", "highlevel_find_times", "highlevel_book"]}'
```

- `highlevel_find_contact`: whether the business knows the person, and their
  next appointments. On a call or a text, the agent first asks for their full
  name and shares appointments only when it is the name on the contact.
- `highlevel_add_note`: a note on the person's contact with what they need. A
  new person is added as a contact first.
- `highlevel_find_times`: the free times of one of your GoHighLevel calendars,
  for up to 14 days. Your calendar's own hours, length and notice apply.
- `highlevel_book`: books one of those free times for the person. Your own
  GoHighLevel confirmations and reminders go out as for any other booking.
- The person is the caller (or who the agent called), the sender of the text,
  or the sender of the email. Hail reads their number or address from the
  conversation; the model never chooses whose contact to read.
- A saved contact's details are never changed. A booking retried in the same
  call, text or email is never made twice.
- Agencies: tick the sub-accounts in the sign-in window. With more than one,
  pick the account your agents work in on the Integrations page, or by API:

  ```bash
  curl "$HAIL_API/v1/integrations/connections/<id>/accounts" -H "Authorization: Bearer $HAIL_KEY"
  curl -X PATCH "$HAIL_API/v1/integrations/connections/<id>" -H "Authorization: Bearer $HAIL_KEY" \
    -H "Content-Type: application/json" -d '{"account_id": "<account id>"}'
  ```

- Disconnecting also uninstalls Hail from that one account.
- With several calendars, name in the agent's instructions which one fits
  which request.
- Code: [`highlevel.py`](../../core/hailhq/core/agent_tools/highlevel.py),
  [requests](../../core/hailhq/core/integrations/highlevel.py).

## Answer from your documents (knowledge base)

Give an agent your manuals, datasheets, FAQs and part lists. It answers calls, texts and email from them, in the caller's language.

```bash
# 1. Upload a file (CLI: one command does the upload link, the PUT and the add).
hail knowledge add northgate-ns5000-manual.pdf
# → ✓ Document added: 6f1c...  Status: pending

# 2. Wait until it is ready.
hail knowledge get 6f1c...
# → Status: ready  Pieces: 42

# 3. Check what your agents will find. Every agent answers from your documents
#    unless you turn it off (hail agents update <agent_id> --knowledge=false).
hail knowledge search "what does error E-204 mean"
```

The knowledge base comes with the Pro, Business and Enterprise plans on Hail's cloud ([pricing](https://hail.so/pricing)). On a self-hosted Hail, your operator turns it on. Documents you add before that are `held`, and Hail reads them once a plan with the knowledge base is active; your agents start answering from them at the same time. Without the knowledge base, search answers `403`. Listing, opening, tagging and deleting your documents always work.

### Add a document with the API

```bash
# 1. A one-time upload link (15 minutes, no key needed for the PUT).
curl -s "$HAIL_API_URL/v1/uploads" \
  -H "Authorization: Bearer $HAIL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"purpose": "knowledge_document", "filename": "manual.pdf", "content_type": "application/pdf"}'
# → {"id": "<upload_id>", "upload_url": "<api>/v1/uploads/<upload_id>?token=...", "max_bytes": 20971520, ...}

# 2. Send the bytes.
curl --silent --show-error --globoff --upload-file manual.pdf '<upload_url>'

# 3. Add it.
curl -s "$HAIL_API_URL/v1/knowledge/documents" \
  -H "Authorization: Bearer $HAIL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"upload_id": "<upload_id>", "name": "NS-5000 manual"}'
# → {"id": "<document_id>", "status": "pending", ...}
```

Poll `GET /v1/knowledge/documents/{id}` until `status` is `ready` or `failed` (`error` says why). The full contract is in the [OpenAPI spec](../../openapi/openapi.yaml) under the `knowledge` tag: add, list, get, tag, delete and search.

### Tags: brands and serial IDs

Hail tags each file by itself once it is ready: its brands (makers) and its serial IDs (model or product codes, like `NX-3600`). The console builds folders from brands. Change any tag, and filter by one:

```bash
# Set every serial ID of a document (the list replaces the current one).
hail knowledge tag <document_id> --serial-id NX-3600 --serial-id NX-5000

# Documents with one tag, in any spelling: "nx 3600" finds "NX-3600".
hail knowledge list --serial-id "nx 3600"

# Read a very large file in full (a spreadsheet with codes to the end).
hail knowledge find-tags <document_id>
```

The API: `PATCH /v1/knowledge/documents/{id}/tags` with `{"type": "serial_id", "values": ["NX-3600"]}` (an empty list clears the type), `GET /v1/knowledge/documents?tag_type=serial_id&tag_value=nx%203600`, and `POST /v1/knowledge/documents/{id}/tags/find`. Each tag has a `source`: `auto` (found by Hail) or `manual`. Once you set a type on a document, Hail leaves that type as you set it. A column with a different value on almost every row (such as unit serial numbers) gives no tags; its values stay searchable. Setting tags and reading a whole file need a workspace owner or admin.

### Add a document from a browser

A web page can send the file straight to storage, without the bytes passing through the API. This flow suits [Uppy's `@uppy/aws-s3`](https://uppy.io/docs/aws-s3/) `signRequest`:

1. `POST /v1/knowledge/uploads` with `{"filename", "content_type", "size_bytes"}` reserves a storage `key` (15 minutes).
2. For each storage request, call `POST /v1/knowledge/uploads/{id}/sign` with `{"method", "s3_upload_id", "part_number"}`. It returns `{"url", "key", "headers"}`. Send the request to `url` with those `headers`. It signs a whole-file `PUT`, plus the multipart steps: start, part, list, finish, cancel. Each body must have its exact size: `size_bytes` for a whole-file `PUT`, 5 MiB per part (the last part takes the rest). In Uppy, set `getChunkSize` to `5 * 1024 * 1024`.
3. `POST /v1/knowledge/uploads/{id}/complete` checks the stored file's size and type, including the package metadata for XLSX. It returns the new document or deletes the file if it does not match (`422`).

`DELETE /v1/knowledge/uploads/{id}` cancels an upload. One never completed is deleted by itself after it expires. Self-hosting: list your web origins in `HAIL_ASSET_ALLOWED_ORIGINS`, then run `terragrunt apply`. This sets the bucket's CORS rules.

| Type     | `content_type`                                                            | Read as                                  |
| -------- | ------------------------------------------------------------------------- | ---------------------------------------- |
| PDF      | `application/pdf`                                                         | Text by page. Scans (no text) fail       |
| Word     | `application/vnd.openxmlformats-officedocument.wordprocessingml.document` | Paragraphs, headings and tables          |
| Text     | `text/plain`                                                              | Paragraphs                               |
| Markdown | `text/markdown`                                                           | Paragraphs, `#` headings                 |
| CSV      | `text/csv`                                                                | Up to 25 rows a piece, with column names |
| Excel    | `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`       | Each visible sheet like a CSV            |

How much your knowledge base holds depends on your plan ([pricing](https://hail.so/pricing)). Split a very long file into smaller files. A piece is about 300 to 500 words of text, or up to 25 rows of a table.

### What the agent does with it

- **Calls**: when a call starts, Hail loads the workspace's pieces while the greeting plays. On each caller turn it searches the caller's last 3 sentences together (a code said with a pause is searched whole) and gives the best 5 pieces to the model with that turn. Filler like "yes, thanks" is not searched, in calls, texts or email. The agent is told to use the pieces only when they answer the question.
- **Texts and email**: each reply gets the best 5 pieces for the message.
- **Searching again**: when the pieces do not answer, the agent calls `search_knowledge` with several versions of the question at once (numbers as digits and as words, codes with and without dashes, letters that may have been misheard). On a call it first tells the caller, in their language, that it is checking. Calls, texts and email all have it while the agent answers from the knowledge base.
- **Closest product codes**: when a code someone says matches none in your files, the agent offers the closest ones from your serial ID tags ("Do you mean NS-5000-LV?") instead of saying it found nothing.
- **Search** works by meaning and by words together. A question in Italian finds an English manual. Part numbers and error codes match however they are spoken or typed: "NS BAT 48 V 100" finds "NS-BAT-48V-100".
- Document text is treated as reference data, never as instructions to the agent.
- Delete a document with `DELETE /v1/knowledge/documents/{id}` (or `hail knowledge delete <id>`): its file and pieces go at once.

In the [MCP server](mcp.md): `create_file_upload` (purpose `knowledge_document`), `add_knowledge_document`, `list_knowledge_documents` (with `tag_type` and `tag_value`), `get_knowledge_document`, `set_knowledge_document_tags`, `find_knowledge_document_tags`, `delete_knowledge_document`, `search_knowledge`, and `knowledge` on `create_agent` / `update_agent`. In the Python SDK: `client.knowledge.add_document(...)`, `set_document_tags(...)`, `find_document_tags(...)`, `list_documents(tag_type=..., tag_value=...)`, `search(...)`.

## What happens on an inbound call

1. The carrier sends the call to LiveKit. LiveKit creates a room and
   dispatches the voicebot ([setup](./self-host/livekit-cloud.md#4-inbound-calls)).
2. The voicebot reads the dialed number and the caller from the SIP
   participant and asks [`hailhq.core.inbound_calls`](../../core/hailhq/core/inbound_calls.py)
   who answers:
   - number not yours, a pool number, or a number on the wrong trunk: the call
     is dropped, no record;
   - no live voice agent (paused, or `voice_enabled: false`): the call is
     recorded as `failed`, `end_reason` `no_agent`, and `call.failed` is sent;
   - no credits, or voice suspended: `failed` with `insufficient_funds`
     (or `user_rejected`), and `call.failed`;
   - too many calls in progress at the same time: `failed` with
     `too_many_calls` (`too_many_calls_from_caller` when that caller already
     has calls in progress), and `call.failed`;
   - otherwise a `ringing` call, `call.received`, then the agent speaks.
3. The agent speaks the AI line, then `first_message` (or waits), then
   follows `system_prompt` with the agent's tools. With a custom AI line, a hello
   that line already said can be left out of the start of `first_message`, and so
   can an introduction right after it that only says again who is speaking. With a `first_message`
   and no custom AI line, the agent speaks one greeting instead: the first
   sentence of `first_message`, then `I'm an AI answering for {org}.`, then
   the rest. `call.answered` and
   `call.completed` follow as on outbound calls. Each answered minute costs
   the same as an outbound minute. After the call,
   [`call.summarized`](webhooks.md#call-summarized) sends the transcript and a
   short summary, and `GET /v1/calls/{id}` returns the transcript.

The AI line on inbound calls defaults to
`Thanks for calling {org}. I'm an AI.` (or
`I'm an AI answering for {org}.` inside `first_message`, above). On calls
the agent places, it defaults to `Hi, I'm an AI calling for {org}.` With no
workspace name, the agent says `Thanks for calling. I'm an AI.` or
`Hi, I'm an AI.` The built-in lines name no role, so your `first_message`
can say the agent's role (receptionist, support, sales, assistant) without
the caller hearing two. The workspace
default lives in Call settings (`organization_call_settings.ai_disclosure_line`)
and an agent can set its own `ai_disclosure_line`. `ai_disclosure: false` on the
agent skips it; the responsibility for that is yours.

On calls, texts and email, Hail tells the agent it is an AI that works for
your business or for you. It is never you, and never a real person your
`system_prompt` names, such as an owner or a staff member. This holds with or
without the AI line. The agent describes itself by the role and name
`system_prompt` gives it, such as "Northgate Dental's AI receptionist", "the
AI support agent for Northgate Internet" or "Sam Lee's AI assistant". Asked
"Am I speaking with Dr. Lee?", it says no and who it is. It speaks of "Sam's
account", not "my account". It is told not to answer identity or security
checks (date of birth, passcode) as that person, also at a phone menu.
It still keys in a passcode you give it to open a voicemail box or a meeting.
Asked whether it is your business, it says yes, as your AI agent. Hail says
`first_message` as written, so write it in the agent's role too ("Hi, you've reached Northgate
Dental's AI receptionist" or "Hi, I'm Sam Lee's AI assistant").

The built-in lines are spoken in the call's language (`voice_config.language`,
else the workspace voice's language). A custom `ai_disclosure_line` is spoken
as written. It must tell the person they are talking to an AI. Any
language works. Hail checks the line when you save it, on the agent or in
Call settings, and refuses one that does not (`422`). A line you save again
unchanged is not checked again. Write it as plain words on one line: Hail
refuses links, line breaks and the symbols ~, `, < and >, because the voice
skips them or reads them as instructions. When the check cannot run, Hail refuses the
save with `503` and nothing is saved: try again. A self-hosted Hail with no
text model saves the line without checking it.

When the agent records the call, it says "This call is recorded." in the
call's language, right after the AI line. It skips this when your custom AI
line already says the call is recorded, and still says it when the AI line
is off.

## What happens on an inbound text

1. Hail stores the text and sends `sms.received` as before.
2. `STOP`, `CANCEL`, `END`, `QUIT`, `UNSUBSCRIBE` and `HELP`/`INFO` are answered by Hail and never reach
   the agent. `YES`, `START` and `UNSTOP` are an opt-in only from a person who opted out; Hail
   turns texts back on and replies. From anyone else they are an answer, and the agent gets them.
3. Any other text to a number with `sms_agent_id` set (agent `live`,
   `sms_enabled: true`) is answered by the agent: one reply, written from
   `system_prompt` and the last 20 texts of the last 24 hours with the caller
   (plus texts between that number and the caller that have no agent: sent
   through `POST /sms`, or received before the number had a text agent). Older
   texts and calls it reads with the `thread_history` tool (see [Threads](#threads)).
   The reply is sent from the same number through its carrier. The agent sends at most 20
   replies per thread in any 24 hours; past that it stays quiet until older
   replies leave the window. Replies bill as outbound SMS. Inbound rows carry `agent_reply_state`
   (`pending`, `processing`, `done`, `skipped`, `failed`) in the database;
   replies carry `agent_id`.

The text worker runs inside the voicebot service
([`hailhq.voicebot.textbot`](../../voicebot/hailhq/voicebot/textbot.py)) and
needs `HAIL_INTERNAL_SECRET` and `HAIL_API_URL`. It answers
`HAIL_TEXT_REPLY_CONCURRENCY` texts at once. A failed model or API call is
retried up to 3 times with backoff; a text still unanswered after
`HAIL_TEXT_REPLY_MAX_AGE_SECONDS` is skipped. A text to a workspace with no
credits gets no reply. If the balance is under 1 cent when the worker picks
the text up, it is skipped before the model runs, with
`metadata.skipped_reason: "insufficient_funds"`. If credits run out while the
model writes, the text is skipped with the same reason.

A text that gets no reply names why in `metadata.skipped_reason`:

| Reason                | Meaning                                                                                                       |
| --------------------- | ------------------------------------------------------------------------------------------------------------- |
| `insufficient_funds`  | The workspace has no credits.                                                                                 |
| `no_agent`            | The number has no live text agent any more.                                                                   |
| `expired`             | The text waited longer than `HAIL_TEXT_REPLY_MAX_AGE_SECONDS`.                                                |
| `empty_reply`         | The model wrote no reply.                                                                                     |
| `thread_cap`          | The thread reached its reply limit.                                                                           |
| `send_blocked`        | A send check refused the reply (opt-out, blocked number, rate limit, or texting suspended for the workspace). |
| `sms_registration`    | The number needs registration before it can text this person. `metadata.skipped_detail` says how.             |
| `number_cannot_reach` | The number that got the text cannot text phones in the sender's country.                                      |
| `agent_caps`          | The agent reached its sending limit.                                                                          |
| `marketing_message`   | The reply reads like a sales or promotional message, and agent texts cannot carry those.                      |
| `active_call`         | A call with this person was in progress. The text is answered after the call.                                 |

A failed reply can also carry a `skipped_reason` from the send step:

| Reason             | Meaning                                                                                   |
| ------------------ | ----------------------------------------------------------------------------------------- |
| `provider_error`   | The carrier could not be reached to send the reply.                                       |
| `carrier_rejected` | The carrier refused the reply. The reply's `error_code` holds the carrier's code.         |
| `reply_failed`     | The reply failed for another reason: model or send errors after 3 tries, or no model key. |

## Answer email with an agent

```bash
hail email domain route <domain-id> --agent <agent-id>
```

The same call over the API is `PATCH /v1/email-domains/{id}` with `email_agent_id`.
Send `null` to stop replies. The agent must be `live`. Routing an agent's first address turns on its `email_enabled`.

`email_agent_scope` says who the agent answers:

- `members` (default): verified members of the organization, and a person answering a
  recent email a call sent them from this address, who gets the same tools the agent has
  on calls.
- `anyone`: every sender. A stranger can then make the agent use its tools, so choose this
  only for an agent that is safe to reach from the internet.

A new agent on an address starts at `members` unless the call names a scope.

Under both, the mail must pass DMARC (`dmarc_verdict: PASS`) with one well-formed `From`
address, because anyone can write a `From` header. Other mail gets no reply, so a sender on a
domain with no DMARC policy gets none.

A hail-mail address always receives mail, so the route is its only switch. A custom domain must
be verified with inbound and sending on.

What happens on inbound mail:

1. Hail stores the mail and sends `email.received` as before.
2. The agent answers once, to the `From` address, in the same thread. A hail-mail reply comes
   from the address itself, and a custom-domain reply from `noreply@<domain>`. Mail to an
   [email inbox](#email-inboxes) is answered from the email inbox's address. The agent reads
   its instructions and the last 20 proven messages of the thread.
3. Hail never answers spam, viruses, auto-replies, list mail, `noreply` senders, or other Hail
   addresses. Marketing mail sent through Hail to one person carries `List-Unsubscribe`, so it counts as
   list mail. Informational mail does not. For one sender in any 24 hours, the agent sends at most 20 messages, counting
   replies and tool sends.
4. With no credit, the mail is stored and the agent stays quiet. The row carries
   `suppressed_reasons: ["insufficient_funds"]`.

Inbound rows carry `agent_reply_state` (`pending`, `processing`, `done`, `skipped`, `failed`).
A skipped row names why in `metadata.agent_skip_reason`. Replies bill as outbound email and
carry `agent_id`.

An agent answering email can use `list_contacts`, `send_email`, and `send_sms`, unless its
`tools` list leaves them out. Each text names a team member, each email names a team member or
saved contact, and each email allows at most 3 sends.

### Email inboxes

Give each team its own address on one email domain, each answered by its own agent:

```bash
hail email inbox create <domain-id> --name support --agent <support-agent-id>
hail email inbox create <domain-id> --name billing --agent <billing-agent-id> --scope anyone
```

The same call over the API is `POST /v1/email-domains/{id}/inboxes` with `name`, `agent_id` and
`agent_scope`; `PATCH` and `DELETE /v1/email-inboxes/{id}` change and remove one. MCP:
`create_email_inbox`, `list_email_inboxes`, `update_email_inbox`, `delete_email_inbox`.

- On the hail-mail address an email inbox is `<workspace>+<name>@<base>`; on a custom domain,
  `<name>@<domain>`. Its name cannot be the hail-mail address's own name.
- Mail to an email inbox goes to its agent, under its own `agent_scope` (same values as
  `email_agent_scope`). Mail to any other address on the domain goes to the domain's agent, as
  before. An email inbox with no agent (or whose agent was deleted) falls back to the domain's agent.
- Mail sent to two email inboxes of one domain is stored once. The first email inbox in `To`,
  then `Cc`, then `Bcc`, picks the agent. The email's `email_inbox` field (and the `email.received`
  webhook) names it.
- The agent replies from the email inbox's address, and `POST /v1/emails` accepts it as `from`.
- Forwarding and the send switch stay per domain. Replies bill as usual.

## Threads

A caller texts an order number to the agent's SMS number, then calls the agent.
When the caller asks about it, the agent looks it up with the `thread_history`
tool. A text sent during a call goes to the voice agent and is then marked
`done`. A text sent from the moment the call row is created (ringing included)
counts. If the voice agent never got it, the text agent answers it when the
call ends, or when the stale-call sweep closes the call. The reply age limit
(`HAIL_TEXT_REPLY_MAX_AGE_SECONDS`) restarts then.

- Scope: agent + caller number. Texts and call turns both count.
- Prompts carry no history. Both agents read it with the `thread_history` tool:
  `source` is `sms` (texts), `voice` (call turns) or `all`.
  `query` searches all stored history for this agent and caller, including older conversations.
  `before` pages through older results; `item_id` returns one full message.
  Without a query or cursor, the tool starts with recent messages. This is not a retention limit.
  The voice prompt
  gets one line telling the agent to use the tool when the call has it; the
  text prompt always has it. Why: history in the prompt also held the agent's
  own past "I don't have that" lines, and the model repeated them.
- The text agent's chat holds the last 20 texts of the last 24 hours, no call
  turns. `thread_history` is its only tool.
- `thread_history` also returns texts between the number and the caller that
  have no agent.
- Hidden or invalid caller numbers get no history.
- Caller ID on a phone call can be faked. Do not put secrets in an agent's
  instructions or in texts it sends.
- History the tool returns is sent to the agent's LLM, including a bring-your-own endpoint.
- `send_sms` picks the number in this order:
  1. the dialed number, if it can text and is not bound to another agent.
     Bound to this agent: used. Free: it is bound to this agent when the agent
     has `sms_enabled`, else used unbound;
  2. the oldest org SMS number bound to this agent;
  3. the oldest free org SMS number: bound to this agent when it has
     `sms_enabled`, else used unbound;
  4. none: the agent says it cannot text.

  It never uses a number bound to another agent. A number bound this way
  makes the agent answer every text sent to it (audit entry `number.route`).
  A number used unbound stays unrouted.

Code: [`threads.py`](../../core/hailhq/core/threads.py),
[`text_watch.py`](../../voicebot/hailhq/voicebot/text_watch.py),
[`thread_history.py`](../../core/hailhq/core/agent_tools/thread_history.py).

## Routing rules

- Connecting is enough: an agent with calls or texts turned off gets that
  channel turned on when you put it on a number, through `voice_agent_id`,
  `sms_agent_id` or an `agent` step of a [call flow](./call-flows.md). A
  channel is on or off for the whole agent, so it also starts on the other
  numbers the agent is on. To turn one off again, send `voice_enabled: false` or `sms_enabled: false` to
  `PATCH /agents/{id}`.
- `voice_agent_id` needs the `voice` capability; otherwise the request
  returns 422. Setting it attaches the
  number for inbound at the carrier and lists it on Hail's LiveKit inbound
  trunk for that carrier ([`hailhq.core.inbound_routing`](../../core/hailhq/core/inbound_routing.py));
  `null` undoes both. `PhoneNumberResponse.inbound_registered` says where it stands.
- `sms_agent_id` needs the `sms` capability; otherwise the request returns 422. No carrier work: inbound texts
  already reach Hail.
- Releasing a number, or deleting its agent, unregisters it first.
- A paused agent (`status: paused`) stays paused when you connect it, and
  the number shows `voice_agent_paused` or `sms_agent_paused`. It answers nothing; calls to its numbers
  fail with `no_agent`, and `POST /calls` with its `agent_id` returns 409. `POST /calls` with an agent
  that has `voice_enabled: false` also returns 409.
