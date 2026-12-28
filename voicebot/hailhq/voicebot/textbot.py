"""Text worker: the agent answers inbound SMS. Inbound email runs on its own
polling tasks here, through ``hailhq.voicebot.emailbot``, and so does the
``call.summarized`` webhook, through ``hailhq.voicebot.callsummary``.

Runs inside the voicebot process (``main.py`` starts it in a daemon thread
with its own event loop) so text replies use the same LLM precedence and
keys as calls: ``build_llm(None, org_llm)`` (org BYO with optional fallback,
else the house chain). The DB side lives in ``hailhq.core.text_agent``; its
claim skips texts of an org with no funds, so the model never runs for them.
The send goes through ``POST /internal/agent/reply-sms`` where the thread
cap, funds (checked again), suppression, billing and delivery live.

Process model: this thread is the only DB user in the worker's main process
(call jobs run in child processes that LiveKit starts with ``spawn`` or a
``forkserver``, never a fork of this process), so the shared engine in
``hailhq.core.db`` is created on this thread's loop and used only here.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any

from hailhq.core.agent_tools import connected
from hailhq.core.agent_tools.client import AgentApiClient
from hailhq.core.agent_tools.http_tool import Conversation, load_http_tool_specs
from hailhq.core.agent_tools.search_knowledge import SPEC as SEARCH_KNOWLEDGE
from hailhq.core.agent_tools.spec import ToolContext, ToolSpec
from hailhq.core.agent_tools.thread_history import SPEC as THREAD_HISTORY
from hailhq.core.config import settings
from hailhq.core.db import dispose_engine, session_scope
from hailhq.core.integrations.store import earlier_booked_texts
from hailhq.core.telemetry import operation, telemetry_enabled
from hailhq.core.telemetry_identity import (
    db_queue_poll,
    identity_scope,
    resolve_identity,
    tag_context,
)
from hailhq.core.text_agent import (
    EMPTY_REPLY_SKIP,
    MAX_REPLY_CHARS,
    SKIP_REASONS,
    ClaimedReply,
    ReplyState,
    build_chat_messages,
    claim_pending_reply,
    finish_reply,
    reply_clock,
    retry_reply,
    thread_history_for_reply,
)
from hailhq.core.threads import ThreadScope
from hailhq.voicebot import callsummary, emailbot
from hailhq.voicebot.chat_loop import (
    HTTP_TOOL_BUDGET_SECONDS,
    LLM_TIMEOUT_SECONDS,
    MAX_TOOL_ROUNDS,
    TOOL_APOLOGY,
    HttpToolTime,
    run_chat,
    tool_args,
)
from hailhq.voicebot.knowledge import (
    ReplySearch,
    reply_knowledge,
    with_knowledge,
    worth_searching,
)
from hailhq.voicebot.pipeline import ProviderKeyError, build_llm, resolve_org_configs
from hailhq.voicebot.tools import wrap_tool
from livekit.agents.llm import FunctionToolCall

logger = logging.getLogger("hailhq.voicebot.textbot")

POLL_SECONDS = 2.0

__all__ = [
    "MAX_TOOL_ROUNDS",
    "POLL_SECONDS",
    "TOOL_APOLOGY",
    "generate_reply",
    "reply_once",
    "run_forever",
    "start_thread",
]


def _tool_context(
    claimed: ClaimedReply, search: ReplySearch | None = None
) -> ToolContext:
    """``thread_history`` reads this caller's thread, fixed by the inbound
    text, never by the model's arguments. ``search`` is the reply's
    knowledge search, when the agent uses the knowledge base."""
    org = claimed.agent.organization_id
    sms = claimed.sms
    return ToolContext(
        call_id=None,
        organization_id=org,
        api=None,
        hangup=None,
        send_dtmf=None,
        thread=ThreadScope(org, claimed.agent.id, sms.from_e164, sms.to_e164),
        search_knowledge=search,
    )


async def _run_tool(
    call: FunctionToolCall,
    tctx: ToolContext,
    specs: dict[str, ToolSpec] | None = None,
) -> tuple[str, bool]:
    """``(output, is_error)`` for one tool call. Never raises."""
    spec = (specs or {THREAD_HISTORY.name: THREAD_HISTORY}).get(call.name)
    if spec is None:
        return TOOL_APOLOGY, True
    try:
        return str(await spec.execute(tctx, tool_args(call)) or ""), False
    except Exception:
        logger.exception("text agent tool %s failed", call.name)
        return TOOL_APOLOGY, True


async def _http_tools(claimed: ClaimedReply) -> list[ToolSpec]:
    """The agent's HTTP tools for this text. A failure loses only these."""
    return await load_http_tool_specs(
        Conversation(
            channel="sms",
            id=claimed.sms.id,
            agent_id=claimed.agent.id,
            organization_id=claimed.agent.organization_id,
        )
    )


async def _integration_specs(claimed: ClaimedReply) -> list[ToolSpec]:
    """The agent's connected-tool tools (``integration_tools``) this reply can use."""
    return await connected.load_integration_tool_specs(
        connected.Where(claimed.agent.organization_id, "sms", claimed.sms.id),
        claimed.agent.integration_tools,
    )


async def generate_reply(
    claimed: ClaimedReply,
    messages: list[dict[str, Any]],
    integration: list[ToolSpec] | None = None,
    search: ReplySearch | None = None,
) -> str:
    """The model's reply over the chat, trimmed to the SMS cap. The model may
    call ``thread_history``, the agent's HTTP tools and its integration
    tools (``integration_tools``), and ``search_knowledge`` when ``search``
    is set (the agent uses the knowledge base); each call's result
    goes back into the chat and the model is asked again, for at most
    ``MAX_TOOL_ROUNDS`` model calls. ``integration``: those tools, already
    loaded; None loads them."""
    if integration is None:
        # Its own limit: it ran under the reply's timeout before it moved here.
        integration = await asyncio.wait_for(
            _integration_specs(claimed), timeout=LLM_TIMEOUT_SECONDS
        )
    # An HTTP tool saved before Hail took its name loses to the built-in or
    # integration tool, as on calls: two tools with one name would fail the
    # model request.
    taken = {THREAD_HISTORY.name, *(s.name for s in integration)}
    http = [s for s in await _http_tools(claimed) if s.name not in taken]
    specs = [THREAD_HISTORY, *http, *integration]
    if search is not None:
        # An HTTP tool saved before Hail took the name loses to it, as on
        # calls: two tools with one name would fail the model request.
        specs = [s for s in specs if s.name != SEARCH_KNOWLEDGE.name]
        specs.append(SEARCH_KNOWLEDGE)
    org_cfgs = await resolve_org_configs(claimed.agent.organization_id)
    llm = build_llm(None, org_cfgs.get("llm"))
    tctx = _tool_context(claimed, search)
    by_name = {s.name: s for s in specs}
    tool_time = HttpToolTime()

    async def run_tool(call: FunctionToolCall) -> tuple[str, bool]:
        return await tool_time.run(
            by_name.get(call.name), lambda: _run_tool(call, tctx, by_name)
        )

    text = await run_chat(
        llm,
        messages,
        [wrap_tool(s, tctx) for s in specs],
        run_tool,
        max_rounds=MAX_TOOL_ROUNDS,
        log_label=f"sms_id={claimed.sms.id}",
    )
    return text[:MAX_REPLY_CHARS]


async def _prepare(
    claimed: ClaimedReply, integration: list[ToolSpec] | None = None
) -> tuple[list[dict[str, Any]], ReplySearch | None]:
    """Load the thread on a short session; nothing stays open afterwards.
    ``integration`` names the connected-tool tools, so the prompt carries
    their default steps. Also the reply's knowledge search, None when the
    agent does not use the knowledge base."""
    async with session_scope() as db:
        history = await thread_history_for_reply(db, claimed.sms, claimed.agent)
        booked = [
            connected.Where(row.organization_id, "sms", row.id)
            for row in await earlier_booked_texts(db, claimed.sms)
        ]
    messages = build_chat_messages(
        claimed.agent,
        history,
        clock=reply_clock(claimed.sms),
        tool_names=[s.name for s in integration or []],
    )
    if note := await connected.earlier_booked_note(booked):
        messages[0]["content"] += f"\n\n{note}"
    body = claimed.sms.body or ""
    # A filler text ("thanks") gets no search tool: it would only add a
    # model round.
    search = (
        ReplySearch(claimed.agent.organization_id) if worth_searching(body) else None
    )
    section = await reply_knowledge(
        claimed.agent.organization_id,
        claimed.agent.id,
        body,
        agent_knowledge=claimed.agent.knowledge,
        search=search,
    )
    return with_knowledge(messages, section), (search if section else None)


async def _settle(
    claimed: ClaimedReply,
    state: ReplyState | None,
    *,
    retry: bool = False,
    reason: str | None = None,
    detail: str | None = None,
) -> None:
    async with session_scope() as db:
        if retry:
            await retry_reply(db, claimed)
        elif state is not None:
            await finish_reply(
                db,
                claimed.sms,
                state,
                attempt=claimed.attempt,
                reason=reason,
                detail=detail,
            )


async def reply_once(api: AgentApiClient) -> bool:
    """Claim one pending text and answer it. Returns False when none waited.

    The claim commits first, so no row lock or connection is held while the
    model writes and the API sends. A transient error (model call, API call)
    puts the text back for a later retry; the API's reply-sms route is
    idempotent per ``sms_id``, so a retried send cannot double-send.
    """
    with db_queue_poll():
        async with session_scope() as db:
            claimed = await claim_pending_reply(db)
    if claimed is None:
        return False
    identity = {}
    if telemetry_enabled():
        try:
            async with session_scope() as db:
                identity = await resolve_identity(db, claimed.agent.organization_id)
        except Exception:
            # Telemetry enrichment must not strand a claimed reply.
            logger.warning("sms_id=%s actor telemetry lookup failed", claimed.sms.id)
    with (
        identity_scope(identity),
        operation(
            "invoke_agent hail-textbot",
            **{
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": "hail-textbot",
                "sms_id": str(claimed.sms.id),
                "agent_id": str(claimed.agent.id),
                "organization_id": str(claimed.agent.organization_id),
                "attempt": claimed.attempt,
            },
        ) as span,
    ):
        tag_context(
            channel="sms",
            direction="inbound",
            agent_id=claimed.agent.id,
            sms_id=claimed.sms.id,
            from_=claimed.sms.from_e164,
            to=claimed.sms.to_e164,
        )
        return await _reply_claimed(api, claimed, span)


async def _reply_claimed(api: AgentApiClient, claimed: ClaimedReply, span=None) -> bool:
    sms = claimed.sms
    try:
        # Its own limit: it ran under the reply's timeout before it moved here.
        integration = await asyncio.wait_for(
            _integration_specs(claimed), timeout=LLM_TIMEOUT_SECONDS
        )
        messages, search = await _prepare(claimed, integration)
        text = await asyncio.wait_for(
            generate_reply(claimed, messages, integration, search),
            timeout=LLM_TIMEOUT_SECONDS * MAX_TOOL_ROUNDS + HTTP_TOOL_BUDGET_SECONDS,
        )
    except ProviderKeyError as exc:
        if span is not None:
            span.set_attribute("reply.state", "failed")
            span.record_exception(exc)
        # A missing or bad key does not fix itself: no retry.
        logger.warning("sms_id=%s text agent provider error: %s", sms.id, exc)
        await _settle(claimed, "failed")
        return True
    except Exception as exc:
        if span is not None:
            span.set_attribute("reply.state", "retry")
            span.record_exception(exc)
        logger.exception(
            "sms_id=%s text agent failed to write a reply (attempt %s)",
            sms.id,
            claimed.attempt,
        )
        await _settle(claimed, None, retry=True)
        return True
    if not text:
        if span is not None:
            span.set_attribute("reply.state", "skipped")
        logger.info("sms_id=%s text agent wrote nothing; skipped", sms.id)
        await _settle(claimed, "skipped", reason=EMPTY_REPLY_SKIP)
        return True
    try:
        result = await api.post(
            "/internal/agent/reply-sms", {"sms_id": str(sms.id), "body": text}
        )
    except Exception as exc:
        if span is not None:
            span.set_attribute("reply.state", "retry")
            span.record_exception(exc)
        logger.exception(
            "sms_id=%s reply-sms POST failed (attempt %s)", sms.id, claimed.attempt
        )
        await _settle(claimed, None, retry=True)
        return True
    state = str(result.get("state") or "failed")
    if state not in ("done", "skipped", "failed"):
        state = "failed"
    reason = result.get("reason")
    detail = result.get("detail")
    # Known codes only: an older API sent a sentence or a carrier code here (a
    # rolling deploy can pair this worker with it). Those are not stored.
    code = reason if isinstance(reason, str) and reason in SKIP_REASONS else None
    if state != "done":
        # An older API's sentence can hold the recipient's number: not logged.
        logger.info(
            "sms_id=%s reply %s: %s %s",
            sms.id,
            state,
            code if code or reason is None else "[sentence hidden]",
            detail or "",
        )
    if span is not None:
        span.set_attribute("reply.state", state)
    # The reason is saved on the text, so the console can say why it got no reply.
    await _settle(
        claimed,
        state,  # type: ignore[arg-type]
        reason=code,
        detail=str(detail) if code and detail else None,
    )
    return True


# scripts/deploy/roll-voicebot.sh writes this file into the old voicebot just
# before it drains. Texts then go to the new voicebot's code at once; the old
# one only finishes its live calls.
DRAIN_FLAG = Path("/tmp/hail-draining")


async def _poll(name: str, work, api: AgentApiClient, stop) -> None:
    while stop is None or not stop.is_set():
        if DRAIN_FLAG.exists():
            logger.info("%s worker stopped: this voicebot is draining", name)
            return
        try:
            busy = await work(api)
        except Exception:
            logger.exception("%s worker iteration failed; will retry", name)
            busy = False
        if not busy:
            await asyncio.sleep(POLL_SECONDS)


async def _poll_loop(api: AgentApiClient, stop: threading.Event | None) -> None:
    await _poll("text", reply_once, api, stop)


async def _email_poll_loop(api: AgentApiClient, stop: threading.Event | None) -> None:
    await _poll("email", emailbot.reply_once, api, stop)


async def _analysis_poll_loop(
    api: AgentApiClient, stop: threading.Event | None
) -> None:
    await _poll("call analysis", callsummary.analyze_once, api, stop)


async def run_forever(stop: threading.Event | None = None) -> None:
    api = AgentApiClient(settings.hail_api_url, settings.hail_internal_secret)
    n = settings.hail_text_reply_concurrency
    logger.info("text worker started (%s at once, poll every %ss)", n, POLL_SECONDS)
    try:
        # Separate tasks: a slow email model call must not delay a text reply.
        await asyncio.gather(
            *(_poll_loop(api, stop) for _ in range(n)),
            *(_email_poll_loop(api, stop) for _ in range(n)),
            # Each call is claimed first, so parallel loops never summarize
            # the same call twice.
            *(_analysis_poll_loop(api, stop) for _ in range(n)),
        )
    finally:
        try:
            await api.aclose()
        finally:
            if DRAIN_FLAG.exists():
                # A draining voicebot runs up to an hour more for its live
                # calls (in child processes with their own engines). The
                # pollers have stopped, so return this process's connections.
                await dispose_engine()


def start_thread() -> threading.Thread | None:
    """Start the worker in a daemon thread; None when the API secret is unset
    (self-host without the internal routes: texts reach webhooks only)."""
    if not settings.hail_internal_secret or not settings.hail_api_url:
        logger.warning(
            "text worker disabled: HAIL_INTERNAL_SECRET or HAIL_API_URL unset"
        )
        return None

    def _run() -> None:
        asyncio.run(run_forever())

    thread = threading.Thread(target=_run, name="hail-textbot", daemon=True)
    thread.start()
    return thread
