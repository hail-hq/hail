---
target: "Claude.ai Connectors Directory"
slug: claude-ai-connectors-directory
category: mcp-registry
url: "https://claude.ai/directory/manage"
score: 5
status: submitted
---

# Claude.ai Connectors Directory

Review the live [Directory Policy](https://support.claude.com/en/articles/13145358-anthropic-software-directory-policy) before submitting.

## TODO

- [x] Submitted (reported by the owner before 2026-11-16)
- [x] Portal shows "In review" (owner, 2026-11-16)
- [ ] Confirm these steps from the earlier draft were done before submitting:
  - [ ] Written permission for AI phone calls (Directory Policy 4.B), or a separate connector scope agreed with Anthropic
  - [ ] Description and MCP telemetry changes deployed and verified
  - [ ] Review account prepared, and every tool tested through a Claude custom connector
- [ ] Approved
- [ ] Published

## Content

Paste these into the portal at <https://claude.ai/directory/manage>.

- **Name:** Hail
- **Tagline (55 characters or fewer):**

  <!-- copy:tagline -->

  Get an AI agent that answers calls, texts, and email.
  <!-- /copy -->

- **Categories:** Communication, Productivity, Developer Tools
- **Docs URL:** <https://hail.so/docs/mcp>
- **Privacy policy URL:** <https://hail.so/legal/privacy>
- **Support contact:** hi@hail.so
- **Server:** `https://mcp.hail.so`, Streamable HTTP at the root path
- **Authentication:** OAuth with Dynamic Client Registration. Public discovery precedes sign-in for tool execution.
- **Icon:** the square app icon from the hail-website repo, `public/assets/brand/icons/icon-512.png`.

**Description (2,000 characters or fewer):**

<!-- copy:long -->

> Get an AI agent that answers calls, texts, and email. Make people glad they reached out.
>
> Run an AI receptionist or answering service for your business, support for your customers, outbound calls for sales, or a personal assistant. Your agent handles calls, texts, and email day and night, books appointments in your calendar, and passes a call to you or your team when a person is needed.
>
> Get a number in 120+ countries, or port your number, and send and answer email from your own domain.
>
> Your agent opens tickets in your help desk, and every call, text, and email reaches your app by webhook.
>
> Set it all up by chat from any MCP client, like Claude, ChatGPT, or Cursor, or build your own agent with the API. Hail is open source.

<!-- /copy -->

**Use cases:**

- Place an outbound AI call and read the outcome.
- Send an email, then check whether it was delivered, opened or bounced.
- Send a text message and read the replies.
- Buy a phone number and route it to a saved agent.

**Prerequisites:** a Hail account with credit. Calls and texts need an active phone number. Email needs a verified sending domain.

**Data direction:** read and write.

**Tools:** the portal syncs the live list. The server has 60 tools, listed in `mcp/hailhq/mcp/tools.py`.

| Group                | Tools                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Calls                | `place_call`, `get_call`, `list_calls`, `get_events`                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| Text messages        | `send_sms`, `get_sms`, `list_sms`                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| Email                | `send_email`, `upload_email_attachment`, `create_file_upload`, `get_email`, `list_emails`, `get_email_raw`, `get_email_attachment`, `get_email_events`, `get_email_stats`, `list_email_domains`, `route_email_domain`, `list_email_inboxes`, `create_email_inbox`, `update_email_inbox`, `delete_email_inbox`, `check_email_domain`, `add_email_domain`, `get_email_domain`, `check_email_domain_dns`, `verify_email_domain`, `set_email_domain_sending`, `set_hail_mail_address`, `delete_email_domain` |
| Agents               | `create_agent`, `update_agent`, `get_agent`, `list_agents`, `delete_agent`, `route_number`, `get_call_flow`, `set_call_flow`, `delete_call_flow`                                                                                                                                                                                                                                                                                                                                                         |
| Numbers              | `find_number_places`, `list_number_regions`, `quote_numbers`, `acquire_number`, `list_numbers`, `get_number`, `release_number`                                                                                                                                                                                                                                                                                                                                                                           |
| Registrations        | `get_verification`, `list_verifications`, `cancel_verification`                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| Knowledge base       | `add_knowledge_document`, `get_knowledge_document`, `list_knowledge_documents`, `delete_knowledge_document`, `search_knowledge`, `find_knowledge_document_tags`, `set_knowledge_document_tags`                                                                                                                                                                                                                                                                                                           |
| Contacts and account | `create_contact`, `list_contacts`, `lookup_contact`, `whoami`                                                                                                                                                                                                                                                                                                                                                                                                                                            |

## Steps to submit

1. Introduction: read the overview.
2. Connection: server URL `https://mcp.hail.so`, transport HTTP (Streamable), per-user OAuth.
3. Tools: the portal syncs the live tools and checks `title` and the read-only and destructive hints.
4. Listing and use cases: paste the fields above.
5. Company: use the legal name and contact on <https://hail.so/legal>.
6. Authentication: OAuth. Discovery is at `https://mcp.hail.so/.well-known/oauth-protected-resource`.
7. Data handling: first-party API.
8. Test and launch: paste reviewer access (see Reviewer testing below).
9. Compliance: check the acknowledgements below only after reading each against current practice.
10. Review: fix what the checklist flags, then submit.

## Policy acknowledgements

1. The submitter must read the guidelines personally before affirming that statement.
2. Hail's MCP server calls Hail's own API. The API operates the communication and registration services.
3. Tools charge for Hail services, including number purchases. They do not transfer money or financial assets between users.
4. **AI audio needs written permission.** Hail's live AI calls use text-to-speech. Section 4.B includes voice models and text-to-speech. The current connector cannot truthfully affirm that it generates no AI audio.
5. Descriptions must state tool contracts without model instructions or directions to invoke other tools. Runtime consent, confirmation and authorization checks remain necessary.
6. The MCP interface receives tool arguments, not Claude's full chat history. MCP diagnostic exports exclude request bodies, tool content, model messages and transcripts. Functional call, text, email and registration records remain subject to the privacy policy.
7. Public documentation must remain available before publication.

Code changes must be merged, deployed and verified before they support a live-server acknowledgement.
The code review is not a legal or organization-wide privacy certification.

## Reviewer testing

The policy requires a review account with sample data and at least three working examples.
A credit code alone does not supply a populated review account.
Reviewer instructions must include account access, OAuth steps, available senders and test destinations.

The self-tested statement requires actual tool execution through MCP Inspector or a custom Claude connector.
Unit tests, tool discovery and calls through other clients are separate evidence.
Tests that require paid actions, number release or registration documents need explicit authorization and disposable resources.
Each tool needs a recorded result. An error response alone does not demonstrate successful functionality.

## Notes

### Status

The owner reports the connector was submitted before 2026-11-16 and is in review (2026-11-16). No email from Anthropic yet.

Check the status (from <https://claude.com/docs/directory/submission-status.md>, read 2026-11-16):

1. Open <https://claude.ai/directory/manage>. Sign in with the organization that submitted Hail.
2. Open the Hail connector from the list of submissions.
3. Read the card at the top. It shows the status and the next step.

| Status            | Who acts next | What to do                                                       |
| ----------------- | ------------- | ---------------------------------------------------------------- |
| Draft             | Hail          | Nothing was sent. Finish the steps and submit.                   |
| In review         | Anthropic     | Wait. Anthropic emails the primary contact if it needs anything. |
| Changes requested | Hail          | Click **View feedback**, fix, resubmit.                          |
| Not approved      | Hail          | Click **View feedback**. Edit and resubmit.                      |
| Approved          | Hail          | Click **Publish**. Editing first sends it back to draft.         |
| Published         | Nobody        | Live as a Community connector.                                   |

Anthropic gives no fixed review time. Escalate a stuck review to `mcp-review@anthropic.com` with the listing name, the organization, and the status the portal shows.
