"""Voice-pipeline assembly for the Hail voicebot worker.

Centralizes the ``AgentSession`` construction so :mod:`hailhq.voicebot.agent`
stays focused on lifecycle (connect, parse metadata, attach event handlers,
clean up). Three LLM modes are supported:

* **Mode A, Hail fallback chain** (``llm`` is ``None`` and no org BYO llm
  config): assemble a :class:`livekit.agents.llm.FallbackAdapter` over
  Anthropic (on Bedrock when ``ANTHROPIC_BEDROCK_REGION`` is set), its
  backup model, OpenAI, then Gemini, so a single provider outage doesn't
  take the call down.
* **Mode B, caller-provided endpoint** (dispatch metadata's ``llm`` is a
  dict with ``base_url``/``api_key``/``model``, possibly decrypted from
  ``api_key_enc``): a single :class:`livekit.plugins.openai.LLM` pointed at
  the OpenAI-compatible endpoint the caller supplied (the Responses client
  on OpenAI's own API, see ``_openai_chat_llm``). No fallback, the
  caller chose this brain explicitly. Takes precedence over mode C.
* **Mode C, per-org BYO provider config** (``resolve_org_configs`` finds a
  row for the org): the org's own key/provider is used for the layer, with
  Hail's own key used as a fallback only if the org opted in
  (``fallback_enabled``). Absent a per-call override, this is the org's
  standing choice.

Precedence per layer: per-call (mode B; LLM only, TTS/STT have no per-call
override) > org BYO (mode C) > house default (mode A). STT provider
selection is console-BYO-only: the org's BYO row (mode C) wins, else the
call auto-routes by language (see ``hailhq.core.languages``). A BYO layer
that cannot be built (no key, unknown provider, unsafe URL) and has
fallback disabled raises :class:`ProviderKeyError`, deliberately
fail-fast, since silently substituting Hail's keys would defeat the point
of BYO unless the org opted into the fallback.

API surface verified 2026-04-28 against:

* ``livekit-agents/livekit/agents/voice/agent_session.py`` (AgentSession init).
* ``livekit-agents/livekit/agents/llm/fallback_adapter.py`` (FallbackAdapter).
* ``livekit-plugins/livekit-plugins-openai/livekit/plugins/openai/llm.py``
  (the openai plugin's LLM accepts ``base_url``/``api_key``/``model``).

Plugin ``api_key`` keyword support (2026-07-08, task 6 Step 0): confirmed
present on ``cartesia.TTS``, ``elevenlabs.TTS``, ``deepgram.STT``,
``anthropic.LLM``, ``google.LLM``, ``openai.LLM`` in the installed version.
``livekit.agents.llm.FallbackAdapter`` stores its wrapped instances on the
private ``_llm_instances`` attribute (no public accessor), so the BYO+fallback
branch below constructs the three house LLMs inline rather than reaching into
a private attribute of the house chain.

Speechmatics 1.8.8 uses Agent STT's Linden-1 model. Legacy operating-point
inputs normalize to that model; the previous service's enhanced/standard
settings no longer apply. Audio turn detection uses the SDK's built-in
inference.TurnDetector, with STT/VAD fallback outside its supported languages.
Verified against current docs on 2026-10-18:
https://docs.livekit.io/agents/models/stt/speechmatics/
https://docs.livekit.io/agents/logic/turns/turn-detector/
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
from collections.abc import AsyncIterable, Callable
from functools import partial
from typing import Any, NamedTuple
from uuid import UUID

from google.auth.exceptions import GoogleAuthError
from hailhq.core import google_cloud
from hailhq.core.approved_voices import approved_voices
from hailhq.core.config import settings
from hailhq.core.db import session_scope
from hailhq.core.languages import (
    SUPPORTED_LANGUAGES,
    TTSProvider,
    default_stt_for,
    elevenlabs_language,
    resolve_stt_provider,
    tts_providers_for,
    turn_mode_for,
    xai_language,
)
from hailhq.core.provider_config import (
    TTS_PRESET_MODELS,
    configured_house_voice_provider,
    load_org_provider_configs,
    provider_cipher,
    tts_preset,
    tts_preset_configured,
)
from hailhq.core.providers.llm.bedrock import bedrock_client, is_bedrock_client
from hailhq.core.providers.llm.openai_api import is_openai_api
from hailhq.core.providers.llm.thinking import call_thinking, thinking_off
from hailhq.core.url_guard import UnsafeUrlError, assert_public_https_url
from hailhq.core.voice_catalog import (
    default_voice_owner,
    house_default_voice,
    house_key,
    plain_voice_id,
)
from hailhq.core.voice_genders import (
    Gender,
    backup_voice,
    listed_voice_owner,
    voice_gender,
)
from hailhq.voicebot.spell import WithoutSpellTags
from livekit.agents import (
    AgentSession,
    APIConnectOptions,
    TurnHandlingOptions,
    inference,
    tokenize,
)
from livekit.agents import llm as agents_llm
from livekit.agents import stt as agents_stt
from livekit.agents import tts as agents_tts
from livekit.agents import vad as agents_vad
from livekit.agents.llm.fallback_adapter import (
    DEFAULT_FALLBACK_API_CONNECT_OPTIONS,
    FallbackLLMStream,
)
from livekit.agents.metrics import LLMMetrics
from livekit.agents.tts.fallback_adapter import (
    AvailabilityChangedEvent,
    FallbackChunkedStream,
    FallbackSynthesizeStream,
)
from livekit.agents.types import NOT_GIVEN, NotGivenOr
from livekit.agents.utils import is_given
from livekit.plugins import (
    anthropic as anthropic_plugin,
)
from livekit.plugins import (
    assemblyai as assemblyai_plugin,
)
from livekit.plugins import (
    cartesia as cartesia_plugin,
)
from livekit.plugins import (
    deepgram as deepgram_plugin,
)
from livekit.plugins import (
    elevenlabs as elevenlabs_plugin,
)
from livekit.plugins import (
    google as google_plugin,
)
from livekit.plugins import (
    openai as openai_plugin,
)
from livekit.plugins import (
    speechmatics as speechmatics_plugin,
)
from livekit.plugins import (
    xai as xai_plugin,
)

logger = logging.getLogger("hailhq.voicebot")

# The longest wait after the other party stops, when the turn detector is not
# sure they are done. LiveKit's default (2.5 s) plus the reply time left a
# silence so long that people said "hello?" again, which restarted the wait.
MAX_TURN_WAIT_SECONDS = 1.0

__all__ = [
    "ProviderKeyError",
    "ResolvedLayer",
    "build_llm",
    "build_session",
    "build_stt",
    "build_tts",
    "decrypt_llm_metadata",
    "house_llm",
    "org_llm",
    "resolve_org_configs",
    "startup_capability_warnings",
    "stt_takes_keyterms",
]


class ProviderKeyError(RuntimeError):
    """A BYO layer could not be built and fallback is disabled.

    agent.py maps this to end_reason='provider_key_error' (fail-fast by
    design - the org chose BYO deliberately; silently substituting Hail's
    keys would defeat the point unless they opted in).
    """


@dataclasses.dataclass(frozen=True)
class ResolvedLayer:
    provider: str
    api_key: str | None
    params: dict
    fallback_enabled: bool


async def resolve_org_configs(
    organization_id: UUID | None,
    *,
    skip_llm: bool = False,
) -> dict[str, ResolvedLayer]:
    """Load + decrypt the org's BYO rows. {} when org id absent or no rows.

    For the ``llm`` layer on ``openai-compatible``, also re-runs the
    resolving SSRF guard here (off the event loop via ``asyncio.to_thread``)
    rather than at LLM-build time in ``org_llm``: a stored base_url could
    have been written before the guard existed, or DNS could have
    re-pointed since. Raising ``ProviderKeyError`` here means this always
    runs inside the caller's guarded try/except (see ``agent.py``), which
    funnels straight into clean provider_key_error finalization.

    ``skip_llm`` is set when a per-call llm override (mode B) is already
    present, mode B always wins over the org's llm config (see
    ``build_llm``), so decrypting/re-validating it here would be wasted
    work, and worse, could fail an otherwise-valid override call on an
    unrelated, unused org llm config problem (a stale base_url, or a key a
    ``HAIL_PROVIDER_SECRET_KEY`` rotation invalidated).
    """
    if organization_id is None:
        return {}
    async with session_scope() as session:
        rows = await load_org_provider_configs(session, organization_id)
    resolved: dict[str, ResolvedLayer] = {}
    for layer, row in rows.items():
        if layer == "llm" and skip_llm:
            continue
        api_key: str | None = None
        if row.encrypted_api_key is not None:
            api_key = provider_cipher().decrypt(row.encrypted_api_key)
        params = dict(row.params)
        if layer == "llm" and row.provider == "openai-compatible":
            stored_base_url = params.get("base_url")
            if not stored_base_url:
                raise ProviderKeyError("org llm config is missing base_url")
            try:
                params["base_url"] = await asyncio.to_thread(
                    assert_public_https_url, stored_base_url
                )
            except UnsafeUrlError as exc:
                raise ProviderKeyError(
                    f"org llm base_url is not permitted: {exc}"
                ) from exc
        resolved[layer] = ResolvedLayer(
            provider=row.provider,
            api_key=api_key,
            params=params,
            fallback_enabled=row.fallback_enabled,
        )
    return resolved


def decrypt_llm_metadata(llm_cfg: dict[str, Any] | None) -> dict[str, Any] | None:
    """Per-call llm from dispatch metadata -> plaintext-key dict.

    Accepts the encrypted shape (api_key_enc, from an API with
    HAIL_PROVIDER_SECRET_KEY set) and the legacy plaintext shape.
    """
    if llm_cfg is None:
        return None
    if "api_key_enc" in llm_cfg:
        cfg = dict(llm_cfg)
        cfg["api_key"] = provider_cipher().decrypt(cfg.pop("api_key_enc"))
        return cfg
    return llm_cfg


# A model that may think needs room for it: thinking tokens count against
# the output limit (the plugin's default is 1024).
CALL_MAX_TOKENS = 2048


class _AnthropicLLM(anthropic_plugin.LLM):
    """With ``caching`` on, a reply that may not use a tool
    (``tool_choice="none"``: "still on it", a goodbye) keeps the tool list
    and sends Anthropic's own ``none``. The plugin drops the list instead.
    The list comes first in the cached prompt, so without it nothing
    matches, and the whole prompt is paid for again at the higher
    cache-write price."""

    def chat(
        self,
        *,
        tools: list[agents_llm.Tool] | None = None,
        tool_choice: NotGivenOr[agents_llm.ToolChoice] = NOT_GIVEN,
        extra_kwargs: NotGivenOr[dict[str, Any]] = NOT_GIVEN,
        **kwargs: Any,
    ) -> agents_llm.LLMStream:
        if tools and tool_choice == "none" and is_given(self._opts.caching):
            extra = dict(extra_kwargs) if is_given(extra_kwargs) else {}
            extra["tool_choice"] = {"type": "none"}
            # Not given: the plugin then leaves the list and the value above.
            tool_choice, extra_kwargs = NOT_GIVEN, extra
        return super().chat(
            tools=tools, tool_choice=tool_choice, extra_kwargs=extra_kwargs, **kwargs
        )


class _FastAnthropicLLM(_AnthropicLLM):
    """Thinking off where the model allows it, and low effort on every
    request: a voice turn needs the first word fast, and the call's turns
    are short. On a live call (``call=True``) on Bedrock, a model sends its
    ``CALL_THINKING`` value: Sonnet 5.5 then sends none and may think
    briefly. The plugin drops thinking blocks from the history, which
    Anthropic accepts (docs/operations/voice-llm.md)."""

    def __init__(self, *, call: bool = False, **kwargs: Any) -> None:
        # Measured on Bedrock only, so only there. The client is built before
        # the plugin sees it, so its type is known here.
        self._call_values = call and is_bedrock_client(kwargs.get("client"))
        if self._call_values:
            kwargs.setdefault("max_tokens", CALL_MAX_TOKENS)
        super().__init__(**kwargs)

    async def _prewarm_impl(self) -> None:
        # The plugin prewarms with models.list, which the Bedrock client
        # does not have.
        if is_bedrock_client(self._client):
            return
        await super()._prewarm_impl()

    def chat(self, *, extra_kwargs: Any = NOT_GIVEN, **kwargs: Any) -> Any:
        extra = dict(extra_kwargs) if is_given(extra_kwargs) else {}
        thinking = (
            call_thinking(self.model) if self._call_values else thinking_off(self.model)
        )
        if thinking is not None:
            extra.setdefault("thinking", thinking)
        extra.setdefault("output_config", {"effort": "low"})
        return super().chat(extra_kwargs=extra, **kwargs)


def house_anthropic_ready() -> bool:
    """Bedrock signs with the AWS keys; otherwise Anthropic's API key."""
    return bool(settings.anthropic_bedrock_region or settings.anthropic_api_key)


def house_anthropic(model: str, *, call: bool = False) -> agents_llm.LLM:
    # caching="ephemeral" caches the system prompt, tools and history, so turns
    # after the first in a call read them from the cache. Probed on Bedrock
    # with the Sonnet model: second request read all prompt tokens.
    if not settings.anthropic_bedrock_region:
        return _FastAnthropicLLM(model=model, caching="ephemeral")
    # The plugin insists on a key even when handed a client; Bedrock signs
    # with the AWS credential chain instead.
    return _FastAnthropicLLM(
        model=model,
        client=bedrock_client(settings.anthropic_bedrock_region),
        api_key="bedrock",
        caching="ephemeral",
        call=call,
    )


def _openai_chat_llm(*, model: str, api_key: str, base_url: str) -> agents_llm.LLM:
    """OpenAI's own API gets the Responses API: it takes function tools on
    every OpenAI model, and some reasoning models refuse them in Chat
    Completions. HTTP, not the plugin's WebSocket, which needs a LiveKit job
    context that texts and emails do not have. ``store=False`` keeps OpenAI
    from saving the conversation, as Chat Completions does by default. Every
    other OpenAI-compatible endpoint stays on Chat Completions."""
    if not (api_key or "").strip():
        # A blank key would fail on every turn (or the SDK could pick up
        # another key from the environment), so stop the call here.
        raise ProviderKeyError("OpenAI llm config is missing api_key")
    if is_openai_api(base_url):
        return openai_plugin.responses.LLM(
            model=model,
            api_key=api_key,
            base_url=base_url,
            use_websocket=False,
            store=False,
        )
    return openai_plugin.LLM(model=model, api_key=api_key, base_url=base_url)


def _house_gemini(model: str) -> dict[str, Any]:
    """Hail's own Gemini: Vertex AI, as Hail's Google Cloud service account."""
    return {
        "model": model,
        "vertexai": True,
        "project": google_cloud.project(),
        "location": google_cloud.chat_location(),
    }


def house_llm(
    provider: str, model: str, *, call: bool = False, **kwargs: Any
) -> agents_llm.LLM | None:
    """One house LLM client on Hail's key, or None when its model id or key
    is missing, so a self-host with only some keys still gets a chain.
    ``provider`` is ``anthropic``, ``openai`` or ``google``; ``kwargs`` go to
    the Google client. ``call``: the client answers on a live call."""
    if not model:
        return None
    if provider == "anthropic":
        if not house_anthropic_ready():
            return None
        return house_anthropic(model, call=call)
    if provider == "openai":
        if not settings.openai_api_key:
            return None
        return _openai_chat_llm(
            model=model,
            api_key=settings.openai_api_key,
            base_url=settings.openai_api_base_url,
        )
    if not google_cloud.configured():
        return None
    try:
        house = _house_gemini(model)
    except ValueError as exc:
        # A bad GOOGLE_CLOUD_CHAT_LOCATION drops only the Gemini backup, not
        # the whole chain.
        logger.warning("house Gemini skipped: %s", exc)
        return None
    return google_plugin.LLM(**house, **kwargs)


def _house_llms(*, call: bool = False) -> list[agents_llm.LLM]:
    """Sonnet 5.5, then Haiku 5.5, then OpenAI: the order that passed the
    replayed hard turns in docs/operations/voice-llm.md. Gemini is the last
    backup. ``call``: the chain answers on a live call."""
    llms = [
        house_llm("anthropic", settings.anthropic_model, call=call),
        house_llm("anthropic", settings.anthropic_backup_model, call=call),
        house_llm("openai", settings.openai_model),
        house_llm(
            "google",
            settings.google_model,
            thinking_config={"thinking_level": "minimal"},
        ),
    ]
    return [llm for llm in llms if llm is not None]


def _after_repeat(sent: str, new: str) -> int | None:
    """Index in ``new`` just past its repeat of ``sent``, ignoring case and
    whitespace. -1 when ``new`` does not repeat ``sent``; None when ``new``
    is still too short to tell."""
    i = 0
    for ch in sent:
        if ch.isspace():
            continue
        while i < len(new) and new[i].isspace():
            i += 1
        if i == len(new):
            return None
        if new[i].lower() != ch.lower():
            return -1
        i += 1
    return i


class _ToolCallSent(BaseException):
    """Stops the chain when a model fails after it sent a tool call. A
    BaseException, so ``FallbackLLMStream._run`` lets it through: no
    hand-over, and no "retrying" log for a retry that does not happen."""


class _CallLLMStream(FallbackLLMStream):
    """One call reply over the chain (docs/operations/voice-llm.md):

    * After a tool call was sent, a model that fails ends the reply. The
      tool already runs, so the next model must not send it again.
    * After text was sent, the next model restarts the reply. Its repeat of
      the words already sent is dropped, so they are said once.
    * When every model failed, the session reruns the chain (its
      ``max_retry``) only if nothing was sent yet. The adapter's
      ``retry_on_chunk_sent`` still lets one model hand over to the next."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Read by LLMStream._main_task (llm/llm.py): an error after output
        # was sent is not retried. FallbackLLMStream copies the adapter's
        # True here; the hand-over reads the adapter's own flag.
        self._retry_on_chunk_sent = False
        self._said = ""
        # Trailing spaces go out with the next text, so a model that takes
        # over decides the space after the words said ("Aw" + ", great.").
        self._space = ""
        self._tool_call_sent = False
        self._failed: tuple[agents_llm.LLM, Exception] | None = None

    async def _run(self) -> None:
        try:
            await super()._run()
            return
        except _ToolCallSent:
            assert self._failed is not None
            llm, error = self._failed
        # What the adapter does for a failed model: mark it down until a
        # background request succeeds (fallback_adapter.py, _run).
        adapter = self._fallback_adapter
        status = adapter._status[adapter._llm_instances.index(llm)]
        status.selection_id = 0
        if status.available:
            status.available = False
            adapter.emit(
                "llm_availability_changed",
                agents_llm.AvailabilityChangedEvent(llm=llm, available=False),
            )
        self._try_recovery(llm)
        # LiveKit already logged "switching to next LLM" in _try_generate.
        logger.warning(
            "%s failed after a tool call was sent; no hand-over, "
            "no switch to the next LLM",
            llm.label,
        )
        # Raised outside the except block, so its cause and context stay.
        raise error

    def _out(self, content: str) -> str:
        text = self._space + content
        body = text.rstrip()
        self._space = text[len(body) :]
        self._said += body
        return body

    async def _try_generate(
        self, *, llm: agents_llm.LLM, check_recovery: bool = False
    ) -> AsyncIterable[agents_llm.ChatChunk]:
        if check_recovery:
            async for chunk in super()._try_generate(llm=llm, check_recovery=True):
                yield chunk
            return
        # The failed model's trailing spaces are not said.
        self._space = ""
        restart = bool(self._said)
        pending = "" if restart else None
        try:
            async for chunk in super()._try_generate(llm=llm):
                delta = chunk.delta
                if delta and (delta.content or pending):
                    rest = delta.content or ""
                    if pending is not None:
                        pending += rest
                        end = _after_repeat(self._said, pending)
                        if end is None:
                            # So far only a repeat of the words said: hold
                            # it. The chunk still goes out, for its usage,
                            # extra or tool call.
                            rest = ""
                        elif end == -1:
                            # Not a repeat: keep it, apart from the words said.
                            # A space held from before a tool call counts.
                            gap = pending[:1].isspace() or bool(self._space)
                            rest = pending if gap else " " + pending
                            pending = None
                        else:
                            rest = pending[end:]
                            pending = None
                    delta = delta.model_copy(
                        update={"content": self._out(rest) or None}
                    )
                    chunk = chunk.model_copy(update={"delta": delta})
                if delta and delta.tool_calls:
                    self._tool_call_sent = True
                    if restart:
                        # A tool call drops a held repeat; the text after it
                        # is matched and spaced again.
                        pending = ""
                yield chunk
        except Exception as e:
            if not self._tool_call_sent:
                raise
            self._failed = (llm, e)
            raise _ToolCallSent() from None


class _CallFallbackAdapter(agents_llm.FallbackAdapter):
    def chat(
        self,
        *,
        chat_ctx: agents_llm.ChatContext,
        tools: list[agents_llm.Tool] | None = None,
        conn_options: APIConnectOptions = DEFAULT_FALLBACK_API_CONNECT_OPTIONS,
        parallel_tool_calls: NotGivenOr[bool] = NOT_GIVEN,
        tool_choice: NotGivenOr[agents_llm.ToolChoice] = NOT_GIVEN,
        extra_kwargs: NotGivenOr[dict[str, Any]] = NOT_GIVEN,
    ) -> agents_llm.LLMStream:
        return _CallLLMStream(
            llm=self,
            conn_options=conn_options,
            chat_ctx=chat_ctx,
            tools=tools or [],
            parallel_tool_calls=parallel_tool_calls,
            tool_choice=tool_choice,
            extra_kwargs=extra_kwargs,
        )


def _fallback_chain(
    llms: list[agents_llm.LLM], *, retry_on_chunk_sent: bool
) -> agents_llm.LLM:
    # One try per model, no retry: a failed model hands over to the next at
    # once. ``retry_on_chunk_sent`` is for calls: a model that fails after it
    # sent text hands over too (docs/operations/voice-llm.md).
    adapter = (
        _CallFallbackAdapter if retry_on_chunk_sent else agents_llm.FallbackAdapter
    )
    return adapter(
        llm=llms,
        attempt_timeout=10.0,
        max_retry_per_llm=0,
        retry_on_chunk_sent=retry_on_chunk_sent,
    )


def org_llm(org: ResolvedLayer, *, call: bool = False) -> agents_llm.LLM:
    """The workspace's own model. ``call``: it answers on a live call, where
    each turn reads the prompt again, so a Claude model caches it. A text or
    email is often one request with a new clock line: a cache written there
    costs more than plain input and is seldom read."""
    model = org.params.get("model", "")
    if org.provider == "openai-compatible":
        # openai-compatible has no house equivalent, base_url is inherently
        # customer-specific, so a missing org key always fails fast here.
        if org.api_key is None:
            raise ProviderKeyError("org llm config has no stored api key")
        # The resolving SSRF guard already ran (off the event loop) in
        # resolve_org_configs, which normalizes org.params["base_url"] to
        # the canonicalized, verified-public form. A legacy/malformed row
        # missing base_url would KeyError out of the ProviderKeyError
        # contract, so still fail fast explicitly on that.
        base_url = org.params.get("base_url")
        if not base_url:
            raise ProviderKeyError("org llm config is missing base_url")
        return _openai_chat_llm(base_url=base_url, api_key=org.api_key, model=model)
    if org.provider == "anthropic":
        kwargs: dict[str, Any] = {"model": model}
        if org.api_key is not None:
            kwargs["api_key"] = org.api_key
        elif not settings.anthropic_api_key:
            raise ProviderKeyError("no org or house anthropic key available")
        if call:
            kwargs["caching"] = "ephemeral"
        return _AnthropicLLM(**kwargs)
    if org.provider == "google":
        # Always say which API: the plugin would otherwise read environment
        # variables meant for Hail's own setup. A workspace key calls the
        # Gemini API; without one, Hail's own Gemini on Vertex AI.
        if org.api_key is not None:
            return google_plugin.LLM(model=model, vertexai=False, api_key=org.api_key)
        if not google_cloud.configured():
            raise ProviderKeyError("no org or house google key available")
        try:
            house = _house_gemini(model)
        except ValueError as exc:
            # A bad GOOGLE_CLOUD_CHAT_LOCATION: the same clean failure as a
            # missing key, for calls, texts and email alike. The setting name
            # stays in the log: the error text reaches the workspace's events.
            logger.warning("workspace Gemini unavailable: %s", exc)
            raise ProviderKeyError("house google model unavailable") from exc
        return google_plugin.LLM(**house)
    raise ProviderKeyError(f"unknown org llm provider '{org.provider}'")


def build_llm(
    llm_cfg: dict[str, Any] | None,
    org: ResolvedLayer | None = None,
    *,
    retry_on_chunk_sent: bool = False,
    on_house_metrics: Callable[[LLMMetrics], None] | None = None,
) -> agents_llm.LLM:
    """Precedence: per-call llm (mode B) > org BYO (mode C) > house chain (mode A).

    ``on_house_metrics`` gets the metrics of each request that ran on Hail's
    key: a house model, or the org's model with no key of its own. It listens
    to the models themselves, so an org model named like a house one is never
    mistaken for it.

    ``retry_on_chunk_sent`` is True for calls: a model that fails mid-reply
    hands over to the next one. Texts keep it False, so a failed reply is
    retried whole instead of carrying the failed model's first words."""
    if llm_cfg is not None:
        return _openai_chat_llm(
            base_url=llm_cfg["base_url"],
            api_key=llm_cfg["api_key"],
            model=llm_cfg["model"],
        )

    def watched(llms: list[agents_llm.LLM]) -> list[agents_llm.LLM]:
        if on_house_metrics is not None:
            for llm in llms:
                llm.on("metrics_collected", on_house_metrics)
        return llms

    if org is not None:
        byo = org_llm(org, call=retry_on_chunk_sent)
        if org.api_key is None:
            watched([byo])
        if org.fallback_enabled:
            return _fallback_chain(
                [byo, *watched(_house_llms(call=retry_on_chunk_sent))],
                retry_on_chunk_sent=retry_on_chunk_sent,
            )
        return byo
    # Only calls hand a failed reply over mid-way, so the flag marks a call.
    llms = watched(_house_llms(call=retry_on_chunk_sent))
    if not llms:
        raise ProviderKeyError("no house LLM has a model and a key")
    return _fallback_chain(llms, retry_on_chunk_sent=retry_on_chunk_sent)


class _OneWayChunkedStream(FallbackChunkedStream):
    def _try_recovery(self, tts: agents_tts.TTS) -> None:
        """A failed voice is not tried again: see ``_CallTTSFallbackAdapter``."""
        adapter = self._fallback_adapter
        if isinstance(adapter, _CallTTSFallbackAdapter) and adapter.recovers(tts):
            super()._try_recovery(tts)


class _OneWaySynthesizeStream(FallbackSynthesizeStream):
    def _try_recovery(self, tts: agents_tts.TTS) -> None:
        """A failed voice is not tried again: see ``_CallTTSFallbackAdapter``."""
        adapter = self._fallback_adapter
        if isinstance(adapter, _CallTTSFallbackAdapter) and adapter.recovers(tts):
            super()._try_recovery(tts)


class _CallTTSFallbackAdapter(agents_tts.FallbackAdapter):
    """A call's speech chain that does not go back to a voice that failed.

    LiveKit's adapter tests a failed voice in the background and returns to
    it once it answers, so a voice that fails now and then flips back and
    forth during a call. Here a failed voice of Hail's stays out for the
    rest of the call. A voice in ``recovering`` (a workspace's voice on its
    own key) keeps LiveKit's background test and comes back once it works.

    When every voice has failed, they come back in one of two ways:
    - Every voice failed with nothing spoken in between, such as on one
      request that every voice rejects, or a short outage before the call's
      first words: the cause is not the call's voice, so every voice is
      tried again, the call's own voice first.
    - Only the backups failed since a voice last spoke (the call's first
      voice failed earlier): the backups are tried again first. The call's
      first voice comes back if they all fail once more with nothing spoken
      in between: a working voice beats silence.
    """

    def __init__(
        self,
        tts: list[agents_tts.TTS],
        *,
        recovering: tuple[agents_tts.TTS, ...] = (),
    ) -> None:
        # Times every voice failed since a voice last spoke.
        self._all_failed = 0
        # The voices that failed since a voice last spoke.
        self._failed: set[int] = set()
        self._recovering = frozenset(id(voice) for voice in recovering)
        super().__init__(tts)
        self.on("tts_availability_changed", self._retry_after_all_failed)

    def recovers(self, tts: agents_tts.TTS) -> bool:
        """Whether LiveKit may test ``tts`` again after it failed."""
        return id(tts) in self._recovering

    @property
    def _active_instance(self) -> agents_tts.TTS:
        return self._serving

    @_active_instance.setter
    def _active_instance(self, tts: agents_tts.TTS) -> None:
        # LiveKit sets this when a voice's first audio of a request plays,
        # before the voice can still drop halfway through the sentence:
        # the caller heard it, so it counts as speech.
        self._serving = tts
        self._all_failed = 0
        self._failed.clear()

    def synthesize(
        self,
        text: str,
        *,
        conn_options: APIConnectOptions = DEFAULT_FALLBACK_API_CONNECT_OPTIONS,
    ) -> FallbackChunkedStream:
        return _OneWayChunkedStream(
            tts=self, input_text=text, conn_options=conn_options
        )

    def stream(
        self, *, conn_options: APIConnectOptions = DEFAULT_FALLBACK_API_CONNECT_OPTIONS
    ) -> FallbackSynthesizeStream:
        return _OneWaySynthesizeStream(tts=self, conn_options=conn_options)

    def _retry_after_all_failed(self, event: AvailabilityChangedEvent) -> None:
        if event.available:
            return
        self._failed.add(id(event.tts))
        if any(status.available for status in self._status):
            return
        self._all_failed += 1
        together = len(self._failed) == len(self._status)
        first = 0 if together or self._all_failed > 1 else 1
        for status in self._status[first:]:
            status.available = True


class _Speaker(NamedTuple):
    """One voice planned for a call's speech chain, not yet set up.

    ``make`` sets the voice up. The chain is planned, trimmed and ordered
    first, so a voice left out is never set up: each one holds a connection
    to its provider.
    """

    provider: str
    voice: str | None
    make: Callable[[], agents_tts.TTS]


class _Voices:
    """Sets up each planned voice once, for one call.

    A preset voice Hail cannot set up is skipped, as if it were not planned.
    """

    def __init__(self) -> None:
        self._built: dict[tuple[str, str], agents_tts.TTS | None] = {}

    def build(self, speaker: _Speaker) -> agents_tts.TTS | None:
        key = (speaker.provider, (speaker.voice or "").casefold())
        if key not in self._built:
            try:
                self._built[key] = speaker.make()
            except (GoogleAuthError, ValueError):
                if speaker.provider not in TTS_PRESET_MODELS:
                    raise
                logger.warning(
                    "Could not configure Hail's %s speech.", speaker.provider
                )
                self._built[key] = None
        return self._built[key]

    def build_all(self, speakers: list[_Speaker]) -> list[agents_tts.TTS]:
        built = (self.build(speaker) for speaker in _unique(speakers))
        return [tts for tts in built if tts is not None]

    def start(self, speakers: list[_Speaker]) -> list[_Speaker]:
        """``speakers`` without the voices at the front Hail cannot set up."""
        while (
            speakers
            and speakers[0].provider in TTS_PRESET_MODELS
            and self.build(speakers[0]) is None
        ):
            speakers = speakers[1:]
        return speakers


def _unique(speakers: list[_Speaker]) -> list[_Speaker]:
    """One voice on Hail's key once: a second copy only repeats a failure."""
    unique: dict[tuple[str, str], _Speaker] = {}
    for speaker in speakers:
        unique.setdefault((speaker.provider, (speaker.voice or "").casefold()), speaker)
    return list(unique.values())


def _house_tts(
    voice_id_override: str | None,
    language: str | None,
    *,
    skip_preset: str | None = None,
    gemini_last: bool = False,
    override_provider: TTSProvider | None = None,
    voice_provider: str | None = None,
    gender: Gender | None = None,
) -> list[_Speaker]:
    allowed = tts_providers_for(language)
    legacy: dict[str, _Speaker] = {}
    # A preset voice ID means nothing to Cartesia or ElevenLabs.
    preset = (
        voice_provider
        if not override_provider and voice_provider in TTS_PRESET_MODELS
        else None
    )
    # Cartesia and ElevenLabs take the id as given: one that is not a plain
    # voice id is never sent, and Hail's backup voices speak instead.
    unscoped_voice = (
        None if override_provider or preset else _plain_or_warn(voice_id_override)
    )
    defaults = {
        "cartesia": settings.cartesia_voice_id,
        "elevenlabs": settings.elevenlabs_voice_id,
    }
    # Each backup speaks a voice of the call's voice gender where it has one.
    backups = {
        provider: backup_voice(
            provider, language, gender, default, exclude=voice_id_override
        )
        for provider, default in defaults.items()
    }
    cartesia_voice = unscoped_voice or backups["cartesia"] or defaults["cartesia"]
    elevenlabs_voice = unscoped_voice or backups["elevenlabs"] or defaults["elevenlabs"]

    def legacy_tts(provider: str, voice: str) -> _Speaker:
        def make() -> agents_tts.TTS:
            if provider == "cartesia":
                kwargs: dict[str, Any] = {
                    "model": settings.cartesia_model,
                    "voice": voice,
                }
                if language:
                    kwargs["language"] = language
                return cartesia_plugin.TTS(**kwargs)
            kwargs = {"voice_id": voice, "model": settings.elevenlabs_model}
            if language:
                kwargs["language"] = elevenlabs_language(language)
            return WithoutSpellTags(elevenlabs_plugin.TTS(**kwargs))

        return _Speaker(provider, voice, make)

    if settings.cartesia_api_key and "cartesia" in allowed:
        legacy["cartesia"] = legacy_tts("cartesia", cartesia_voice)
    if settings.eleven_api_key and "elevenlabs" in allowed:
        legacy["elevenlabs"] = legacy_tts("elevenlabs", elevenlabs_voice)
    configured = list(legacy)
    speakers: list[_Speaker] = []
    if override_provider is not None and override_provider in legacy:
        default = (
            cartesia_voice if override_provider == "cartesia" else elevenlabs_voice
        )
        if voice_id_override == default:
            speakers.append(legacy.pop(override_provider))
        else:
            selection = ResolvedLayer(
                override_provider, None, {"voice_id": voice_id_override}, False
            )
            speakers.append(
                _Speaker(
                    override_provider,
                    voice_id_override,
                    partial(_org_tts, selection, None, language),
                )
            )
    speakers.extend(legacy.values())
    # Every configured preset joins the chain, so a call speaks while any
    # house voice can. An explicit preset voice leads; inherited voices
    # start with Gemini. The others are backups with a voice of the call's
    # voice gender.
    # A call with no voice starts with Gemini (Charon) where it speaks the
    # language; it is left out of ``allowed`` elsewhere.
    lead = preset or ("gemini" if not voice_id_override else None)
    for provider in TTS_PRESET_MODELS:
        if provider == skip_preset:
            continue
        if provider not in allowed or not tts_preset_configured(provider):
            continue
        leads = provider == lead and not (gemini_last and provider == "gemini")
        default_voice = tts_preset(provider)[0]
        if provider == preset:
            voice = voice_id_override
        elif leads:
            voice = None
        else:
            voice = backup_voice(
                provider, language, gender, default_voice, exclude=voice_id_override
            )
        # A preset Hail cannot set up is skipped when the chain is built.
        speaker = _Speaker(
            provider,
            voice or default_voice,
            partial(
                _org_tts, ResolvedLayer(provider, None, {}, False), voice, language
            ),
        )
        if leads:
            speakers.insert(0, speaker)
        else:
            speakers.append(speaker)
    for provider in configured:
        # An unscoped voice may belong to only one of them, so each one that
        # got it also keeps a backup voice. The configured default voice is
        # the last backup: an account that cannot use Hail's picks still has
        # a voice. A voice already in the chain is dropped when it is built.
        if unscoped_voice and backups[provider]:
            speakers.append(legacy_tts(provider, backups[provider]))
        if defaults[provider]:
            speakers.append(legacy_tts(provider, defaults[provider]))
    return speakers


def _spoken_gender(provider: str | None, voice: str | None) -> Gender | None:
    """The gender of ``voice`` as the provider that speaks it knows it.

    A voice saved with no provider goes to Cartesia and ElevenLabs only
    (``_house_tts``), so a preset voice of the same name does not count.
    """
    if provider is not None:
        return voice_gender(provider, voice)
    return next(
        (
            gender
            for owner in ("cartesia", "elevenlabs")
            if (gender := voice_gender(owner, voice)) is not None
        ),
        None,
    )


def _same_voice_first(
    speakers: list[_Speaker], gender: Gender | None
) -> list[_Speaker]:
    """Order the backups so the next voice sounds most like the call's voice.

    The first speaker is the call's voice and stays first. Backups on another
    provider come first: a quota or an outage takes down every voice on one
    provider. Within each group, backups of the call's voice gender come
    first, then those of unknown gender, then the others. A call whose voice
    has no known gender keeps the order.
    """
    if gender not in ("female", "male") or len(speakers) < 2:
        return speakers
    lead, *rest = speakers

    def rank(speaker: _Speaker) -> tuple[bool, int]:
        found = voice_gender(speaker.provider, speaker.voice)
        matched = 0 if found == gender else 2 if found in ("female", "male") else 1
        return speaker.provider == lead.provider, matched

    return [lead, *sorted(rest, key=rank)]


def _org_tts(
    org: ResolvedLayer, voice_id_override: str | None, language: str | None
) -> agents_tts.TTS:
    speaker = _provider_tts(org, voice_id_override, language)
    # Only Cartesia reads <spell> tags: any other voice would say them.
    return speaker if org.provider == "cartesia" else WithoutSpellTags(speaker)


def _plain_or_warn(voice: str | None) -> str | None:
    """``voice`` when it is a plain voice id; else None, logged."""
    if voice and plain_voice_id(voice) is None:
        logger.warning("ignoring a voice id that is not a plain id")
        return None
    return voice


def _provider_tts(
    org: ResolvedLayer, voice_id_override: str | None, language: str | None
) -> agents_tts.TTS:
    voice = voice_id_override or org.params.get("voice_id")
    if org.provider in ("cartesia", "elevenlabs"):
        # Cartesia and ElevenLabs take the id as given, ElevenLabs in its URL
        # path: a value that is not a plain voice id is never sent, and the
        # workspace's own voice speaks instead.
        voice = _plain_or_warn(voice_id_override) or _plain_or_warn(
            org.params.get("voice_id")
        )
    if org.provider == "cartesia":
        kwargs: dict[str, Any] = {
            "model": org.params.get("model") or settings.cartesia_model
        }
        if org.api_key is not None:
            kwargs["api_key"] = org.api_key
        elif not settings.cartesia_api_key:
            raise ProviderKeyError("no org or house cartesia key available")
        if voice:
            kwargs["voice"] = voice
        if language:
            kwargs["language"] = language
        return cartesia_plugin.TTS(**kwargs)
    if org.provider == "elevenlabs":
        kwargs = {"model": org.params.get("model") or settings.elevenlabs_model}
        if org.api_key is not None:
            kwargs["api_key"] = org.api_key
        elif not settings.eleven_api_key:
            raise ProviderKeyError("no org or house elevenlabs key available")
        if voice:
            kwargs["voice_id"] = voice
        if language:
            kwargs["language"] = elevenlabs_language(language)
        return elevenlabs_plugin.TTS(**kwargs)
    if org.provider in TTS_PRESET_MODELS:
        default_voice, house_key = tts_preset(org.provider)
        voice = voice or default_voice
        model = TTS_PRESET_MODELS[org.provider]
        if org.params.get("model") not in (None, model):
            raise ValueError(f"{org.provider} speech uses {model}.")
        key = house_key if org.api_key is None else org.api_key
        if org.provider == "gemini":
            if org.params.get("project") or org.params.get("location"):
                raise ValueError("Use a Gemini API key for workspace speech.")
            project = google_cloud.project() if org.api_key is None else ""
            endpoint_override = (
                "GOOGLE_VERTEX_BASE_URL" if project else "GOOGLE_GEMINI_BASE_URL"
            )
            if os.environ.get(endpoint_override):
                raise ValueError("Gemini speech requires Google's standard endpoint.")
            if project:
                return google_plugin.beta.GeminiTTS(
                    model=model,
                    voice_name=voice,
                    vertexai=True,
                    project=project,
                    location=google_cloud.location(),
                )
        if not key.strip():
            raise ValueError(
                f"No workspace or Hail key is available for {org.provider} speech."
            )
        if org.provider == "gemini":
            return google_plugin.beta.GeminiTTS(
                model=model, voice_name=voice, vertexai=False, api_key=key
            )
        if org.provider == "assemblyai":
            return assemblyai_plugin.TTS(
                api_key=key,
                voice=voice,
                language=language or "en",
                model=model,
            )
        return xai_plugin.TTS(
            api_key=key,
            voice=voice,
            language=xai_language(language),
            tokenizer=tokenize.basic.WordTokenizer(
                ignore_punctuation=False, retain_format=True
            ),
        )
    raise ProviderKeyError(f"unknown org tts provider '{org.provider}'")


def house_tts_speaks(language: str) -> bool:
    """Whether a voice provider Hail has a key for speaks ``language``: the
    same keys and language lists :func:`_house_tts` builds from."""
    allowed = tts_providers_for(language)
    return (
        (bool(settings.cartesia_api_key) and "cartesia" in allowed)
        or (bool(settings.eleven_api_key) and "elevenlabs" in allowed)
        or any(
            provider in allowed and tts_preset_configured(provider)
            for provider in TTS_PRESET_MODELS
        )
    )


def org_tts_speaks(org: ResolvedLayer | None, language: str) -> bool:
    """Whether a call with this workspace voice row can get a voice for
    ``language`` from :func:`build_tts`: the workspace's own provider when
    it speaks the language, else one of Hail's voices for it (without a
    row, with a row that has no key of its own, or with fallback on)."""
    if org is not None and org.api_key is not None:
        if org.provider in tts_providers_for(language):
            return True
        if not org.fallback_enabled:
            return False
    return house_tts_speaks(language)


def _inherited_voice(
    language: str | None, gender: Gender | None = None
) -> tuple[Any, bool]:
    """What a call with no voice of its own starts with in ``language``: the
    language's first approved voice Hail can speak, and whether Gemini's
    Charon leads instead (where Gemini speaks the language). With
    ``gender``, a voice of that gender where the language has one: a call
    that moves into another language keeps the gender it started with."""
    voices = [
        voice
        for voice in approved_voices(language)
        if voice.provider in tts_providers_for(language) and house_key(voice.provider)
    ]
    gemini_leads = "gemini" in tts_providers_for(language) and tts_preset_configured(
        "gemini"
    )
    of_gender = next((v for v in voices if v.gender == gender), None)
    if gender is not None and of_gender is not None:
        charon = voice_gender("gemini", tts_preset("gemini")[0])
        return of_gender, gemini_leads and charon == gender
    return (voices[0] if voices else None), gemini_leads


def inherited_voice_gender(
    language: str | None, org: ResolvedLayer | None = None
) -> Gender | None:
    """The gender of the voice a call with no voice of its own starts with
    in ``language`` (``build_tts``). With a workspace row that has its own
    key and speaks ``language``, the call starts with the workspace's voice:
    its gender, None when Hail does not know it."""
    if (
        org is not None
        and org.api_key is not None
        and (language is None or org.provider in tts_providers_for(language))
    ):
        return voice_gender(
            org.provider,
            org.params.get("voice_id")
            or (
                tts_preset(org.provider)[0]
                if org.provider in TTS_PRESET_MODELS
                else None
            ),
        )
    first, gemini_leads = _inherited_voice(language)
    if gemini_leads:
        return voice_gender("gemini", tts_preset("gemini")[0])
    return first.gender if first is not None else None


def call_voice_gender(
    org: ResolvedLayer | None,
    voice_id_override: str | None,
    language: str | None,
    voice_provider: str | None = None,
) -> Gender | None:
    """The gender of the voice a call starts with (``build_tts``): its own
    voice, the voice of a workspace row without its own key, else the voice
    a call with none starts with. None when Hail does not know it, or on any
    failure: the call then keeps the default voice order, and its setup
    never fails for this."""
    try:
        return _call_voice_gender(org, voice_id_override, language, voice_provider)
    except Exception:
        logger.warning("call voice gender not known", exc_info=True)
        return None


def _call_voice_gender(
    org: ResolvedLayer | None,
    voice_id_override: str | None,
    language: str | None,
    voice_provider: str | None,
) -> Gender | None:
    if not voice_id_override and org is not None and org.api_key is None:
        voice_id_override = org.params.get("voice_id") or house_default_voice(
            org.provider
        )
        voice_provider = org.provider if voice_id_override else None
    if voice_id_override:
        return _spoken_gender(
            voice_provider
            or default_voice_owner(voice_id_override)
            or listed_voice_owner(voice_id_override),
            voice_id_override,
        )
    return inherited_voice_gender(language, org)


def build_tts(
    org: ResolvedLayer | None = None,
    voice_id_override: str | None = None,
    language: str | None = None,
    *,
    voice_id_explicit: bool = False,
    voice_provider: str | None = None,
    keep_gender: Gender | None = None,
) -> agents_tts.TTS:
    """Construct the TTS for one call.

    ``org`` present (mode C): the org's provider is used, with Hail's house
    TTS instances appended as a fallback only if ``org.fallback_enabled``.
    Inherited English voices start with Gemini when credentials are available.
    ``org`` absent (mode A): Cartesia and ElevenLabs, plus every configured
    Gemini, xAI or AssemblyAI voice that speaks the language. A provider is
    included only when its key is configured, so a single-key self-host
    still works (tenet 4). Two or more are wrapped in a ``FallbackAdapter``;
    one is used directly with no adapter.

    ``language`` is the per-call ``voice_config.language`` (ISO 639-1); it is
    applied to every instance built here, BYO and house fallbacks alike,
    so a provider failover never silently switches the call's language back
    to English. ``None`` keeps each plugin's default (English).

    ``keep_gender`` is for a call that moves into ``language``: when it has
    no voice of its own, or its voice cannot speak ``language``, Hail's
    voice there has the gender of the one it started with
    (``call_voice_gender``), where the language has one. Ignored when the
    call's own voice speaks ``language``.

    ``fallback_enabled`` on the org row is consent to house-provider
    rerouting: if the org's BYO provider can't speak ``language`` at all,
    consent means skip the incapable BYO instance and build the house
    chain only. Without consent it's a hard error,
    the API gate (``routes/calls.py``) is meant to catch this before the
    voicebot ever sees it; this is defense-in-depth for direct LiveKit
    dispatches that bypass the API.
    """
    # Callers that did not look the voice up still know the saved defaults
    # and the preset voices in the weekly list (Gemini's Kore, say).
    # Saved with the voice; older saves name only a default voice.
    voice_provider = (
        voice_provider
        or default_voice_owner(voice_id_override)
        or listed_voice_owner(voice_id_override)
    )
    override_provider = None
    if org is not None and org.api_key is None:
        # A row without the workspace's own key is a choice among Hail's
        # voices, not BYO. The agent's or call's voice leads; the row's voice
        # is the default; Hail's other voices back it up in every case.
        if not voice_id_override:
            voice_id_override = org.params.get("voice_id") or house_default_voice(
                org.provider
            )
            voice_provider = org.provider if voice_id_override else None
        # Hail's key speaks Hail's model: a row's own model needs its own key.
        org = None
    if (
        org is not None
        and language is not None
        and org.provider not in tts_providers_for(language)
    ):
        if not org.fallback_enabled:
            raise ProviderKeyError(
                f"org tts provider '{org.provider}' does not support "
                f"language '{language}' and fallback is disabled"
            )
        logger.warning(
            "org tts provider %r does not support language %r; "
            "skipping the BYO instance and using the house chain only "
            "(fallback consented)",
            org.provider,
            language,
        )
        # Keep the chosen voice. A known one goes to its own provider; a
        # preset voice is filtered out in _house_tts.
        override_provider = configured_house_voice_provider(voice_id_override)
        org = None
    if org is not None:
        preset_provider = org.provider in TTS_PRESET_MODELS
        fallback_voice = None if preset_provider else voice_id_override
        try:
            primary_voice = voice_id_override
            foreign_preset = (
                voice_provider in TTS_PRESET_MODELS and voice_provider != org.provider
            )
            keeps_row_voice = preset_provider and primary_voice in (
                tts_preset(org.provider)[0],
                org.params.get("voice_id"),
            )
            if (
                preset_provider
                and (foreign_preset or not voice_id_explicit)
                and voice_provider != org.provider
                and not keeps_row_voice
            ) or (not preset_provider and foreign_preset):
                # The voice belongs to another provider: use the row's own.
                # With fallback on, the house chain gets the chosen voice.
                primary_voice = None
            byo = _org_tts(org, primary_voice, language)
        except (GoogleAuthError, ValueError, ProviderKeyError):
            if not (preset_provider and org.fallback_enabled):
                raise
            logger.warning(
                "Could not configure %s speech. Using the house chain.", org.provider
            )
            return build_tts(
                None,
                fallback_voice,
                language,
                voice_provider=voice_provider if fallback_voice else None,
                keep_gender=keep_gender,
            )
        if org.fallback_enabled:
            explicit_legacy_voice = not preset_provider and org.params.get("voice_id")

            def house_plan(gender: Gender | None) -> list[_Speaker]:
                return _house_tts(
                    fallback_voice,
                    language,
                    gemini_last=org.provider == "gemini" or bool(explicit_legacy_voice),
                    voice_provider=None if preset_provider else voice_provider,
                    gender=gender,
                )

            # Hail's backups have the gender of the voice its chain starts
            # with: the call's chosen voice where it leads, else the
            # workspace's own voice.
            plan = (
                house_plan(_spoken_gender(voice_provider, fallback_voice))
                if fallback_voice
                else []
            )
            if (
                not plan
                or (plan[0].voice or "").casefold() != (fallback_voice or "").casefold()
            ):
                plan = house_plan(
                    voice_gender(
                        org.provider,
                        primary_voice
                        or org.params.get("voice_id")
                        or (tts_preset(org.provider)[0] if preset_provider else None),
                    )
                )
            house = _Voices().build_all(plan)
            if house:
                # The house chain keeps its order: its copy of the workspace's
                # voice is on Hail's key, which a workspace key failure spares.
                # The workspace's own voice comes back once it works again;
                # Hail's voices stay one-way.
                return _CallTTSFallbackAdapter([byo, *house], recovering=(byo,))
        return byo
    inherited = not voice_id_override
    first, gemini_leads = _inherited_voice(language, keep_gender if inherited else None)
    if inherited and first is not None and not gemini_leads:
        # A call with no voice speaks Charon where Gemini speaks the language,
        # else the language's first approved voice.
        voice_id_override, voice_provider = first.voice_id, first.provider
    if override_provider is None and voice_provider in ("cartesia", "elevenlabs"):
        # A voice saved with its own provider is not sent to the other one.
        override_provider = voice_provider
    # The gender of the voice the call starts with picks its backup voices.
    # A chosen voice whose provider cannot speak here does not start the call.
    gender = None
    # The chosen voice cannot speak here and the call moved into this
    # language: Hail's voices for it keep the gender the call started with.
    kept = False
    if not voice_id_override:
        if gemini_leads:
            gender = voice_gender("gemini", tts_preset("gemini")[0])
    elif voice_provider is None or (
        voice_provider in tts_providers_for(language)
        and (
            tts_preset_configured(voice_provider)
            if voice_provider in TTS_PRESET_MODELS
            else bool(house_key(voice_provider))
        )
    ):
        gender = _spoken_gender(voice_provider, voice_id_override)
    elif keep_gender is not None:
        gender, kept = keep_gender, True
    speakers = _house_tts(
        voice_id_override,
        language,
        override_provider=override_provider,
        voice_provider=voice_provider,
        gender=gender,
    )
    voices = _Voices()
    started = voice_id_override or tts_preset("gemini")[0]
    if (
        gender
        and not kept
        and speakers
        and (
            (speakers[0].voice or "").casefold() != started.casefold()
            or voices.build(speakers[0]) is None
        )
    ):
        # The chosen voice could not be set up, so another voice starts the
        # call: its backups follow the default order, or keep the gender the
        # call started with when it moved into this language. Only the chosen
        # voice was set up to find out, so no voice of the first plan is left
        # over.
        gender = keep_gender
        speakers = _house_tts(
            voice_id_override,
            language,
            override_provider=override_provider,
            voice_provider=voice_provider,
            gender=keep_gender,
        )
    speakers = voices.start(speakers)
    if inherited and first is not None and gemini_leads and speakers:
        # Charon leads; an approved voice of its gender backs it up, made for
        # the language where one exists. When Charon could not be set up,
        # the language's approved voice starts the call instead.
        lead_dropped = (speakers[0].voice or "").casefold() != started.casefold()
        voice = backup_voice(first.provider, language, gender, first.voice_id)
        backup = partial(
            _org_tts,
            ResolvedLayer(first.provider, None, {"voice_id": voice}, False),
            None,
            language,
        )
        speakers.insert(
            0 if lead_dropped else 1, _Speaker(first.provider, voice, backup)
        )
    instances = voices.build_all(_same_voice_first(_unique(speakers), gender))
    if not instances:
        # Distinguish between no keys configured vs. language filtering all keys out.
        if (
            settings.cartesia_api_key
            or settings.eleven_api_key
            or any(
                tts_preset_configured(provider)
                and provider not in tts_providers_for(language)
                for provider in TTS_PRESET_MODELS
            )
        ):
            # Keys exist but the language filtered them all out. (Every
            # supported language has at least Cartesia, so `providers` is
            # never empty here.)
            providers = tts_providers_for(language)
            raise ProviderKeyError(
                f"Configured TTS providers cannot speak language '{language}'; "
                f"language requires: {', '.join(sorted(providers))}."
            )
        if any(tts_preset_configured(provider) for provider in TTS_PRESET_MODELS):
            # A configured preset failed to build; its warning names it.
            raise ProviderKeyError("Hail's configured speech could not be set up.")
        raise ProviderKeyError(
            "No TTS provider configured: set at least one speech provider "
            "key (see the speech section of .env.example)."
        )
    if len(instances) == 1:
        return instances[0]
    return _CallTTSFallbackAdapter(instances)


def build_stt(
    org: ResolvedLayer | None = None,
    language: str | None = None,
    provider: str = "deepgram",
    stt_drives_turns: bool = False,
) -> agents_stt.STT:
    """Construct the STT for one call.

    ``provider`` arrives already resolved (org BYO row > language
    auto-route, ``resolve_stt_provider``). The org row is used only when
    its provider matches ``provider``; a row the auto-route degraded away
    from (e.g. an unsupported-language fallback) is ignored rather than
    billed. ``stt_drives_turns`` is set when the session's turn detection
    is ``"stt"``: Speechmatics then runs its VAD end-of-utterance
    mode instead of EXTERNAL.

    An org row on a provider outside ``("deepgram", "speechmatics")`` fails
    fast with ``ProviderKeyError`` (matching ``org_llm``/``_org_tts``)
    rather than silently billing Hail's key for a BYO org.

    Deepgram fallback semantics are unchanged: BYO + fallback_enabled
    appends the house instance. Speechmatics mirrors them.
    """
    if org is not None and org.provider not in ("deepgram", "speechmatics"):
        raise ProviderKeyError(f"unknown org stt provider '{org.provider}'")

    org_matches = org is not None and org.provider == provider
    if provider == "speechmatics":
        # Agents 1.8 uses Speechmatics Agent STT (Linden-1). The previous
        # service's operating points have no equivalent on the new endpoint.
        # https://docs.livekit.io/agents/models/stt/speechmatics/
        model = settings.speechmatics_model
        if not model:
            raise ProviderKeyError("SPEECHMATICS_MODEL is empty")
        if org_matches and org.params.get("operating_point"):
            logger.warning("Speechmatics operating_point is retired; using %s", model)
        if org_matches and org.params.get("model") not in (None, model):
            raise ProviderKeyError(f"Speechmatics Agent STT supports model {model}")
        kwargs: dict[str, Any] = {
            "language": language or "en",
            "model": model,
        }
        if stt_drives_turns:
            kwargs["turn_detection_mode"] = speechmatics_plugin.TurnDetectionMode.VAD
        if org_matches and org.api_key is not None:
            kwargs["api_key"] = org.api_key
        elif not settings.speechmatics_api_key:
            raise ProviderKeyError("no org or house speechmatics key available")
        byo = speechmatics_plugin.STT(**kwargs)
        if org_matches and org.fallback_enabled and settings.speechmatics_api_key:
            house_kwargs = dict(kwargs)
            house_kwargs.pop("api_key", None)
            return agents_stt.FallbackAdapter(
                [byo, speechmatics_plugin.STT(**house_kwargs)]
            )
        return byo

    # Spoken numbers as digits where Deepgram can ("three hundred" as "300"): a
    # product code or an order number is then searched as written. A call
    # with no language runs English; another code (AMD's "multi") gets none.
    caps = SUPPORTED_LANGUAGES.get(language or "en")
    numerals = caps is not None and caps.deepgram_numerals
    house_kwargs: dict[str, Any] = {
        "model": settings.deepgram_model,
        "numerals": numerals,
    }
    if language:
        house_kwargs["language"] = language
    if org_matches:
        kwargs = {
            "model": org.params.get("model") or settings.deepgram_model,
            "numerals": numerals,
        }
        if language:
            kwargs["language"] = language
        if org.api_key is not None:
            kwargs["api_key"] = org.api_key
        elif not settings.deepgram_api_key:
            raise ProviderKeyError("no org or house deepgram key available")
        byo = _deepgram_stt(**kwargs)
        if org.fallback_enabled and settings.deepgram_api_key:
            return agents_stt.FallbackAdapter([byo, _deepgram_stt(**house_kwargs)])
        return byo
    return _deepgram_stt(**house_kwargs)


def _deepgram_stt(**kwargs: Any) -> agents_stt.STT:
    """Deepgram that finishes its text as soon as the other party stops.

    When the voice detector hears the end of speech, LiveKit flushes an STT
    that declares ``manual_flush``, and the Deepgram plugin answers a flush
    with Deepgram's ``Finalize`` message. The plugin does not declare the
    flag (livekit-plugins-deepgram 1.8.8 to 1.9.2), so the turn waited for
    Deepgram's own end of speech, which a phone line can hold back for
    seconds: the agent stayed silent until the caller spoke again. The
    plugin itself changes its capabilities in place (``update_options``).
    https://developers.deepgram.com/docs/finalize
    """
    stt = deepgram_plugin.STT(**kwargs)
    stt.capabilities.manual_flush = True
    return stt


def stt_takes_keyterms(stt: agents_stt.STT | None) -> bool:
    """Whether the call's STT can be given keyterms (a known name).

    Deepgram takes them on Nova-3 only; an older model answers HTTP 400, and
    the session path skips the plugin's own model check. Speechmatics Agent
    STT ignores them. ``_stt_instances`` is the FallbackAdapter's wrapped
    list in livekit-agents 1.8.8; the adapter forwards session keyterms to
    each of them (``FallbackAdapter._update_session_keyterms``).
    """
    if stt is None or not stt.capabilities.keyterms:
        return False
    instances = getattr(stt, "_stt_instances", [stt])
    return all(
        s._opts.model.startswith("nova-3")
        for s in instances
        if isinstance(s, deepgram_plugin.STT)
    )


def startup_capability_warnings() -> list[str]:
    """Voicebot startup capability warnings based on configured provider keys.

    Checks for missing TTS and STT provider keys and returns warning messages
    for languages that will have degraded capability as a result.

    Returns:
        List of warning messages. Empty when all keys are configured.
    """
    warnings: list[str] = []

    # Check for unservable TTS languages when cartesia is not configured
    if not settings.cartesia_api_key:
        # Determine which TTS providers are available
        available_tts_providers = set()
        if settings.eleven_api_key:
            available_tts_providers.add("elevenlabs")
        available_tts_providers.update(
            provider
            for provider in TTS_PRESET_MODELS
            if tts_preset_configured(provider)
        )

        # Find languages that have no available TTS provider
        unservable_langs = []
        for code in sorted(SUPPORTED_LANGUAGES.keys()):
            lang_tts_providers = SUPPORTED_LANGUAGES[code].tts
            if not (lang_tts_providers & available_tts_providers):
                unservable_langs.append(code)

        if unservable_langs:
            warnings.append(
                f"No Cartesia key configured; the following languages have no "
                f"usable TTS provider: {', '.join(unservable_langs)}"
            )

    # Check for speechmatics-routed languages when speechmatics is not configured
    if not settings.speechmatics_api_key:
        # Identify languages that route to speechmatics by default
        speechmatics_routed = []
        for code in sorted(SUPPORTED_LANGUAGES.keys()):
            if default_stt_for(code) == "speechmatics":
                speechmatics_routed.append(code)

        if speechmatics_routed:
            warnings.append(
                f"No Speechmatics key configured; the following languages will "
                f"fall back to Deepgram with VAD turn detection: "
                f"{', '.join(speechmatics_routed)}"
            )

    return warnings


class Recognizer(NamedTuple):
    """A call's speech recognition in one language, and how the call then
    tells that the person finished speaking."""

    stt: agents_stt.STT
    turn_detection: Any


def call_recognizer(org_stt: ResolvedLayer | None, language: str | None) -> Recognizer:
    """Speech recognition for ``language``, at the start of a call
    (:func:`build_session`) or when the person asks for another language
    during it (``hailhq.voicebot.language_switch``). Raises
    ``ProviderKeyError`` when the workspace's own provider does not hear
    the language and has no fallback."""
    provider = resolve_stt_provider(org_stt.provider if org_stt else None, language)
    if language is not None and provider not in SUPPORTED_LANGUAGES[language].stt:
        # An org BYO STT row can name a provider that doesn't cover this
        # language. ``fallback_enabled`` on that row is consent to
        # house-provider rerouting: with consent, degrade to deepgram
        # (which covers every supported language); without it, this is a
        # hard error naming the provider and language, the API gate
        # (routes/calls.py) is meant to catch this before the voicebot ever
        # sees it, so this is defense-in-depth for direct LiveKit dispatches
        # that bypass the API.
        if org_stt is not None and not org_stt.fallback_enabled:
            raise ProviderKeyError(
                f"org stt provider '{provider}' does not support language "
                f"'{language}' and fallback is disabled"
            )
        logger.warning(
            "language %r resolved to stt provider %r, which does not "
            "support it; dropping %r and falling back to deepgram (turn "
            "detection degrades accordingly)",
            language,
            provider,
            provider,
        )
        provider = "deepgram"
    if (
        provider == "speechmatics"
        and not settings.speechmatics_api_key
        and not (org_stt and org_stt.provider == "speechmatics" and org_stt.api_key)
        and (org_stt is None or org_stt.fallback_enabled)
    ):
        # No speechmatics key anywhere (house or org BYO). With no org row,
        # or an org row that consented via fallback_enabled, degrade to
        # deepgram + VAD turn detection (tenet 4: a deepgram-only self-host
        # keeps working). An org row with fallback_enabled=False has NOT
        # consented to this reroute, leave provider="speechmatics" so this
        # falls through to build_stt(), which raises ProviderKeyError
        # ("no org or house speechmatics key available") instead of
        # silently substituting deepgram.
        logger.warning(
            "auto-routing picked speechmatics for language %r but no "
            "SPEECHMATICS_API_KEY is configured (house or org BYO); "
            "skipping speechmatics routing and running deepgram + VAD "
            "turn detection instead",
            language,
        )
        provider = "deepgram"
    mode = turn_mode_for(language, provider)
    turn_detection: Any = inference.TurnDetector() if mode == "semantic" else mode
    return Recognizer(
        build_stt(org_stt, language, provider, stt_drives_turns=(mode == "stt")),
        turn_detection,
    )


def build_session(
    llm_cfg: dict[str, Any] | None,
    vad: agents_vad.VAD,
    org_cfgs: dict[str, ResolvedLayer] | None = None,
    voice_id_override: str | None = None,
    language: str | None = None,
    *,
    voice_id_explicit: bool = False,
    voice_provider: str | None = None,
) -> AgentSession:
    """Build the :class:`AgentSession` for one job.

    ``vad`` is the per-process Silero instance loaded once in
    :func:`hailhq.voicebot.agent.prewarm`. ``org_cfgs`` is the org's resolved
    BYO layers (from :func:`resolve_org_configs`); ``voice_id_override`` and
    ``language`` are the per-call ``voice_config.voice_id`` /
    ``voice_config.language`` from dispatch metadata. The language pins
    both STT and TTS. ``voice_id_explicit`` identifies caller-supplied voices
    when a saved agent voice may belong to a previous workspace provider.

    STT provider selection is console-BYO-only (no per-call knob): the
    org's BYO STT row wins (:func:`resolve_stt_provider`), else the call
    auto-routes by language. Auto-routing only picks speechmatics when a
    key exists for it (org or house), a deepgram-only self-host keeps
    working (tenet 4). Turn detection: semantic inference.TurnDetector for its
    14 languages, "stt" when speechmatics serves the call, "vad" as the
    floor.

    ``language`` arrives raw from dispatch metadata (a direct LiveKit
    dispatch can carry any string, bypassing the API's request-validation
    gate), a code outside :data:`SUPPORTED_LANGUAGES` is degraded to
    ``None`` (provider defaults / English) rather than raising, so a
    malformed dispatch never crashes the call.
    """
    org_cfgs = org_cfgs or {}
    org_tts = org_cfgs.get("tts")
    language = language or (org_tts.params.get("language") if org_tts else None)
    if language is not None and language not in SUPPORTED_LANGUAGES:
        logger.warning(
            "unsupported language %r from dispatch metadata; falling back to "
            "provider defaults",
            language,
        )
        language = None
    recognizer = call_recognizer(org_cfgs.get("stt"), language)
    session = AgentSession(
        vad=vad,
        stt=recognizer.stt,
        tts=build_tts(
            org_cfgs.get("tts"),
            voice_id_override,
            language,
            voice_id_explicit=voice_id_explicit,
            voice_provider=voice_provider,
        ),
        llm=build_llm(llm_cfg, org_cfgs.get("llm"), retry_on_chunk_sent=True),
        turn_handling=turn_handling(recognizer.turn_detection),
    )
    return session


def turn_handling(turn_detection: Any) -> TurnHandlingOptions:
    return TurnHandlingOptions(
        turn_detection=turn_detection,
        endpointing={"max_delay": MAX_TURN_WAIT_SECONDS},
        # A transcribed word, not VAD energy alone, stops the agent. Short
        # sounds said over it never reach this check: see short_speech.py.
        interruption={"min_words": 1},
    )
