"""A call flow forward ring: every target of a ``ring`` step rings at once.

Each approved target (:func:`hailhq.core.forward_dial.approve_forward`) is
dialed as ``fwd-{call_id}-{n}`` into a room of its own
(:mod:`hailhq.voicebot.ring_room`). The caller hears ringback; each leg that
picks up runs the step's answer check (:mod:`hailhq.voicebot.answer_check`)
in its room. The first leg to pass is moved into the caller's room; every
other leg is hung up with its room. No STT, LLM or TTS runs for the caller
meanwhile. The ringback goes on when nobody takes the call: the walk
(:mod:`hailhq.voicebot.flow_walk`) or the next agent ends it.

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
from hailhq.core.sip_outcomes import sip_outcome
from hailhq.voicebot import answer_check
from hailhq.voicebot.answer_check import LegAudio
from hailhq.voicebot.handover_watch import contact_speaks
from hailhq.voicebot.ring_room import RingRoom
from hailhq.voicebot.sip_legs import HANDOVER_SILENCE_SECONDS, allowed_attributes
from livekit.api import CreateSIPParticipantRequest, Destination, SipCallError

logger = logging.getLogger("hailhq.voicebot")

# How long after a dial is cancelled the ring keeps watching its leg's room,
# so a phone that picks up after the ring ended is hung up.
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
    # False: Hail could not ring anyone (no confirmed phone, no balance...).
    dialed: bool = True


def forward_state(state: dict[str, Any]) -> dict[str, Any]:
    """The forward ring's part of the call's bridge state.

    ``open``: identities that may still ring or be checked; ``bridged``: the
    leg moved into the caller's room. Read by the disconnect handler and the
    shutdown. Ring rooms still open are in ``state["ring_rooms"]``."""
    fw = state.setdefault("forward", {})
    fw.setdefault("open", set())
    fw.setdefault("bridged", None)
    fw.setdefault("tasks", set())
    fw.setdefault("dials", 0)
    return fw


def forward_leg_open(state: dict[str, Any]) -> bool:
    return bool((state.get("forward") or {}).get("open"))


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
        return RingResult("failed", dialed=False)

    audio = LegAudio(ctx, call_id)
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
    rings: dict[str, RingRoom] = {}
    for route in routes:
        fw["dials"] += 1
        identity = forward_identity(call_id, fw["dials"])
        by_leg[identity] = route
        # Before the dial: the leg can join before create_sip_participant
        # returns, and the leg tracker reads its row id at join.
        live[identity] = route.live_leg_id
        fw["open"].add(identity)
        rings[identity] = RingRoom(
            ctx, call_id, identity, voice=audio, legs=state.get("legs"), state=state
        )
    ended: set[str] = set()
    try:
        await answer_check.start_caller_ringback(ctx, call_id, state)
    except BaseException:
        # A cancel during the ringback publish: nothing was dialed yet.
        await audio.aclose()
        for identity, ring in rings.items():
            await ring.close()
            fw["open"].discard(identity)
            # This phone may ring for another call now.
            row_id = by_leg[identity].live_leg_id
            if row_id is not None:
                await close_live_leg(row_id)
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
            room_name=rings[identity].name,
            participant_identity=identity,
            participant_name=route.name,
            participant_attributes=allowed_attributes(
                handover_seconds, route.max_seconds
            ),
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
        rings[identity].dialed = True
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
        await rings[identity].redial()
        if rings[identity].closed or state.get("ending"):
            # The call ended meanwhile: no second dial (counts as no answer).
            raise TimeoutError
        await ctx.api.sip.create_sip_participant(
            _request(identity, route, left, show=False)
        )

    async def _leg(identity: str, route: ForwardRoute) -> tuple[str, int | None, int]:
        ring = rings[identity]
        try:
            # Joined first: the prompt plays the moment the phone picks up.
            await ring.connect()
        except Exception as exc:
            logger.warning(
                "call_id=%s ring room refused (%s)", call_id, type(exc).__name__
            )
            ended.add(identity)
            return "failed", None, _ms()
        if ring.closed or state.get("ending"):
            # The call ended while the ring room was joined: never dialed.
            ended.add(identity)
            return "no_answer", None, _ms()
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
        passed = await _check(ring)
        if (
            passed
            and ring.joined()
            and fw["bridged"] is None
            and not state.get("ending")
        ):
            # No await between the check and the set: one winner.
            fw["bridged"] = identity
            return "answered", None, ring_ms
        return "no_answer", None, ring_ms

    def _ms() -> int:
        return int((time.monotonic() - started) * 1000)

    async def _check(ring: RingRoom) -> bool:
        if check == "detect":
            verdict = await answer_check.detect(
                ring.room,
                call_id,
                ring.identity,
                org_cfgs=org_cfgs,
                language=snap.language,
            )
            if verdict == "machine":
                return False
            if verdict == "no_verdict" and vad is not None:
                # No verdict: connect, unless nobody speaks (a mailbox).
                return await contact_speaks(
                    ring.room, ring.identity, vad, HANDOVER_SILENCE_SECONDS
                )
            return True
        return await answer_check.press_1(
            ring.room,
            ring,
            ring.identity,
            caller_e164=caller_e164,
            language=snap.language,
            recording=recording,
            pbx=caller_pbx,
            vad=vad,
        )

    closed: set[str] = set()

    async def _close(identity: str) -> None:
        row_id = by_leg[identity].live_leg_id
        if row_id is not None and identity not in closed:
            closed.add(identity)
            await close_live_leg(row_id)

    async def _hang_up(identity: str) -> None:
        """Hang up a leg that did not win, with its room; one that may still
        pick up is watched for ``LATE_LEG_SECONDS``."""
        await rings[identity].close(0 if identity in ended else LATE_LEG_SECONDS)
        fw["open"].discard(identity)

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
    leg_tasks: dict[str, asyncio.Task] = {}
    # Losers hung up in the background: a slow room delete never holds up
    # the leg that pressed 1.
    losers: list[asyncio.Task] = []

    async def _end_loser(identity: str) -> None:
        await _hang_up(identity)
        # This phone may ring for another call now.
        await _close(identity)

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
                        losers.append(asyncio.ensure_future(_end_loser(identity)))
            if fw["bridged"] is not None:
                winner = fw["bridged"]
                break
        if winner is not None:
            ring = rings[winner]
            if check == "detect" and recording:
                await answer_check.notice_to_leg(ring, winner, snap.language)
            await answer_check.stop_caller_ringback(state)
            # While it moves, its leaving the caller's room (a refused move
            # taken out again) is not the forwarded person hanging up.
            fw["moving"] = winner
            try:
                moved = not state.get("ending") and await ring.move()
                # Hung up while it moved in: the disconnect handler skipped
                # it, so the ring takes its failed path here.
                moved = moved and winner in ctx.room.remote_participants
            finally:
                fw.pop("moving", None)
            if not moved:
                # The caller left, or the leg could not be moved: it never
                # reaches the caller's room unchecked.
                logger.warning("call_id=%s forward leg could not be joined", call_id)
                fw["bridged"] = None
                results[winner] = ("failed", None, results[winner][2])
                winner = None
                if not state.get("ending"):
                    # Nobody joined the caller after all: ringing again until
                    # the next step talks to them.
                    await answer_check.start_caller_ringback(ctx, call_id, state)
    finally:
        # The others: cancelled and hung up (also when the caller left).
        for identity, task in leg_tasks.items():
            if not task.done():
                task.cancel()
        if leg_tasks:
            await asyncio.gather(*leg_tasks.values(), return_exceptions=True)
        if losers:
            await asyncio.gather(*losers, return_exceptions=True)
        for identity in by_leg:
            if identity not in results:
                results[identity] = ("no_answer", None, _ms())
        # All at once: one slow room delete never keeps the other phones
        # ringing.
        await asyncio.gather(
            *(_hang_up(identity) for identity in by_leg if identity != winner),
            return_exceptions=True,
        )
        if winner is not None:
            # Moved: the voicebot leaves the empty ring room.
            await rings[winner].close()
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
    """At job shutdown: give the notice posts a moment before the API client
    closes. The ring rooms are closed by the room teardown
    (``agent.drop_handover_leg``)."""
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
