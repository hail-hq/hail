# GoHighLevel

Part of [Integrations through Nango](../integrations.md). In Nango:
**HighLevel**, unique key `highlevel`, with your own HighLevel app.

## App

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
4. For your own app, put its id (the client id up to the dash) in `APP_ID` in
   `core/hailhq/core/integrations/highlevel.py`. It is not a secret. HighLevel
   asks for it to list an agency's accounts and to uninstall the app.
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
  `companyId`). `GET /oauth/installed-locations` lists them, and one is picked
  as for any tool whose sign-in covers several accounts
  ([How a connection is saved](../integrations.md#how-a-connection-is-saved)).
- HighLevel refuses an agency's token on account requests. Hail swaps it for a
  token of the one account (`POST /oauth/location-token`, 24 hours), sends it
  through Nango's proxy as the `Authorization` header, keeps it in memory
  until 5 minutes before its end, and never logs or stores it.
- A disconnect uninstalls the app from the one account with that account's own
  token, so the agency's other accounts keep it.
- `loginWindowOpenMode=self` joins the sign-in address
  (`catalog.Integration.sign_in_params`): the HighLevel login opens in the
  sign-in window, not in a second one.

## Tools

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
