"""transfer_call — hand the live call to a person the admin picked.

session_control tier: the agent finishes its sentence first. The LLM only
sees names and notes (dispatch metadata ``handover_targets``); the API
resolves and re-checks the number (``/internal/agent/handover``), the
voicebot's ``bridge`` handle dials it into the room, and the API records
the outcome (``/internal/agent/handover-result``). While it dials, the API
texts and emails the person the caller's number and the reason
(``/internal/agent/handover-sms``, ``/internal/agent/handover-email``).

The dial runs in the background: the tool returns at once, so the agent
keeps talking with the caller while it rings, and ``cancel_transfer``
stops the ring. When the dial ends without a connect, ``ctx.prompt`` has
the agent tell the caller.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import uuid
from collections.abc import Awaitable
from typing import Any

from hailhq.core.agent_tools.spec import (
    SPOKEN_FALLBACK,
    BridgeOutcome,
    BridgeRoute,
    Refusal,
    ToolContext,
    ToolSpec,
)
from hailhq.core.handover import ON_CALL_LINE
from hailhq.core.schemas import BROWSER
from hailhq.core.welcome_calls import sample_step
from sqlalchemy.ext.asyncio import AsyncSession

MAX_REASON_CHARS = 200

_log = logging.getLogger("hailhq.core.agent_tools")

_UNAVAILABLE = Refusal("I can't connect you to anyone right now.")
# Instruction to the agent in the sample of a new user's setup
# (hailhq.core.welcome_calls): the person's own phone is on the call, and
# Hail rings them next as the passed call.
_SAMPLE_PASS = (
    "Tell the caller you are passing them to {name} now and say goodbye, "
    "then end the call."
)
# The answer in a conversation from the browser. As a plain sentence the model
# still says that it is connecting the caller.
_BROWSER_ANSWER = (
    "Nobody was called and nobody is being connected. Tell the caller this, in "
    'the language of the conversation, and offer more help: "{spoken}"'
)
# Instruction to the agent when the dial ends without a connect.
_NO_ANSWER = "{name} could not pick up. Tell the caller and offer to take a message."
# How long a new transfer waits for a ring that is ending (a cancel in the
# same turn) before it answers "still ringing".
_RING_END_WAIT_SECONDS = 3.0
# The tool's answer while another dial still rings.
_STILL_RINGING = (
    "{name} is still ringing. To try someone else, call cancel_transfer first."
)
# How long the result's follow-up waits for a text or email still in flight,
# so the handover event records what became of it rather than "pending".
_NOTICE_WAIT_SECONDS = 30.0
# " (2)" that core.handover adds to repeated names in the tool's labels.
_DEDUPE_SUFFIX = re.compile(r"\s\(\d+\)$")
# Waits between the 7 attempts of the "answered" result post (about a minute
# in all). The stale-call and pool sweeps rely on that event to lift the time
# limit, so a short API outage must not lose it.
_ANSWERED_BACKOFF = (0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
# How long a takeover waits for :func:`report_connected`.
_REPORT_SECONDS = 10.0


async def _always(_org: uuid.UUID, _session: AsyncSession) -> bool:
    # The static spec is only for allowlists; bind() decides per call.
    return True


async def _unbound(_ctx: ToolContext, _args: dict[str, Any]) -> str:
    return _UNAVAILABLE


SPEC = ToolSpec(
    name="transfer_call",
    description="Connect the caller to a person on the team.",
    parameters={"type": "object", "properties": {}, "required": []},
    risk_tier="session_control",
    is_available=_always,
    execute=_unbound,
    uninterruptible=True,
)


# Text, email and dial tasks still running when the tool returns, per call:
# held so they are not garbage collected before they finish, and so a call's
# shutdown waits only for its own.
_pending: dict[Any, set[asyncio.Task]] = {}


def _hold(call_id: Any, task: asyncio.Task) -> asyncio.Task:
    tasks = _pending.setdefault(call_id, set())
    tasks.add(task)

    def _done(t: asyncio.Task) -> None:
        tasks.discard(t)
        if not tasks:
            _pending.pop(call_id, None)

    task.add_done_callback(_done)
    return task


async def finish_pending(call_id: Any, timeout: float) -> None:
    """At job shutdown, give this call's background dial, result and notice
    posts up to ``timeout`` seconds before the API client closes."""
    tasks = _pending.get(call_id)
    if tasks:
        await asyncio.wait(set(tasks), timeout=timeout)


async def _notify_contact(ctx: ToolContext, channel: str, body: dict[str, Any]) -> str:
    """Ask the API to text (``sms``) or email (``email``) the contact; what
    became of it, never raises."""
    try:
        reply = await ctx.api.post(f"/internal/agent/handover-{channel}", body)
    except Exception:
        _log.exception("handover %s post failed", channel)
        return "failed"
    return str(reply.get(channel) or "failed")


def _notice_state(task: asyncio.Task[str]) -> str:
    if not task.done():
        return "pending"
    return "failed" if task.cancelled() else task.result()


def _spoken(label: str) -> str:
    """A label as the agent should say it: "Sam (2)" is Sam."""
    return _DEDUPE_SUFFIX.sub("", label)


async def _post_answered(ctx: ToolContext, body: dict[str, Any]) -> None:
    """Post the "answered" result; retried, never raises."""
    for attempt in range(len(_ANSWERED_BACKOFF) + 1):
        try:
            await ctx.api.post("/internal/agent/handover-result", body)
            return
        except Exception:
            _log.exception("handover answered post failed")
        if attempt < len(_ANSWERED_BACKOFF):
            await asyncio.sleep(_ANSWERED_BACKOFF[attempt])


def _flow_targets(metadata: dict[str, Any]) -> list[str] | None:
    """A call flow's handover ring: its targets replace the agent's own
    contacts, so every post names them and the API checks against them."""
    ring = metadata.get("handover_ring")
    if not isinstance(ring, dict) or not isinstance(ring.get("targets"), list):
        return None
    return [str(t) for t in ring["targets"]]


async def report_connected(
    api: Any, call_id: Any, metadata: dict[str, Any], arguments: str
) -> bool:
    """Record that the person of an earlier ``transfer_call`` (its JSON
    ``arguments``) is on the line, when the process that dialed them died
    before its own "answered" post. The API keeps one answer per call. False
    when it is not recorded; never raises."""
    try:
        label = json.loads(arguments).get("contact")
        contact_id = next(
            t["contact_id"]
            for t in metadata.get("handover_targets") or []
            if t["label"] == label
        )
        targets = _flow_targets(metadata)
        async with asyncio.timeout(_REPORT_SECONDS):
            reply = await api.post(
                "/internal/agent/handover-result",
                {
                    "tool_invocation_id": str(uuid.uuid4()),
                    "call_id": str(call_id),
                    "contact_id": contact_id,
                    "outcome": "answered",
                    "sip_status": None,
                    "ring_ms": 0,
                    **({"flow_targets": targets} if targets is not None else {}),
                },
            )
        return bool(reply.get("ok"))
    except Exception as exc:
        _log.error(
            "call_id=%s connected person not recorded (%s)", call_id, type(exc).__name__
        )
        return False


def bind(metadata: dict[str, Any]) -> ToolSpec | None:
    raw = metadata.get("handover_targets") or []
    if not isinstance(raw, list):
        return None
    targets = [
        t for t in raw if isinstance(t, dict) and t.get("label") and t.get("contact_id")
    ]
    if not targets:
        return None
    by_label = {t["label"]: t["contact_id"] for t in targets}
    flow_targets = _flow_targets(metadata)
    ring = metadata["handover_ring"] if flow_targets is not None else None
    flow: dict[str, Any] = {"flow_targets": flow_targets} if ring else {}
    # The other party on this call: listed so the agent can explain, never
    # dialed (it would ring the phone already in use). In a sample nobody is
    # dialed: the agent says it passes the call, and Hail rings the person
    # next with the passed call.
    sample = sample_step(metadata) == "agent"
    # A conversation from the browser has no phone number to ring from: the
    # tool's answer says who a phone call would reach.
    browser = metadata.get("transport") == BROWSER
    on_call = set() if sample else {t["label"] for t in targets if t.get("on_call")}

    def _entry(t: dict) -> str:
        if t["label"] in on_call:
            line = ON_CALL_LINE.format(name=_spoken(t["label"]))
            return f"{t['label']} (already on this call, do not connect; say: {line})"
        return f"{t['label']} ({t.get('note') or ''})"

    menu = "; ".join(_entry(t) for t in targets)
    # The label of this call's dial while it rings (set before the first
    # await, so a second call in the same turn sees it), else None; set
    # when the ring is over.
    ringing: list[str | None] = [None]
    ring_over = asyncio.Event()
    ring_over.set()

    async def execute(ctx: ToolContext, args: dict[str, Any]) -> str | None:
        if ctx.api is None or ctx.bridge is None:
            return _UNAVAILABLE
        label = str(args.get("contact", ""))
        contact_id = by_label.get(label)
        if contact_id is None:
            return Refusal("I can only connect you to: " + ", ".join(by_label) + ".")
        if label in on_call:
            return Refusal(ON_CALL_LINE.format(name=_spoken(label)))
        if sample:
            return _SAMPLE_PASS.format(name=_spoken(label))
        if ringing[0] is not None:
            # "Never mind, get Bob": a cancel_transfer in the same turn ends
            # the ring in a moment.
            try:
                await asyncio.wait_for(ring_over.wait(), _RING_END_WAIT_SECONDS)
            except TimeoutError:
                pass
        if ringing[0] is not None:
            return Refusal(_STILL_RINGING.format(name=_spoken(ringing[0])))
        ringing[0] = label
        ring_over.clear()
        try:
            return await _start(ctx, args, label, contact_id)
        except BaseException:
            ringing[0] = None
            ring_over.set()
            raise

    async def _start(
        ctx: ToolContext, args: dict[str, Any], label: str, contact_id: str
    ) -> str | None:
        reason = " ".join(str(args.get("reason", "")).split())[:MAX_REASON_CHARS]

        # One id per attempt: the route stores one event per id, so a retried
        # post (timeout, dropped connection) is not recorded twice.
        invocation_id = str(uuid.uuid4())

        sms: asyncio.Task[str] | None = None
        email: asyncio.Task[str] | None = None

        def _result(outcome: str, sip_status: int | None, ring_ms: int) -> dict:
            return {
                "tool_invocation_id": invocation_id,
                "call_id": str(ctx.call_id),
                "contact_id": contact_id,
                "outcome": outcome,
                "sip_status": sip_status,
                "ring_ms": ring_ms,
                "sms": _notice_state(sms) if sms is not None else None,
                "email": _notice_state(email) if email is not None else None,
                **flow,
            }

        async def _settle_notices(body: dict) -> None:
            """Post the result again once a text or email still in flight
            finishes, so the event records it. Never raises."""
            notices = {t for t in (sms, email) if t is not None and not t.done()}
            if not notices:
                return
            await asyncio.wait(notices, timeout=_NOTICE_WAIT_SECONDS)
            try:
                await ctx.api.post(
                    "/internal/agent/handover-result",
                    _result(body["outcome"], body["sip_status"], body["ring_ms"]),
                )
            except Exception:
                _log.exception("handover notice update failed")

        answer_reported = False

        async def _answered(ring_ms: int) -> None:
            # Posted at once: job shutdown waits only a few seconds for it,
            # and it lifts the call's time limit. The notices follow.
            body = _result("answered", None, ring_ms)
            await _post_answered(ctx, body)
            _hold(ctx.call_id, asyncio.create_task(_settle_notices(body)))

        def on_answered(ring_ms: int) -> Awaitable[None]:
            # Called once someone on the contact's side speaks; the bridge
            # runs the returned post in the background. The flag is set
            # here, synchronously, so the result is never posted twice.
            nonlocal answer_reported
            answer_reported = True
            return _answered(ring_ms)

        route = await ctx.api.post(
            "/internal/agent/handover",
            {"call_id": str(ctx.call_id), "contact_id": contact_id, **flow},
        )
        if not route.get("ok"):
            ringing[0] = None
            ring_over.set()
            spoken = str(route.get("spoken") or SPOKEN_FALLBACK)
            return Refusal(_BROWSER_ANSWER.format(spoken=spoken) if browser else spoken)
        notice = {
            "tool_invocation_id": invocation_id,
            "call_id": str(ctx.call_id),
            "contact_id": contact_id,
            "reason": reason,
            **flow,
        }
        sms = _hold(
            ctx.call_id, asyncio.create_task(_notify_contact(ctx, "sms", notice))
        )
        email = _hold(
            ctx.call_id, asyncio.create_task(_notify_contact(ctx, "email", notice))
        )
        bridge = ctx.bridge

        async def _dial() -> None:
            try:
                outcome = await bridge(
                    BridgeRoute(
                        to_e164=route["to_e164"],
                        from_e164=route["from_e164"],
                        trunk_id=route["trunk_id"],
                        headers=route.get("headers"),
                        name=_spoken(label),
                        max_seconds=route.get("max_seconds"),
                        on_answered=on_answered,
                        ring_seconds=ring.get("ring_seconds") if ring else None,
                        answer_check=ring.get("answer_check") if ring else None,
                    )
                )
            except Exception:
                _log.exception("handover bridge failed")
                outcome = BridgeOutcome("failed", None, 0)
            finally:
                # The ring is over: a new transfer may start.
                ringing[0] = None
                ring_over.set()
            if outcome.outcome == "answered" and answer_reported:
                return
            if outcome.outcome not in ("answered", "cancelled") and ctx.prompt:
                # Tell the caller first; the bookkeeping can wait. Connected:
                # the agent is muted. Cancelled: cancel_transfer already gave
                # the agent its turn.
                try:
                    await ctx.prompt(_NO_ANSWER.format(name=_spoken(label)))
                except Exception:
                    _log.exception("handover no-answer prompt failed")
            body = _result(outcome.outcome, outcome.sip_status, outcome.ring_ms)
            try:
                await ctx.api.post("/internal/agent/handover-result", body)
            except Exception:
                _log.exception("handover result post failed")
            await _settle_notices(body)

        _hold(ctx.call_id, asyncio.create_task(_dial()))
        # None: no reply turn. The agent already told the caller it is
        # connecting them and that it is still here while it rings.
        return None

    how = (
        "The caller talks from the browser, so no phone rings and nobody is "
        "connected: say nothing before you call this tool, then tell the "
        "caller what its answer says. Never say that you are connecting them."
        if browser
        else "First tell the caller you are connecting them, and that you are "
        "still here while it rings so they can say stop if they change their "
        "mind. This tool starts the ring and returns at once; say nothing "
        "more unless the caller speaks."
    )
    return dataclasses.replace(
        SPEC,
        description=(
            "Connect the caller to a person on the team when they ask for a "
            f"person or when the note says so. {how} People: {menu}."
        ),
        parameters={
            "type": "object",
            "properties": {
                "contact": {"type": "string", "enum": list(by_label)},
                "reason": {
                    "type": "string",
                    "description": (
                        "What the caller needs, as a short phrase the person "
                        "reads in a text and email, e.g. 'an invoice question'. "
                        "Leave it out when the caller only asked for a person."
                    ),
                },
            },
            "required": ["contact"],
        },
        execute=execute,
        bind=None,
    )


SPEC = dataclasses.replace(SPEC, bind=bind)


async def _cancel(ctx: ToolContext, _args: dict[str, Any]) -> str:
    if ctx.cancel_bridge is None:
        return _UNAVAILABLE
    if await ctx.cancel_bridge():
        return "The ring is stopped. Ask the caller what they would like instead."
    return Refusal("Nothing is ringing, so there is nothing to stop.")


# Bound next to transfer_call (never on its own, see voicebot tools.py).
CANCEL_SPEC = ToolSpec(
    name="cancel_transfer",
    description=(
        "Stop ringing the person you are connecting the caller to. Use it "
        "when the caller asks to stop, changes their mind, or wants someone "
        "else while it still rings."
    ),
    parameters={"type": "object", "properties": {}, "required": []},
    risk_tier="session_control",
    is_available=_always,
    execute=_cancel,
    # Stop at once, not after the agent's "okay, stopping": the phone keeps
    # ringing while the agent speaks, and the contact could pick up. And
    # "stop, stop" over that sentence must not cut the stop short.
    waits_for_speech=False,
    uninterruptible=True,
)

__all__ = [
    "CANCEL_SPEC",
    "MAX_REASON_CHARS",
    "SPEC",
    "bind",
    "finish_pending",
    "report_connected",
]
