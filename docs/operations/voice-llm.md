# Voice LLM chain

The house chain (`voicebot/hailhq/voicebot/pipeline.py`, `_house_llms`) is
`ANTHROPIC_MODEL`, then `ANTHROPIC_BACKUP_MODEL`, then `OPENAI_MODEL`, then
`GOOGLE_MODEL` (Gemini) as the last backup. A model without its model id or
key is skipped (Anthropic needs `ANTHROPIC_BEDROCK_REGION` or
`ANTHROPIC_API_KEY`). Every Anthropic request runs at effort `low` with
thinking off, so the first word comes fast. One exception: on a live call on
Bedrock, Sonnet 5.5 gets no thinking value (see First word below). Calls and
texts use the same chain of models.

Each model in the chain gets one try per run, with no retry (`max_retry_per_llm=0`
in `_fallback_chain`, used by `_house_llm` and by `build_llm` for an org LLM
with fallback). The
setting is one value for the whole LiveKit `FallbackAdapter`, not per model
(livekit-agents 1.8.8, `livekit/agents/llm/fallback_adapter.py`).

- `attempt_timeout=10.0` is not a total cap on a try. The adapter passes it
  as the request's `timeout`, and the Anthropic and OpenAI clients apply it
  to each httpx phase (connect, each read). A try fails after 10 s with no
  bytes; a reply that keeps streaming has no total limit.
- A failed model is marked unavailable and skipped on later turns. On a
  turn, the adapter walks the chain until a model answers (`_run`). Each
  model it passes without an answer gets one background request with that
  turn's chat (`_try_recovery`): an unavailable model it skips, and a model
  that just failed, right away. Models after the one that answers get none.
  A model never has two such requests at once. The model is back in the
  chain once such a request succeeds.
- Calls only ([`_CallLLMStream`](../../voicebot/hailhq/voicebot/pipeline.py)):
  - A model that fails mid-reply hands over. The next one restarts the
    reply, and its repeat of the words already said is dropped.
  - After a tool call, there is no hand-over, so a tool never runs twice.
  - When every model fails before any output, the session reruns the chain,
    up to 3 more times. After any output, there is no rerun.
  - Known limits: a next model that repeats only part of the words said, or
    two mid-reply failures in one turn, can say some words twice.
- Texts keep LiveKit's default: a failure after text fails the reply, which
  is retried whole later.

The classifier (`build_classifier` in `amd.py`) is `ANTHROPIC_BACKUP_MODEL`,
then `OPENAI_MODEL`, then `GOOGLE_AMD_MODEL`, with the same skip rule. Every
usable one is built: a fast failure (403, 429) leaves time for the next one.
`ANTHROPIC_MODEL` is the classifier only when none of these can be built. It
runs every yes/no check on a call: AMD, the pickup recheck, the unavailable
recheck and the phone menu check. It is built once per call and closes once,
at call end. It never uses the call's chain. With none of them, AMD is skipped
and the call talks. A per-call LLM, or an org LLM without fallback, is used
alone. An org LLM with fallback goes first, then every usable house
classifier: its fallback chain starts with Sonnet 5.5, which rejects a forced
tool. The hold check (a word heard during a hold) uses the same classifiers,
with one change: with a per-call LLM, or an org LLM without fallback, it
uses the house classifiers instead of the conversation model
(`build_hold_classifier` in `agent.py`), and with none of them a word ends
the hold. With an org LLM and fallback on, it tries the org model first,
as AMD does.

`ANTHROPIC_MODEL` as the classifier works only when that model accepts a
forced tool (Haiku 5.5 does, Sonnet 5.5 does not, see Forced tools). With
Sonnet 5.5 there and no other classifier, every check fails with HTTP 400.

`ANTHROPIC_BACKUP_MODEL` also reads verification documents before submit, unless `DOCUMENT_READER_MODEL` names another model (see [carrier-verification.md](carrier-verification.md#document-check-ai-read)). When another model may help (`_next_model_may_help` in [`document_reader.py`](../../core/hailhq/core/providers/llm/document_reader.py)), the reader tries the next model of the same request: `DOCUMENT_READER_MODEL` (or `ANTHROPIC_BACKUP_MODEL`), then `ANTHROPIC_BACKUP_MODEL`, then `ANTHROPIC_MODEL`, each id once. Every model must read images and PDFs with structured output (effort `low`). Each model gets its own thinking-off value from `THINKING_OFF` (Sonnet 5.5 refuses `disabled` with HTTP 400; Opus 5.5 gets none). A model that refuses the request costs nothing: that try fails and the read fails open.

Each classifier gets one try of at most 3 s
(`CLASSIFIER_ATTEMPT_TIMEOUT_SECONDS` in `amd.py`), then the next one runs.

- A check is capped at 5 s in total (`CLASSIFY_TIMEOUT_SECONDS` in
  `classify.py`). `ClassifierFailover` applies it to all its tries, so it
  also stops LiveKit's AMD call, which has no timeout of its own. A first
  try that times out leaves the next classifier 2 s. `classify_speech`
  applies the same cap to a customer's LLM used alone in the menu and
  unavailable checks. In AMD, that LLM has no timeout of its own: detection
  still ends 20 s after SIP answer (`POST_ANSWER_TIMEOUT_SECONDS`).
- The pickup recheck has one 5 s cap for transcription and classification
  together (`RECHECK_TIMEOUT_SECONDS` in `pickup.py`). A slow transcript can
  leave less than 3 s, so the backup classifier may not be reached.

```bash
# .env
OPENAI_MODEL=gpt-4.1
ANTHROPIC_MODEL=eu.anthropic.claude-sonnet-5-5
ANTHROPIC_BACKUP_MODEL=eu.anthropic.claude-haiku-5-5
ANTHROPIC_BEDROCK_REGION=eu-central-1
GOOGLE_MODEL=gemini-3.5-flash-lite
```

- `GOOGLE_MODEL` or `GOOGLE_CLOUD_PROJECT` empty: the chain skips Gemini. Gemini runs on Vertex AI as Hail's Google Cloud service account (`hailhq.core.google_cloud`).

- `ANTHROPIC_BEDROCK_REGION` set: the model runs on Amazon Bedrock in that
  region, signed with `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`. The `eu.`
  inference profile keeps requests in EU regions.
- Empty: Anthropic's API with `ANTHROPIC_API_KEY`, and `ANTHROPIC_MODEL` is a
  first-party id like `claude-haiku-5-5`.

## Bedrock access

1. The IAM policy in `infra/terraform/iam.tf` (`VoiceLLMBedrock`) allows any
   Bedrock model and any of the account's inference profiles. Apply it once:

   ```bash
   cd infra && terragrunt apply
   ```

2. A new Anthropic model on Bedrock needs a one-time Marketplace agreement in
   the account, or every request returns 403 `aws-marketplace:Subscribe`:

   ```bash
   aws bedrock list-foundation-model-agreement-offers \
     --region eu-central-1 --model-id anthropic.claude-haiku-5-5
   aws bedrock create-foundation-model-agreement \
     --region eu-central-1 --model-id anthropic.claude-haiku-5-5 \
     --offer-token <offerToken from the first command>
   ```

## Changing a model

Before you set a new id, list the provider's models and send one real request
with the deploy's own keys. A wrong id fails every call over to the next model.

- OpenAI's own API (`https` on `api.openai.com` or a regional host such as
  `eu.api.openai.com`) gets the Responses API, for house, workspace and
  per-call models (`is_openai_api` in
  [`openai_api.py`](../../core/hailhq/core/providers/llm/openai_api.py)).
  Responses takes function tools on every OpenAI model; some reasoning
  models refuse them in Chat Completions. Hail sends no per-model value and
  `store=false`, so OpenAI does not keep the conversation. It uses HTTP, not
  the plugin's WebSocket, which needs a LiveKit job context that texts and
  emails do not have.
- Every other OpenAI-compatible endpoint (gateways, proxies such as
  Helicone, other providers) stays on Chat Completions with nothing added.
- Before you set a new OpenAI model, send one tool-enabled request through
  the Responses API. The model list only confirms access.
  [LiveKit API modes](https://docs.livekit.io/agents/models/llm/openai/)
- `OPENAI_API_BASE_URL` in [`.env.example`](../../.env.example) is the base
  URL of the house OpenAI chat model and the pickup transcription. Blank
  means OpenAI's default endpoint. Hail passes it to each client, so the
  SDK's own `OPENAI_BASE_URL` variable has no effect. Workspace and
  per-call model URLs are in [Bring your own LLM](../public/byo-llm.md).
- Thinking off: Sonnet 5.5 takes `between_tools`, Haiku 5.5 takes `disabled`
  (`THINKING_OFF` in
  [`thinking.py`](../../core/hailhq/core/providers/llm/thinking.py)). Texts,
  emails, call summaries and the document reader send these values. Opus 5.5
  cannot turn it off, so it runs with thinking on and answers slower.
- First word: on a live call on Bedrock, Sonnet 5.5 gets no thinking value,
  only effort `low` (`CALL_THINKING` in the same file). On Anthropic's own
  API a call keeps `between_tools`.
  - Sonnet 5.5 then thinks before some replies. Thinking counts against the
    output limit, so a call's client allows 2048 tokens (`CALL_MAX_TOKENS`).
  - A file the agent reads during a call (an email attachment) is read by
    the call's client, so with the same setting.

- `GOOGLE_MODEL` must accept thinking level `minimal` (Gemini 3.7 and 3.8
  Flash return 400).
- A model missing from `THINKING_OFF` runs with thinking `disabled` and logs
  one warning. Add the first-party id there; the region prefix, `anthropic.`
  and `-v1:0` are stripped before the lookup.
- Sonnet 5.5 can still think: between tool calls, and on a live call before
  a reply. The LiveKit plugin drops
  those thinking blocks when it sends the history back. Anthropic accepts a
  tool result after an assistant turn without its thinking block.

## Prompt caching

Hail's Claude clients cache the tools, the system prompt and the history. A
workspace's own Claude model does so on calls only (`org_llm` in
[`pipeline.py`](../../voicebot/hailhq/voicebot/pipeline.py)): a text or email
is often one request, and a cache write costs more than plain input. OpenAI
and Gemini cache a repeated start of the prompt by themselves.

- The cache matches from the start of the request: tools, then system prompt,
  then messages. A change in one drops it and everything after it
  ([what invalidates the cache](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#what-invalidates-the-cache)).
- A reply that may not use a tool sends `tool_choice` `none` and keeps the
  tool list. Never drop or reorder tools for one reply.
- Text for one turn only (document passages, notes) goes after the history.
  It is new on each turn, so it is paid for at the full input price.
- Check a call: its `llm_request` spans carry `prompt_tokens`,
  `prompt_cached_tokens` and `cache_creation_tokens` in `lk.llm_metrics`. A
  request in the middle of a call with 0 cached tokens means the start of the
  prompt changed.

## Forced tools

LiveKit's AMD classifier forces its tool (`tool_choice="required"` in
`livekit/agents/voice/amd/classifier.py`, livekit-agents 1.8.8), and so does
`classify_speech` in `classify.py`. Sonnet 5.5 on Bedrock rejects a forced
tool with HTTP 400 (`tool_choice: type "tool" and "any" are not supported for
this model.`), with or without thinking settings. So every check runs on the
classifier, which starts with `ANTHROPIC_BACKUP_MODEL` (Haiku 5.5), never on
Sonnet 5.5.

## Prompt

The prompt has no rule for correcting a wrong word mid-sentence (LiveKit's
[self-corrections](https://docs.livekit.io/agents/start/prompting/#self-corrections-and-restarts)).
It was removed on purpose: it made the agent say a wrong name aloud before
correcting it ("Mike... I mean, <name>").

## Why this order

Sonnet 5.5 comes first, and the prompt is tuned on Claude. Compare models
again with [`reply_model_eval.py`](../../scripts/ops/reply_model_eval.py)
(how: [voice-call-quality.md](voice-call-quality.md)) and send the results to
the owner, not into this repo.
