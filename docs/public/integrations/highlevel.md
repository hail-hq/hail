# Save leads and book in your CRM (GoHighLevel)

Connect your GoHighLevel account once, then let each agent know returning
customers, save new leads and book appointments, on calls, texts and email.

[Connect it](../agents.md#connect-your-own-tools-integrations) first (id `highlevel`). Then turn its tools on for an agent:

```bash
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
  [pick the account](../agents.md#connect-your-own-tools-integrations) your
  agents work in.
- Disconnecting also uninstalls Hail from that one account.
- With several calendars, name in the agent's instructions which one fits
  which request.
- Code: [`highlevel.py`](../../../core/hailhq/core/agent_tools/highlevel.py),
  [requests](../../../core/hailhq/core/integrations/highlevel.py).
