# Integrations through Nango

A workspace connects its own tools (help desk, calendar and more). A new one
is a catalog entry, its agent tools, one Nango integration, and a migration
that adds its id to `integration_connections_provider_check` (the same list in
`models.py`): without it no connection saves. Nango keeps the sign-in (OAuth tokens or an API token), refreshes it, and forwards Hail's
requests with it (the Nango proxy). Hail stores only Nango's ids and the
account name (a subdomain or an email address) in `integration_connections`. Code: `core/hailhq/core/integrations/`,
one module per kind of tool in `core/hailhq/core/agent_tools/`,
`api/hailhq/api/routes/integrations.py`.

Why Nango and not an agent HTTP tool for calendars: an HTTP tool sends fixed
headers, so it cannot refresh a Google or Microsoft OAuth token. Nango keeps
and refreshes the sign-in. The cost: calendars are integrations, so they come
with the plans that include integrations, and each OAuth calendar needs the
one-time OAuth app below.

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
4. Integrations > Configure new integration > **Google Calendar**, unique key
   `google-calendar`, with your own Google OAuth client (below).
5. Integrations > Configure new integration > **Outlook**, unique key
   `outlook`, with your own Microsoft app (below).
6. Integrations > Configure new integration > **HighLevel**, unique key
   `highlevel`, with your own HighLevel app (below).
7. Environment Settings > API keys: copy the secret key into `NANGO_SECRET_KEY`
   in `.env` and restart `api` and `voicebot`.

The unique keys must match each entry's `nango_integrations` in
`catalog.INTEGRATIONS` (`zendesk`, `zendesk-api-key`, `google-calendar`,
`outlook`, `highlevel`).
A self-hosted Nango also sets `NANGO_BASE_URL` (code default:
`https://api.nango.dev`). Without `NANGO_SECRET_KEY`, the routes answer 503 and
agents get none of its tools.

## Google Calendar OAuth client

Nango's guide: <https://nango.dev/docs/api-integrations/google-calendar/how-to-register-your-own-google-calendar-api-oauth-app>.

1. Google Cloud console, the project that holds Hail's Google APIs: APIs &
   Services > Library > turn on **Google Calendar API**.
2. Google Auth Platform > Branding: app name, support email, the home page,
   privacy policy and terms links, and the authorized domain. Verify the
   domain in Google Search Console with an account that is Owner or Editor
   on the project.
3. Audience: **External**.
4. Data Access: add the scopes
   `https://www.googleapis.com/auth/calendar.events.owned` (book, and find a
   booking it made, on calendars the person owns),
   `https://www.googleapis.com/auth/calendar.freebusy` (busy times), `openid`
   and `https://www.googleapis.com/auth/userinfo.email` (the account name
   Hail shows). The tools call only events list, get and insert on the
   primary calendar, and freeBusy, which these scopes cover.
5. Clients > Create client > **Web application**. Authorized redirect URI:
   `https://api.<your domain>/oauth/callback` (the same callback as Zendesk).
   Put the client id and secret, and the four scopes, in Nango's Google
   Calendar integration.
6. Verification: the Data Access page marks each sensitive scope. While the
   app asks for one and Google has not verified it, only test users can sign in, they see the unverified
   app warning, the app has a user cap and its sign-ins expire after a short
   time. Submit the app for verification under Verification Center: Google
   checks the branding (usually minutes) and reviews the sensitive scopes,
   with a written reason per scope and an unlisted YouTube video that shows a
   person connecting the calendar in the console and the agent booking. The
   scope review can take up to 10 days
   (<https://developers.google.com/identity/protocols/oauth2/production-readiness/sensitive-scope-verification>).

## Outlook Calendar (Microsoft) app

Nango's guide: <https://nango.dev/docs/api-integrations/outlook/how-to-register-your-own-outlook-api-oauth-app>.

1. Microsoft Entra admin center, signed in with a work account: App
   registrations > New registration. Supported account types: **any
   organizational directory and personal Microsoft accounts**. Redirect URI
   (Web): `https://api.<your domain>/oauth/callback`.
2. Certificates & secrets > New client secret. Put the application (client)
   id and the secret in Nango's Outlook integration, with the scopes
   `offline_access`, `User.Read` and `Calendars.ReadWrite` (delegated).
3. Branding & properties: set the publisher domain to Hail's own domain.
4. Publisher verification: with risk-based step-up consent on, people in
   other organizations cannot consent to a newer multitenant app from an
   unverified publisher that asks for more than sign-in and profile. Link
   the app to a verified Microsoft AI Cloud Partner Program account (its
   Partner One ID) under Branding & properties
   (<https://learn.microsoft.com/en-us/entra/identity-platform/publisher-verification-overview>).
   Some organizations still let only their admin consent; their admin
   approves the app once.

## GoHighLevel app

Guides: <https://marketplace.gohighlevel.com/docs/oauth/CreateMarketplaceApp>,
<https://nango.dev/docs/api-integrations/highlevel/how-to-register-your-own-highlevel-api-oauth-app>.

1. <https://marketplace.gohighlevel.com/>, a developer account: My Apps >
   Create App. App type **Public**, target user **Sub-Account** (it cannot
   change later), who can install **Everyone**, listing type **Standard (Non
   white-label)**: Nango's `highlevel` signs in there. A white-label app needs
   Nango's `highlevel-white-label` instead.
2. Advanced Settings > Auth, scopes: `contacts.readonly`, `contacts.write`,
   `notes.write`, `calendars.readonly`, `calendars/events.write`,
   `locations.readonly`, `oauth.readonly` (list the accounts an agency
   installed the app on), `oauth.write` (a token for one of them, and the
   uninstall). Redirect URL: `https://api.<your domain>/oauth/callback`.
3. Manage > Secrets > Client Keys > Add: put the client id and secret, and the
   eight scopes, in Nango's HighLevel integration. The secret shows once.
4. Only for your own app: set `HIGHLEVEL_APP_ID` in `.env` to the client id up
   to its dash, and restart `api` and `voicebot`. Not a secret. HighLevel asks
   for it to list an agency's accounts and to uninstall the app. The code
   default is Hail's app.
5. Test on a sandbox: Testing > Create App Test Account.

A public app is open to every account once HighLevel approves its listing
(<https://marketplace.gohighlevel.com/docs/oauth/AppReviewGuidelines>). A
private app needs no listing, but from the sixth agency HighLevel blocks new
installs until it is listed or passes a security review
(<https://marketplace.gohighlevel.com/docs/MarketplacePolicies/PrivateAppInstallLimits>).

The tools work in one business account (a HighLevel "location"), kept in
`integration_connections.account_id`:

- A sub-account user's sign-in is that one account. Nango keeps its
  `locationId`, and requests go out with the sign-in itself.
- An agency user's sign-in covers every account they ticked (Nango keeps only
  `companyId`). `GET /oauth/installed-locations` lists them. With one, the
  save picks it. With several, the response says `needs_account`, the tools
  stay off, and the customer picks one in the console
  (`GET /v1/integrations/connections/{id}/accounts`, then `PATCH
/v1/integrations/connections/{id}`). A reconnect keeps the picked account
  while the app is still installed on it. With none, the save answers 422 and
  deletes the sign-in.
- HighLevel refuses an agency's token on account requests. Hail swaps it for a
  token of the one account (`POST /oauth/location-token`, 24 hours), sends it
  through Nango's proxy as the `Authorization` header, keeps it in memory
  until 5 minutes before its end, and never logs or stores it.
- A disconnect (or a closed workspace) uninstalls the app from that one
  account with that account's own token, then deletes the sign-in. A failed
  uninstall is logged (`the app stays installed`) and never stops the
  disconnect. While another workspace is connected to the same account, the
  app stays.
- `loginWindowOpenMode=self` joins the sign-in address
  (`catalog.Integration.sign_in_params`): the HighLevel login opens in the
  sign-in window, not in a second one.

## GoHighLevel tools

- `highlevel_find_contact` and `highlevel_add_note` find the contact by the
  conversation's phone or verified email, then by the other detail on the
  workspace's contact list. Only a person with no contact is added (upsert);
  a saved one is never changed.
- `highlevel_find_times` and `highlevel_book` use the calendar's own free
  slots, in the account's time zone. A booking holds the workspace's lock,
  reads the person's appointments and the slot again, then books. The API
  takes no key of ours: a retry finds the appointment by the person and start.
  An appointment another conversation made reads as taken.
- A booking runs the account's own automations (confirmations, reminders).

## Calendar tools

- `google_calendar_find_times`, `outlook_calendar_find_times`: busy times of
  the main calendar for 1 to 14 days, shown in the business's time zone (the
  zone of its number in the conversation, the same the prompt's clock uses,
  when that number keeps one UTC offset all year;
  else the Google calendar's own zone, read from an event list). With
  neither (Outlook, or a Google calendar with no zone), times show in UTC,
  the agent is told to ask which zone the person means, and a booking needs
  that zone's name (`time_zone`): Hail works out its offset for the day.
  Outlook's own zone is not read: it needs the `MailboxSettings.Read` scope
  and usually holds a Windows zone name. The result starts with today's date
  in that zone, since it can differ from the prompt's clock. Outlook reads up
  to 5 pages of 100 events; a range with more fails rather than show a busy
  time as free, and the agent is told to check fewer days. If the read of
  the Google calendar's zone fails, both tools fail, so they never read
  times in two zones.
- `google_calendar_book`, `outlook_calendar_book`: hold a database lock per
  workspace and calendar (`calendar:<org>:<provider>`), check the time is
  still free, then create the event on the main calendar. Its key is made of
  the conversation (the call, or the text or email being answered), the
  start and the length: Google gets it as the event `id`, Microsoft as
  `transactionId`. A retried booking finds that event and never books
  twice. Before the request, the booking is noted on the text or email
  (`metadata`, `calendar_booking:<provider>:<start>`): when the reply fails
  after the booking and runs again, both tools tell the new run what is
  already booked for the person, and it cannot book them a second time.
  The key never rests on the person's number alone, since caller ID
  can be faked: a time booked in another conversation reads as taken. No attendee is added, so
  the calendar emails nobody. A person with no phone number or verified
  email address gets no booking. A start with no time of day, or a local
  time the clocks skip, is refused.
- No tool moves or cancels an event. The prompt tells the agent to book once
  per appointment and pass a change or cancellation to the team.
- Outlook all-day events (a day off) are read as whole days in the
  business's time zone.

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
  when not. The console and onboarding show Connect only when `ready` is
  true, and `connect-session` answers 503 for a tool Nango does not have.
  Adding the Google or Microsoft app in Nango turns the buttons on, with no
  deploy.

## How a connection is saved

1. `POST /v1/integrations/<id>/connect-session` (`zendesk`,
   `google_calendar`, `outlook_calendar`, `highlevel`): Hail asks Nango for a connect
   session tagged `organization_id=<workspace>`.
2. The console opens Nango's Connect UI with the token.
3. On its connect event, the console posts `connection_id` and
   `integration_key` to `POST /v1/integrations/<id>/connections`. Hail reads
   the connection from Nango and saves it only when its `organization_id` tag
   is the caller's workspace. For a calendar it also reads the account's
   email address through the new sign-in (3 seconds at most; the label stays
   empty otherwise).
4. A tool with `many_accounts` in the catalog also saves which of the
   sign-in's accounts the agents work in (see GoHighLevel app above).

## Delete by hand

A disconnect or an account closing uninstalls Hail's app where the tool has
one, deletes the Nango connection, then the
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
  "https://api.nango.dev/connections/<connection-id>?provider_config_key=<unique key>" \
  -H "Authorization: Bearer $NANGO_SECRET_KEY"
```

## Email senders

On email, the tools act only when the sender is verified
(`emails.from_verified`, a DMARC pass). An unverified From gets no lookup.
