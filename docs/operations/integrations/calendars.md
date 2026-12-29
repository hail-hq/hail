# Google Calendar and Outlook Calendar

Part of [Integrations through Nango](../integrations.md). In Nango:
**Google Calendar** has the unique key `google-calendar`, **Outlook** the
unique key `outlook`, each with your own OAuth app.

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
   `https://api.<your domain>/oauth/callback` (the callback every tool shares).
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
