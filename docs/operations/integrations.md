# Integrations (Zendesk) through Nango

A workspace connects its own Zendesk. Nango keeps the sign-in (OAuth tokens or
an API token) and forwards Hail's Zendesk requests with it (the Nango proxy).
Hail stores only Nango's ids and the Zendesk subdomain
(`integration_connections`). Code: `core/hailhq/core/integrations/`,
`core/hailhq/core/agent_tools/zendesk.py`, `api/hailhq/api/routes/integrations.py`.

## Set up Nango once

1. Sign in at <https://app.nango.dev> and open the production environment.
2. Integrations > Configure new integration > **Zendesk** (OAuth). Set its
   unique key to `zendesk`, with a Zendesk OAuth client (client id, secret,
   scopes `read,write`). Register the client's redirect URL as
   `https://api.<your domain>/oauth/callback`: the API forwards it to Nango
   (`GET /oauth/callback`, a 308 that keeps the query string), so customers
   see your domain, not Nango's. Deploy the API first and check that
   `GET https://api.<your domain>/oauth/callback` answers 308; then set
   Nango's Environment Settings > Backend > **Callback URL** to the same
   address. That setting covers every OAuth integration in the environment:
   register the new redirect URL on each OAuth client there before you change
   it. A local OAuth client signs in only to the Zendesk account it was
   made in. Signing in to other companies' Zendesk accounts needs a
   **global** OAuth client: Zendesk converts a local client on request
   (<https://developer.zendesk.com/documentation/marketplace/building-a-marketplace-app/set-up-a-global-oauth-client/>;
   it is requested from a `d3v-` account and its identifier starts with
   `zdg-`).
3. Integrations > Configure new integration > **Zendesk (API Token)**, unique
   key `zendesk-api-key`, for accounts that still have an API token. Zendesk
   no longer lets accounts create new tokens, and turns all of them off on
   2027-04-30.
4. Environment Settings > API keys: copy the secret key into `NANGO_SECRET_KEY`
   in `.env` and restart `api` and `voicebot`.

The unique keys must match `catalog.INTEGRATIONS["zendesk"].nango_integrations`.
A self-hosted Nango also sets `NANGO_BASE_URL` (code default:
`https://api.nango.dev`). Without `NANGO_SECRET_KEY`, the routes answer 503 and
agents get no Zendesk tools.

## Who may use it

- New connections: workspaces whose plan includes `integrations` (Pro,
  Business, Enterprise; `hailhq.core.plans.FEATURE_TIERS`). Billing off
  (self-host): everyone.
- Agent tools run only while the workspace is connected and its plan includes
  integrations. A lapsed plan keeps the connection but turns the tools off.
- Each agent turns tools on in its `integration_tools` list (apart from
  `tools`, which holds built-in tools only).

## How a connection is saved

1. `POST /v1/integrations/zendesk/connect-session`: Hail asks Nango for a
   connect session tagged `organization_id=<workspace>`.
2. The console opens Nango's Connect UI with the token.
3. On its connect event, the console posts `connection_id` and
   `integration_key` to `POST /v1/integrations/zendesk/connections`. Hail reads
   the connection from Nango and saves it only when its `organization_id` tag
   is the caller's workspace.

## Delete by hand

A disconnect or an account closing deletes the Nango connection, then the
row; a closing also deletes every Nango connection tagged with the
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
  "https://api.nango.dev/connections/<connection-id>?provider_config_key=<zendesk|zendesk-api-key>" \
  -H "Authorization: Bearer $NANGO_SECRET_KEY"
```

## Email senders

On email, the tools act only when the sender is verified
(`emails.from_verified`, a DMARC pass). An unverified From gets no lookup.
