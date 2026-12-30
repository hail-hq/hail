# AGENTS.md

Notes for AI coding agents working in this repo. Claude Code reads this file through `CLAUDE.md`.

## What Hail is

Give your AI agent a voice, a real phone number, and an email inbox. Calls in and out, SMS in and out, email in and out. Saved agents answer calls and texts on numbers (docs/public/agents.md). Self-hostable via Docker Compose. Consumed via OpenAPI, CLI (`hail`), and an MCP server. AGPLv3.

## Repo layout

```
api/        — FastAPI service. Deployed (Docker), not published.
voicebot/   — LiveKit Agents worker service. Deployed (Docker), not published.
mcp/        — MCP service, remote Streamable HTTP transport on :8081. Deployed (Docker), not published.
core/       — shared Python lib. Not published to PyPI in v1 (no external consumers yet).
cli/        — Go binary (`hail`). Released via GitHub Releases; codegens its client from `openapi/openapi.yaml`.
openapi/    — committed openapi.yaml. Source of truth for the CLI.
docs/       — plain markdown prose (architecture, contributing, operations, setup/*); GitHub renders it.
web/        — Next.js workspace for the interactive costs surface (/costs, /costs/compare, /costs.md, /costs/schema/*). Deployed to Vercel; hail-website rewrites /costs/* to it.
```

**PyPI posture for v1**: one external artifact — the Python SDK, published as `hail-sdk` (imports as `import hail`). The internal services `hailhq-api`, `hailhq-voicebot`, `hailhq-mcp` all carry `Private :: Do Not Upload`. `hailhq-core` is not marked private but is not released in v1 either — it's an internal workspace dep.

**MCP distribution**: remote Streamable HTTP is the main path. The MCP container also has a stdio entry point (`python -m hailhq.mcp.stdio`, `HAIL_API_KEY` mode only) for hosts that require stdio; see [docs/public/mcp.md](docs/public/mcp.md#stdio). We do **not** publish a stdio package on PyPI.

Internal packages share the `hailhq.*` namespace (PEP 420 implicit — **no** `hailhq/__init__.py` at the namespace root). The import name `hail` is **reserved** for the external SDK (`hail-sdk` on PyPI); do not introduce top-level `hail` modules inside the monorepo.

Go CLI module path is `github.com/hail-hq/hail/cli`. npm packages are published under the `@hail-hq/` scope.

## Tenets

1. **Clear comms.** Explicit OpenAPI contracts. No hidden behavior.
2. **Simple code.** Boring is best. No abstractions without two concrete uses.
3. **Brief docs.** Each doc fits on one screen. Setup ≤ 10 minutes from a fresh clone.
4. **Self-hostable.** `docker compose up` runs everything except LiveKit Cloud.
5. **Pluggable brain.** BYO endpoint compatible with OpenAI's completions API, or use Hail's bundled fallback (Anthropic → OpenAI → Gemini). Voice pipeline + transport are always Hail's.
6. **Agent-first docs.** AI agents are first-class readers. Lead with concrete, runnable examples; link to canonical sources (OpenAPI spec, MCP tool schemas, code paths) rather than paraphrase them. Every page should let a reader — human or agent — take the next action.
7. **Trivial to set up.** One action connects a thing and turns on what it needs. Never refuse, hide a choice or ask for a second step when Hail can do that step itself.

## Invariants

- **An error never gives the person work Hail can do.** No "split the file", "make it smaller" or "save it again" in a reason or error text. Remove the limit, retry, or keep the input and finish it later; otherwise state the plain fact. `test_no_reason_gives_the_customer_work` checks the knowledge base reasons.
- **OpenAPI is source of truth for the CLI.** After any API route change, regenerate `openapi/openapi.yaml` in the same PR.
- **No MCP tool lists the tools a call agent runs.** An agent's tool permissions (built-in, integration and HTTP tools) are set in the console, API, CLI and SDK, never through MCP: OpenAI's app review flags an MCP tool whose schema or text names other tools as one that runs hidden operations. `mcp/tests/test_agent_tool_permissions.py` checks this.
- **General text names no single integration.** Hail adds integrations at any time, so a docstring, comment, API description, prompt or doc about integrations in general says "the workspace's own tools" or names the kind ("help desk", "calendar"), never one product or a list of today's products. A product name appears only where the code or text is about that product: its catalog entry, its own module, its own docs page (`docs/public/integrations/`, `docs/operations/integrations/`). One tool never adds an env var, a line in `.env.example`, a setting in `config.py` or a branch in the shared routes: general code asks it through `core/hailhq/core/integrations/accounts.py`. `core/tests/test_integration_names.py` checks this.
- **MCP docs ship with MCP changes.** Follow the [MCP documentation checklist](docs/public/contributing.md#updating-mcp-documentation) when changing the server or its tools.
- **Secrets live only in `.env` / `.env.local`.** Only `.env.example` is committed. Adding a new env var? Update `.env.example` in the same commit, under the right provider section.
- **The repo is public: no live security gaps in it.** Never write the current state of a weakness in production in any committed file, PR body or commit message: which path is unlocked, which check is off or not enforced, a security test result against production, a known bypass, real hostnames, trunk ids, account ids or phone numbers. Docs say how a protection works, how to set it up, how to test it, and what a result would mean. The current state of a gap goes to the owner in chat or a private note, never into a doc, runbook, plan or spec.
- **No internal notes in the repo.** Competitors, customers and regulators read every file, commit message and PR. State the rule and its technical reason, never who decided it, when, or their words. Leave out margins, what a unit costs Hail, plans not announced, staff tasks, production measurements, real call ids and customer names. Marketing drafts, launch plans and directory listings live in the private website repo. `python3 scripts/public_text.py` checks files, PR titles and PR bodies for the common cases; it cannot catch all of them, so read the diff as an outsider before each push.
- **No test results in the repo.** Never commit test results, measurements or test status: what was checked and when, its outcome, what is not tested yet, latency or accuracy numbers, model comparisons. This holds for docs, runbooks, plans, PR bodies and commit messages. Docs say how to test and what a result means; results go to the owner in chat or a private note.
- **One key per API, named after that API.** A key's name says which API it calls (`OPENAI_API_KEY`, `DEEPGRAM_API_KEY`). Never a vendor-only name like `GOOGLE_API_KEY` that could mean several APIs, and never two keys for the same API. Before adding a key, check `.env.example` for one that already calls that API and reuse it. Every Google API Hail calls uses one Google Cloud service account (`GOOGLE_CLOUD_PROJECT`, `hailhq.core.google_cloud`), never a Google API key: a new Google API is turned on in that project and signed through `google_cloud`. Every `*_API_KEY` line has a comment right above it: the API it calls and what Hail uses it for. Renaming a key renames it everywhere in the same PR (code, tests, docs, `.env.example`, the main checkout `.env`) with a CHANGELOG line; no old-name fallbacks. `core/tests/test_env_example.py` checks this.
- **`.env` mirrors `.env.example` line for line.** Same keys, same order, same comments; only the values differ. A branch that adds keys writes them, with real values, into the main checkout `.env` so it is deployment-ready at merge. Never add a key or comment to `.env` that its `.env.example` does not have.
- **Provider adapters go in `core/hailhq/core/providers/<channel>/<name>.py`.** `api/` and `voicebot/` must not import provider SDKs directly; they go through `core`.
- **Webhook events have one registry.** Add event names, labels, and channels in `core/hailhq/core/webhook_events.py`. The public `/v1/webhooks/event-types` catalog and subscription validation use this registry. Do not add a console event allowlist.
- **Shared models go in `core/`.** No duplicated Call/SMS/Email schemas across services.
- **AGPLv3.** Any derived SaaS must release source. Be conservative about copying third-party code.
- **Docs are agent-first.** When writing or updating any doc: lead with a concrete runnable example, link canonical sources (OpenAPI spec, MCP tool schemas, code paths) instead of paraphrasing them, and avoid screenshots when a snippet would work. Use GitHub-flavored Markdown.
- **Meta descriptions fit a search result.** A docs guide's lead paragraph and an API route docstring's first paragraph become the page's meta description. Write each as a summary of 160 characters or less and put the details in the next paragraph. Fix a long description by rewriting it, never by cutting it in code. The site audit test checks every guide and operation.
- **URLs are not strings.** Use [`hailhq.core.urls`](core/hailhq/core/urls.py) helpers (`canonical_url`, `url_variants`, `join_url`) — never f-string `{base}/{path}`, never raw `==` against a URL minted by another service, never `.rstrip("/")` ad-hoc. Pydantic adds trailing slashes to root URLs; Node TS doesn't; OAuth audience checks are exact-string equality. Skipping this has cost us OAuth flows already (consent succeeded, token endpoint rejected `resource=https://mcp.hail.so/` because hail-website held `https://mcp.hail.so`). If a URL crosses a language boundary and lands in any comparison, reach for the helpers.

## Schema changes (tables and columns)

Group data by what it is, not by the feature that needs it. No approval step: follow these rules every time.

1. **Reuse first.** Before any migration, list the tables that already hold the same kind of record. Read `core/hailhq/core/models.py` (hail API tables) and `better-auth_migrations/*.sql` (auth tables in hail-website).
2. **Extend the closest table.** A new variant of an existing record gets a `reason` or `kind` column on that table, not a sibling table. Example: idle-number warnings are rows in `number_dunning` with `reason = 'idle'`, next to the low-balance rows (`reason = 'balance'`).
3. **Keep entity tables lean.** Do not add one feature's job state (warn dates, retry counters) as columns on `phone_numbers`, `calls`, `sms`, `emails`, `organizations`, or `users` when a state table for that job exists or fits.
4. **New table only when nothing fits.** That means no existing table holds that kind of record. The migration docstring names the tables you checked and why each does not fit.
5. **Uniqueness and links in the database.** Use FKs with an explicit `ondelete`, CHECK constraints for allowed values, and partial unique indexes when one table holds more than one kind of row.
6. **Remove what you stop using.** A PR that stops using a table or column also drops it, or opens a follow-up issue that names it.

## Dev commands

- Data services (local Postgres): `docker compose -f docker-compose.yml -f docker-compose.local.yml up postgres`
- Migrations: `cd api && uv run alembic upgrade head`
- API: `cd api && uv run uvicorn hailhq.api.main:app --reload --port 8080`
- Voicebot: `cd voicebot && uv run python -m hailhq.voicebot.main start`
- MCP: `cd mcp && uv run uvicorn hailhq.mcp.server:app --reload --port 8081`
- CLI: `cd cli && go run . <cmd>`
- Dev dependencies: `uv sync --all-packages --all-extras` from the repo root. A `uv sync` inside one package prunes the shared venv and breaks the others.
- Full stack (bundled Postgres): `docker compose -f docker-compose.yml -f docker-compose.local.yml up`
- Full stack (managed Postgres via `DATABASE_URL`): `docker compose up`

The base `docker-compose.yml` assumes `DATABASE_URL` reaches a Postgres you bring; `docker-compose.local.yml` is a thin overlay that adds the local `postgres` container and wires `depends_on` for `api` and `voicebot`.

For the comprehensive operations runbook (releases, deployment, DB switching,
known footguns), see [docs/public/self-host/operations.md](docs/public/self-host/operations.md). **AI agents
picking up this codebase: read it before making any infra-shaped change.**

Internal runbooks (not published) live in `docs/operations/`:
[number-order-failures.md](docs/operations/number-order-failures.md) (carrier error references, account restrictions, safe reconciliation, and the number ready and top-up reminder emails),
[carrier-verification.md](docs/operations/carrier-verification.md) (verification states, background pass, cancel rules; [Document check (AI read)](docs/operations/carrier-verification.md#document-check-ai-read): model setting, 30 reads/day cap),
[number-catalog-sync.md](docs/operations/number-catalog-sync.md) (the `costs/<carrier>.json` files, weekly sync, secrets, purchase gate),
[voice-rate-sync.md](docs/operations/voice-rate-sync.md) (carrier call rates in `costs/voice.json`, weekly sync),
[call-leg-costs.md](docs/operations/call-leg-costs.md) (what each carrier charged per call leg, the `call_legs` table),
[refresh-costs.md](docs/operations/refresh-costs.md) (weekly LLM/STT/TTS price refresh),
[didww-by-request.md](docs/operations/didww-by-request.md) (ordering a DIDWW number a customer asked support for; routing a number by hand),
[first-number-call-test.md](docs/operations/first-number-call-test.md) (one test call to the first number of a new carrier, country or type),
[call-record-deletion.md](docs/operations/call-record-deletion.md) (deleting one call, its recording and its charges from a workspace),
[voice-llm.md](docs/operations/voice-llm.md) (the house LLM chain, Bedrock access and model ids),
[voice-call-quality.md](docs/operations/voice-call-quality.md) (where a reply's time is set, how to compare reply models),
[inbound-trunk-lockdown.md](docs/operations/inbound-trunk-lockdown.md) (one LiveKit inbound trunk per carrier, locked by IP or password, plus the Twilio secret header; cutover, negative test, weekly IP check),
[sms-trial-numbers.md](docs/operations/sms-trial-numbers.md) (the pool numbers that send trial texts: mark, unmark, move, readiness),
[connected-numbers.md](docs/operations/connected-numbers.md) (a customer's phone system on its own LiveKit trunks: ops commands, dispatch rule, ownership check),
[3cx-field-notes.md](docs/operations/3cx-field-notes.md) (what a 3CX V20 admin enters to send calls to Hail, and how to read its failures),
[knowledge-base.md](docs/operations/knowledge-base.md) (turning the knowledge base on for a workspace, limits, automatic tags and their backfill, the hosted embedding model and changing it, the size alert),
[integrations.md](docs/operations/integrations.md) (customers' own tools through Nango: the one-time Nango setup, the plan gate, how a connection is saved, deleting one by hand; one page per tool in `docs/operations/integrations/`),
[call-flows.md](docs/operations/call-flows.md) (how the voicebot walks a call flow, forward and handover rings, holding two lines apart, the answer check and its measurement, adding a caller number carrier, the recording switch, loop guards, forward rings to extensions (parked), reading a forward).

## Order of work

Some changes only work when they ship in a fixed order. Follow these every time.

1. **Monday cost jobs.** They run in a fixed order, each writing its own files. The table and rules are in [costs/README.md](costs/README.md#weekly-jobs-in-order).
2. **hail before hail-website.** A change that spans both repos merges and deploys in hail first: migrations, API fields, endpoints, `costs/*.json` (hail-website reads them from `main`). Merge the hail-website PR only after the hail deploy finishes. The hail-website code must never call something hail does not serve yet.
   - Exception: hail code that calls a new hail-website route merges after that route is deployed. Example: the call price quote (`POST /api/internal/voice-rates/quote`) ships in hail-website first, then the hail call balance cap that calls it. In the other order, every billed call and handover falls back to the default limit until the route is live.
   - Exception: a hail-website change that only reads new optional API fields, and prices exactly as today while they are absent, merges first. Example: the low-volume texting brand. The website rater must charge low-volume prices before the API files low-volume brands. In the other order, low-volume companies are charged the vetted prices between the two deploys.
3. **Per-destination call pricing.** The PRs merge in this order, each after the one before is deployed:
   1. hail: carrier call rates in `costs/voice.json` and the weekly sync.
   2. hail: the real carrier cost of each call leg.
   3. hail-website: the rater that charges from those costs.
   4. Plain call forwarding (no agent): ships as call flows, in the order of step 4 below.
   5. hail-website: the pricing copy ("from" a price per minute).

   The copy (step 5) never ships before the rater (step 3) is live. Otherwise the site shows prices Hail does not charge.
   Step 5 (copy) ships before step 4 (plain forwarding), once step 3 is live.

4. **Call flows (an agent, a phone, or both).** Details in the call routing design spec. Each PR merges after the one before it is deployed:
   1. hail-website: the rater and the price quote count a `forward` leg like a `handover` leg. Nothing changes while no `forward` leg exists, so it ships first.
   2. hail: flow tables, API and phone checks. The API refuses `ring` nodes.
   3. hail-website: every page that reads a number's `voice_agent_id` reads the call flow instead.
   4. hail: the voicebot runs the flow and the API allows `ring` nodes.
   5. hail: docs, MCP, CLI and SDK.
   6. hail-website: onboarding, then the flow editor. Both write `ring` nodes, so both need step 4 deployed. Onboarding builds each flow through the call flow API. It ships without one later hail feature, the website reader.

   Neither the API nor the site offers "ring my phone" before the voicebot can run it.

## Public structured data

Before changing costs or docs schema, read
[docs/operations/structured-data.md](docs/operations/structured-data.md).
Use `shared/JsonLd.tsx` and the builders in `shared/structured-data.ts`.
Model comparisons use `web/lib/model-schema.ts` with the checked cost rows.
Keep schema in route templates so new docs, API operations, and pairs inherit it.
Run `pnpm run check:structured-data` for the automatic build-and-render check.
Never invent prices, stock, reviews, images, or publication dates to clear an audit.

## Agent prompt maintenance

Shared runtime instructions live in `core/hailhq/core/prompts.py`. Keep them out of customer APIs and the console.
Customer-authored instructions remain editable. Do not restore the retired prompt-template endpoint or full-prompt preview.
When changing call or agent settings, update `VOICE_CONFIGURATION_HELP`, its tests, and the matching console labels together.
Follow [docs/operations/agent-prompts.md](docs/operations/agent-prompts.md) for the privacy boundary and conversational checks.
Agents talk in many languages. Never hardcode a sentence that the voicebot speaks word for word: add it to the voicebot's translated spoken lines, in every supported language.
A tool result is text for the model, not for the caller: the model says it in the call's language. Keep it short and plain so it translates well.
A call fix applies to inbound and outbound calls alike, unless the problem exists on one side only.
Fix call behavior in the prompt, not with word lists, regex filters on speech, or hard caps on reply length: callers speak many languages.
A voice provider (STT, TTS, LLM) goes through its LiveKit Agents plugin when one exists. Do not write a custom provider for it.

## Style

- **Python**: ruff (lint, `--fix`) + black (format); ruff, black and pytest run in CI. FastAPI async handlers. Type-hinted. Pydantic v2 models.
- **Go**: `gofmt`, stdlib first. Cobra for subcommands if/when the CLI grows them.
- **Docker Compose**: no profiles (`COMPOSE_PROFILES`). A new service goes in the base `docker-compose.yml`, not an override file.
- **Docker**: multi-stage (builder → runtime), runs as non-root `hail` user, runtime image carries no build tools. Third-party deps install into `/app/.venv` in a `deps` stage that copies only `uv.lock` and the workspace `pyproject.toml` files (`uv sync --frozen --no-install-workspace`), so a code change reuses that layer; the builder stage adds our `hailhq` packages, and the runtime copies the deps venv plus only those packages. Newer releases arrive by upgrading `uv.lock` in a PR.
- **Pre-commit**: husky + lint-staged run `ruff`/`black`/`gofmt`/`prettier` on staged files. Install with `pnpm install` at repo root; hooks activate automatically via the `prepare` script. pnpm is the Node package manager for this repo (pinned via `packageManager` in `package.json`).
- **Commits**: Conventional Commits.

## Do not

- Commit `.env` or `.env.local`.
- Introduce a dashboard / web UI in v1.
- Add a dependency without checking license compatibility with AGPLv3.
- Add env vars without updating `.env.example` in the same commit. Exception: a setting with a working code default stays out of `.env` files; document it next to the code and in the ops doc. A value that depends on where the server runs (such as a cloud location) still goes in `.env.example`, even with a code default.
- Duplicate schemas across services (use `core/`).
- Run destructive git operations unprompted.
