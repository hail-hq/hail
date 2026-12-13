"""A call flow forward ring: every target of a ``ring`` step rings at once.

Each approved target (:func:`hailhq.core.forward_dial.approve_forward`) is
dialed into the caller's room as ``fwd-{call_id}-{n}``. The caller hears
ringback; each leg that picks up is held apart from everyone and runs the
step's answer check (:mod:`hailhq.voicebot.answer_check`). The first leg to
pass is joined with the caller; every other leg is removed. No STT, LLM or
TTS runs for the caller meanwhile.

While it rings, each target gets a text and an email with the caller's
number (the agent handover's notice routes, ``kind="forward"``). Each
target's outcome is a ``forward`` call event; a joined one also sends
``call.forwarded`` (:func:`hailhq.core.forwards.record_forward`).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from google.protobuf.duration_pb2 import Duration
from hailhq.core.call_flows import ANSWER_WAIT_SECONDS
from hailhq.core.call_legs import close_live_leg
from hailhq.core.call_limits import handover_call_backstop
from hailhq.core.db import session_scope
from hailhq.core.flow_runtime import FlowSnapshot, SnapNode
from hailhq.core.forward_dial import ForwardRoute, approve_forward
from hailhq.core.forwards import record_forward
from hailhq.voicebot import answer_check
from hailhq.voicebot.answer_check import HoldError, LegAudio
from hailhq.voicebot.handover_watch import contact_speaks
from hailhq.voicebot.sip_legs import (
    HANDOVER_SILENCE_SECONDS,
    remove_leg,
    sip_outcome,
    start_room_teardown,
)
from livekit import rtc
from livekit.api import CreateSIPParticipantRequest, Destination, SipCallError

logger = logging.getLogger("hailhq.voicebot")

# How long after a dial is cancelled the ring keeps watching for its leg to
# join, so a phone that picks up after the ring ended is hung up.
LATE_LEG_SECONDS = 70
# How long the ring's end waits for the text and email posts.
NOTICE_WAIT_SECONDS = 5.0
# The SIP answers with which a carrier refuses a leg that shows the caller's
# number (not the number the trunk owns): that target is dialed once more,
# showing the Hail number. Not 603 Decline: that is the person refusing the
# call, and their phone must not ring again.
CALLER_ID_REFUSED = frozenset({403})

Outcome = Literal["answered", "no_answer", "failed"]


def forward_identity(call_id: UUID, n: int) -> str:
    """Room identity of a forward ring's leg: one per dial on the call."""
    return f"fwd-{call_id}-{n}"


def is_forward_leg(identity: str, call_id: UUID) -> bool:
    return identity.startswith(f"fwd-{call_id}-")


@dataclass
class RingResult:
    outcome: Outcome
    identity: str | None = None
    route: ForwardRoute | None = None
    ring_ms: int = 0
    max_seconds: int | None = None


def forward_state(state: dict[str, Any]) -> dict[str, Any]:
    """The forward ring's part of the call's bridge state.

    ``open``: identities that may still ring or are in the room;
    ``bridged``: the joined leg; ``late``: watches for legs that may still
    join. Read by the disconnect handler and the shutdown."""
    fw = state.setdefault("forward", {})
    fw.setdefault("open", set())
    fw.setdefault("bridged", None)
    fw.setdefault("late", set())
    fw.setdefault("tasks", set())
    fw.setdefault("dials", 0)
    return fw


def forward_leg_open(state: dict[str, Any]) -> bool:
    return bool((state.get("forward") or {}).get("open"))


async def _drop(
    ctx: Any, call_id: UUID, state: dict[str, Any], identity: str, seconds: float
) -> None:
    """Hang up a leg; one that is not in the room yet is hung up when it
    joins, for up to ``seconds``. A leg that cannot be removed ends the
    call, so it never stays on it unchecked."""
    fw = forward_state(state)
    if identity in ctx.room.remote_participants:
        if not await remove_leg(ctx, identity, call_id):
            await _end_call(ctx, state, call_id)
        fw["open"].discard(identity)
        return
    if seconds <= 0:
        fw["open"].discard(identity)
        return

    async def _when_it_joins() -> None:
        joined = asyncio.Event()

        def _on_join(participant: rtc.RemoteParticipant) -> None:
            if participant.identity == identity:
                joined.set()

        ctx.room.on("participant_connected", _on_join)
        try:
            if identity not in ctx.room.remote_participants:
                await asyncio.wait_for(joined.wait(), seconds)
            # The ring's own hold has ended: hold this leg apart until it is
            # gone, so it never hears the call or is heard.
            async with answer_check.held_apart(ctx, call_id, identity):
                if not await remove_leg(ctx, identity, call_id):
                    await _end_call(ctx, state, call_id)
        except TimeoutError:
            pass
        finally:
            ctx.room.off("participant_connected", _on_join)
            fw["open"].discard(identity)

    task = asyncio.ensure_future(_when_it_joins())
    fw["late"].add(task)
    task.add_done_callback(fw["late"].discard)


async def _end_call(ctx: Any, state: dict[str, Any], call_id: UUID) -> None:
    """A leg could not be hung up: end the whole call."""
    if state.get("ending"):
        return
    # Published before the shutdown: the shutdown joins this teardown and
    # retries it when the hang-up is unconfirmed.
    start_room_teardown(ctx, state, call_id)
    ctx.shutdown(reason="forward_leg_stuck")


def _notice(
    api: Any,
    call_id: UUID,
    node: SnapNode,
    route: ForwardRoute,
    fw: dict[str, Any],
) -> None:
    """Text and email the target while it rings. Never blocks the dial."""
    body = {
        "tool_invocation_id": str(uuid.uuid4()),
        "call_id": str(call_id),
        "contact_id": route.contact_id,
        "reason": "",
        "flow_targets": list(node.targets),
        "kind": "forward",
    }

    async def _post(channel: str) -> None:
        try:
            await api.post(f"/internal/agent/handover-{channel}", body)
        except Exception:
            logger.warning("call_id=%s forward %s notice failed", call_id, channel)

    for channel in ("sms", "email"):
        task = asyncio.ensure_future(_post(channel))
        fw["tasks"].add(task)
        task.add_done_callback(fw["tasks"].discard)


async def _record(
    call_id: UUID, node: SnapNode, contact_id: str, outcome: str, sip, ring_ms: int
) -> None:
    try:
        async with session_scope() as db:
            await record_forward(
                db,
                call_id,
                node_key=node.key,
                contact_id=contact_id,
                outcome=outcome,
                sip_status=sip,
                ring_ms=ring_ms,
            )
    except Exception:
        logger.exception("call_id=%s forward outcome not recorded", call_id)


async def run_forward_ring(
    ctx: Any,
    call_id: UUID,
    snap: FlowSnapshot,
    node: SnapNode,
    state: dict[str, Any],
    *,
    caller_identity: str,
    caller_e164: str | None,
    skip_forward: bool,
    caller_pbx: bool = False,
    org_cfgs: dict | None = None,
    vad: Any = None,
    api: Any = None,
    approve: Callable[..., Any] | None = None,
    handover_seconds: int = 0,
) -> RingResult:
    """Ring every target of ``node`` at once; join the first that passes
    the answer check.

    ``answered``: a leg is joined with the caller (``identity``).
    ``no_answer``: a target was dialed but nobody picked up in time or
    passed the check. ``failed``: nothing could be dialed, or every dial
    was busy, refused or failed. Every leg but the joined one is hung up
    and its live leg row closed before this returns, also when it is
    cancelled (the caller hung up)."""
    fw = forward_state(state)
    live = state.setdefault("live_legs", {})
    try:
        async with session_scope() as db:
            routes = await (approve or approve_forward)(
                db,
                call_id,
                node,
                show_caller_number=snap.show_caller_number,
                skip_forward=skip_forward,
            )
    except Exception:
        logger.exception("call_id=%s forward approval failed", call_id)
        routes = []
    approved = {r.contact_id for r in routes}
    refused = [t for t in node.targets if t not in approved]
    for contact_id in refused:
        await _record(call_id, node, contact_id, "failed", None, 0)
    if not routes:
        logger.info("call_id=%s forward ring %s: nothing to dial", call_id, node.key)
        return RingResult("failed")

    audio = LegAudio(
        ctx, call_id, caller_identity, lambda i: is_forward_leg(i, call_id)
    )
    check = node.answer_check or "press_1"
    recording = snap.recording_enabled
    if check == "press_1":
        prompt, notice = answer_check.prompt_text(
            caller_e164, snap.language, recording=recording, pbx=caller_pbx
        )
        if notice is not None:
            audio.prepare(notice, snap.language)
        audio.prepare(prompt, snap.language)
    by_leg: dict[str, ForwardRoute] = {}
    for route in routes:
        fw["dials"] += 1
        identity = forward_identity(call_id, fw["dials"])
        by_leg[identity] = route
        # Before the dial: the leg can join before create_sip_participant
        # returns, and the leg tracker reads its row id at join.
        live[identity] = route.live_leg_id
        fw["open"].add(identity)
        # The recording leaves it out until it is joined.
        audio.expect(identity)
    hold_failed: set[str] = set()
    ended: set[str] = set()
    leg_tasks: dict[str, asyncio.Task] = {}

    def _hold_failed(identity: str) -> None:
        # A background re-hold was refused: that leg is never joined.
        hold_failed.add(identity)
        task = leg_tasks.get(identity)
        if task is not None and not task.done():
            task.cancel()

    audio.on_hold_failed = _hold_failed
    audio.watch()
    try:
        await audio.start_ringback()
    except BaseException:
        # A cancel during the ringback publish: close this LegAudio, so its
        # handlers and track permissions never outlive the ring.
        await audio.aclose()
        raise
    if api is not None:
        for route in routes:
            _notice(api, call_id, node, route, fw)

    started = time.monotonic()
    results: dict[str, tuple[str, int | None, int]] = {}

    ring_seconds = int(node.ring_seconds or 30)
    # The leg's native limit: the ring, the prompt and key window, then the handover
    # limit once connected (``handover_seconds``, 0 for none).
    native_limit = handover_call_backstop(
        handover_seconds, ring_seconds + ANSWER_WAIT_SECONDS
    )

    def _request(
        identity: str, route: ForwardRoute, seconds: int, *, show: bool
    ) -> CreateSIPParticipantRequest:
        headers = dict(route.headers or {})
        if show:
            headers.update(route.caller_headers or {})
        request = CreateSIPParticipantRequest(
            sip_trunk_id=route.trunk_id,
            sip_call_to=route.to_e164,
            sip_number=route.from_e164 if show else route.hail_number,
            room_name=ctx.room.name,
            participant_identity=identity,
            participant_name=route.name,
            headers=headers,
            wait_until_answered=True,
            ringing_timeout=Duration(seconds=seconds),
            play_dialtone=False,
            max_call_duration=(
                Duration(seconds=native_limit) if native_limit is not None else None
            ),
        )
        if route.country:
            # Upper case: LiveKit refuses a lower case country.
            request.destination.CopyFrom(Destination(country=route.country.upper()))
        return request

    async def _dial(identity: str, route: ForwardRoute) -> None:
        """Dial until answered. A leg that shows the caller's number and that
        the carrier refuses for it is dialed once more with the Hail number,
        for what is left of the ring (the same dial hold covers it)."""
        show = route.shows_caller and bool(route.hail_number)
        try:
            await ctx.api.sip.create_sip_participant(
                _request(identity, route, ring_seconds, show=show)
            )
            return
        except SipCallError as exc:
            if not show or exc.sip_status_code not in CALLER_ID_REFUSED:
                raise
            left = ring_seconds - int(time.monotonic() - started)
            if left < 1:
                raise
            logger.info(
                "call_id=%s carrier refused the caller's number (sip %s), "
                "redialing with the Hail number",
                call_id,
                exc.sip_status_code,
            )
        if identity in ctx.room.remote_participants:
            await remove_leg(ctx, identity, call_id)
        # The refused leg's disconnect took it out of the open legs; this
        # dial rings under the same identity.
        fw["open"].add(identity)
        await ctx.api.sip.create_sip_participant(
            _request(identity, route, left, show=False)
        )

    async def _leg(identity: str, route: ForwardRoute) -> tuple[str, int | None, int]:
        try:
            await _dial(identity, route)
        except SipCallError as exc:
            code = exc.sip_status_code
            logger.info("call_id=%s forward dial ended (sip %s)", call_id, code)
            # A final SIP answer: this leg never joins later.
            ended.add(identity)
            return sip_outcome(code), code, _ms()
        except TimeoutError:
            return "no_answer", None, _ms()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("call_id=%s forward dial failed", call_id)
            return "failed", None, _ms()
        ring_ms = _ms()
        if fw["bridged"] is not None or state.get("ending"):
            return "no_answer", None, ring_ms  # another leg won meanwhile
        try:
            await audio.hold_apart(identity)
            passed = await _check(identity)
        except HoldError:
            return "failed", None, ring_ms
        if (
            passed
            and identity not in hold_failed
            and identity in ctx.room.remote_participants
            and fw["bridged"] is None
            and not state.get("ending")
        ):
            # No await between the check and the set: one winner.
            fw["bridged"] = identity
            return "answered", None, ring_ms
        return "no_answer", None, ring_ms

    def _ms() -> int:
        return int((time.monotonic() - started) * 1000)

    async def _check(identity: str) -> bool:
        if check == "detect":
            verdict = await answer_check.detect(
                ctx.room,
                call_id,
                identity,
                org_cfgs=org_cfgs,
                language=snap.language,
            )
            if verdict == "machine":
                return False
            if verdict == "no_verdict" and vad is not None:
                # No verdict: connect, unless nobody speaks (a mailbox).
                return await contact_speaks(
                    ctx.room, identity, vad, HANDOVER_SILENCE_SECONDS
                )
            return True
        return await answer_check.press_1(
            ctx.room,
            audio,
            identity,
            caller_e164=caller_e164,
            language=snap.language,
            recording=recording,
            pbx=caller_pbx,
        )

    closed: set[str] = set()

    async def _close(identity: str) -> None:
        row_id = by_leg[identity].live_leg_id
        if row_id is not None and identity not in closed:
            closed.add(identity)
            await close_live_leg(row_id)

    def _result_of(task: asyncio.Task) -> tuple[str, int | None, int]:
        if task.cancelled():
            return "no_answer", None, _ms()
        if task.exception() is not None:
            logger.error(
                "call_id=%s forward leg failed",
                call_id,
                exc_info=task.exception(),
            )
            return "failed", None, _ms()
        return task.result()

    winner: str | None = None
    try:
        for identity, route in by_leg.items():
            leg_tasks[identity] = asyncio.ensure_future(_leg(identity, route))
        pending = set(leg_tasks.values())
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for identity, task in leg_tasks.items():
                if task in done and identity not in results:
                    results[identity] = _result_of(task)
                    if results[identity][0] != "answered":
                        await _drop(
                            ctx,
                            call_id,
                            state,
                            identity,
                            0 if identity in ended else LATE_LEG_SECONDS,
                        )
                        # This phone may ring for another call now.
                        await _close(identity)
            if fw["bridged"] is not None:
                winner = fw["bridged"]
                break
        if winner is not None:
            await audio.drop_prompt(winner)
            try:
                if check == "detect" and recording:
                    await answer_check.notice_to_leg(audio, winner, snap.language)
                await audio.stop_ringback()
                await audio.join(winner)
            except HoldError:
                logger.warning("call_id=%s forward leg could not be joined", call_id)
                fw["bridged"] = None
                results[winner] = ("failed", None, results[winner][2])
                await _drop(ctx, call_id, state, winner, LATE_LEG_SECONDS)
                winner = None
    finally:
        # The others: cancelled and hung up (also when the caller left).
        for identity, task in leg_tasks.items():
            if not task.done():
                task.cancel()
        if leg_tasks:
            await asyncio.gather(*leg_tasks.values(), return_exceptions=True)
        for identity in by_leg:
            if identity not in results:
                results[identity] = ("no_answer", None, _ms())
                await _drop(ctx, call_id, state, identity, LATE_LEG_SECONDS)
        await audio.aclose()
        for identity in by_leg:
            if identity != winner:
                await _close(identity)
        for identity, route in by_leg.items():
            outcome, sip, ring_ms = results[identity]
            await _record(call_id, node, route.contact_id, outcome, sip, ring_ms)
    if winner is not None:
        route = by_leg[winner]
        logger.info("call_id=%s forward ring %s answered", call_id, node.key)
        return RingResult(
            "answered", winner, route, results[winner][2], route.max_seconds
        )
    outcomes = {r[0] for r in results.values()}
    outcome: Outcome = "no_answer" if "no_answer" in outcomes else "failed"
    logger.info("call_id=%s forward ring %s: %s", call_id, node.key, outcome)
    return RingResult(outcome, ring_ms=_ms())


async def wait_notices(state: dict[str, Any]) -> None:
    """Give the ring's text and email posts up to ``NOTICE_WAIT_SECONDS``
    to finish, before the API client they run on closes."""
    tasks = set((state.get("forward") or {}).get("tasks", ()))
    if tasks:
        await asyncio.wait(tasks, timeout=NOTICE_WAIT_SECONDS)


async def finish_forward(state: dict[str, Any], call_id: UUID) -> None:
    """At job shutdown: stop the late-leg watches, give the notice posts a
    moment before the API client closes."""
    fw = state.get("forward") or {}
    for task in list(fw.get("late", ())):
        task.cancel()
    await wait_notices(state)


__all__ = [
    "RingResult",
    "finish_forward",
    "forward_identity",
    "forward_leg_open",
    "forward_state",
    "is_forward_leg",
    "run_forward_ring",
    "wait_notices",
]
