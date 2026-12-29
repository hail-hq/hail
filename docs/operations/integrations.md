# Integrations through Nango

A workspace connects its own tools (help desk, calendar and more). A new one
is a catalog entry, its agent tools, one Nango integration, and a migration
that adds its id to `integration_connections_provider_check` (the same list in
`models.py`): without it no connection saves. Nango keeps the sign-in (OAuth tokens or an API token), refreshes it, and forwards Hail's
requests with it (the Nango proxy). Hail stores only Nango's ids and the
account name (a subdomain or an email address) in `integration_connections`. Code: `core/hailhq/core/integrations/`,
one module per kind of tool in `core/hailhq/core/agent_tools/`,
`api/hailhq/api/routes/integrations.py`.

Why Nango and not an agent HTTP tool: an HTTP tool sends fixed headers, so it
cannot refresh an OAuth token. Nango keeps and refreshes the sign-in. The
cost: these tools come with the plans that include integrations, and an OAuth
tool needs an app registered once with its maker.

A tool's setup and behavior live on its own page in
[integrations/](integrations/). This page holds only what is the same for all.
Its requests and agent tools live in its own modules; what general code asks a
tool goes through `integrations/accounts.py` (`HOOKS`).

## Set up Nango once

1. Sign in at <https://app.nango.dev> and open the production environment.
2. Register each OAuth client's redirect URL as
   `https://api.<your domain>/oauth/callback`: the API forwards it to Nango
   (`GET /oauth/callback`, a 308 that keeps the query string), so customers
   see your domain, not Nango's. Deploy the API first and check that
   `GET https://api.<your domain>/oauth/callback` answers 308; then set
   Nango's Environment Settings > Backend > **Callback URL** to the same
   address. That setting covers every OAuth integration in the environment:
   register the new redirect URL on each OAuth client there before you change
   it.
3. For each tool you offer: Integrations > Configure new integration, with the
   unique key its `nango_integrations` entry has in `catalog.INTEGRATIONS`.
   What to register with the tool's maker is on that tool's own page in
   [integrations/](integrations/).
4. Environment Settings > API keys: copy the secret key into `NANGO_SECRET_KEY`
   in `.env` and restart `api` and `voicebot`.

A self-hosted Nango also sets `NANGO_BASE_URL` (code default:
`https://api.nango.dev`). Without `NANGO_SECRET_KEY`, the routes answer 503 and
agents get none of its tools.

## Who may use it

- New connections: workspaces whose plan includes `integrations` (Pro,
  Business, Enterprise; `hailhq.core.plans.FEATURE_TIERS`). Billing off
  (self-host): everyone.
- How many tools a workspace may connect is set per tier in
  `hailhq.core.plans.CONNECTED_TOOLS`. At the limit, `connect-session` and the
  save answer 403 and the save deletes the new sign-in. A reconnect to a tool
  already connected always passes. A downgrade keeps every connection and its
  tools; it only stops new ones while over.
- Agent tools run only while the workspace is connected and its plan includes
  integrations. A lapsed plan keeps the connection but turns the tools off.
- Each agent turns tools on in its `integration_tools` list (apart from
  `tools`, which holds built-in tools only).
- A tool is connectable only once its Nango integration exists. The catalog
  (`GET /v1/integrations/catalog`) gives `ready` per tool: Hail asks Nango
  for a connect session with that tool's keys (the only check the secret
  key's scopes allow) and holds the answer 10 minutes when set up, 1 minute
  when not. The API checks every tool at startup, and a search never waits for
  an old answer: it gets the last one, and Hail asks Nango again behind it. The
  console and onboarding show Connect only when `ready` is
  true, and `connect-session` answers 503 for a tool Nango does not have.
  Adding a tool's app in Nango turns its button on, with no deploy: search
  once to start the check, then again.

## How a connection is saved

1. `POST /v1/integrations/<id>/connect-session`, with the id from the catalog:
   Hail asks Nango for a connect session tagged
   `organization_id=<workspace>`.
2. The console opens Nango's Connect UI with the token.
3. On its connect event, the console posts `connection_id` and
   `integration_key` to `POST /v1/integrations/<id>/connections`. Hail reads
   the connection from Nango and saves it only when its `organization_id` tag
   is the caller's workspace. It labels the connection with the account's name
   or email address, read through the new sign-in (3 seconds at most; the
   label stays empty otherwise).
4. One sign-in can cover several accounts of a tool with `many_accounts` in
   the catalog. With one account, the save picks it. With several, the response
   says `needs_account`, the tools stay off, and the customer picks one in the
   console (`GET /v1/integrations/connections/{id}/accounts`, then
   `PATCH /v1/integrations/connections/{id}`). It is kept in
   `integration_connections.account_id`. A reconnect keeps the picked account
   while the sign-in still covers it. With none, the save answers 422 and
   deletes the sign-in.

## Delete by hand

A disconnect or an account closing first uninstalls Hail's app from the
connection's account, for a tool that has such a step. A failed uninstall is
logged (`the app stays installed`) and never stops the disconnect; while
another workspace is connected to the same account, the app stays. Then it
deletes the Nango connection, then the row; a closing also deletes every Nango connection tagged with the
workspace (a sign-in whose save never happened). The verification worker's
pass retries closed workspaces that still have rows. If Nango failed during
a closing, the log says `could not delete the integration connections`.
Delete it then:

```bash
cd api
uv run python - <<'PY'
import asyncio, uuid
from hailhq.core.db import session_scope
from hailhq.core.integrations.store import delete_org_connections

async def main(org: str) -> None:
    async with session_scope() as db:
        print(await delete_org_connections(db, uuid.UUID(org)), "deleted")

asyncio.run(main("<org-id>"))
PY
```

A reconnect that could not delete the old sign-in logs
`old connection of <org> not deleted`. Delete that one connection in the
Nango dashboard (Connections, filter by the tag `organization_id`), or:

```bash
curl -X DELETE \
  "https://api.nango.dev/connections/<connection-id>?provider_config_key=<unique key>" \
  -H "Authorization: Bearer $NANGO_SECRET_KEY"
```

## Email senders

On email, the tools act only when the sender is verified
(`emails.from_verified`, a DMARC pass). An unverified From gets no lookup.
