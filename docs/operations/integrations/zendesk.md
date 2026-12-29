# Zendesk

Part of [Integrations through Nango](../integrations.md). The Nango setup, once:

1. Integrations > Configure new integration > **Zendesk** (OAuth), unique key
   `zendesk`, with a Zendesk OAuth client (client id, secret, scopes
   `read,write`). A local OAuth client signs in only to the Zendesk account it
   was made in. Signing in to other companies' Zendesk accounts needs a
   **global** OAuth client: Zendesk converts a local client on request
   (<https://developer.zendesk.com/documentation/marketplace/building-a-marketplace-app/set-up-a-global-oauth-client/>;
   it is requested from a `d3v-` account and its identifier starts with
   `zdg-`).
2. Integrations > Configure new integration > **Zendesk (API Token)**, unique
   key `zendesk-api-key`, for accounts that still have an API token. Zendesk
   no longer lets accounts create new tokens, and turns all of them off on
   2027-04-30.
