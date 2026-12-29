# Book appointments in your calendar (Google, Outlook)

Connect your Google Calendar or Outlook Calendar once, then let an agent see
when you are busy and book the time a caller agrees to, on calls, texts and
email.

[Connect it](../agents.md#connect-your-own-tools-integrations) first (id `google_calendar` or
`outlook_calendar`). Then turn its tools on for an agent:

```bash
# Say when you take bookings in the instructions.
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
- Code: [`calendar.py`](../../../core/hailhq/core/agent_tools/calendar.py),
  [calendar requests](../../../core/hailhq/core/integrations/calendar.py).
