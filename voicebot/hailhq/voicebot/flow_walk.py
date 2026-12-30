"""Walk an inbound call's flow until an agent takes over, or the call is
connected to a phone, or it ends.

The call keeps the flow it started with: the walk reads the snapshot in the
job metadata (``hailhq.core.flow_runtime``), never the saved flow.

* ``ring`` (forward): :func:`hailhq.voicebot.forward_ring.run_forward_ring`.
  ``answered`` leaves the caller and the person connected until one hangs
  up; ``no_answer`` and ``failed`` follow that edge, and a missing edge
  hangs up (``user_unavailable``).
* ``agent``: the walk returns that agent's metadata and the voicebot's
  agent path runs as for an agent-first call.
* ``end``: hang up (``normal_hangup``).

With no agent on the call, the time limit is :func:`flow_cap_hangup`: the
call's ``max_duration_seconds`` until a forward ring connects, then the
handover limit capped by what the balance pays for.

A flow that records the call (its ``recording_enabled`` switch) tells the
caller first, in the flow's language, and only then starts the recording,
before any phone rings. ``state["recording_notice_said"]`` keeps an agent
that takes over from saying it again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.db import session_scope
from hailhq.core.flow_runtime import FlowSnapshot, next_step
from hailhq.core.handover import HANDOVER_DEFAULT_MAX_SECONDS
from hailhq.core.inbound_calls import start_agent_step
from hailhq.voicebot import answer_check
from hailhq.voicebot.call_time import call_limit_seconds
from hailhq.voicebot.forward_ring import RingResult, run_forward_ring
from hailhq.voicebot.sip_legs import start_room_teardown
from hailhq.voicebot.spoken_lines import spoken_lines

logger = logging.getLogger("hailhq.voicebot")

# How long the time-limit line may take.
CAP_LINE_SECONDS = 10.0
# How long the walk waits for the caller's leg to count as answered before
# the first ring (the ring needs the call in progress).
ANSWER_WAIT_SECONDS = 10.0

Say = Callable[[str, str | None, float], Awaitable[None]]


async def _hang_up(
    ctx: Any,
    state: dict[str, Any],
    captured: dict[str, Any],
    call_id: UUID,
    *,
    end_reason: str,
    status: str | None = None,
) -> None:
    if captured.get("end_reason") is None:
        captured["end_reason"] = end_reason
        if status is not None:
            captured["status"] = status
    if state.get("ending"):
        return
    logger.info("call_id=%s call flow ends the call: %s", call_id, end_reason)
    # Published before the shutdown: the shutdown joins this teardown and
    # retries it when the hang-up is unconfirmed.
    start_room_teardown(ctx, state, call_id)
    ctx.shutdown(reason=end_reason)


async def flow_cap_hangup(
    ctx: Any,
    call_id: UUID,
    seconds: float,
    *,
    captured: dict[str, Any],
    state: dict[str, Any],
    language: str | None,
    say: Say,
) -> None:
    """The time limit while no agent is on the call: wait ``seconds``, say
    the time-limit line to the room, end the call ``soft_cap_reached``."""
    await asyncio.sleep(seconds)
    if state.get("ending"):
        return
    logger.info("call_id=%s call flow time limit reached", call_id)
    captured["end_reason"] = CallEndReason.SOFT_CAP_REACHED.value
    await say(spoken_lines(language).soft_cap, language, CAP_LINE_SECONDS)
    await _hang_up(
        ctx,
        state,
        captured,
        call_id,
        end_reason=CallEndReason.SOFT_CAP_REACHED.value,
    )


def arm_flow_cap(
    ctx: Any,
    call_id: UUID,
    seconds: float,
    *,
    captured: dict[str, Any],
    state: dict[str, Any],
    language: str | None,
    say: Say,
) -> None:
    """Replace the walk's time limit with one of ``seconds`` from now."""
    old = state.pop("flow_cap", None)
    if old is not None and not old.done():
        old.cancel()
    if seconds > 0:
        state["flow_cap"] = asyncio.ensure_future(
            flow_cap_hangup(
                ctx,
                call_id,
                seconds,
                captured=captured,
                state=state,
                language=language,
                say=say,
            )
        )


async def cancel_flow_cap(state: dict[str, Any]) -> None:
    task = state.pop("flow_cap", None)
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def stay_connected(
    ctx: Any,
    call_id: UUID,
    seconds: float,
    state: dict[str, Any],
    *,
    captured: dict[str, Any],
    language: str | None,
    say: Say,
    record: Callable[[], Awaitable[Any]] | None = None,
) -> None:
    """The caller and a person are already talking (the process that connected
    them died): no step runs and no agent speaks. Only the time limit, and the
    recording when ``record`` is given."""
    arm_flow_cap(
        ctx,
        call_id,
        seconds,
        captured=captured,
        state=state,
        language=language,
        say=say,
    )
    if record is not None:
        state["recording_task"] = asyncio.ensure_future(record())


async def _start_agent(
    call_id: UUID, agent_id: UUID, step_key: str
) -> dict[str, Any] | None:
    try:
        async with session_scope() as db:
            return await start_agent_step(db, call_id, agent_id, step_key)
    except Exception:
        logger.exception("call_id=%s could not start the agent step", call_id)
        return None


async def walk_until_agent(
    ctx: Any,
    metadata: dict[str, Any],
    state: dict[str, Any],
    *,
    captured: dict[str, Any],
    say: Say,
    answered: asyncio.Event | None = None,
    org_cfgs: dict | None = None,
    vad: Any = None,
    api: Any = None,
    ring: Callable[..., Awaitable[RingResult]] = run_forward_ring,
    start_agent: Callable[
        [UUID, UUID, str], Awaitable[dict[str, Any] | None]
    ] = _start_agent,
    record: Callable[[], Awaitable[Any]] | None = None,
) -> dict[str, Any] | None:
    """Run the call's flow from ``metadata["flow_step"]``.

    Returns the call metadata for an agent step (that agent's block merged
    in), or None when no agent runs: the call is connected to a phone, or
    it was ended. Sets ``state["flow_cap"]`` (the time limit with no
    agent); it is cancelled before an agent's metadata is returned.
    ``record`` starts the recording (``state["recording_task"]``) when
    the flow records the call.

    The caller hears ringback from the first ring step on. When an agent
    takes over it still plays: the agent path stops it at the agent's first
    word (``answer_check.stop_caller_ringback``), so the caller never waits
    in silence while the agent is set up."""
    walked: dict[str, Any] | None = None
    try:
        walked = await _walk(
            ctx,
            metadata,
            state,
            captured=captured,
            say=say,
            answered=answered,
            org_cfgs=org_cfgs,
            vad=vad,
            api=api,
            ring=ring,
            start_agent=start_agent,
            record=record,
        )
        return walked
    finally:
        if walked is None:
            await answer_check.stop_caller_ringback(state)


async def _walk(
    ctx: Any,
    metadata: dict[str, Any],
    state: dict[str, Any],
    *,
    captured: dict[str, Any],
    say: Say,
    answered: asyncio.Event | None,
    org_cfgs: dict | None,
    vad: Any,
    api: Any,
    ring: Callable[..., Awaitable[RingResult]],
    start_agent: Callable[[UUID, UUID], Awaitable[dict[str, Any] | None]],
    record: Callable[[], Awaitable[Any]] | None,
) -> dict[str, Any] | None:
    """The steps of :func:`walk_until_agent`."""
    call_id: UUID = metadata["call_id"]
    snap = FlowSnapshot.from_meta(metadata["flow"])
    language = snap.language
    first_key = metadata.get("flow_step")
    key = first_key
    arm_flow_cap(
        ctx,
        call_id,
        # Every call has a time limit: the call's own, else the default.
        call_limit_seconds(metadata),
        captured=captured,
        state=state,
        language=language,
        say=say,
    )
    first = snap.nodes.get(first_key) if first_key else None
    if (
        answered is not None
        and not answered.is_set()
        and first is not None
        and first.kind != "end"
    ):
        # LiveKit answers the caller's leg once the voicebot publishes audio.
        # A flow that only ends the call never answers it.
        async with answer_check.answer_track(ctx, call_id):
            try:
                await asyncio.wait_for(answered.wait(), ANSWER_WAIT_SECONDS)
            except TimeoutError:
                logger.warning("call_id=%s caller leg not answered yet", call_id)
    if snap.recording_enabled and record is not None and not state.get("ending"):
        # Told first, then recorded. A call taken over from another process
        # was told already.
        if not state.get("recording_notice_said"):
            await say(
                spoken_lines(language).recording_notice, language, CAP_LINE_SECONDS
            )
        state["recording_notice_said"] = True
        state["recording_task"] = asyncio.ensure_future(record())
    while True:
        if state.get("ending"):
            return None
        node = snap.nodes.get(key) if key else None
        if node is None or node.kind == "start":
            await _hang_up(
                ctx,
                state,
                captured,
                call_id,
                end_reason=CallEndReason.NO_AGENT.value,
                status="failed",
            )
            return None
        if node.kind == "end":
            await _hang_up(
                ctx,
                state,
                captured,
                call_id,
                end_reason=CallEndReason.NORMAL_HANGUP.value,
            )
            return None
        if node.kind == "agent":
            block = (metadata.get("agents") or {}).get(node.key)
            fresh = (
                await start_agent(call_id, node.agent_id, node.key)
                if block is not None and node.agent_id is not None
                else None
            )
            if fresh is None:
                await _hang_up(
                    ctx,
                    state,
                    captured,
                    call_id,
                    end_reason=CallEndReason.NO_AGENT.value,
                    status="failed",
                )
                return None
            await cancel_flow_cap(state)
            logger.info("call_id=%s call flow reached agent step %s", call_id, key)
            return {**metadata, **block, **fresh, "flow_step": node.key}
        # A forward ring (a handover ring has no parent but an agent). The
        # ring dials only once the call is in progress (approve_forward):
        # wait for the answer. The time limit and the caller's hang-up end
        # this wait.
        if answered is not None and not answered.is_set():
            logger.warning("call_id=%s ring waits for the caller's answer", call_id)
            async with answer_check.answer_track(ctx, call_id):
                await answered.wait()
            if state.get("ending"):
                return None
        # Before the ring's own checks: they take a moment, and may find
        # nobody to dial.
        await answer_check.start_caller_ringback(ctx, call_id, state)
        result = await ring(
            ctx,
            call_id,
            snap,
            node,
            state,
            caller_e164=metadata.get("from_e164"),
            caller_pbx=bool(metadata.get("pbx")),
            skip_forward=bool(metadata.get("skip_forward")),
            org_cfgs=org_cfgs,
            vad=vad,
            api=api,
            handover_seconds=int(
                metadata.get("handover_max_duration_seconds")
                or HANDOVER_DEFAULT_MAX_SECONDS
            ),
        )
        if state.get("ending"):
            return None
        if result.outcome == "answered":
            # The handover limit counts from the answer, capped by what the
            # balance pays for.
            limit = int(
                metadata.get("handover_max_duration_seconds")
                or HANDOVER_DEFAULT_MAX_SECONDS
            )
            if result.max_seconds:
                limit = min(limit, result.max_seconds)
            arm_flow_cap(
                ctx,
                call_id,
                limit,
                captured=captured,
                state=state,
                language=language,
                say=say,
            )
            return None
        nxt = next_step(snap, node.key, result.outcome)
        if nxt is None and not result.dialed:
            # Nobody could be rung and the flow has no ``failed`` arrow: the
            # caller goes where an unanswered ring goes, not to a hang-up.
            nxt = next_step(snap, node.key, "no_answer")
            if nxt is not None and nxt.kind == "end":
                # Only a hang-up: keep the ``no_answer`` status below, not
                # the ``completed`` an ``end`` step records.
                nxt = None
        if nxt is None:
            await _hang_up(
                ctx,
                state,
                captured,
                call_id,
                end_reason=CallEndReason.USER_UNAVAILABLE.value,
                status="no_answer",
            )
            return None
        key = nxt.key


__all__ = [
    "arm_flow_cap",
    "cancel_flow_cap",
    "flow_cap_hangup",
    "stay_connected",
    "walk_until_agent",
]
