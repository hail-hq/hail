# Use your help desk (Zendesk)

Connect your Zendesk once, then let each agent find the caller's tickets,
open tickets and add notes, on calls, texts and email.

[Connect it](../agents.md#connect-your-own-tools-integrations) first (id `zendesk`), with a sign-in or an API token.
Then turn its tools on for an agent:

```bash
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
- Code: [`zendesk.py`](../../../core/hailhq/core/agent_tools/zendesk.py).
