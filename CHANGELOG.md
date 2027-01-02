# Changelog

All notable changes to Hail are documented here. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and Hail adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Calls: choose whether call transcripts and summaries are kept, and for how long, with `transcript_enabled` and `transcript_retention_days` (7, 30 or 365 days) in your workspace call settings. Turned off, they are cleared when each call ends, after your webhook and summary email got them. API, MCP, CLI (`hail call settings set --transcript --transcript-days`) and SDK. Nothing changes until you change a setting.
- Calls: recordings can be kept while your account is open, next to 7, 30 or 365 days: send `null` for `recording_retention_days` (CLI: `--recording-days keep`). The default stays 30 days.

## [0.82.0] (2027-01-02)

The phone number you pick stays yours for a few minutes while you decide.

Component versions cut alongside this release:
**CLI `0.69.2`**. The SDK and the MCP server are unchanged.

### Added

- Keep a phone number on hold for a few minutes while you decide: no other workspace can take it until then (`PUT /v1/numbers/hold`).

## [0.81.0] (2027-01-02)

Your agent switches language when the person asks for it, and a person trying it from the browser gets their next setup steps sent to them.

Component versions cut alongside this release:
**SDK `0.51.2`**, **CLI `0.69.1`**, **MCP server `0.27.2`**.

### Added

- Calls: your agent switches to another language when the person asks for it, in any language the call supports; on a conversation from the browser it knows who is signed in and sends the next setup steps by text or email.

### Fixed

- Knowledge base: spreadsheets and CSV files with millions of rows are read to the end.

## [0.80.1] (2027-01-01)

Long files go into the knowledge base whole, and your agent answers from every page.

Component versions cut alongside this release:
**SDK `0.51.1`**, **MCP server `0.27.1`**. The CLI is unchanged.

### Fixed

- Knowledge base: files of any length are read to the end, like manuals with thousands of pages and spreadsheets with hundreds of thousands of rows.
- Knowledge base: finding tags in a whole long file finishes in the SDK and the MCP server, which now wait for the full read.

## [0.80.0] (2027-01-01)

A new agent gets its own email inbox, named after it, and answers mail from the first minute. Calls stop being charged the moment someone hangs up.

Component versions cut alongside this release:
**SDK `0.51.0`**, **CLI `0.69.0`**, **MCP server `0.27.0`**.

### Added

- Signup: ask your agent for a person while you talk to it in the browser, and your phone rings with a test customer the agent passes on to you (internal API for the console).
- Agents: a new agent gets its own email inbox, named after it. The agent response lists its addresses in `email_inboxes`. Create it with `email_enabled: false` for no email inbox.

### Fixed

- Calls: a call ends, and stops being charged, the moment someone hangs up, also when they leave while the agent is still starting.

## [0.79.1] (2026-12-31)

Your agent can stay on hold longer, and routine health checks no longer fill the server logs.

Component versions cut alongside this release:
**MCP server `0.26.1`**. The SDK and CLI are unchanged.

### Changed

- Server logs: successful health checks, routine MCP setup and idle HTTP measurements no longer repeat. Failed checks and worker errors stay visible.

### Fixed

- Calls: your agent can add time while it waits in a phone queue, so a long queue no longer ends the call before a person answers.

## [0.79.0] (2026-12-31)

You can choose who answers a number while it waits for approval: an agent, your own phone, or your phone first and then the agent. Your agent can work in GoHighLevel, and the knowledge base takes files as large as your plan's storage.

Component versions cut alongside this release:
**SDK `0.50.0`**, **CLI `0.68.0`**, **MCP server `0.26.0`**.

### Added

- Numbers: a number Hail buys once your documents are approved can carry a call flow, so it rings your phone or an agent from the first call. Change it while you wait with `PATCH /numbers/pending-purchases/{id}`, `hail numbers pending update`, or the MCP tool `update_pending_purchase`.
- Numbers: a waiting number says whether it takes calls, texts or both (`capabilities`).
- Integrations: connect GoHighLevel, and your agent knows returning customers, saves new leads with what they need, and books appointments in your calendars.
- Agents: a conversation held from the browser runs like a phone call, with the same agent, tools, time limit and billing. Its webhook events carry `"transport": "browser"`.

### Changed

- Call recordings start when the call is answered, so the first words are in the audio. A call that ends before the notice that it is recorded keeps no audio.

### Fixed

- Numbers: a number whose country asks for an address is bought with the address of your approved registration.
- Phone check codes: after a few codes in a row, the next one is ready within 30 seconds.
- Integrations: searching for a tool is faster.
- Texts: when you have no credits yet, the error says how to send a free trial text to your own phone.
- Texts and emails: after your agent books an appointment, its next replies remember it and stand by the time.
- Knowledge base: add PDFs and Word files as large as your plan's storage from the console, like manuals full of photos, and PDFs with stray accent marks are read.

## [0.78.0] (2026-12-29)

A number waiting for approval now says which registration it will be bought with.

Component versions cut alongside this release:
**SDK `0.49.0`**, **CLI `0.67.0`**, **MCP server `0.25.0`**.

### Added

- Numbers: a number Hail buys on approval says which registration buys it, and its state (`verification_id` and `verification_state` in the API, MCP and SDK, a DOCUMENTS column in the CLI). When an approval you already have buys it after 24 hours, `buys_after` says from when.

## [0.77.0] (2026-12-29)

Your agent keeps to its own language for the whole call, and you can read and change your workspace call settings from the API, MCP, CLI and SDK.

Component versions cut alongside this release:
**SDK `0.48.0`**, **CLI `0.66.0`**, **MCP server `0.24.0`**.

### Added

- Calls: read and change your workspace call settings (caller language, recording, time limit, AI line) with `GET` and `PATCH /v1/call-settings`, MCP, CLI (`hail call settings`) and SDK.

### Changed

- Numbers: a list of numbers comes sooner: paperwork rules are read once for the list.
- Calls: your agent answers in its own language unless you turn on Follow the caller's language (`follow_caller_language`) for the agent, the call or your workspace. Existing agents go back to their own language.

### Fixed

- Calls: when the caller says something while the agent gets its answer ready, and that answer already covers it, like "Are you there?", the agent does not reply to it again a turn late. New questions said meanwhile still get their answer.
- Numbers: a number you picked from the list is found again when you buy it or check its price again, also in countries where the carrier does not answer a search for the whole number.

## [0.76.0] (2026-12-28)

An address the carrier does not know no longer stops your number registration, your agent never says it is you, and a number search answers sooner.

Component versions cut alongside this release:
**CLI `0.65.0`**.

### Added

- Number registrations: check an address before you send the papers (`POST /verifications/address-check`).
- API: `GET /numbers/places?stock=false` answers sooner, with the matching places and no stock check.

### Changed

- Call events: a key press's `tool_call` event now records how many keys were pressed (`{"keys": 2}`), not which, and says `ok: false` when the press did not go out. `hail tail` shows "pressed 2 keys" or "key press failed".
- Calls: the built-in AI line says only that the agent is an AI, with no role like "assistant", in every language, so your greeting can name the agent's role.
- Number registrations: an address the carrier does not know no longer stops you. Your papers are saved and Hail settles the address. When the API names a closest address and yours is right, send `keep_address=true` to keep yours (API).
- Numbers: prices and paperwork for a list of numbers come sooner.

### Fixed

- Agents: on calls, texts and email, your agent never says it is you or a person your instructions name, and never answers identity checks as them.
- Number registrations: a mistake in the address is corrected for you, or you get the closest address to pick.
- Number registrations: a region is needed only in the US and Canada, and a postal code only where the country has them.
- Number registrations: forms that asked for a country now send it to the carrier the way it accepts it.

## [0.75.0] (2026-12-28)

Questions about your prices, hours and policies get the right answer from the first file you upload, with no setting to turn on.

Component versions cut alongside this release:
**SDK `0.47.0`**, **CLI `0.64.0`**, **MCP server `0.23.0`**.

### Changed

- Agents: every agent answers from your documents as soon as your knowledge base has one, unless you turn its `knowledge` setting off. In a workspace that never had a paid plan, agents set to off are switched on, since the setting did nothing there before; turn one off again with `knowledge` set to false. Workspaces that have or had a plan keep their setting (API, MCP, CLI, SDK).

### Fixed

- Calls: when the agent stops working mid-call, the caller hears a short line and the call ends, instead of silence on an open line.

## [0.74.0] (2026-12-27)

Pick a number that needs documents, send them, and Hail buys it for you once they are approved. You no longer come back to buy it.

Component versions cut alongside this release:
**SDK `0.46.0`**, **CLI `0.63.0`**, **MCP server `0.22.0`**.

### Added

- Numbers: Hail buys a number that needs documents once they are approved (`POST /numbers/pending-purchases`, `hail numbers pending`, MCP `create_pending_purchase` and the SDK).
- Numbers: a number Hail buys on approval can arrive with your agent already answering its calls and texts (`connect_agent_id` in the API, MCP and SDK, `--agent-id` in the CLI).

### Fixed

- Agents: an agent with no language of its own can save any of Hail's voices for the workspace's language.
- Number registrations: an address written another way ("07" for "7", a comma after the number, a postal code without its space) is accepted. When the address is not found, the closest one comes back in `ctx.suggested_address` (API), and an address problem shows before you pay.

## [0.73.2] (2026-12-27)

Your agent answers in the caller's language when they switch, books appointments in a connected Google or Outlook calendar, and stops calling anyone who asks not to be called again. Number registrations and knowledge base documents can be added before you pay. Hail's MCP Registry listing now leads with what a business gets.

Component versions cut alongside this release:
**SDK `0.45.0`**, **CLI `0.62.0`**, **MCP server `0.21.4`**.

### Added

- Signup: before you pay, you get a free test run of your own setup. Your agent answers your call like a caller's, passes the call on when you set that up, and sends you a test text and email (internal API for the console).
- Number registrations: send your papers first and pay after. They are saved on hold (`draft`) and go to the carrier once your plan or credit covers them. The amount set aside leaves out what your plan pays toward an included number (API).
- Integrations: connect Google Calendar or Outlook Calendar, and your agent books appointments at free times in your calendar, on calls, texts and email.
- Calls: your agent answers in the caller's language when they switch to another one the call can hear and speak ([Languages](docs/public/languages.md#calls-in-more-than-one-language) lists the call languages), with a voice for that language. On by default; turn it off with the agent's new `follow_caller_language` setting, or for one call on `POST /calls` (API, MCP, CLI, SDK).
- Calls: when a person you call asks not to be called again, in any language, the agent saves it and ends the call. Calls to that number are then refused, with no line in your instructions. `GET /v1/calls/suppressions` lists these numbers and `DELETE /v1/calls/suppressions/{number}` removes one (CLI `hail call suppressions`, SDK `calls.list_suppressions`).
- Knowledge base: add your documents before you choose a plan. They show as `held`, and your agent starts answering from them once a plan with the knowledge base is active (API, MCP, CLI, SDK). Upgrade the Python SDK to read them.

### Changed

- MCP Registry: the Hail server description now reads "Customers answered 24/7, leads chased, calls made for you. Get an AI agent or connect yours by MCP." (MCP server `0.21.4`).

### Fixed

- API: a request sent while Hail restarts for a release waits a few seconds and is answered, instead of failing with a `502`.

## [0.73.1] (2026-12-26)

Hail's listing in the official MCP Registry now names every use: an AI receptionist, a support agent, outbound sales, and a personal assistant.

Component versions cut alongside this release:
**MCP server `0.21.3`**. The SDK and CLI are unchanged.

### Changed

- MCP Registry: the Hail server description now reads "Phone and email API for AI receptionists, support agents, outbound sales, and personal assistants." (MCP server `0.21.3`).

## [0.73.0] (2026-12-25)

A phone check says how to send the next code and how the last code call ended. Call summaries say what the other person asked for or agreed to. When a call flow save is refused, the error names the field to fix, so your app can mark it.

Component versions cut alongside this release:
**SDK `0.44.0`**, **CLI `0.61.0`**. The MCP registry is unchanged.

### Added

- Phone checks: `methods` says how to send the next code (text, call, both or none), and `last_call` says how a code call ended. Read them with `GET /v1/phone-checks/{id}`, SDK `phone_checks.get` or `hail phone-checks get` (API, SDK, CLI).

### Changed

- Call summaries say what the other person asked for or agreed to and any next step, on calls your agent takes and calls it places (email and `call.summarized` webhook).

### Fixed

- Phone checks: when a code call cannot go through, any earlier code works again. A call Hail cannot place to a country is refused right away, and the `422` says what to use instead.
- Call flows: a refused save names the field a rule is about (`["body", "nodes", "ring", "ring_seconds"]`), so an app can mark that field. The CLI prints the step and the field (API, CLI).

## [0.72.0] (2026-12-25)

Put an agent on a number and it answers: its calls or texts turn on by themselves. Your address is checked when you register, so a wrong one shows on the form right away.

Component versions cut alongside this release:
**SDK `0.43.0`**, **CLI `0.60.0`**, **MCP registry `0.21.0`**.

### Changed

- Agents: putting an agent on a number's calls, texts or call flow turns that channel on for it. The number, and the call flow step, show when the agent is paused (API, MCP, CLI, SDK).
- Calls that answer from your documents: the agent reads the best match, the other documents that match and the text around them first, and each reply uses fewer tokens.
- Phone checks: a code goes by text to many more countries. When a text cannot carry it, the `422` is on `method`: send the code by call.
- Plans: Pro takes more calls at the same time, and each plan sets how many tools you can connect.
- Calls: a call whose agent answers from your documents is priced at the Premium rate.

### Fixed

- Agents and call settings: the console shows and plays Hail's AI line in the language your calls speak, not only in English.
- Numbers: your address is checked when you register, so an address the carrier will not take shows on the form instead of stopping the purchase later.
- Calls on your own Anthropic key: the agent's instructions and the conversation are cached between turns, so Anthropic charges less for a call with several turns.
- Call flows: when nobody takes a forwarded call and your agent is next, the caller hears ringing until the agent speaks, not a few seconds of silence.
- Calls: when the other person says a few words while the agent gets its answer ready, the agent gives that answer, then replies to those words, instead of starting over, so nobody waits on a silent line.
- Calls: when the agent's model, voice or speech-to-text stops working for good, the agent says it has to end the call and hangs up, instead of leaving the line silent.
- Calls: the help for `system_prompt` with `agent_id`, in the API, MCP, CLI and SDK, says it replaces the saved agent's instructions for that call, and points to `context` to add details and keep them.

## [0.71.0] (2026-12-24)

One phone that is no longer confirmed no longer stops your call flow: Hail skips that person and keeps ringing the others. AI clients that stay connected to Hail through an update keep reading your agents and other results.

Component versions cut alongside this release:
**SDK `0.42.0`**, **CLI `0.59.0`**, **MCP registry `0.20.0`**.

### Added

- Call flows: a ring step's `skipped_targets` lists the people Hail skips until their phone is confirmed (API, MCP, CLI, SDK).

### Fixed

- Call flows: a phone that is no longer confirmed no longer blocks the whole flow. Hail skips that person and keeps ringing the others.
- MCP: an AI client that stays connected across a Hail update keeps reading results, such as your agents, after a result field is added or removed.

## [0.70.0] (2026-12-24)

Free trial texts reach your own phone in any country Hail can text, not only the US, so you can try texting before you get a number.

Component versions cut alongside this release:
**CLI `0.58.1`**, **MCP registry `0.19.1`**.

### Added

- Texting: `GET /v1/sms/trial` takes an optional `phone` and returns `own_sender`, your own sender ID or number that texts that phone, when you have one.

### Changed

- Texting: free trial texts reach your own phone in any country Hail can text, not only the US.

## [0.69.0] (2026-12-24)

Once your registration is approved, the numbers it covers are ready to buy, with no second registration. Your agent can email a summary after each call. Phone check codes are free, and calls and texts go out from your own number.

Component versions cut alongside this release:
**SDK `0.41.0`**, **CLI `0.58.0`**, **MCP registry `0.19.0`**.

### Added

- Phone checks: codes are free for every workspace and never need credits or a plan. A workspace with no number of its own verifies its phone this way, then places its free trial calls.
- Phone checks: when too many codes go out in a short time, the `429` says when to try again, gives the wait in `Retry-After` and names the limit in `Hail-Error-Code`.
- Calls: `GET /v1/calls/trial` shows a workspace's free trial calls (used, left, and whether one is in progress), the phones they can reach, and `retry_after_seconds` while the next one has to wait.
- Agents: `call_summary_to` emails the people you list a short summary after each call the agent takes (API, MCP, CLI `--summary-to`, SDK).

### Changed

- **Breaking.** Calls go out from a phone number of your own. Without one, a workspace can place a few free trial calls to its own phone, once that phone is verified with a code. Other calls get `422` from the API and `hail call`, with the next step; get a number with `hail numbers acquire`.
- **Breaking.** Texts go out from your own number, or under your own sender ID where the country shows it; Hail's `HAIL` sender name is no longer used for them. `effective_default` on `GET /v1/sms/sender-id` is deprecated.
- Calls: Hail's welcome call to a new user is recorded like the workspace's other calls, following its recording setting.

### Fixed

- Numbers: once your registration is approved, the numbers it covers show first and are ready to buy, with no second registration. Numbers that need another one stay in the list, marked `reverification: true`.
- Voices: languages that offered only male voices, like Chinese, now have a female voice too.
- Calls and texts: the audit log keeps only the result of the marketing check, never a sentence about the call or text or the person contacted. Older entries are cleaned on upgrade.

## [0.68.0] (2026-12-24)

One saved agent can call each new lead with that lead's details, from the API, MCP, the CLI and the SDK. Hail checks a custom AI line when you save it: it must tell the person they are talking to an AI.

Component versions cut alongside this release:
**SDK `0.40.0`**, **CLI `0.57.0`**, **MCP registry `0.18.0`**.

### Added

- Calls: `context` on `POST /v1/calls`, MCP `place_call` and the SDK, and `--agent` with `--context` on `hail call`, so one saved agent can call each new lead with that lead's details.
- Texting: before your US number's texting registration is approved, your agent answers texts from your own verified test phone with a free trial text, so you can test it right away.
- Plans: each plan month records the usage warning its owners got (80% or 100% of its minutes, texts or emails).

### Changed

- Calls: shorter built-in AI lines, like "Hi, I'm an AI calling for {org}." on calls your agent places.
- Calls: when your agent records a call, it says "This call is recorded." in the call's language. If your AI line already says so, it skips this.
- Agents and call settings: a custom AI line must tell the person they are talking to an AI. Hail checks it when you save it in the console, API, or MCP.
- Agents and call settings: AI lines saved before this check are checked too. A line that does not say AI is cleared, and your agent says Hail's built-in AI line. Self-host: run `uv run python scripts/ops/check_ai_lines.py --yes` once after the update.
- Calls: when your agent records a call, the recording starts after the person on the call hears that it is recorded.
- Agents and call settings: a custom AI line can't contain < or >, because some voices read them as instructions.

### Fixed

- Numbers: each quote's new `plan_cents` names the part of the first month your plan pays.
- Calls: when an agent's greeting introduces it again right after the AI line ("I'm an AI assistant for ..."), the agent now leaves that part out, in every language.
- Calls: an agent on hold now answers a virtual assistant or menu that greets it or asks it something, instead of staying silent.
- Phone numbers: toll-free numbers in Caribbean countries and Bermuda no longer ask for papers you do not need to buy them.
- Phone numbers: a toll-free number that takes days to turn on now stays pending until it is ready, instead of failing after 2 hours.

## [0.67.0] (2026-12-21)

Searching your files shows exactly what your text and email agents read.

Component versions cut alongside this release:
**SDK `0.39.0`**, **CLI `0.56.0`**, **MCP registry `0.17.0`**.

### Fixed

- Knowledge base: searching your files (console, API, MCP) now shows exactly the pieces your text and email agents read, product code matches and surrounding text included.
- Knowledge base: a one-word text, email or search (a keyword, or a serial made only of letters) now searches your files.

## [0.66.0] (2026-12-20)

MCP agent results link to each agent's console page, where you choose the tools it may use on calls and replies.

Component versions cut alongside this release:
**MCP registry `0.16.0`**. The SDK and the CLI are unchanged.

### Changed

- MCP: the agent tools no longer set or show which tools an agent may use on calls and replies. Set them in the console, API, CLI or SDK.

### Fixed

- Verifications: a file of the wrong type is now refused naming its form field (`file.<slot>`), never the file's name.

## [0.65.0] (2026-12-19)

MCP clients see exactly which tools an agent may use, and saved HTTP tools show only their name, method and body mode.

Component versions cut alongside this release:
**MCP registry `0.15.0`**. The SDK and the CLI are unchanged.

### Fixed

- MCP now lists the allowed tool names for calls and agents and shows only the name, method and body mode of each saved HTTP tool.

## [0.64.0] (2026-12-19)

The Python SDK now tells you why a request conflicts, for example when a number's call flow is not one agent.

Component versions cut alongside this release:
**SDK `0.38.0`**. The CLI and the MCP registry entry are unchanged.

### Fixed

- Python SDK: a 409 now raises `HailConflictError` with the API's reason, for example when you route a number whose call flow is not one agent. `HailIdempotencyConflict` is only for a reused `Idempotency-Key`.
- The docs and the costs pages keep working when the browser translates them.
- Calls: on a quiet line the agent checks on the other person sooner and up to three times, and it says goodbye before it hangs up.

## [0.63.0] (2026-12-18)

US trial texts to your own verified phone are now free, with no credits needed.

Component versions cut alongside this release:
**CLI `0.55.0`**. The SDK and the MCP registry entry are unchanged.

### Changed

- US trial texting: trial texts to your own verified phone are now free and need no credits. A long text uses more than one.

## [0.62.0] (2026-12-18)

Your AI agent can call any API during a call, text or email, for example to find a free time in a calendar and book it.

Component versions cut alongside this release:
**SDK `0.37.0`**, **CLI `0.54.0`**.

### Added

- HTTP tools can call any API, for example to find a free time in a calendar and book it: pick the `method` (`GET`, `POST`, `PUT`, `PATCH`) and set `body_mode` to `arguments` to send only your inputs. Saved tools work as before. API, CLI and SDK; MCP shows both settings.

### Fixed

- Phone numbers: toll-free numbers for calls in Bermuda and Caribbean countries show up again when you look for a number.
- HTTP tools: an answer too long for the agent now says that part of it is missing, so the agent asks for less instead of saying something is not available.
- Calls: a call the person declines now ends as `busy`, not `failed`. `failed` stays for calls the carrier blocks.
- Knowledge base: each table in a Markdown or Word file is stored with its heading and column names, so your agent reads every figure under the right section and model.
- Knowledge base: when a caller says a model code without its brand or a speech error garbles its letters, your agent offers every model that fits, instead of one wrong guess or none.

## [0.61.0] (2026-12-16)

Set up call flows from the guide, MCP, the CLI and the SDK: ring your phone, or let your AI agent answer first and hand the call to you.

Component versions cut alongside this release:
**SDK `0.36.0`**, **CLI `0.53.0`**, **MCP registry `0.14.0`** (published).

### Added

- Call flows: a "Call flows" guide with the four starting flows (your AI agent answers, ring your phone, your AI agent first and then your phone, your phone first and then your AI agent) and the phone check.
- MCP: `get_call_flow`, `set_call_flow` and `delete_call_flow`, so your AI client can set who answers a number's calls.
- CLI: `hail numbers flow get|set|delete` and `hail phone-checks start|confirm|list|stop`.
- SDK: `client.numbers.get_call_flow`, `set_call_flow`, `delete_call_flow`, and `client.phone_checks` (`start`, `confirm`, `list`, `stop`).

### Changed

- Call flows: each phone a ring step calls rings apart from the caller and from every other phone, and joins the caller only after its answer check.
- Handovers: a contact who picks up after the caller cancelled no longer hears the call.

### Fixed

- Call flows: when your AI agent hands calls over to your phone, the handover works even when the agent has its own list of tools.
- Calls: when an email, a text or a lookup takes a few seconds, your agent tells the caller it is on it, so they never wait in silence.
- Calls: when a text to the caller cannot go through, your agent offers to send it by email instead of trying another text.
- Calls: your agent tells similar models apart by the part that differs, like "T4P or T4S?", and offers every close match, instead of saying each full model code again.
- Knowledge base: when speech recognition mishears a product code, your agent reads the data sheet around the closest code's own piece, not the file that matched the misheard words.

## [0.60.0] (2026-12-14)

Set up number registrations, carrier codes, HTTP tools and your own model key in the Hail console; MCP results link you to the right page.

Component versions cut alongside this release:
**MCP registry `0.13.0`** (published).
One database migration: a new table for signup calls.

### Changed

- MCP: number registrations, carrier codes, HTTP tools for agents and your own model key are now set in the Hail console. MCP results link to the right console page.

### Fixed

- Knowledge base: when a caller names a product code, your agent reads every document that names it first, so a figure on a short form or table is found even when other models' data sheets match the question's words better.
- Test key for your own ElevenLabs, Cartesia or Deepgram key no longer passes a key that cannot run calls, and names the provider's error.
- Call flows: when a ring step rings your phone, you get 10 seconds to press 1 after you hear the whole prompt, and the caller no longer hears the prompt meant for you.
- When a caller's answer does not come through, your agent asks them to repeat it within seconds instead of staying silent.
- Knowledge base: your agent lists similar models with their figures in written follow-ups, looking them up first when needed, and gives a figure that differs by mode (on-grid or back-up) with its mode.

## [0.59.0] (2026-12-13)

Describe an HTTP tool only when it helps: the description is optional.

Component versions cut alongside this release:
**`cli-v0.52.0`** (Homebrew + GitHub Releases).
No database migration.

### Changed

- Agents: an HTTP tool's description is optional.

## [0.58.0] (2026-12-13)

Give each team its own email address, like support or billing, and its own agent answers it.
Your agent leaves a short message at a voicemail box, and a call flow that rings your phone first now rings it.

Component versions cut alongside this release:
**`sdk-v0.35.0`** (PyPI), **`cli-v0.51.0`** (Homebrew + GitHub Releases), MCP registry **0.12.0**.
One database migration: a new table for email inboxes.

### Added

- Email: give each team its own email inbox (like support or billing), each answered by its own agent.

### Changed

- Calls Hail places: when a call reaches a voicemail box after the greeting, your agent leaves one short message and hangs up, instead of waiting for a person.

### Fixed

- Call flows: a flow that rings your phone first now picks up the call and rings your phone. Before, the caller heard ringing and your phone never rang.
- Calls: when a caller asks for an email and none is on file, your agent asks them for their address first, and finds it in your help desk twice as fast.
- Call flows: a ring step now dials the phones it lists. Before, it skipped every phone and went straight to its next step.

## [0.57.0] (2026-12-13)

Your texts go out from a number that can reach the person's country. When none of your numbers can, Hail tells you the next step before anything is sent, and never charges for it.

Component versions cut alongside this release:
**`sdk-v0.34.0`** (PyPI), **`cli-v0.50.0`** (Homebrew + GitHub Releases), MCP registry **0.11.0**.
No database migration.

### Fixed

- Texts: with no `from`, Hail picks a number that can text the recipient's country, and refuses the text, with the next step, when none of your numbers can, instead of sending one the carrier will refuse. Agent texts, replies and handover notices follow the same rule. A text the carrier refuses for its route has `failure_reason` and `failure_message`.

## [0.56.0] (2026-12-12)

Your call flow can ring your phone, record the whole call, and show your caller's number on the phones it rings.
Your agent can speak British, Australian, Canadian, Irish, Indian, New Zealand or South African English.

Component versions cut alongside this release:
**`cli-v0.49.0`** (Homebrew + GitHub Releases).
Two database migrations: a new call flow shows the caller's number by default, and an index for the calls a flow connects to a phone.

### Added

- Call flows: a step can ring your phone before your agent, or instead of it. Turn on the answer check, and the person who picks up presses 1 to take the call. A voicemail can't take it by mistake.
- Call flows: record the whole call. The caller and each person who picks up hear a notice first, and you can show the caller's number on the phones that ring.
- Webhooks: you get a `call.forwarded` event when your call flow connects the caller to a phone.
- Calls: your agent can speak British, Australian, Canadian, Irish, Indian, New Zealand or South African English, with 4 to 6 voices for each.
- Calls: your agent can speak Spanish from Spain, Mexico or Argentina, Portuguese from Brazil or Portugal, and French from France or Canada, with 4 voices for each.

### Changed

- Self-host: set the Google Cloud location of Gemini speech, chat and document search one by one, to run each where Google answers your server fastest (`GOOGLE_CLOUD_LOCATION`, `GOOGLE_CLOUD_CHAT_LOCATION`, `GOOGLE_CLOUD_EMBEDDING_LOCATION`).
- Self-host: every Google API (Gemini chat, speech and document search, the Gemini voice list, place search) now runs as one Google Cloud service account. Set `GOOGLE_CLOUD_PROJECT` and `GOOGLE_APPLICATION_CREDENTIALS`; `GEMINI_API_KEY`, `GOOGLE_CLOUD_API_KEY` and `GOOGLE_GENAI_USE_VERTEXAI` are removed.
- Calls: your agent never asks for, or reads back, the number of the call when someone asks to be called back.
- Calls: a caller who spells out their email address can get more than one email from your agent, on the same call or a later one, and your agent tells them the real reason when an email cannot go out.
- Calls: most of your agent's turns go straight to the point, without an acknowledgement.
- Calls Hail places: when the call is answered but nobody speaks, your agent says its AI introduction, then waits a few seconds for an answer before saying why it is calling.
- Knowledge base: when several models match what the person said, your agent names them and confirms which one is theirs before giving a figure, gives every figure with its full model code, and lists the similar models in a written follow-up.
- Email: the notice that Hail stopped forwarding to an address links to Email settings in the console.

### Fixed

- A greeting or AI line of only spaces now counts as not set: calls no longer open with a stray ".", and a blank agent AI line falls back to the workspace AI line.
- Calls: your agent answers as soon as the other person stops talking, even when the speech-to-text is slow to finish their words. Before, it could stay silent until they spoke again.

## [0.55.0] (2026-12-11)

Calls and texts that read like sales or promotional messages go out only when you mark them as marketing, and your agent never texts one.
Your agent keeps calls quick.
Set up your own email domain, turn it on or off, and change your hail-mail address from your AI assistant.

Component versions cut alongside this release:
**`sdk-v0.33.0`** (PyPI), **`cli-v0.48.0`** (Homebrew + GitHub Releases), MCP registry **0.10.0**.
One database migration: a hail-mail address may have no name after the `+`.

### Added

- Calls and texts sent with an API key or MCP that look like sales or promotional messages need `message_type: "marketing"`. Without it, Hail refuses the send with `403` and says what to change. Hail also refuses a marketing call or text whose content shows the recipient did not agree to hear from you.
- Texts your agent writes that look like sales or promotional messages are not sent.
- Email: turn sending from a custom domain on or off from MCP (`set_email_domain_sending`), the CLI (`hail email domain sending`) and the SDK (`sends_enabled`).
- MCP: set up your own email domain from your AI assistant: `check_email_domain`, `add_email_domain`, `get_email_domain`, `check_email_domain_dns`, `verify_email_domain` and `delete_email_domain`.
- Email: the name after the `+` in a hail-mail address is optional. Send `local_prefix_name` as `null` or `""` for `<workspace>@<base>` (CLI: `--local-prefix-name ""`, SDK: `local_prefix_name=""`, or `clear_local_prefix_name=True` on `patch`). Change the address later from MCP (`set_hail_mail_address`) or the CLI (`hail email domain address`).

### Changed

- Calls: your agent keeps calls quick. It acknowledges in a word or two, reads back only details that are costly to get wrong, and files a help desk request without reading it all back.
- Knowledge base: your agent reads the text around the best match in a document, so a data sheet whose tables are split across pages gives the right figure.
- Calls: your agent reads product and model codes without saying "dash", and says it only when the caller asks to hear the code again.

## [0.54.0] (2026-12-10)

Your agent searches your documents during calls, texts, and email, understands product codes even when they are misheard, and offers the closest codes when none match exactly.
On a call, your agent can send the answer by text or email, and it answers the caller when they reply.

Component versions cut alongside this release:
**`cli-v0.47.0`** (Homebrew + GitHub Releases).
No database migration.

### Added

- Knowledge base: your agent searches your documents again with other spellings when the first passages do not answer, and tells the caller it is checking.
- Knowledge base: when a product code matches none in your files, your agent offers the closest codes.
- Calls: the knowledge search reads the caller's last few sentences together, and spoken numbers are written as digits where speech recognition can.
- Calls: your agent can follow up by email even when the caller's address is not saved, and answers their reply.

### Changed

- Call recordings are made by the voicebot itself and no longer use LiveKit recording minutes. Each is one stereo file, the agent on the left and everyone else on the right, including the person a call is handed over to and keypad tones.
- Calls: long numbers and codes are read with a clear pause between groups, in every voice.
- Calls: asked to say a number or code more slowly, the agent says it two characters at a time.

### Fixed

- Calls: every voice pauses between the groups of a long number without saying "point".

## [0.53.0] (2026-12-09)

Your agent waits quietly when someone asks it to hold, and reads long numbers and codes slowly, one group at a time.
Give an agent an email address and it answers that email inbox right away.

Component versions cut alongside this release:
**`cli-v0.46.0`** (Homebrew + GitHub Releases).
No database migration.

### Added

- Agents with help desk tools on get default steps for them: check the person's tickets first, add to an open ticket instead of opening another, check a new request with them before filing it, and speak of their request, not of tickets. The agent's own instructions win when they differ.
- Calls: when the other person asks the agent to hold, it stays quiet until they speak again, and checks in every two minutes of silence while it waits.

### Changed

- Email: routing an address to an agent with Email off turns its Email on, instead of refusing. An agent that already answers another address keeps its Email setting.
- Calls Hail places: the agent starts its greeting sooner after a person answers.
- Calls: asked to say a number or code more slowly, the agent says it one group at a time and checks that you got it.
- If one of Hail's voices stops working during a call, the agent goes on in a voice of the same gender when Hail knows the voice's gender, without switching back and forth or announcing the change.
- Each tool call in a call's `tool_call` event now says whether it worked (`ok`, left out when Hail cannot tell), and Hail's own tools add when they ran (`started_at`, `ended_at`).
- Every call has a time limit. `HAIL_VOICE_MAX_DURATION_SECONDS=0` no longer turns it off: 0 or less means 300 seconds.
- Calls: only workspace members on the line hear how to change the agent's setup; other callers get a short apology.
- Calls: the agent stays in the call's language and says it cannot switch, instead of offering to.
- A call with `agent_id` that sends only part of `voice_config` keeps the agent's other settings, and its voice while the language stays the same.

### Fixed

- Calls: after a phone menu hands over to a person, the agent no longer speaks every few seconds of silence.
- Calls: long spelled numbers and codes are read in short groups, with a pause between them.
- Calls: no voice reads the agent's spelling markup aloud when it spells out a code or number.
- Calls: a word heard inside hold music no longer ends a hold, and music on the line no longer makes the agent ask whether it can be heard.
- Calls: after a silent stretch the agent asks whether the other person is still there, not to repeat themselves.
- Calls: the agent acknowledges a request to wait once.
- Calls: the agent gives details when asked, not before.
- Calls: the agent presses a menu key only after the menu offers it.
- Calls: the agent confirms the result before it ends a business call.
- Calls: a slow database no longer delays the start of a call.

## [0.52.0] (2026-12-07)

Find a local number by typing a place the way people say it: a city, a nickname like NYC, or a borough like Brooklyn.
Your agent can add time to a call that needs it, and the call hangs up cleanly at its time limit.

Component versions cut alongside this release:
**`sdk-v0.32.0`** (PyPI), **`cli-v0.45.0`** (Homebrew + GitHub Releases), MCP registry **0.9.0**.
No database migration.

### Added

- Find numbers by place: type a city, a nickname like NYC, or a borough. Nicknames need the optional `GOOGLE_CLOUD_API_KEY`, a Google Cloud key that can call Places API (New).
- `GET /v1/numbers/places` turns what you typed into up to 5 places with local numbers in stock, each with the `city` and `region` to send to `POST /v1/numbers/quotes`.
- MCP: `find_number_places`.
- CLI: `hail numbers places <query> --country US`.
- SDK: `client.numbers.places(country_code, query)`.
- Your agent can add time to a call that needs it (`extend_call`, on every call), and is reminded to wrap up before the time limit.

### Changed

- `GOOGLE_API_KEY` is renamed `GEMINI_API_KEY`: move its value. Hail's key names now say which API each key calls.
- At the time limit, the call really hangs up after the goodbye, also on calls without a handover.

## [0.51.0] (2026-12-07)

Hail tags each knowledge base file with its brands and serial IDs, and you can set them yourself from the API, MCP, CLI and SDK.

Component versions cut alongside this release:
**`sdk-v0.31.0`** (PyPI), **`cli-v0.44.0`** (Homebrew + GitHub Releases), MCP registry **0.8.0**.
No database migration.

### Added

- Knowledge base: Hail finds the brands and serial IDs (model or product codes) in each file it reads and tags the file with them.
- `POST /v1/knowledge/documents/{id}/tags/find` reads the whole file, not only its start, and replaces its automatic tags. For large files such as spreadsheets.
- MCP: `set_knowledge_document_tags` and `find_knowledge_document_tags`. `list_knowledge_documents` filters by `tag_type` and `tag_value`.
- CLI: `hail knowledge tag`, `hail knowledge find-tags`, and `hail knowledge list --brand` or `--serial-id`. `hail knowledge get` shows a document's tags.
- SDK: `client.knowledge.set_document_tags`, `find_document_tags`, and `list_documents(tag_type=..., tag_value=...)`.

### Changed

- Tags you set on a document stay as you set them: Hail never changes that tag type on that document again.

## [0.50.0] (2026-12-07)

Gemini, xAI and AssemblyAI voices, Charon as the default voice, several tag values per
knowledge base document, and call flows and phone checks in the API.

Component versions cut alongside this release:
**`cli-v0.43.2`** (Homebrew + GitHub Releases), MCP registry **0.7.2**. The SDK is unchanged.
Two database migrations: knowledge base tags hold several values, and new call flow and phone check tables.

### Added

- Call flows: `GET`, `PUT` and `DELETE /v1/numbers/{id}/call-flow` set what happens to a number's incoming calls.
- Phone checks: `POST /v1/phone-checks` confirms a phone with a 6-digit code, by text or by call.
- Knowledge base: a document holds several values of each tag type, including the new `serial_id` type (a model or product code). `GET /v1/knowledge/documents` takes `tag_type` and `tag_value`.
- Pick and preview Gemini, xAI, and AssemblyAI voices for your calls, in more languages.
- Connect your own Gemini, xAI, or AssemblyAI API keys for speech.
- `voice_config.voice_provider` names the provider of an agent's or call's voice. Hail fills it in when you save a voice.

### Changed

- `PATCH /v1/numbers/{id}` with `voice_agent_id` answers 409 when the number has a call flow with more steps than one agent.
- Calls answered by Claude Sonnet 5.5 on Bedrock: the agent starts its reply sooner.
- One Google key: `GOOGLE_API_KEY` now also serves knowledge base embeddings. `GEMINI_API_KEY` is removed; move its value to `GOOGLE_API_KEY`.
- Charon is Hail's default voice in every language it speaks. Saved voices stay.
- A voice that is not one of Hail's voices needs your own key for its voice provider.
- If a voice stops working during a call, the agent goes on in another voice and says so once.
- The voice picker shows Charon first, then Hail's other phone voices, chosen to stay available for years.
- On Hail's speech key, calls use Hail's speech model. Choosing another model needs your own key.

### Fixed

- Calls through a phone menu: no extra turn right after the greeting.
- Call recordings are saved and shown again.

## [0.49.0] (2026-12-03)

Excel files and long tables in the knowledge base are searchable, down to one row.

Component versions cut alongside this release:
**`sdk-v0.30.1`** (PyPI), **`cli-v0.43.1`** (Homebrew + GitHub Releases), MCP registry **0.7.1**.
One data migration: stored Excel files are read again.

### Changed

- Documents: the embedding key is read from `GEMINI_API_KEY` (empty: `GOOGLE_API_KEY`).
- Documents: Excel files are read and searchable, sheet by sheet, and long tables are searchable down to one row.
- Documents: after a rate limit from the embedding service, Hail sends fewer pieces per request and waits as long as the service asks.

## [0.48.0] (2026-12-03)

Search for a phone number by its digits, or quote one exact number again, in the API,
MCP server, SDK and CLI. Calls answer sooner, call recording is part of the call price, and
plan minutes can pay a call's per-call fee.

Component versions cut alongside this release:
**`sdk-v0.30.0`** (PyPI), **`cli-v0.43.0`** (Homebrew + GitHub Releases), MCP registry **0.7.0**.
No database migration.

### Added

- Number catalogs: `in_stock` and `stock_checked_at` on each row, from the weekly carrier sync.
- Number search by digits (`contains`, `ends_with`) and by exact number (`e164`) on `POST /numbers/quotes`, MCP `quote_numbers`, the SDK (`numbers.quotes()`, `numbers.acquire()`) and the CLI (`--contains`, `--ends-with`, `--e164` on `hail numbers quotes` and `hail numbers acquire`).

### Changed

- Calls: the agent answers sooner after the other party stops talking.
- Plans: plan minutes pay a call's per-call fee before the balance, at call start, for inbound calls and on handover.
- Call recording is included in the call price. The API and `hail call --recording` help say so.
- Call rates: Telnyx rates from its 2026-11-30 rate update, and DIDWW outbound rates added to `costs/voice.json`.

### Fixed

- Voice: OpenAI reasoning models get tool requests that OpenAI accepts. The house chat model and pickup transcription read `OPENAI_API_BASE_URL` (blank: OpenAI's default).
- A late recording update no longer undoes a failed, finished or unavailable recording, and an upload that ends after a recording was deleted is removed too.

## [0.47.0] (2026-12-02)

Calls open with one greeting after the AI line. The CLI and MCP server
describe the greeting the same way.

Component versions cut alongside this release:
**`cli-v0.42.1`** (Homebrew + GitHub Releases), MCP registry **0.6.1**.
No database migration.

### Changed

- Calls open with one greeting: the agent leaves out a second hello after the AI line.

### Fixed

- Handover: the person who answers the handover phone no longer hears the end of a sentence meant for the caller.

## [0.46.0] (2026-12-01)

Documents: upload Excel workbooks and view them in the console, and get an
email when a number you bought is active. The CLI, SDK and MCP server take
Excel files.

Component versions cut alongside this release:
**`cli-v0.42.0`** (Homebrew + GitHub Releases), **`sdk-v0.29.0`** (PyPI),
MCP registry **0.6.0**. Two database migrations (plan end reason, number top-up reminder).

### Added

- Documents: upload Excel (.xlsx) workbooks to your knowledge base and view them in the console. In the API, SDK, CLI and MCP.
- Numbers: the workspace owners get an email when a number they bought is active, and a reminder an hour after a purchase that needed more credits.

### Fixed

- Zendesk: team members on the Contacts list (any role) link their phone and email like saved contacts.

### Changed

- Zendesk: a contact saved with both a phone number and an email gets their tickets from both found and updated, on calls, texts and email.

## [0.45.0] (2026-12-01)

Documents: open the original file of any knowledge document, and sort
documents with tags. The CLI, SDK and MCP server catch up with the 0.44.0
plan wording and Zendesk tools.

Component versions cut alongside this release:
**`cli-v0.41.0`** (Homebrew + GitHub Releases), **`sdk-v0.28.0`** (PyPI),
MCP registry **0.5.0**. One database migration (document tags).

### Added

- Documents: open a knowledge document's original file, and tag documents (for example by brand) to sort them. In the API, SDK and CLI.
- MCP: `create_agent` and `update_agent` take `integration_tools`, to turn on a connected integration's tools (such as Zendesk) for an agent.

### Changed

- Knowledge base: files are deleted when a plan ends, or 30 days later when it ended for failed payments.
- Zendesk sign-in now returns through your own API domain.
- CLI, SDK and MCP: knowledge base help says it comes with the Pro, Business and Enterprise plans.

## [0.44.0] (2026-12-01)

Zendesk: your agents find, open and add notes to the caller's tickets, on
calls, texts and email. Each workspace has a limit on calls at the same time.

Component versions cut alongside this release: none. Two database
migrations (call limits, integration connections).

### Added

- Zendesk: connect your help desk once, then your agents find the person's tickets, open new ones and add internal notes, on calls, texts and email. Comes with the Pro, Business and Enterprise plans. Self-host: set `NANGO_SECRET_KEY`.
- Calls: each workspace has a limit on calls at the same time, set by its plan. A call over it is refused: `POST /calls` returns 429, and a call in fails with `end_reason` `too_many_calls` (or `too_many_calls_from_caller` when that caller already has calls in progress).

### Changed

- Knowledge base: help, errors and docs say it comes with the Pro, Business and Enterprise plans, instead of early access turned on by support.
- Calls: a short sound said while the agent talks no longer stops it. Speaking over it for about a second does, in every language.
- Calls: the agent gives a long answer in short parts and checks in between, even when its instructions ask for detail.
- Calls: when the agent hears speech that does not fit the conversation (a TV, a radio, other people), it says so and asks instead of answering it.
- Calls: on a call the agent places, it starts speaking sooner after a one-word pickup such as "Hello?".
- Knowledge base: an agent that answers from your documents says it is not sure when they do not cover a question, in calls, texts and email, instead of guessing.

## [0.43.0] (2026-11-28)

Subscription plans: the call minutes, texts, emails and numbers a plan
includes are used first, then credits pay the rest. Knowledge files can go
from a browser straight to storage.

Component versions cut alongside this release:
**`cli-v0.40.0`** (Homebrew + GitHub Releases). One database migration
(subscription plans).

### Added

- Plans: the call minutes, texts, emails and numbers a workspace's plan includes are used first, then credits pay the rest.
- Knowledge files can go from a browser straight to storage (`/v1/knowledge/uploads`, for Uppy). Self-host: run `terragrunt apply` for the bucket's CORS rules.

### Changed

- Connecting a new phone system comes with the Business and Enterprise plans (`POST /v1/sip-connections`). Self-hosted Hail has no plans, so every workspace can connect one.

## [0.42.0] (2026-11-27)

Agents answer calls, texts and email from your own documents with the
knowledge base (early access). A call whose phone system sent one of your own
numbers as the caller now says why its caller is hidden.

Component versions cut alongside this release:
**`cli-v0.39.0`** (Homebrew + GitHub Releases), **`sdk-v0.27.0`** (PyPI),
MCP registry **0.4.0**. One database migration (the knowledge base).

### Added

- Knowledge base (early access): upload manuals, FAQs and part lists, and agents answer calls, texts and email from them, in any supported language (`/v1/knowledge`, `knowledge` on agents, CLI `hail knowledge`, SDK and MCP).
- A call whose phone system sent one of your own numbers as the caller says why its caller is `anonymous`: `caller_hidden_reason` on the call and its `call.*` webhooks.

### Changed

- `POST /v1/calls` reserves the `caller_hidden_reason` metadata key.

## [0.41.0] (2026-11-27)

Connect your phone system needs no country: Hail reads each caller with the
country of the number called. The SIP server shows its first characters,
then dots, until Hail's team sends the full address.

Component versions cut alongside this release:
**`cli-v0.38.0`** (Homebrew + GitHub Releases). No SDK or MCP change. One
database migration (the connection's country becomes optional).

### Changed

- Connect your phone system needs no country: Hail reads each caller with the country of the number called. `hail sip-connections create --region` is optional, and `update --region` / `--clear-region` set or clear it.
- The masked SIP server shows its first characters, then dots.

## [0.40.0] (2026-11-25)

Connect your phone system is open to every workspace, in the console, the API
and the CLI. A failed ownership check names the cause and the next step.

Component versions cut alongside this release:
**`cli-v0.37.0`** (Homebrew + GitHub Releases). No SDK or MCP change. No
database migration.

### Added

- Connect your phone system is open to every workspace, in the console, the API and the CLI (`hail sip-connections`).

### Fixed

- A failed ownership check of a connected number names the cause and the next step.

## [0.39.0] (2026-11-25)

Connect your phone system: keep your number and your phone system (PBX), and
send the calls you choose to a Hail agent. Hail's team sets it up with you.
Contacts can be phone system extensions, for handover. A failed webhook
delivery shows a short reason, such as a TLS or connection failure.

Component versions cut alongside this release:
**`cli-v0.36.0`** (Homebrew + GitHub Releases), **`sdk-v0.26.0`** (PyPI),
MCP registry **0.3.0**. One database migration (connected phone systems).

### Added

- Connect your phone system: keep your number and phone system, and send its calls to a Hail agent. Hail's team sets it up with you.
- Contacts can be phone system extensions, for handover.

### Fixed

- Webhooks: a delivery that cannot reach its endpoint shows a short reason, such as a TLS or connection failure.

## [0.38.0] (2026-11-24)

Calls can always hang up: every call keeps `end_call` and `send_dtmf`, whatever
its tools list says, so a bring-your-own model must support tool calling.
Webhooks can send a test event before you save an endpoint.

Component versions cut alongside this release:
**`cli-v0.35.0`** (Homebrew + GitHub Releases). No database migrations.

### Added

- Webhooks: send a test event to an endpoint before you save it with `POST /v1/webhooks/test`, and see the receiver's answer.
- Self-host: set `HAIL_SIP_INBOUND_SECRET` to refuse Twilio calls that lack the shared SIP header. Empty means no check.

### Changed

- `end_call` and `send_dtmf` stay on every call, so a bring-your-own model must support tool calling.

### Fixed

- Calls can always hang up, and call prompts never name a tool the call does not have.

## [0.37.0] (2026-11-23)

A refused US texting registration now says why: Hail's fix first, then the
carrier's own words. Trial texting help points to the console Overview.

Component versions cut alongside this release:
**`cli-v0.34.0`** (Homebrew + GitHub Releases). No database migrations.

### Changed

- US texting registration: a rejection now shows the carrier's own reason after Hail's fix, in the console, the API and the email.
- Trial texting: the CLI help, the MCP tool and the API point to the console's Overview > Test a text.

## [0.36.0] (2026-11-22)

An AI agent using the MCP server can now upload a US texting consent
screenshot and get its public evidence link. The consent disclosure check
accepts policies named by their link words. Self-hosts drop the old hail-mail
prefix columns: upgrade to 0.35.0 first.

No component versions are cut alongside this release: the CLI and SDK did not
change for users. Database migrations run on deploy.

### Added

- MCP: upload a US texting consent screenshot with `create_file_upload` and get its public evidence link.

### Changed

- US texting registration: the consent disclosure may name "Privacy Policy" and "SMS Terms" instead of their web addresses.
- Self-host: the database drops the old `local_prefix_user` and `local_prefix_org` columns. Read `local_prefix_workspace` and `local_prefix_name`. The API still accepts the old field names. Upgrade to the 0.35.0 release first (the commit tagged `sdk-v0.25.0`).

## [0.35.0] (2026-11-21)

Hail-mail address fields have clearer names: `local_prefix_workspace` is the
part before the `+`, and `local_prefix_name` is the part after it. The old
names are deprecated. Used alone in CLI flags or SDK client methods, they still
work with any server. With an older server, requests that use the new names
fail with a 422 error.

Component versions cut alongside this release:
**`cli-v0.33.0`** (Homebrew + GitHub Releases) and **`sdk-v0.25.0`** (PyPI).
Database migrations run on deploy.

### Changed

- Email: hail-mail prefix fields are now `local_prefix_workspace` (before the `+`) and `local_prefix_name` (after it). The old `local_prefix_user` and `local_prefix_org` still work and are deprecated.
- CLI and SDK: the new prefix names (`--local-prefix-workspace` and `--local-prefix-name` in the CLI, `local_prefix_workspace` and `local_prefix_name` in the SDK) need a Hail server from this release or newer. The old names, used alone, still work with older servers.
- CLI: `hail email domain` commands (register, get, verify, route) print `Workspace:` and `Name:` instead of `User prefix:` and `Org prefix:`.

## [0.34.0] (2026-11-21)

Webhooks can send your receiver's own `Authorization` header. Companies
register for US texting at low volume by default, with lower fees. Agent emails
to callers go only to their saved address and use the call's language.
Self-hosts with per-carrier inbound trunks must update the shared trunk
before upgrading (see Changed).

Component versions cut alongside this release:
**`sdk-v0.24.0`** (PyPI). Database migrations run on deploy.

### Added

- Webhooks can send an `Authorization` header to your receiver: set `authorization` on `POST`/`PATCH /v1/webhooks` (SDK too). Hail encrypts it and never returns it.
- US texting registration: companies register at low volume (up to 2,000 texts a day, lower fees) unless they set `daily_texts` to `OVER_2000`.
- US texting registration: when the faster lane still cannot verify your company, the registration waits for you (`step: needs_information`) and can be cancelled, so you can register again.

### Changed

- Self-host: inbound calls can use one LiveKit trunk per carrier, locked to that carrier ([LiveKit Cloud §4](docs/public/self-host/livekit-cloud.md#4-inbound-calls)).
- Self-host: the voicebot image is about 0.9 GB smaller, and a release that changes only Hail code adds a few MB of new image layers instead of every package again.
- Self-host: US trial texts come from pool numbers marked with `scripts/ops/sms_trial_numbers.py` ([Twilio setup](docs/public/self-host/twilio.md)). `HAIL_SMS_TRIAL_NUMBER` and `HAIL_SMS_TRIAL_SENDING` are gone.
- **Breaking.** Self-host with a `LIVEKIT_<CARRIER>_SIP_INBOUND_TRUNK_ID` set: before upgrading, add `hail-placeholder-shared` to the shared inbound trunk's `numbers`, or empty `LIVEKIT_SIP_INBOUND_TRUNK_ID`. A shared trunk with no numbers now takes calls to every number.

### Fixed

- Agents: "email me" on a call reaches only the caller's own saved email.
- Agents: one phone call sends at most 3 emails, and emails to the caller say they came from a phone call.
- Agents: the fixed lines of an email to the caller are in the call's language.

## [0.33.0] (2026-11-19)

Agents can call your own API with HTTP tools, answer email, and know the
date and time. Calls return their transcript and a summary. Number
verification can read documents before filing and resubmit after a rejection.
A workspace can send trial texts to its own verified US phone.

Component versions cut alongside this release:
**`cli-v0.32.0`** (Homebrew + GitHub Releases) and **`sdk-v0.23.0`** (PyPI).
The MCP registry entry moves to 0.2.0. Database migrations run on deploy.

### Added

- Agents can email your saved contacts by name, and the caller when their number is a saved contact. They never email an address someone says or types.
- Agents can call your own API during calls, texts and email: add `http_tools` on `POST`/`PATCH /v1/agents` (CLI, SDK, MCP too). Each request is signed like a webhook. A tool `url` that is private or does not resolve is refused on save with `URL host is private or could not be resolved`.
- Call agents know the date, time and time zone at the start of each call.
- Text and email reply agents know the date, time and time zone too.
- Calls: `GET /v1/calls/{id}` returns the call's transcript, and the new `call.summarized` webhook sends the transcript and a short summary after each call.
- US trial texting: a workspace can send trial texts to its own verified phone from a Hail number, with no US registration needed. Set it up in the console under Numbers.
- Rejected number registrations can be fixed and sent again for 30 days with `POST /v1/verifications/{id}/resubmit` (MCP: `resubmit_verification`).
- `sms.received` webhooks and `received` SMS events have a new `compliance_keyword` field: `STOP`, `START` or `HELP` when the text is one of those keywords, otherwise `null`.
- [Hail for Vercel Chat SDK](https://github.com/hail-hq/chat-sdk-adapter/releases/tag/v0.1.0): the published [`@hail-hq/chat-sdk-adapter`](https://www.npmjs.com/package/@hail-hq/chat-sdk-adapter) connects SMS webhooks and replies to Chat SDK. Hail maintains the adapter; its Vercel vendor-official listing requires separate acceptance.
- MCP: the server now sends usage instructions, a website link and a vector icon when a client connects. Every tool input has a description.
- MCP: supports protocol 2026-07-28 (`server/discover`) and sends a title and description.
- MCP: `resources/list`, `resources/templates/list` and `prompts/list` answer without signing in (the lists are empty).
- Upload links: `POST /v1/uploads` returns a one-time URL to `PUT` a file to with no key, for email attachments and verification documents. `POST /v1/verifications/check` checks a verification form without filing it. MCP: `create_file_upload` and `check_verification`.
- US texting: a registration that waits for credit now says how much it needs in `credit_needed_cents`. The sum over the waiting registrations is one top-up for all.
- US texting registration: upload a consent screenshot with `POST /v1/verifications/sms/evidence`, use the public link it returns, and delete it with `DELETE` on that link. Verbal consent no longer needs a screenshot link.
- MCP: `preview_sms_application` shows the campaign text a carrier reviews before a US texting registration is submitted. It files and charges nothing.
- Hail records what the carrier charged for each call, from Twilio, Telnyx and DIDWW.
- New `GET /v1/numbers/options`: number types per country, with prices and papers, filtered by `capabilities`.
- Carrier call rates per minute, by country and line type, in `costs/voice.json` (Twilio, refreshed weekly; Telnyx, added by hand).
- `POST /v1/numbers/quotes` takes an optional `subject_type` (`person` or `business`) and returns each offer's `paperwork` for it.
- Number paperwork says when the address can be in any country: the new `address_any_country` item, from DIDWW.
- Email agents: route an address to an agent, and it answers inbound mail in the thread (CLI `hail email domain route`, MCP `route_email_domain`). Turn it off per agent with `--no-email` or `email_enabled=False`.
- CLI: `--http-tools-file` on `hail agents create|update`, `--no-http-tools` on `update`, and `hail agents rotate-tool-secret <id>`.
- `hail-sdk`: `http_tools`, `agents.rotate_tool_secret()`, call `transcript`, and `email_agent_id` on `email_domains.patch()`.
- Number verification: `POST /v1/verifications/document-check` (MCP `check_verification_documents`) reads uploaded documents with AI to fill the form and warn.
- US texting: read and correct a saved registration with `GET`/`PATCH /v1/verifications/{id}/application` (CLI `hail numbers amend-sms`, MCP `amend_sms_application`).
- US texting: free toll-free texting verification for an owned US or Canadian toll-free number (`purpose=sms` with its `number_id`).
- US texting: companies outside the US and Canada can register with their own tax or company number.
- Email: turn off sending from a custom domain with `sends_enabled: false`; inbound mail still arrives.
- Hail Cloud: a new workspace can talk to its saved agent in the browser before it buys a number, with 5 free minutes.
- MCP: with `NEXT_PUBLIC_POSTHOG_KEY` set, the HTTP server sends PostHog tool and argument names, timings, client and model names, and for signed-in callers their user id, email, name and organization id. Tools then take an optional `llm_model` input. Argument values and results are never sent.

### Changed

- Webhooks to CGNAT addresses (`100.64.0.0/10`, used by Tailscale), multicast, IPv6 site-local, or hosts that do not resolve are now refused, and existing ones fail on delivery. Self-hosters can allow them with `HAIL_WEBHOOK_ALLOW_PRIVATE_NETWORKS=true`.
- A webhook `target_url` or BYO LLM `base_url` whose host is private or does not resolve is refused with one error text, which ends in `URL host is private or could not be resolved`.
- Calls: on Hail's cloud, a call's time limit is cut to the minutes your credit pays for, and `POST /v1/calls` returns 402 when it pays for less than one minute to that destination.
- **Breaking.** A hail-mail user prefix now belongs to one organization (`409` if taken), and mail to `<user>@` or `<user>+<any alias>@` reaches that organization.
- **Breaking.** An organization holds one hail-mail address, role names such as `admin` cannot be new user prefixes, and an address given up stays out of reach of other organizations.
- A send with no `from` now uses a verified custom domain over the hail-mail address.
- Inbound email is free at zero balance: the message is still stored and shown, with no charge.
- The built-in AI line on calls is spoken in the call's language. Custom lines are spoken as written.
- **Breaking.** `GET /v1/agents/prompt-templates` is retired and returns 410. Hail's shared prompts are no longer shown to customers.
- Number verification (`purpose=number`) holds the setup fee and first month at start, or returns 402; the hold returns on rejection or cancel.
- US texting: credit is checked again before the campaign is filed (`waiting_for_credit: true` until then).
- US texting samples: only one needs STOP, the sender name check ignores spaces and case, and `sample_N_type` is optional.
- US texting: the opt-in reply filed with a campaign now states message frequency and rates.
- US texting: numbers in US territories need US texting registration too, and text-capable quotes include the monthly SMS fee.
- UK numbers: local, mobile and toll-free come from one carrier; national (03) numbers are for companies only.
- Text agents: `metadata.skipped_reason` now covers more reasons, such as `sms_registration` and `send_blocked`.
- US and Canada toll-free quotes that ask for `sms` list only numbers Hail can verify for texting.
- Verification: a rejected number verification's `rejection_reason` now says what to fix.
- Hail Cloud: closing an account releases its numbers, cancels carrier registrations and deletes texting answers.
- MCP: tool input rules live in the schema, so a bad argument is refused before the API call.

### Fixed

- Webhook deliveries waiting to be sent are kept, without using a retry, while their subscription is paused. They go out once it is active again.
- Call agents no longer pause before saying a person's name.
- MCP: `preview_sms_application` no longer fails with "the API and this MCP version differ" on a US texting form that lists its consent methods.
- Email: informational mail no longer carries `List-Unsubscribe` headers, so an email agent no longer skips it as list mail. Marketing mail still does.
- Billing: the same charge or credit can no longer be written to the ledger twice.
- Numbers: among numbers you can buy online, the cheapest now comes first, even when it needs more papers.
- Verification: when several Twilio requirements accept only the same document, the form asks for it once.
- Verification: Twilio checks where one document covers several items (a passport for name and ID number, one company register extract for several items) no longer fail.
- Voice replies start sooner: the call's instructions are cached after the first turn.
- Verification: when Twilio refuses to check the submitted details, the customer sees that the details were not accepted, instead of "carrier unavailable; try again later".
- Numbers: a number whose carrier asks for a company registration certificate is offered to companies only.
- Numbers: a number you can buy online now ranks above one only support can order, even when that one needs no papers.
- Email: a forward is checked for credit again when it is sent, not only when the mail arrives.
- US texting: a filing with changed details now needs enough credit for a new submission before Hail files it.
- US texting: a number the carrier refuses for a registration now gets an audit row with the reason (a new one when the reason changes), and Hail retries it less often.
- US texting: when the carrier refuses a person's number, Hail now tries their next number.
- Text agents: a text to a workspace with no credits is skipped before the AI writes a reply (`metadata.skipped_reason: "insufficient_funds"`).
- Numbers: a DIDWW number routed to an agent now takes calls.
- Numbers: US and Canadian searches by area code no longer hide numbers or return another area code.
- Email: a phone call can no longer read a member's email history through the phone number in their profile.
- Webhook and BYO LLM URL checks now read international domain names the way the connection does (IDNA 2008).
- Call agents answer follow-up questions before they say goodbye.

## [0.32.0] (2026-10-30)

Email stops sending to addresses that hard bounce, complain or unsubscribe,
and the Gmail and Yahoo unsubscribe button now works. Verifications carry a
name, and US texting registration is charged per step.

Component versions cut alongside this release:
**`cli-v0.31.0`** (Homebrew + GitHub Releases) and **`sdk-v0.22.0`** (PyPI).
Database migrations run on deploy.

### Added

- Email: every send carries the sending organization in its `Feedback-ID` header, so Google Postmaster Tools can show spam rate per organization for mail from the Hail mail domain.
- Verifications carry the person's or company's name (`subject_name`); an organization may hold several of each kind and picks one at purchase with `verification_id`.
- CLI: `hail numbers quotes` lists live offers and the verifications that can buy each one.
- Email suppressions: list them with `GET /v1/emails/suppressions` and remove one with `DELETE /v1/emails/suppressions/{address}`. CLI: `hail email suppressions list` and `hail email suppressions delete <address>`.
- Verifications show where a US texting filing is (`step`: `confirm_identity`, `filing`, `carrier_review`).
- US texting: after a rejected campaign, a person who files again with the same details keeps their confirmed brand, with no new PIN or brand fee.
- `hail-sdk`: `emails.list_suppressions()` and `emails.delete_suppression(address)` list and remove suppressed email addresses.
- Handover: while the agent dials a contact, the contact gets a text and an email with the caller's number and the reason.
- Hail Cloud emails the organization's owners when a verification is approved or rejected.
- Email: a hard bounce or a spam complaint adds the recipient to the organization's suppression list, so the next send to that address is blocked (403).

### Changed

- Agent texts and emails are no longer limited to 5 per call; each is billed as usual.
- **Breaking.** `GET /verifications/sms-fees` is removed. US texting registration fees are charged per step (submission, carrier review, monthly) and shown in the console.
- **Breaking.** US texting registration (`purpose=sms`) needs `fields.text_types` when its requirements list it: the kinds of texts you send, as option keys joined by commas (a person picks 1 to 5, a company 2 to 5). Without it: 422. Fields of kind `choices` take several options; see `min_choices` and `max_choices`.
- Verification forms now enforce `max_length` on every field, for every carrier: a longer value gets 422. Length counts UTF-16 code units (an emoji counts as 2).
- US texting registration: on Telnyx, the website, company name, person name and email take at most 100 characters.
- US texting registration: refusal and rejection messages no longer say "the carrier"; refusals name the 10DLC registry.
- The time-limit goodbye and the goodbye when a call's own LLM keeps failing are spoken in the call's language.
- Email: a send to more than one recipient (to, cc and bcc together) no longer carries the one-click unsubscribe header. Unsubscribe links now work for one year.

### Fixed

- Email: the unsubscribe button in Gmail and Yahoo now works. Hail accepted only a click on the link before.
- US SMS registration: Telnyx campaigns are filed with the reply sent after STOP, which Telnyx requires.
- US SMS registration: the STOP and HELP replies a subscriber gets are the ones filed with the campaign, named for the sender; HELP gives your own contact email.
- Quotes list only the verifications that can buy the offer, and a second verification with no name for the same kind is refused (409).
- Handover: the agent connects the caller and says nothing to the contact.
- Handover: the caller can say stop while it rings.
- Handover: a silent line or a carrier message gives the caller back.
- `call.transferred` fires once the contact's side speaks and stays on.

## [0.31.0] (2026-10-23)

The API stops naming the carrier behind numbers, quotes and verifications.
Verifications are kept per person or company, and a call's own recording
choice wins over the workspace setting.

Component versions cut alongside this release:
**`cli-v0.30.0`** (Homebrew + GitHub Releases) and **`sdk-v0.21.0`** (PyPI).
`hail-sdk` 0.20.0 cannot read quotes from this API; upgrade to 0.21.0.
Database migrations run on deploy.

### Added

- Verifications: `GET /verifications/requirements` and `POST /verifications` accept a number offer's `quote_id` (for `purpose=number`) or one of your `number_id`s (for `purpose=sms`).
- MCP: a stdio entry point in the MCP container (`python -m hailhq.mcp.stdio`) for hosts that require stdio. It uses `HAIL_API_KEY`.
- Numbers: quotes return `incomplete` and, per offer, your matching `verification` (`id`, `state`). `GET /verifications/sms-fees` takes an optional `number_id`.
- Numbers: an organization may hold a verification as a person and one as a business for the same number type. Each quote offer lists `subject_types` and your `verifications` per subject type; `POST /numbers` takes `subject_type`, and numbers return the `subject_type` they were bought with.

### Changed

- Calls: `recording_enabled` on a call or agent now wins in both directions. `true` records even when the workspace has recording off, and `false` turns it off.
- MCP: number, quote and verification tools no longer show which carrier backs a number. Verification tools take `quote_id` or `number_id` instead of `provider`.
- **Breaking.** API responses no longer name the carrier or carry carrier ids or carrier error text. `provider` in requests is ignored; see the OpenAPI spec.
- **Breaking.** Number verifications need the offer's `quote_id` (422 without it). Quotes also list numbers support orders by hand (`by_request: true`).
- `hail-sdk` 0.21.0 and the CLI drop `provider`. `hail numbers register-sms` takes `--number-id`.
- **Breaking.** `subject_type` (`person` or `business`) is required on `GET /verifications/requirements` and `POST /verifications`, and on the MCP verification tools. Quote offers' `verification` is deprecated: read `verifications`.
- `hail-sdk` 0.21.0: `numbers.acquire(subject_type=...)`. CLI: `hail numbers acquire --subject-type`; `hail numbers register-sms` requires `--subject-type` (`--subject` still works).

### Fixed

- Numbers: an approved verification as a person now buys numbers that accept one. Before, only a business verification was used.
- MCP: every tool now sets `annotations.title`, and `submit_verification` declares types for `fields`, `documents`, `files` and `address`, so MCP directories list them correctly.
- Voice: carrier-confirmed rejections finish as `failed` instead of `busy`. Call responses and failure webhooks include a readable `failure_message`; blocked destinations explain that calling the destination is disabled. Genuine busy responses keep their status.

## [0.30.0] (2026-10-20)

Sender ID SMS to about 110 countries, voice suggestions by language, and call
recording on by default.

Component version cut alongside this release:
**`cli-v0.29.0`** (Homebrew + GitHub Releases). No SDK release.
Database migrations run on deploy.

### Added

- Sender ID corridors cover every country Twilio documents, not six. `POST /sms` with no `from` sends from the organization's sender ID (or `HAIL`) to about 110 countries where Twilio delivers a dynamic alphanumeric sender ID unchanged (Denmark, Sweden, France, Italy, Jamaica, ...); 43 countries where operators replace the ID (Finland, Mexico, India, ...) and 68 with no dynamic sender ID, or none Twilio vouches for (US, Canada, Spain, Luxembourg, ...), keep using the organization's dedicated number. Destinations resolve by country, so +1 Jamaica no longer follows the US rule. There is one table per carrier that can send sender-ID SMS (`sender_id_sms_carrier`): Twilio (108 countries) and Telnyx (111), each generated from that carrier's own per-country documentation by `scripts/sender_id_corridors.py`; a carrier without a table requires a dedicated number everywhere. A sender-ID send on Telnyx names the organization's messaging profile (`messaging_profile_id`, required by Telnyx for an alphanumeric sender), found on the org's Telnyx numbers or created once.
- Voice suggestions by language: onboarding and Call settings suggest up to three voices that speak the workspace's language. The workspace's default language applies to every call unless the call or agent sets one. New env: `VOICE_SHORTLIST_PREFERENCES`, `CARTESIA_MODEL_LANGUAGES` (values in `.env.example`).
- The console plays a workspace's first line in the chosen voice.
- Self-host: `HAIL_ASSET_ALLOWED_ORIGINS` lists extra browser origins that may load call recordings. Empty keeps only `https://hail.so`. Apply with `terragrunt apply`.

### Changed

- Call recording is on by default with 30 days of retention. A workspace that has not saved a choice is asked once during onboarding.
- Voice: an unsure voicemail check rechecks the whole recorded greeting with Deepgram.
- Call recordings are encoded at 48 kbps instead of 128 kbps: files are half the size and load faster, with no audible change to speech.
- CLI: `hail tail` prints "Waiting for new events. Press Ctrl-C to stop." on stderr when it starts following, so an idle stream no longer looks stuck.
- Voice: LiveKit upgraded to 1.8.8.
- Self-host: `deploy.yml` prunes unused Hail images older than 48 hours, needs 20 GiB free before a pull, and rotates container logs at 10 MB.

### Fixed

- Voice: calls recover better from background noise and interruptions, and voicemail detection works in more languages.
- Voice: the wait after pickup is capped, the agent no longer greets twice, and longer voicemail greetings finish before the pickup fallback.

## [0.29.0] (2026-10-19)

Optional call recording, US SMS registration, and number search by area code
and city in every country.

Component versions cut alongside this release:
**`cli-v0.28.0`** (Homebrew + GitHub Releases) and **`sdk-v0.20.0`** (PyPI).
Database migrations run on deploy.

### Added

- Optional call recording. A workspace turns it on and picks 7, 30 or 365 days of retention. Agents and single calls can opt out. Playback via `GET /calls/{id}/recording`. Off by default. CLI: `hail call --recording`. SDK and MCP: `recording_enabled`.
- US SMS registration: organizations register their own A2P 10DLC brand and campaign (business or person) with Twilio or Telnyx via console, API (`purpose=sms` on `/verifications`), CLI (`hail numbers register-sms`) and MCP. A person registering through Telnyx confirms with the PIN Telnyx texts them (`POST /verifications/{id}/confirm`, `hail numbers confirm-sms`, MCP `confirm_verification`); `confirmation` on a verification says when. The carrier fee is debited from prepaid credit at filing. Texts from a US long code to a US number need the sending number on an approved registration (422 otherwise); `POST /sms` without `from` prefers such a number. An approved registration can be cancelled (`DELETE /verifications/{id}`, `hail numbers cancel-sms`, MCP `cancel_verification`); its monthly fee stops after the month of the cancellation (Telnyx: at least 3 monthly fees from approval; `minimum_months` in `GET /verifications/sms-fees`). New env: `TWILIO_PRIMARY_PROFILE_SID`.
- US SMS campaign filings need a privacy policy link and a terms link. Hail adds the standard consent text to the opt-in description.
- Number search by area code and by city, in every country: `area_code`, `city` and `region` on `POST /numbers/quotes`. CLI: `hail numbers acquire --area-code --city --region`. SDK and MCP take the same fields. Each offer has `locality` and `region`.
- `GET /numbers/regions` lists US states and Canadian provinces. An unknown `region` gets 422.
- Database support for low-balance reminders (3 days and 1 day before release) and idle-number warnings.

### Changed

- Voice: the voicemail-detection and Speechmatics model ids are read from env. New env: `OPENAI_TRANSCRIBE_MODEL`, `GOOGLE_AMD_MODEL`, `SPEECHMATICS_MODEL` (values in `.env.example`).

### Removed

- **Breaking.** `conversation_id` is gone from `POST /v1/calls` and `POST /v1/emails` requests and from call and email responses. Nothing ever created a conversation, so the field was always null. A request that still sends it now gets 422 (the request bodies reject unknown fields). `hail-sdk`: `client.emails.create()` no longer takes `conversation_id`, and the `Call` / `Email` models no longer have it. The empty `conversations` table and the `calls.conversation_id` / `emails.conversation_id` columns are dropped.

### Fixed

- `hail-sdk`: `NumberOffer.provider` accepts `didww`. Before, a DIDWW offer failed SDK validation.
- The key check for your own Cartesia key uses `sonic-3.6`. `sonic-2` is retired on 2026-10-20.
- Self-host docs and the Terraform output use `aws ses set-active-receipt-rule-set` to activate the receipt rule set.

## [0.28.0] (2026-10-13)

A public webhook event catalog, and multi-org users land in their oldest
workspace by default.

Component versions cut alongside this release:
**`cli-v0.27.0`** (Homebrew + GitHub Releases). No SDK release. No migrations.

### Added

- `GET /v1/webhooks/event-types` lists every webhook event with its label and channel. It needs no API key and is exempt from the anonymous rate limit. Subscription create and update validate against the same list (`core/hailhq/core/webhook_events.py`). The OpenAPI spec now has one shared `WebhookEventType` enum.

### Changed

- **Behavior change.** A user in more than one workspace now resolves to their oldest membership when the request names no workspace. This applies to API keys and to console tokens without an active workspace. Before, the API picked the lowest workspace id, which could differ from the console's default workspace. A multi-org user's API key can now act in a different workspace than before.
- CLI: the generated API client is rebuilt from `openapi/openapi.yaml`. Go callers of the internal client see `WebhookEventType` in place of `WebhookSubscriptionCreateEventTypes` and `WebhookSubscriptionPatchEventTypes`. No `hail` command changes.

## [0.27.0] (2026-10-13)

An agent can buy numbers, manage agents and pass carrier verification over
MCP, with a server-checked price lock. An agent can hand a live call to a person.

Component versions cut alongside this release:
**`cli-v0.26.0`** (Homebrew + GitHub Releases) and **`sdk-v0.19.0`** (PyPI).
Migrations `0052` to `0056`.

### Added

- `POST /numbers` takes an optional `expected_total_cents` (monthly plus setup, in cents). The order is refused with 409 and nothing is charged when the quoted total differs. Python SDK: `client.numbers.acquire(expected_total_cents=...)`. CLI: `hail numbers acquire --expected-total-cents`. Clients that omit it behave as before.
- MCP tool `acquire_number`: buys a quoted number. It needs `confirm_total_cents` (monthly plus setup) from `quote_numbers`, and the server checks it. Marked destructive because it spends money. Deploy the API before the MCP service: against an API without `expected_total_cents`, the hosted MCP tool fails with 422.
- MCP tools `quote_numbers`, `list_numbers`, `get_number`, `release_number`, `get_agent`, `update_agent` and `delete_agent`. `release_number` and `delete_agent` need a matching confirmation argument. `update_agent` takes `handover_contacts` and `handover_max_duration_seconds`, and `clear_fields` accepts `handover_max_duration_seconds`. All MCP tools now set `readOnlyHint`, `destructiveHint`, `idempotentHint` and `openWorldHint` annotations and a title.
- MCP tools for carrier verification: `get_verification_requirements`, `submit_verification`, `list_verifications`, `get_verification` and `cancel_verification`. An agent can now read what a carrier needs, submit the user's details and documents, poll the state, and then buy the number, with no console step. `submit_verification` is irreversible and needs `attest_authorized: true`. The telemetry exporter drops tool-call arguments, requests, responses and exception text by design, so verification details never reach exported traces.
- Human handover: agents can hand a live call to a contact you pick (`handover_contacts` on agents, `hail agents --handover`, `transfer_call` tool, `call.transferred` webhook).
- Human handover to team members: `handover_contacts[].contact_id` also takes `member:<user id>` (the id `GET /contacts` returns), so an agent can hand a call to an org member with a phone, not only a contact.
- Forward addresses are verified before Hail relays mail to them. A new `forward_to` address gets a confirm link (7-day token, one button, POST confirms); a verified member's own login email is verified at once. `GET /v1/forward-targets` lists statuses and `POST /v1/forward-targets/{address}/resend` sends a new link (10-minute cooldown). Mail to an unverified address is skipped with `suppressed_reasons: forward_target_pending`. A spam complaint on a forward stops that address and notifies the org's owners. Per org: at most 10 unconfirmed addresses and 20 confirm mails per day. Addresses already in `forward_to` are marked verified by migration `0055`; nothing changes for them.
- Optional Logfire backend and AI-agent observability: service logs, request/HTTP/database traces, actor identity, voice/SMS model and tool spans, and API-to-voicebot correlation. Payload filtering keeps conversation content and credentials out of exported traces.

### Changed

- **Behavior change.** MCP: `recipient_consent` on `place_call`, `send_sms` and `send_email` must be the boolean `true`; strings and numbers are refused. Clients that sent a string such as `"true"` must now send a JSON boolean.
- Forwards and Hail's own confirm mails are sent from `noreply+<org>@mail.hail.so`. `noreply` and `forwarder` are reserved user prefixes: minting or renaming to them returns 422, and migration `0056` adds the matching CHECK.
- API, voicebot, and MCP deployments report their deployed commit SHA in telemetry. Backend images roll through the existing deployment workflow; no CLI or SDK release is required for these changes.

## [0.26.0] (2026-10-06)

Agents that answer calls and texts on a number, inbound calls on Twilio,
Telnyx and DIDWW, and SMS that sets itself up.

Component versions cut alongside this release:
**`cli-v0.25.0`** (Homebrew + GitHub Releases) and **`sdk-v0.18.0`** (PyPI).
Migrations `0050` and `0051`.

### Added

- **Agents.** `POST /v1/agents` saves a brain (instructions, greeting, AI
  line, voice, tools, limits). `PATCH /v1/numbers/{id}` routes a number's
  calls (`voice_agent_id`) and texts (`sms_agent_id`) to one. `POST /v1/calls`
  accepts `agent_id`. CLI `hail agents`, `hail numbers route`; MCP
  `list_agents`, `create_agent`, `route_number`; SDK `client.agents`,
  `client.numbers.route`. [docs/public/agents.md](docs/public/agents.md).
- **Inbound calls** on Twilio, Telnyx and DIDWW numbers. Hail registers the
  number at the carrier and on a per-carrier LiveKit inbound trunk when it
  routes calls to an agent, and the voicebot answers with the agent. New
  webhook `call.received`; every `call.*` payload carries `direction`,
  `from`, `to`, `agent_id`. New `end_reason` values `no_agent`,
  `insufficient_funds`. Setup: [LiveKit Cloud §4](docs/public/self-host/livekit-cloud.md#4-inbound-calls)
  and the carrier pages.
- **Inbound texts answered by an agent.** A text worker in the voicebot
  service replies from the agent's instructions and the thread, through the
  same LLM chain as calls; STOP/HELP stay Hail's. YES/START/UNSTOP are an
  opt-in only from a person who opted out; from anyone else the agent gets them.
- **AI line templates.** Inbound default `Hi, this is an AI assistant
answering on behalf of {org}.`; workspace default in
  `organization_call_settings.ai_disclosure_line`, per-agent override.
- `GET /v1/agents/prompt-templates` returns the full prompt the model gets
  for calls it answers, calls it makes and texts, read-only. The console shows
  it under Instructions.
- DIDWW numbers can be quoted and bought through `POST /numbers/quotes` and
  `POST /numbers`; end-user registration runs through `/verifications`
  (`provider=didww`). New settings `DIDWW_API_KEY`, `DIDWW_ENVIRONMENT`.
- Env: `LIVEKIT_SIP_INBOUND_TRUNK_ID` (one inbound trunk for every carrier;
  `LIVEKIT_TWILIO_SIP_INBOUND_TRUNK_ID` and friends stay as optional
  per-carrier overrides), `TWILIO_SIP_TRUNK_SID`, `DIDWW_VOICE_IN_TRUNK_ID`.
  Migration `0050`.

### Changed

- **SMS setup is automatic.** An SMS-capable number joins its organization's
  messaging service when it becomes active, and again when a texts agent is
  assigned to it. A background pass finishes any setup that failed. Twilio
  Messaging Services now carry Hail's inbound webhook (`/sms/inbound`), so
  inbound texts need no console setup. `POST /numbers/{id}/enable-sms` stays
  as the idempotent repair call, and a carrier refusal is a 502 with a plain
  message.
- A text reply and an inbound call now say what the agent can help with when
  the opening line did not.
- `CallResponse`, `SmsResponse` gain `agent_id`; `PhoneNumberResponse` gains
  `voice_agent_id`, `sms_agent_id`, `inbound_registered`.
- `organization_call_settings.max_duration_seconds` is nullable (null = service default).
- `POST /v1/calls` 422 text: "either system_prompt, llm or agent_id must be provided".

## [0.25.0] (2026-09-28)

Hardening after the `/v1` move: rate-limit buckets key on the parsed token,
deprecation headers only go on real legacy routes, MCP discovery no longer
500s on odd bodies, and every SMS surface states the same sender rule.
Verifications are sent to the carrier when created, and each carrier has its
own number catalog.

Component versions cut alongside this release:
**`cli-v0.24.0`** (Homebrew + GitHub Releases). The SDK stays at `sdk-v0.17.0`
(docstring change only).

### Changed

- **`email.received` webhook URLs.** `raw_url` and each attachment `url` are
  built from `HAIL_API_URL` and start with `/v1`, matching
  [docs/public/webhooks.md](docs/public/webhooks.md) and `GET /v1/emails/{id}`.
  Before, they carried the host SES posted to and the legacy path. Consumers
  that match the old prefix must update.
- **`API_RATE_LIMIT_PER_MINUTE` must be ≥ 1.** `0` or a negative value fails
  at startup instead of returning 429 or 500 on every request.
- **`hail tail` waits on 429.** It sleeps for `Retry-After` and retries the
  same cursor. `--no-follow` waits once, then returns the API error.
- `/healthz`, `/openapi.json`, `/docs`, `/redoc` and unmatched paths no longer
  carry `Deprecation` and `Link` headers. Only matched legacy customer routes
  do.
- Anonymous MCP `tools/list` needs an `Mcp-Session-Id`; `notifications/initialized`
  is accepted with one before auth. Anonymous `initialize` counts are pruned.
- **Number catalog files.** `costs/telephony.json` is now `costs/twilio.json`
  and `costs/schema/telephony.schema.json` is now
  `costs/schema/numbers.schema.json` (v3). Rows gain `provider`,
  `verification_required`, `available` and optional `setup_usd`.

### Added

- **Verifications go to the carrier at creation.** `POST /v1/verifications`
  submits the draft to the carrier. If the carrier refuses or is down, the
  row stays `awaiting_review` and a background worker retries it once it is
  2 minutes old. The same worker pulls the carrier's decision for submitted
  rows. Interval: `HAIL_VERIFICATION_POLL_SECONDS` (default 600).
  `DELETE /v1/verifications/{id}` returns 409 while one is under review.
- **One number catalog per carrier.** `costs/telnyx.json` and
  `costs/didww.json` join `costs/twilio.json`. `POST /v1/numbers` checks the
  quoted carrier's own catalog. `scripts/costs/sync_numbers.py` fills the
  catalogs from the carriers' APIs; rows marked hand-verified are never
  overwritten. New `.env.example` key: `DIDWW_API_KEY`.
- **Telnyx verification plug-in.** Countries where Telnyx needs the number
  holder verified (Sweden, Portugal, Italy, ...) now go through the same
  `/v1/verifications` flow as Twilio: the form comes from Telnyx's own
  requirements, files go to Telnyx, and approval submits the requirement
  group. Pass `provider=telnyx` on `GET /v1/verifications/requirements` and
  `POST /v1/verifications`; the default provider stays Twilio.

### Fixed

- Rate-limit buckets key on the parsed bearer token, so `Bearer K`,
  `bearer K` and `Bearer  K` share one bucket.
- The deprecation `Link` header is percent-encoded and keeps the query string.
  A non-latin-1 path returned 500. An existing `Link` is appended to, not
  replaced.
- MCP discovery returned 500 on `[]`, `{}`, deeply nested or huge-integer
  bodies before auth. It returns 401.
- `/v1/sms/inbound` and `/v1/sms/status` verify the Twilio signature against
  the mounted URL.
- MCP tool errors on 429 carry the retry delay when `Retry-After` is
  delta-seconds.
- OpenAPI text: the email send description and its 502 response match the
  code. `SmsCreate.from` and `SuppressionResponse.source` describe what the
  code does: without `from`, UK and Germany use the org sender ID or `HAIL`,
  Australia always `HAIL`, everywhere else the org's oldest active SMS-capable
  number (422 with none). The same rule is stated in the MCP `send_sms`
  docstring, SDK `sms.create`, `hail sms --help` and
  [docs/public/architecture.md](docs/public/architecture.md).
- docs-site: 92 redirects from the old operationId slugs.
- CI: `openapi-check.yml` also runs on `core/**`.
- Number quotes listed Twilio under `unavailable_providers` for countries
  where Twilio sells no numbers of that type (for example PT local). An empty
  Twilio inventory is now an empty offer list.
- Telnyx numbers with no ordering rules (US and CA local) were skipped as
  "unknown coverage" because Telnyx answers an empty list for them. They are
  now offered as ready.
- Telnyx voice searches no longer require the `emergency` feature. It is a
  US/CA emergency-address capability, not an outbound-calling requirement,
  and most numbers outside North America lack it.

## [0.24.0] (2026-09-25)

Numbers now come from a live comparison of carriers: Hail quotes Twilio and
Telnyx inventory, prices and verification requirements, buys the offer you
pick, and routes every call and SMS through the carrier that owns the number.
DIDWW joins as an outbound voice carrier, and countries that need the number
holder verified get a carrier-neutral verification API.

Component versions cut alongside this release:
**`sdk-v0.17.0`** (PyPI: `hail-sdk==0.17.0`), **`cli-v0.23.0`** (Homebrew + GitHub Releases).

### Changed (breaking): buying a number needs a quote

- **`POST /v1/numbers` now requires `quote_id`.** A request without one
  returns 422. The old no-quote purchase (the Twilio catalog path) is removed.
  Get a quote first with `POST /v1/numbers/quotes`, then pass the `quote_id` of
  the offer you want. `provider` defaults to `auto`; `number_type` is optional
  and must match the quote when sent. Twilio offers work the same way as
  Telnyx offers.
- **CLI:** `hail numbers acquire` requests a quote and buys the cheapest ready
  offer (monthly plus setup). New flags: `--quote-id`, `--provider`,
  `--voice-only`, `--sms-only`.
- **SDK:** `client.numbers.acquire(...)` without `quote_id` calls `quotes()` and
  buys the cheapest ready offer. New argument `capabilities` (default voice and
  SMS). It raises `HailError` when no offer is ready.
- **Migrate:** any client that sent `{"country_code": "US", "number_type":
"local"}` alone must first call `POST /v1/numbers/quotes` with
  `{"country_code": "US", "capabilities": ["voice", "sms"]}`. Older CLI and SDK
  versions fail with a 422 until upgraded.

### Added

- **Telnyx as a second carrier for numbers, calls and SMS.** `POST /v1/numbers/quotes`
  returns live offers from every configured carrier (Twilio, Telnyx), ranked
  ready-first, then by verification effort, monthly price and setup price;
  `provider` restricts the search. Telnyx orders complete asynchronously: the
  number is returned `pending`, a sweeper polls the order, credits are
  reserved up front and refunded once on a definite failure. Setup:
  [docs/public/self-host/telnyx.md](docs/public/self-host/telnyx.md).
- **DIDWW as an outbound voice carrier.** A number's `provider` picks its
  LiveKit trunk (`core/hailhq/core/carrier_routing.py`); DIDWW numbers are
  registered by hand. `POST /calls` fails with `end_reason =
carrier_route_failed` before any LiveKit room exists when the number's
  carrier has no trunk. Setup:
  [docs/public/self-host/didww.md](docs/public/self-host/didww.md).
- **Carrier verification API** (`/v1/verifications`): countries such as the UK
  require the number holder to be verified with the carrier first. Hail
  collects the fields and documents the carrier asks for (choice fields carry
  `options`), builds the carrier-side record through a per-carrier plug-in
  (Twilio first), holds it for approval, and buys with it. Only state and
  opaque carrier IDs are stored.
- Per-carrier LiveKit trunk settings: `LIVEKIT_TWILIO_SIP_OUTBOUND_TRUNK_ID`,
  `LIVEKIT_TWILIO_SIP_INBOUND_TRUNK_ID`, `LIVEKIT_TELNYX_SIP_OUTBOUND_TRUNK_ID`,
  `LIVEKIT_DIDWW_SIP_OUTBOUND_TRUNK_ID`. The old `LIVEKIT_SIP_OUTBOUND_TRUNK_ID`
  and `LIVEKIT_SIP_INBOUND_TRUNK_ID` keep working as Twilio aliases.
- `hail numbers acquire --provider`, `--quote-id`, `--voice-only`, `--sms-only`;
  SDK `client.numbers.quotes()`.
- Optional tracking domain for email open and click links. Set
  `HAIL_TRACKING_DOMAIN` and Caddy proxies that host to the SES tracking
  server; set `HAIL_SES_TRACKING_DOMAIN` (creates the SES identity) and then
  `HAIL_SES_TRACKING_ENABLED=true`, and Terraform makes SES write it into
  every tracked link instead of `awstrack.me`, which ad blockers skip. No API
  change. Steps and their required order:
  [docs/public/self-host/aws-ses.md](docs/public/self-host/aws-ses.md#tracking-domain).

### Fixed

- `GET /v1/emails/{id}` built `raw_url` and attachment `url` values from the
  host of the incoming request. Through the MCP server that host is the
  internal `http://api:8080`, so agents got links they could not open. Both
  are now built from `HAIL_API_URL` and point at `/v1`.

## [0.23.0] (2026-09-21)

Email goes out exactly as you wrote it: no Hail footer, full react-email HTML
documents pass through unchanged, and custom-domain setup now tells you which
DNS records Hail can already see.

Component versions cut alongside this release:
**`sdk-v0.16.0`** (PyPI: `hail-sdk==0.16.0`), **`cli-v0.22.0`** (Homebrew + GitHub Releases).

### Changed: Hail no longer adds a footer to email

- **Behaviour change for every org.** Sent email no longer ends with
  "Sent via Hail.so (https://hail.so), an AI communication platform.", and
  forwarded inbound email no longer ends with "Forwarded by Hail.so". There is
  no setting and no replacement line. The message on the wire now equals the
  stored `body_text` / `body_html`.
- That line was also Hail's AI disclosure for email. **The sender now discloses
  AI use where the law asks for it.** Voice-call disclosure is unchanged.
- Unchanged: the `X-Hail-*` headers on forwarded mail and the
  `List-Unsubscribe` / `List-Unsubscribe-Post` headers.

### react-email

- A full `<!DOCTYPE html>…</html>` document in `body_html` reaches SES
  unchanged, on both the simple and the raw-MIME (attachments) path. Before
  this release the footer was appended after `</html>`.
- New guide: [docs/public/react-email.md](docs/public/react-email.md), render
  with `react-email`, send the strings as `body_html` and `body_text`. Hail does
  not render React and does not store templates.

### Custom domains: DNS check

- New read-only route `GET /v1/email-domains/{id}/dns-check`. It returns:
  - `kind`: `custom` or `hail_mail`. A `hail_mail` address has no records to
    check.
  - `dns_provider`: the DNS host found from the domain's nameservers, with a
    link to its DNS page (13 hosts; `null` when not recognised).
  - `records[].observed`: `true` when Hail saw the record in public DNS,
    `false` when it looked and did not, `null` when that one lookup failed.
    SES stays the authority for `verification_status`.
  - `dmarc`: whether a DMARC record exists at `_dmarc.<domain>` or at the
    organizational domain, and a suggested `v=DMARC1; p=none;` record when
    none does.
  - `lookup_ok`: `false` when the zone or DMARC lookup failed or the check hit
    its 8 s deadline. Every `observed` is then `null`. Clients must not report
    records as missing in that case.
- The zone search stops at the organizational domain (`acme.co.uk`), so Hail
  never suggests a record on a public suffix such as `co.uk`.
- SDK: `client.email_domains.dns_check(domain_id)`.
- CLI: `hail email domain dns-check <id>`. The `SEEN` column prints `?` for a
  record that could not be checked.
- The OpenAPI change is additive.

### Internal

- New dependency in `core`: `tldextract` (BSD-3-Clause), for the Public Suffix
  List. It reads the list snapshot shipped in the package: no network fetch
  and no cache write at runtime.
- MinIO is removed from all compose files. The MinIO image is gone from
  Docker Hub and Quay (`quay.io/minio/minio` returns 401), which blocked a
  deploy. Call recordings are not stored yet, so nothing used it.

## [0.22.0] (2026-08-31)

An agent-ready API surface: `/v1` URLs, rate-limit headers on every response,
a fully described OpenAPI spec, and MCP capability discovery without auth.

Component versions cut alongside this release:
**`sdk-v0.15.1`** (PyPI: `hail-sdk==0.15.1`), **`cli-v0.21.0`** (Homebrew + GitHub Releases).

### API versioning: `/v1`

- Every customer-facing route is now canonical under `/v1/<resource>`, and
  `/v1` is the only mount in the OpenAPI schema. The legacy unprefixed paths
  still work but carry `Deprecation: true` plus a successor-version `Link`
  header and are excluded from the schema. See
  [docs/public/versioning.md](docs/public/versioning.md).
- The regenerated spec and Go CLI client talk to `/v1`.

### Rate limiting

- Every customer response carries `RateLimit-Limit` / `RateLimit-Remaining` /
  `RateLimit-Reset`; exceeding the limit returns `429` with `Retry-After`.
  Documented in the OpenAPI spec. Three public, self-credentialed routes
  (Twilio webhook receivers, the RFC 8058 unsubscribe endpoint) are exempt so
  they don't share a bucket with anonymous internet traffic.

### OpenAPI descriptions

- Every schema-visible operation and every transitively-referenced schema
  field (56 schemas) now has a real, accurate description.

### MCP discovery

- `initialize` and `tools/list` succeed without a bearer token, so an agent
  can see what Hail offers before authenticating. Every other method still
  401s. A 64 KiB cap bounds the pre-auth body peek; a per-IP rate cap bounds
  anonymous session creation.

### Voicebot

- The AI-disclosure line and `first_message` are spoken as one turn. They
  were two separate utterances with an awkward gap between them.

### Email

- `GET /email-domains` reports `default_from: null` when the hail-mail
  address the org would mint is already claimed by another tenant. A pinned
  `HAIL_MAIL_FROM` is one address per deployment, so the first org to send
  takes it and every other org's send 409s, the preview promised an
  address the send path refuses.
- Every surface that mentions opens or clicks now says that open and click
  tracking only works for emails with an HTML body: a plain-text-only email
  still gets `sent` / `delivered` / bounce events, but never `opened` /
  `clicked` (the SES tracking pixel and link rewriting live in the HTML
  part). Stated in the API schema descriptions, MCP tool docstrings, SDK
  docstrings, CLI help, and [docs/public/webhooks.md](docs/public/webhooks.md).
  The website console shows matching notes in the email drawer and the
  deliverability dashboard.

### Docs

- Every docs page and every generated API reference page is also served as
  plain markdown: append `.md` to its URL. `/docs/llms.txt` indexes every
  guide and API operation; `/docs/llms-full.txt` concatenates everything
  into one file. The API markdown carries the same field descriptions as
  the HTML pages.
- Tagline refreshed everywhere to "Give your AI agent a voice, a real phone
  number, and an inbox."

### Internal

- Deploy prunes images older than two weeks on the production VM after a
  successful rollout. Each deploy pulled `:latest` plus `sha-<commit>` for
  three services and removed nothing, until the disk filled and a deploy
  died mid-pull.
- Release tags: there is no umbrella `v<X.Y.Z>` tag any more. GoReleaser strips
  the `cli-` prefix, so that name already belongs to the CLI's release page; a
  hand-made one made `cli-v0.20.0` publish its binaries onto a page whose tag
  pointed at older code. `release-cli.yml` now fails when the stripped tag
  already exists on another commit, and the runbook documents the rule.

## [0.21.0] (2026-08-13)

No more guessing which address your mail goes out as, and a `whoami` on every surface.

Component versions cut alongside this release:
**`sdk-v0.15.0`** (PyPI: `hail-sdk==0.15.0`), **`cli-v0.20.0`** (Homebrew + GitHub Releases).

### Email sender resolution (breaking)

- `POST /emails` no longer guesses a sender. An org with **two or more**
  verified identities and no `from` now gets a `422` listing every address
  it can send from, instead of silently using the oldest one, that pick
  changed the sending identity whenever a domain was added or deleted.
  One verified identity (or none, which auto-mints hail-mail) behaves as
  before. The voicebot's internal send route keeps the old pick: a voice
  agent has no way to name a domain mid-call.
- `GET /email-domains` gained `default_from`, the address a `from`-less
  send goes out as, `null` when the caller must choose. With no rows at all
  it shows the hail-mail address a first send would mint, which was
  previously unknowable until that send happened. Surfaced on the SDK
  (`.default_from`) and the CLI (`hail email domain list` footer).

### Whoami

- New `GET /whoami` returns the caller's `auth_kind`, `organization_id`,
  `user_id`, `email`, and `name`. The user fields are `null` for a shared
  operator key. Exposed as `client.whoami()` (SDK), `hail whoami` (CLI),
  and the `whoami` MCP tool, an agent reads `email` and passes it as
  `reply_to` so replies reach the person, not an unattended `noreply@`.
- New `list_email_domains` MCP tool, so an agent can discover sending
  identities instead of guessing a domain.

## [0.20.0] (2026-08-10)

Sender display names on outbound email, and a 25MB attachment cap.

Component versions cut alongside this release:
**`sdk-v0.14.0`** (PyPI: `hail-sdk==0.14.0`), **`cli-v0.19.0`** (Homebrew + GitHub Releases).

### Email

- `POST /emails` accepts an optional `from_name`, a display name rendered
  on the `From:` header (`"Acme Billing" <billing@acme.com>`, RFC-2047-encoded
  for non-ASCII). Exposed on the SDK (`from_name=`), MCP `send_email`
  (`from_name`), and CLI (`--from-name`); persisted and returned on email
  reads. Control characters are rejected (422).
- The per-send attachment cap (body + all attachments, pre-encoding) rose
  from 10MB to 25MB, SESv2 allows 40MB post-base64, and 25MB raw ≈ 34MB
  encoded leaves headroom. Same cap applies to `POST /email-attachments`
  single-file uploads.

## [0.19.0] (2026-07-27)

The voice agent never speaks tool-call syntax again, and call events say
what tools actually did. `cli-v0.18.0` cut alongside; the SDK is unchanged
and stays at `hail-sdk==0.13.0`.

### Voicebot speech sanitizer

- LLM turns that are tool-call syntax (code fences, bare JSON, seen when
  fast-tier models leak arguments as text during IVR navigation) are no
  longer spoken or recorded as agent turns; the IVR prompt now names an
  explicit nothing-to-say reply instead of the impossible "say nothing".
- `tool_call` events now carry per-call arguments (string values capped at
  200 chars); `hail tail` renders them as `send_dtmf(digits=2)`.
- New `person_detected` call event marks the machine→person handoff after
  IVR navigation; `hail tail` uses it (with the AMD verdict) to label phone-
  tree speech `[machine]` even when transcripts arrive after the verdict.

### CLI

- `hail tail` no longer prints per-second `[wait] .` filler lines (shipped
  in 0.18.0, removed after real-world use: they drowned the transcript).

### Internal

- Repo conformed to ruff 0.16 defaults (mechanical fixes plus documented
  rule ignores for FastAPI and resilience idioms); `.claude` excluded from
  lint walks.

## [0.18.0] (2026-07-23)

Readable call tails in the CLI. `cli-v0.17.0` cut alongside; the SDK is
unchanged and stays at `hail-sdk==0.13.0`.

- `hail tail` call-transcript display overhaul: turns render as `[hail]` /
  `[human]` (was `[agent]` / `[user]`); pickup speech that AMD attributes
  to a machine renders as `[machine]` with a plain-language `[amd]`
  verdict line ("answered by a machine (phone menu)") instead of payload
  JSON; silent seconds render as timestamped dim `[wait] .` lines (gaps
  beyond 10s compress to three dots plus a duration); and `--id` now
  accepts a bare call UUID or a 4+ char hex prefix (`hail tail df10f471`),
  resolved like git short hashes.

## [0.17.0] (2026-07-23)

Optional AI disclosure and a voice agent that opens the call itself.

Component versions cut alongside this release:
**`sdk-v0.13.0`** (PyPI: `hail-sdk==0.13.0`), **`cli-v0.16.0`** (Homebrew + GitHub Releases).

### Self-opening voice agent

- `first_message` is now truly optional: without one the agent opens the
  conversation itself with a generated first turn, reacting to how the
  call was answered (the AMD pickup transcript) or introducing itself
  after silence, instead of waiting mute for the callee to speak.

### Optional AI disclosure

- `POST /calls` gains `ai_disclosure` (default `true`): set `false` to skip
  the spoken "this is an AI assistant" line at the start of the call. The
  line stays non-customizable, the agent still identifies as an AI when
  asked, and the opt-out is recorded in the audit log, disabling is the
  caller's responsibility (47 CFR 64.1200(b)(1) and state AI bot-disclosure
  laws may require it). Exposed via SDK `calls.create(ai_disclosure=...)`,
  CLI `hail call --ai-disclosure=false`, MCP `place_call(ai_disclosure=...)`.

## [0.16.0] (2026-07-23)

Multi-language calls and a more natural-sounding voice agent.

Component versions cut alongside this release:
**`sdk-v0.12.0`** (PyPI: `hail-sdk==0.12.0`), **`cli-v0.15.0`** (Homebrew + GitHub Releases).

### Multi-language calls

- `POST /calls` accepts `voice_config.language` (lowercase ISO 639-1, e.g.
  `"fr"`). The voicebot pins both STT (Deepgram) and TTS (Cartesia /
  ElevenLabs) to the requested language on every instance it builds, BYO
  and house fallbacks alike, so a provider failover never flips the call
  back to English. Omitted: English defaults, as before.
- Exposed end to end: SDK `calls.create(language=...)`, CLI
  `hail call --language fr`, MCP `place_call(language=...)`. OpenAPI spec
  and the generated Go client regenerated.

### Voice agent realism

- The voicebot's non-overridable preamble is restructured per LiveKit's
  prompting guide (Identity / Output rules / Sounding natural /
  Conversational flow / Tools / Guardrails): natural fillers and
  punctuation-driven pauses, occasional mid-sentence self-corrections,
  varied turn openers, a calm emotion baseline, automated-menu (IVR)
  keypad guidance, and first-class tool rules, confirm before sending
  SMS/email, state failures once, summarize tool results instead of
  reciting raw data.

## [0.15.0] (2026-07-18)

Multi-country numbers milestone, contacts from the CLI, and a public SMS
pricing dataset.

Component versions cut alongside this release:
**`sdk-v0.11.0`** (PyPI: `hail-sdk==0.11.0`), **`cli-v0.14.0`** (Homebrew + GitHub Releases).

### Multi-country numbers

- `costs/telephony.json` grows a broad multi-country catalog: per-country
  number types, monthly prices, and per-row capabilities (voice/SMS), synced
  from Twilio's price lists by a scheduled CI job that opens a PR on drift.
- New `national` number type end to end: schema literal + migration, API,
  SDK (`NumberType` gains `national`), and `hail numbers acquire --type
national`.
- `POST /numbers` validates against the catalog allow-list: unlisted
  country/number-type combinations are rejected, and the acquired number's
  capabilities derive from the catalog row instead of being assumed. The
  catalog is bundled into the API image and read from the runtime path.
- `/costs` shows number capabilities across all countries.

### Contacts CLI

- `hail contacts list|create|update|delete|set-phone|clear-phone`: manage
  the org contact directory, including member phone numbers, from the CLI.
  OpenAPI client regenerated for the contacts + member-phone endpoints.

### SMS pricing dataset

- `costs/sms.json`: provider base rates for US outbound SMS per segment
  (Twilio, Vonage, Plivo, AWS End User Messaging, Telnyx) with per-row
  provenance and a JSON Schema; validated in CI and staleness-checked like
  the other costs files. Rates verified against official provider sources
  on 2026-07-17.
- `/costs` renders the dataset as a new SMS section and links the free
  tools at hail.so/tools that consume it.

### Fixed

- Number acquire guard hardened and capability derivation corrected
  (code review follow-ups to the multi-country work).
- Costs page and contacts CLI code-review fixes.

## [0.14.0] (2026-07-17)

Voicebot agent tools milestone. The voice agent can now act mid-call, text
the person it's talking to, email a directory contact, and hang up on its
own, through a channel-agnostic tool registry that picks up new modalities
automatically. Alongside: agent workspace self-signup with platform abuse
guardrails, and the contacts directory.

Component versions cut alongside this release:
**`sdk-v0.10.0`** (PyPI: `hail-sdk==0.10.0`), **`cli-v0.13.0`** (Homebrew + GitHub Releases).

### Voicebot agent tools

- Four in-call tools, on by default per configured channel: `send_sms` (call
  counterpart only), `send_email` (directory recipients only), `end_call`,
  and `list_contacts`. The agent never handles raw addresses, tool schemas
  accept directory names only; resolution happens server-side.
- `POST /calls` gains an optional `tools` field (omit = all available,
  `[]` = none, names validated against the registry), propagated through
  the OpenAPI spec, SDK (`calls.create(tools=...)`), CLI
  (`hail call --tools end_call,send_sms`, `--tools none` to disable), and
  MCP `place_call`.
- Sends execute through HMAC-signed internal routes that reuse the full
  outbound stack, suppression/velocity gates, funds, audit
  (`agent.sms.send` / `agent.email.send`, plus `send_failed` reconciliation),
  AI-disclosure footer, and usage billing (same refs/rates as API sends).
- Guardrails: per-call send cap (5, serialized under a row lock with
  idempotent retries), platform agent caps + kill switch enforced on
  voicebot sends, confirm-before-send prompt rule, and a mandatory verbal
  goodbye before `end_call` deletes the room (actually dropping the SIP leg).

### Contacts directory

- Manual contacts and org-member phone numbers join the voicebot directory;
  `list_contacts` and email/SMS recipient resolution draw from both sources,
  always scoped to the calling org.

### Agent workspaces & abuse guardrails

- Agent-origin workspace self-signup, with per-recipient velocity caps,
  per-channel hourly/daily limits, and a platform kill switch on all
  agent-origin sends (`429` + `Retry-After` on the create routes).
- SMS pricing tiers: usage events now carry a per-destination tier
  (`sms:<id>:<tier>`) for corridor-accurate billing.

### SMS dedicated numbers & Sender ID

SMS dedicated numbers & Sender ID. Provision a number, attach it to a
per-org Messaging Service, and send to no-registration corridors via an
alphanumeric Sender ID with no dedicated number.

- `POST /numbers` (idempotent acquire), `GET /numbers`, `GET /numbers/{id}`;
  `POST /numbers/{id}/enable-sms` attaches the number to the org's Twilio
  Messaging Service.
- `GET`/`PATCH /sms/sender-id`: org-level custom alphanumeric Sender ID
  (2 to 11 chars). `POST /sms` now requires a dedicated number only for
  destinations that need one (US/Canada/India); UK and Germany send via the
  Sender ID with no dedicated number.
- CLI: `hail numbers acquire|list|get|enable-sms` and `hail sms sender-id
get|set`.
- SDK: `client.numbers` (acquire/list/get/enable_sms) and
  `client.sms.sender_id` (get/set).

## [0.13.1] (2026-07-14)

Bug fix. `cli-v0.12.1` cut alongside; the SDK is unchanged and stays at
`hail-sdk==0.9.0`.

- `hail email attachment-upload` and `hail email send` no longer swallow
  the server's real error message behind a raw JSON-unmarshal error when
  the API returns a plain-string `detail` (e.g. the attachment size-cap
  rejection) instead of FastAPI's list-shaped validation-error detail.

## [0.13.0] (2026-07-14)

Outbound email attachments. Upload a file once, reference its id from as
many sends as you like.

Component versions cut alongside this release:
**`sdk-v0.9.0`** (PyPI: `hail-sdk==0.9.0`), **`cli-v0.12.0`** (Homebrew + GitHub Releases).

- `POST /email-attachments`: upload a file (multipart/form-data,
  ≤10MB), get back a reusable id. `POST /emails` gains
  `attachment_ids` to attach one or more uploaded files; oversize
  requests (body + attachments combined, matching SES's 10MB raw-message
  cap) get a clear 422 suggesting a hosted link instead. Unused uploads
  are garbage-collected 24h after upload; used ones are kept
  indefinitely and reusable across sends.
- MCP: new `upload_email_attachment` tool; `send_email` gains
  `attachment_ids`.
- SDK: `client.email_attachments.create()`; `client.emails.create(...,
attachment_ids=...)`.
- CLI: `hail email attachment-upload <file>`; `hail email send` gains
  `--attach <file>` (upload + attach in one step) and `--attach-id <id>`.
- Internal: the S3 bucket/client backing inbound mail storage is renamed
  from "inbound" to a generic "mail" name (`HAIL_MAIL_NAME_PREFIX`
  replaces `HAIL_INBOUND_EMAIL_NAME_PREFIX`) since it now also holds
  outbound attachment uploads. No data migration; self-hosters recreate
  the bucket under the new prefix.

## [0.12.0] (2026-07-10)

SMS inbound & compliance milestone. Hail now receives inbound SMS, routes each
message to the owning organization, fans it out to that org's webhook
subscribers, and honors STOP/HELP/START opt-out signals, plus an
abuse-monitoring guardrail that protects the shared A2P 10DLC campaign.

Component versions cut alongside this release:
**`sdk-v0.8.0`** (PyPI: `hail-sdk==0.8.0`), **`cli-v0.11.0`** (Homebrew + GitHub Releases).

### Inbound SMS & opt-out

- `POST /sms/inbound`: the Twilio inbound webhook. Verified with Twilio's own
  `X-Twilio-Signature` (HMAC-SHA1) scheme against the configured public API
  URL, not the raw request URL, so it stays correct behind a TLS-terminating
  proxy. Returns `200` even for numbers Hail doesn't own, so Twilio never
  retries a drop.
- Org resolution is by the `To` number (dedicated numbers only, no pool
  fallback). Inbound and outbound number foreign keys are now split
  (`from_number_id` / `to_number_id`).
- Inbound messages are idempotent on Twilio's `MessageSid` (a retried delivery
  never creates a second row) and delivered to subscribers as an
  `sms.received` webhook event.
- Opt-out keywords write/clear rows in the shared `Suppression` list
  (`channel='sms'`, checked before every send): STOP-family opts out,
  START-family re-subscribes, HELP is recognized. Optional Hail-sent
  compliance auto-replies (`HAIL_SMS_COMPLIANCE_REPLIES_ENABLED`, off by
  default, with STOP/HELP/START templates) for deployments that disable
  Twilio's built-in opt-out handling.

### Suppression management

- `GET /sms/suppressions` (cursor-paginated, org-scoped) and
  `DELETE /sms/suppressions/{number}`, manual review and correction of the
  opt-out list. No MCP tool: suppression management is account configuration,
  not an agent-facing action.

### Abuse monitoring

- New `channel_suspensions` table and an `AbuseMonitorWorker` (runs in the API
  lifespan, hourly by default via `HAIL_ABUSE_MONITOR_POLL_SECONDS`). It
  computes each org's rolling SMS opt-out rate over a window and suspends the
  channel when it crosses a threshold (`HAIL_SMS_ABUSE_WINDOW_HOURS` /
  `_MIN_SENDS` / `_MAX_OPT_OUT_RATE`), the mitigation for the shared-campaign
  risk where one org's abuse can get the whole platform throttled. A
  suspension blocks further SMS sends via `check_sms_allowed` until an operator
  lifts it. Thresholds are conservative starting values, expected to be tuned
  post-launch.

### CLI (`cli-v0.11.0`)

- New `hail sms suppressions list` / `hail sms suppressions delete <number>`.

### SDK (`sdk-v0.8.0`)

- `client.sms.list_suppressions` / `client.sms.delete_suppression` added.

## [0.11.0] (2026-07-10)

Bring-your-own provider keys. Cloud organizations can now supply their own API
keys and parameters for each layer of the voice pipeline (STT, LLM, and TTS)
instead of using Hail's bundled providers. Transport (Twilio + LiveKit) and the
pipeline stay Hail's; the brain and voice become yours.

No component versions were cut alongside this release: the feature is served
entirely by internal HMAC routes (`include_in_schema=False`), so the public
OpenAPI spec, CLI, and SDK are unchanged.

### BYO provider keys

- Per-organization provider config (`org_provider_config` table) storing keys
  **Fernet-encrypted at rest** under a dedicated `HAIL_PROVIDER_SECRET_KEY`.
  Keys are write-only, only a last-4 and a set-at timestamp are ever read
  back. Providers: STT (Deepgram), LLM (OpenAI-compatible / Anthropic /
  Google), TTS (Cartesia / ElevenLabs, with voice id).
- Managed via internal HMAC-signed routes under
  `/internal/orgs/{org}/providers` (list / upsert / delete / validate /
  activate). The customer-facing console lives in the hail-website repo.
- Runtime resolution: the voicebot loads and decrypts the org's **active**
  provider per layer at call time; precedence is per-call params → org config →
  deployment env. A per-call `llm` key is now encrypted in transit through
  LiveKit dispatch metadata rather than sent in plaintext.
- **Failure semantics:** a bad or revoked BYO key fails the call fast with a
  new `provider_key_error` end reason, unless the org opts into falling back to
  Hail's keys for that layer.

### Capability-based key validation

- The key check probes each provider's real capability endpoint with
  deliberately-invalid parameters, so auth **and** the specific permission are
  exercised without running (or billing) a synthesis/transcription. This
  catches granular-permission keys (common with ElevenLabs / Cartesia /
  Deepgram) that authenticate but lack the needed capability, which a plain
  auth probe silently passes.
- Tri-state result (**valid / invalid / couldn't-verify**), so a transient
  429 / 5xx / network error no longer reads as a bad key. Customer
  `openai-compatible` base URLs are SSRF-guarded (public HTTPS only, private/
  loopback/metadata ranges rejected).

### Multiple providers per layer

- A layer can hold several saved provider configs with exactly one **active**
  per layer, DB-enforced by a partial unique index. Switching the active
  provider is a single action; the voicebot always resolves the active one.
  Existing single-provider rows are backfilled to active.

## [0.10.0] (2026-07-09)

SMS outbound milestone. Hail can now send SMS via Twilio, gated by the same
consent, suppression, and velocity-cap infrastructure as calls and email.

Component versions cut alongside this umbrella release:
**`sdk-v0.7.0`** (PyPI: `hail-sdk==0.7.0`), **`cli-v0.10.0`** (Homebrew + GitHub Releases).

### SMS outbound

- `SmsProvider` interface in `core/hailhq/core/providers/sms/` with `TwilioSmsProvider` shipping.
- `Sms` model (`sms` table) and `SmsEvent` model (`sms_events` table, feeding the unified event stream below).
- Requires a dedicated, SMS-capable phone number on the organization, unlike calls, SMS does **not** fall back to a shared pool number, since a pool number cannot provide unambiguous number-to-org routing for a channel with no forced voice-menu context.
- A carrier-level rejection (e.g. an unregistered or filtered number) is recorded as a failed, unbilled send with the carrier's `error_code`, not a false "sent" status, and not charged.
- `Suppression.channel` CHECK widened to include `sms`; new `check_sms_allowed` gate mirrors the existing call/email checks. SMS velocity caps count attempted sends rather than billed sends, so a burst of carrier-rejected probing still trips the cap.
- **Audit-log shape change (calls):** generalizing the phone-channel compliance gate to cover SMS renamed the call `audit_log.payload.checks` keys `internal_dnc_checked` / `internal_dnc_hit` to `suppression_checked` / `suppression_hit` (voice and SMS now share one destination scrub). Update any external queries or dashboards that match the old key names; existing rows are not backfilled.
- SMS content is now covered by the existing DSAR export/delete and account-closure retention flows, on the same schedule as call transcripts and email content.

### API

- `POST /sms`, `GET /sms/{id}`, `GET /sms`.
- Unified `/events` stream (`GET /events`) extended to a three-way union across calls, email, and SMS; `EventResponse.source` now includes `sms`.
- Fixed: a same-idempotency-key retry of a request that failed pre-send validation (e.g. a malformed body, or a 403 from the consent/compliance/balance gates) previously replayed as "still processing" until the idempotency key expired, instead of replaying the original failure. Now also covers the per-call BYO `llm.base_url` safety rejection; the shared-pool-exhausted `503` on `/calls` releases the key instead, so a same-key retry can go through once capacity frees. Affects `/calls`, `/emails`, and `/sms`.
- Fixed: an outbound voice call with no explicit `from` could select an SMS-only number; `/calls` now resolves a from-number carrying the `voice` capability (mirroring `/sms`'s `sms` requirement) and falls back to the shared voice pool otherwise.

### CLI (`cli-v0.10.0`)

- New `hail sms send / status / list` subcommand.
- `hail tail` (unified event stream) surfaces `sms:` resource IDs alongside `call:` and `email:`.

### SDK (`sdk-v0.7.0`)

- `client.sms.create / get / list` resource added.
- Resource-ID parsing (`client.events.get`) widened to accept `sms:` alongside `call:` and `email:`.

### MCP

- `send_sms`, `get_sms`, `list_sms` tools added (eleven → fourteen tools total).

### Deferred to next milestone

- Inbound SMS: webhook receipt, STOP/HELP/START opt-out keyword processing.
- Self-serve dedicated-number provisioning: today, assigning a number to an organization is a manual database operation; see `docs/public/self-host/operations.md`.
- Custom per-org Sender ID (international, outbound-only corridors).
- Console UI for SMS activity, numbers, and suppression management.

[0.10.0]: https://github.com/hail-hq/hail/releases/tag/v0.10.0

## [0.9.1] (2026-07-08)

Component version cut alongside this release: **`cli-v0.9.1`** (Homebrew + GitHub Releases). No SDK change: `sdk-v0.6.0` is unaffected and still current.

- Fixed a crash in the CLI (and any other strictly-typed OpenAPI client) when
  the API rejected a request with a 422 whose `detail` was a plain string
  instead of the OpenAPI-documented `HTTPValidationError` list shape,
  surfaced as `json: cannot unmarshal string into Go struct field
HTTPValidationError.detail of type []client.ValidationError` instead of
  the actual validation message. Affected `POST /calls`, `POST /emails`
  (including `/emails/stats`), and the webhooks endpoints; all hand-raised
  422s across the API now go through a shared helper that matches the
  documented shape.
- The CLI now checks `--recipient-consent` client-side before making any
  request: previously a bare bool flag defaulting `false` with no local
  check, so an omitted or explicitly-`false` value always round-tripped to
  the server before failing. Same treatment for `call`'s `--prompt`/
  `--llm-*` mode group and `email send`'s `--body`/`--body-html`/
  `--body-file`/`--body-html-file` group, plus previously-unenforced
  conditional requirements (`--consent-source` when
  `--message-type=marketing`, `--domain` when `--kind=custom`).
- `--help` output now visually distinguishes unconditionally-required flags
  (`Required flags:`) and one-of-N groups (`Required (one of):`) from
  genuinely optional ones, instead of one undifferentiated alphabetical
  list, falls back to the prior single `Flags:` block for every command
  with neither.

## [0.9.0] (2026-07-07)

**Breaking change.** Component versions cut alongside this release:
**`sdk-v0.6.0`** (PyPI: `hail-sdk==0.6.0`), **`cli-v0.9.0`** (Homebrew + GitHub Releases).

- `POST /calls` and `POST /emails` now **require** a `recipient_consent: bool`
  field (rejected with 422 if missing or `false`). This attests that the
  caller has obtained the lawful consent required to contact the recipient,
  Hail does not verify consent itself. Optional `consent_source` and
  `consent_obtained_at` fields record how/when consent was obtained; a
  required non-empty `consent_source` is enforced when the new optional
  `message_type: "marketing"` field is set (default remains
  `"informational"`).
  - **Every existing integration must add `recipient_consent: true` (or the
    real attestation) to its calls/emails, or requests will start failing
    with 422 the moment the API deploys this change.** The CLI (`--recipient-consent`),
    SDK (`recipient_consent=` kwarg), and MCP tools (`recipient_consent`
    param) all already require and forward it as of this release, pin to
    `hail-sdk>=0.6.0` and `cli-v0.9.0`+ before or at the same time as
    upgrading against a Hail API instance running this change.
- Outbound voice calls now open with a fixed, non-configurable AI-disclosure
  line spoken before anything else; outbound email carries an equivalent
  disclosure appended at send time, outside the caller-authored body.
- New global suppression list + one-click email unsubscribe
  (`List-Unsubscribe`/`List-Unsubscribe-Post` headers); a pre-send
  compliance gate blocks suppressed recipients, premium-rate destinations,
  and per-org rate limits before any call or email goes out.
- New data-retention purge job and DSAR (lookup/export/delete) tooling for
  recipient data requests.
- `/legal/*` pages (Terms of Use, AUP, Privacy Policy, DPA, sub-processors,
  Cookie Policy) published on hail-website.

## [0.8.1] (2026-07-02)

Internal consolidation release. `cli-v0.8.1` cut alongside; the SDK is
unchanged and stays at `hail-sdk==0.5.0`.

- One shared cursor-pagination helper now backs every paginated API route
  (was seven hand-copies) and one generic page-walker backs all three CLI
  list commands. Wire contract unchanged, with one edge unified: an
  empty-string `cursor` query param is now ignored everywhere instead of
  returning 400 on some routes.
- `hail email events --all` now emits the same walked-items stderr warning
  as `call list --all` and `email list --all`.

## [0.8.0] (2026-07-02)

Component versions cut alongside this umbrella release:
**`sdk-v0.5.0`** (PyPI: `hail-sdk==0.5.0`), **`cli-v0.8.0`** (Homebrew + GitHub Releases).

- `GET /emails/{id}/events` is now cursor-paginated (`cursor`, `limit` 1..1000,
  `next_cursor` in the response). `hail email events` gains
  `--cursor/--limit/--all`; SDK `emails.events()` and MCP `get_email_events`
  accept `cursor`/`limit`. Existing callers are unaffected (default limit 100).

## [0.7.0] (2026-07-02)

Email deliverability milestone. Every outbound email now has a tracked
lifecycle, delivered, delayed, bounced, complained, rejected, opened,
clicked, visible per message, aggregated per account, and pushed to
customer webhooks.

Component versions cut alongside this umbrella release:
**`sdk-v0.4.0`** (PyPI: `hail-sdk==0.4.0`), **`cli-v0.7.0`** (Homebrew + GitHub Releases).

### Deliverability tracking

- New `email_events` table (append-only, migration `0020`); outbound sends write a synthetic `sent` event, and SES configuration-set events (Delivery, Bounce, Complaint, Reject, DeliveryDelay, Open, Click) are ingested via SNS → ingest Lambda → `POST /internal/ses-events`. Duplicate SNS deliveries are absorbed by a dedup constraint; status transitions are guarded so terminal states never regress. `emails.status` gains `delivered`.
- `GET /emails/{id}/events`: per-email lifecycle timeline. `GET /emails/{id}` gains `last_event_at`.
- `GET /emails/stats?from=&to=&bucket=hour|day`: account-level counts, rates (delivery, hard-bounce, complaint, unique open/click), and a zero-filled time series.
- Email events join the unified `GET /events` stream (`source: "email"`, `id=email:<uuid>` filter).
- Webhooks: `email.delivered`, `email.delivery_delayed`, `email.opened`, `email.clicked` are new; `email.bounced` and `email.complained` now actually fire.
- CLI: `hail email events <id>`, `hail email stats`. SDK: `client.emails.events()`, `client.emails.stats()`. MCP: `get_email_events`, `get_email_stats`.
- Infra: SES configuration set (`HAIL_SES_CONFIGURATION_SET`, Terraform default `hail-events`), SNS topic with explicit SES publish policy, subscription DLQ. Open/click tracking uses the default SES tracking domain in v1.

## [0.6.0] (2026-06-28)

Custom sender domains milestone. Tenants can now send and receive on their own
domain, with DKIM and a custom MAIL FROM configured automatically.

### Custom sender domains: send and receive on your own domain

- Register a tenant-controlled domain: `POST /email-domains` with `kind=custom` (or `hail email domain register --kind custom --domain acme.com`). Hail calls SES `CreateEmailIdentity` **and auto-configures a custom MAIL FROM** on `send.<domain>` via `PutEmailIdentityMailFromAttributes`, no AWS-console step for the tenant.
- The registration response returns the full DNS record set to publish: three DKIM `_domainkey` CNAMEs **plus** the MAIL FROM `send.<domain>` MX (`feedback-smtp.<region>.amazonses.com`) and SPF TXT (`v=spf1 include:amazonses.com ~all`). `DnsRecord` gains an optional `priority` for MX rows.
- `POST /email-domains/{id}/verify` re-polls SES for **both** DKIM and MAIL FROM, surfacing `mail_from_status` alongside `verification_status`. On-demand only, clients/console re-poll; there is no background poller.
- Receive inbound mail on **verified** custom domains. Inbound is matched by the owning identity, so a message to two of an org's domains yields one inbound row + webhook **per matched domain**, with the domain name on the event payload.
- New IAM grant `ses:PutEmailIdentityMailFromAttributes` for the production identity (`infra/terraform/iam.tf`), required for the custom MAIL FROM call.

### Auth

- The managed console now authenticates to the API with a short-lived Better Auth **session JWT** (carrying `sub` and the session `activeOrganizationId`) rather than a cached per-browser API key. The API resolves the request's organization from the active-org claim, validated against membership, closing a cross-tenant write path.

## [0.5.0] (2026-06-12)

Inbound email milestone. Hail can now receive mail at hail-mail addresses,
forward it, and fire webhooks on receipt and on bounce/complaint events.

Component versions cut alongside this umbrella release:
**`sdk-v0.3.0`** (PyPI: `hail-sdk==0.3.0`), **`cli-v0.5.0`** (Homebrew + GitHub Releases).

### Inbound email

- SES Receipt Rule → S3 (raw MIME) + Lambda (HMAC-signed JSON) → `POST /internal/ses-events` ingest pipeline.
- `Email.direction='inbound'` rows with `message_id`, `in_reply_to`, `references_ids`, `raw_s3_key`, and SES SPF/DKIM/DMARC/spam/virus verdicts persisted.
- `email_attachments` table, MIME attachments stored as separate S3 objects under `attachments/<email_id>/<att_id>`.
- Threading via `In-Reply-To` / `References` chains.
- Spam/virus `FAIL` verdicts persist the row but suppress forwarding and webhook fan-out.
- Idempotency via a partial unique index on `(organization_id, message_id) WHERE direction='inbound'`, duplicate SES deliveries short-circuit.

### Forwarding

- Per-domain `forward_to` list on `email_domains`. Inbound matches trigger one outbound row per target through the existing send loop.
- Header-rewrite forwarding (Cloudflare Email Routing-style): `From:` = `forwarder+<org>@<base_domain>` (SPF/DKIM aligned), `Reply-To:` = original sender, `References:` preserves threading.
- Loop guards: 3-hop max via `X-Hail-Forward-Hops`, refuse targets on `HAIL_MAIL_BASE_DOMAIN`, per-domain rate cap (default 200/hour, override via `forward_rate_per_hour`).

### Webhooks

- Org-wide `webhook_subscriptions` (multi-event firehose) + per-domain `email_domains.webhook_url` (single-target ergonomic). Both fire independently.
- Background `WebhookWorker` polls `webhook_deliveries` with `FOR UPDATE SKIP LOCKED`, signs (`X-Hail-Signature: t=<unix>,v1=<hmac-sha256>`), POSTs via httpx with a private-network guard.
- Retry ladder: 0s, 30s, 2m, 10m, 1h, 6h, 24h. After the last slot the row is `dead`; 50 consecutive deads auto-disable the subscription.
- `POST /webhooks/{id}/deliveries/{did}/redeliver` to replay a dead row.
- Webhook secrets are Fernet-encrypted at rest (`HAIL_WEBHOOK_SECRET_KEY`), so the worker survives an API restart without secret rotation.

### Schema rename: `sender_domains` → `email_domains`

- The table now carries both directions, so the historical "sender" name no longer fits. Renames the table, indexes, trigger, CHECK constraints, and the FK column on `emails`.
- Wire format: routes moved from `/sender-domains` → `/email-domains`; audit-action strings from `sender_domain.*` → `email_domain.*`; pydantic schemas `SenderDomain*` → `EmailDomain*`.

### API

- `GET /emails?direction=inbound|outbound` filter.
- `GET /emails/{id}/raw` and `GET /emails/{id}/attachments/{aid}`, 302 redirect to presigned S3 URLs (5-min TTL).
- `PATCH /email-domains/{id}` accepts inbound action fields (`inbound_enabled`, `forward_to`, `webhook_url`, `forward_rate_per_hour`). Setting `webhook_url` mints a secret returned once.
- `POST /email-domains/{id}/rotate-webhook-secret` rotates and returns the new plaintext once.
- Full `/webhooks` CRUD + `/rotate-secret` + `/deliveries` + `/deliveries/{id}/redeliver`.

### CLI (`cli-v0.5.0`)

- New `hail webhooks` subcommand tree (`create`, `list`, `deliveries`, `redeliver`).
- `hail email list --direction inbound` filter.
- `hail email sender-domain` renamed to `hail email email-domain` (alias `ed`); the legacy `sd` / `sender-domain` aliases are removed, **breaking** for users with scripts hitting the old name.
- Short-ID prefix resolution on every UUID-taking subcommand (was `call status` only): `email get`, `email-domain get/verify/delete`, `webhooks deliveries`, `webhooks redeliver` all accept the 4+ char hex prefix shown in `list` output, mirroring `git rev-parse`'s short-hash UX.

### SDK (`sdk-v0.3.0`)

- `client.webhooks.*` resource added.
- `client.emails.list(direction=...)` parameter added.
- `client.email_domains.patch()` accepts inbound action fields; `client.email_domains.rotate_webhook_secret(id)` added.
- `SenderDomain*` back-compat aliases removed (deprecated since `sdk-v0.2.0`), **breaking** for users importing the legacy names.

### Infrastructure

- Terraform module under `infra/terraform/` provisions S3 (raw + attachments + lifecycle), SES Receipt Rule + Rule Set, Lambda + IAM + log group, and emits the MX record + the `set-active-receipt-rule-set` activation command.
- Stdlib-only `infra/ses-ingest-lambda/handler.py` bridges SES events into the HMAC-signed POST.
- Three migrations: `0006` (rename + auxiliary objects), `0007` (Email inbound columns + `email_attachments` + `email_domains` action columns + idempotency partial unique index), `0008` (`webhook_subscriptions` + `webhook_deliveries`). See `docs/public/self-host/operations.md` → "Inbound email rollout" for the staged deploy sequence.
- `InboundProvider` interface in `core/hailhq/core/providers/email/inbound/` with `SesInboundProvider` shipping and `SmtpInboundProvider` stubbed for a future cloud-agnostic milestone.
- Operator-facing env vars (`HAIL_INBOUND_EMAIL_NAME_PREFIX`, `HAIL_IAM_USER_NAME`) are required in `.env`, terragrunt fails fast on missing values instead of silently using a hardcoded default. The inbound bucket name is now a single source of truth (`Settings.hail_inbound_bucket` is a computed `${prefix}-raw`), so Terraform and the API can't drift.

### Deferred to next milestone

- Custom-domain inbound (tenant MX → SES): schema is ready; the operator-side flow isn't.
- `inbound_routes` table for per-mailbox routing within custom domains.
- `SmtpInboundProvider` implementation (cloud-agnostic / OSS-only path).
- Reply-composition endpoint (`POST /emails/{id}/reply`).
- MCP push transport for inbound events.

[0.5.0]: https://github.com/hail-hq/hail/releases/tag/v0.5.0

## [0.1.0] (2026-04-30)

First public release. Outbound phone calls for AI agents, end-to-end.

### Phone calls

- Outbound calls via Twilio SIP through LiveKit Cloud.
- `POST /calls`, `GET /calls/{id}`, and `GET /calls` with cursor pagination.
- Per-org API-key auth with audit logging on every authenticated request.
- Idempotency-Key support on `POST /calls` (24h TTL).

### Voice pipeline

- Deepgram STT.
- Cartesia TTS (primary) with ElevenLabs fallback.
- Silero VAD (prewarmed once per worker process).
- LiveKit turn-detector for end-of-utterance detection.
- LLM system-prompt mode with OpenAI to Gemini to Anthropic fallback chain.
- LLM BYO-endpoint mode for any OpenAI chat-completions-compatible endpoint.
- Per-turn `call_events` rows for transcript reconstruction.

### Distribution

- OpenAPI 3.1 spec at `openapi/openapi.yaml` as the source of truth.
- `hail` CLI binary published via GitHub Releases (darwin and linux, amd64 and arm64) and a Homebrew tap.
- Remote MCP server bundled with every Hail deploy at `/sse`, exposing a `place_call` tool.
- `hail-sdk` on PyPI (imports as `hail`) with `Client.calls.create / get / list`.

### Infrastructure

- `docker compose up` brings up `api`, `voicebot`, `mcp`, and Postgres.
- Alembic migrations for the v1 schema.
- CI runs lint, pytest with a Postgres service container, Go build and test, and a docker-compose build smoke.

### Deferred to v1.x

- LiveKit Egress recording (`recording.py` is stubbed; `Call.recording_s3_key` is always `NULL`).
- `idempotency_keys` GC sweeper and in-flight reaper.
- Inbound calls (`LIVEKIT_SIP_INBOUND_TRUNK_ID` is reserved in env but unused).
- SMS channel (Twilio outbound and inbound).
- Email channel (AWS SES outbound and inbound).
- `CallEvent` dedupe across voicebot redispatch.

[0.1.0]: https://github.com/hail-hq/hail/releases/tag/v0.1.0
