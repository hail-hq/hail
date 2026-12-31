# Backend telemetry (Logfire EU)

Enable in the deployment's secret `.env` file, then roll the services through the
normal deployment workflow:

```dotenv
HAIL_LOGFIRE_ENABLED=true
LOGFIRE_TOKEN=<your-project-send-only-token>
LOGFIRE_ENVIRONMENT=production
LOGFIRE_BASE_URL=https://logfire-eu.pydantic.dev
LOGFIRE_SERVICE_VERSION=<release SHA>
HAIL_LOGFIRE_SAMPLE_RATE=1.0
```

For local development, select the same project with the CLI and point
`LOGFIRE_CREDENTIALS_DIR` at its absolute `.logfire` directory. Set
`LOGFIRE_ENVIRONMENT=development`. Never commit credentials or bake them into
images. Compose already passes `.env` to all three services.

Open your project in Logfire. Add `organization_name`, `user_email`, `actor_kind`,
and the corresponding IDs as Live/Explore columns to scan who did what.
Filter by `service_name`: `hail-api`, `hail-voicebot`, or `hail-mcp`.

Coverage: existing Hail INFO+ logs and dependency WARNING+ logs, exceptions,
FastAPI/Starlette requests, HTTPX/Requests/aiohttp clients,
MCP requests, native LiveKit voice/model/tool spans, SMS and email agent invocations,
webhook deliveries, and email forwards. Request spans carry a generated
`request_id`; authenticated API requests carry `organization_name`, `organization_id`, `user_email`, `user_id`, and `auth_kind`. Other API workers share the API's log,
HTTP, and database instrumentation. The API injects W3C trace context into
outbound LiveKit dispatch metadata. SMS and email work is correlated by message, agent and
organization IDs; each claimed message starts a new trace.

## Trace tags

Every span and log of a call, SMS, email or MCP tool call carries these
attributes. Child spans (Hail and native LiveKit) and logs get them from the
scope, set with `tag_context()` in
[`telemetry_identity.py`](../../core/hailhq/core/telemetry_identity.py).

| Attribute                                                       | Values                                |
| --------------------------------------------------------------- | ------------------------------------- |
| `hail.channel`                                                  | `voice`, `sms`, `email`, `mcp`, `api` |
| `hail.direction`                                                | `inbound`, `outbound`                 |
| `hail.call_id`, `hail.sms_id`, `hail.email_id`, `hail.agent_id` | record ids                            |
| `hail.from`, `hail.to`                                          | the two parties                       |
| `mcp.tool.name`                                                 | the MCP tool called                   |
| `organization_id`, `organization_name`                          | the organization                      |

The Hail side (`hail.from` on outbound, `hail.to` on inbound) is the full
number or address. The other party is masked: a phone keeps its country code
and last 4 digits (`+46 ***4567`), an email keeps its domain
(`***@example.com`). The trace's root span also gets Logfire tags, for
example `voice` and `outbound`, shown in the Live view.

```sql
SELECT start_timestamp, span_name, attributes->>'hail.to' AS to_party
FROM records
WHERE attributes->>'hail.channel' = 'voice'
  AND attributes->>'hail.direction' = 'inbound'
ORDER BY start_timestamp DESC LIMIT 20
```

## LLM content

The export always sends these keys in full, not masked:
`gen_ai.system_instructions`, `gen_ai.input.messages`,
`gen_ai.output.messages`, `gen_ai.tool.call.arguments`,
`gen_ai.tool.call.result` and `lk.pii.user_transcript`. Logfire shows the
`llm_request` spans of voice calls, SMS replies, and email replies in its LLM view: the system
prompt, the conversation and the reply. Tool definitions stay dropped.
This content can hold the other party's full number, address or name:
masking applies only to the `hail.from` and `hail.to` tags. Email model inputs
include thread content and file indexes. Attachment inspection can send extracted
text and normalized page images to the model. Native model spans can therefore
export that content too. The worker removes the storage `attachment_data`
envelope from tool results; this does not promise that model image inputs are
absent from telemetry. Manual email tool spans add only a known tool name and
outcome, without copying arguments, results, file bytes, or search queries.

There is no attribute length limit: the OpenTelemetry SDK default is
unlimited and Hail does not set `OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT`, so
long prompts are not cut. LiveKit sends the content unless the LiveKit Cloud
project turns on redaction (LiveKit Cloud dashboard), which strips it for
every exporter.

## Email worker metrics

Each claimed email attempt records these metrics through the existing OTLP reader:

- `hail.email.reply.attempts`: one count with a bounded `outcome` label.
- `hail.email.reply.duration`: elapsed attempt time in seconds, with the same label.
- `hail.email.reply.queue_age`: seconds since the original email arrived, without labels.

Outcomes are `done`, `skipped`, `retry`, `failed`, `superseded`, or `cancelled`.
A retry that exhausts its attempts reports `failed`. A retry that loses its
claim reports `superseded`. Waiting on an existing send reports `retry`.
Queue age includes earlier attempts and backoff; it is not just this attempt's wait.
No metric label contains an email address, message ID, organization ID, or body.
The invocation span carries `reply.state`. Failed attempts and caught exceptions
mark the span as an error. Email tool child spans show safe outcomes and duration.
Empty polls do not create attempt metrics or traces.

These metrics and spans do not create alerts. Configure alerts separately through
an authorized infrastructure change, then verify delivery with a real email flow.

## Export filter

Apart from the LLM content keys above, the common export boundary removes
conversation content, tool arguments/results, MCP payloads, SQL text, URL
credentials/query strings/fragments, and GenAI content events. Authenticated actor identity fields intentionally retain the acting user's
email and organization name; these fields propagate into child spans and logs.
Automated inbound voice/SMS agents carry organization identity and `actor_kind=agent`,
without inventing a human actor. Other logs and exceptions redact email addresses, international
phone numbers and credential patterns. Free-form application logs must still
avoid sensitive data; regex redaction cannot identify arbitrary personal prose.
Database audit records are independent of these filters. Uvicorn skips the
access log line for a successful `GET /healthz` (200) on both HTTP services.
Failed probes still appear in the container logs. The voicebot omits per-call
tool lists and routine poller starts and stops. Worker failures still log
the exception.

Histograms report new observations per export interval (delta). Idle routes
no longer repeat their last response sizes and timings. To count requests
across intervals, sum histogram counts. Active request and connection counts
still report current levels.

Logfire excludes health probes and duplicate Uvicorn access logs. On `hail-mcp`,
it skips successful analytics batch uploads and routine handshake and
discovery spans (`initialize`, `ping`, `tools/list`, `prompts/list`, `resources/list`,
`resources/templates/list`), `GET /` (the event stream), `/.well-known/*`,
`POST /` envelopes and `DELETE /` session closes (kept when the status is
400 or more), and 404s on unknown paths (scanners) are not exported;
`tools/call` is. The `hail-api` exporter keeps SQLAlchemy spans at warning
level or above and spans with OpenTelemetry error status. SQLAlchemy spans
without a level default to info. The voicebot exporter skips successful SQL
spans for queue checks that claim SMS replies, email replies, and call
summaries. Logfire still receives pool metrics, application traces, and worker
error logs. Exported SQL spans retain operation, timing, parent trace, and
error status.
SQL text and parameters stay private, including display messages and parent-span errors.

The lock has SQLAlchemy 2.1.6, Logfire/Logfire SDK 5.6.0, and SQLAlchemy
instrumentation 0.66b1. A temporary compatibility bridge in
[`db.py`](../../core/hailhq/core/db.py) turns tracing on for any SQLAlchemy 2.x,
so a Logfire or instrumentation bump keeps it on.
[Upstream support](https://github.com/open-telemetry/opentelemetry-python-contrib/commit/5e23f93d7cdd01498d6521aa1ebcc53d7e9c82c0)
widened the range to SQLAlchemy <2.2 without changing the 2.x hooks.
The latest released instrumentor, 0.66b2, still rejects 2.1 as of 2026-11-15.
SQLAlchemy 3 and later use normal dependency checks. Unsupported tracing logs
"SQLAlchemy tracing is off" once per process and leaves the database available.
Remove the bridge when a released instrumentor supports 2.1. Run
`cd core && uv run --frozen pytest tests/test_db.py tests/test_telemetry.py`.
Those tests use real Postgres queries and an offline exporter. They cover all
three pools, recreated pools, query errors, and old/new database conventions.

Sampling applies to
traces and logs within them; standalone logs are retained. At 1.0 nothing is
sampled out. All HTTP export uses the EU endpoint, with five-second network
and flush timeouts. Shutdown flushes pending telemetry. Existing LiveKit Cloud exporters are
preserved; only the copy sent to Logfire is filtered.

Verification query (CLI OAuth login required):

```sh
uvx logfire-cli --region=eu --org YOUR_ORGANIZATION --no-input --output json mcp query run \
  "SELECT start_timestamp, service_name, span_name FROM records WHERE start_timestamp > now() - interval '15 minutes' ORDER BY start_timestamp DESC LIMIT 30" \
  --project YOUR_PROJECT
```

Caddy/container/host telemetry, SES Lambda instrumentation, production alerts
and dashboards require a separate infrastructure rollout. Production deployments
the deploy workflow writes `LOGFIRE_SERVICE_VERSION` into the VM `.env` as the deployed commit SHA for API, MCP, and voicebot.
CLI and SDK package versions are unaffected. This change does not
deploy or restart production services.

Data protection: Pydantic Logfire (EU region) is a listed sub-processor of the
hosted service. The legal records ([RoPA](../legal/ropa.md),
[DPIA summary](../legal/dpia-summary.md)) also cover voice and SMS agent
prompts, transcripts, replies and tool call arguments and results, sent as
is (they can hold a counterparty's full number, address or name). They also cover email agent threads, replies, file indexes, and attachment
content sent to the model. They cover call, SMS and email tags: the counterparty's number is masked to its
country code and last 4 digits and an email to its domain; the
organization's own number and address are sent in full.
Update them if what is exported changes. Retention follows the Logfire project
retention setting.
