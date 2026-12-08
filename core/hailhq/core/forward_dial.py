"""Which targets of a call flow forward ring Hail may dial now, and how.

The voicebot calls :func:`approve_forward` (in its own database session, as
it calls ``open_inbound_call``) before a forward ring dials. It runs the
gates the agent handover route (``/internal/agent/handover``) runs, once
per target: the dial-time checks of the call flow save on the target's
current phone, loop guard 2, the carrier route, the caller ID and the
balance hold (one dial per target). A target that fails one is left out and
logged as ``call.forward.blocked`` with a reason code.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from uuid import UUID

from hailhq.core.billing import CALL_META_BILLED, has_funds
from hailhq.core.call_allowance import dial_cap
from hailhq.core.call_flows import CALLER_NUMBER_CARRIERS
from hailhq.core.call_legs import (
    close_live_leg,
    extension_loops_back,
    open_live_leg,
    phone_on_live_forward,
)
from hailhq.core.carrier_routing import PBX, voice_route
from hailhq.core.db import independent_session_scope
from hailhq.core.flow_runtime import SnapNode
from hailhq.core.handover import (
    PBX_CALLER_ID,
    country_of,
    dial_check,
    handover_limit,
    pbx_extension,
    resolve_people,
)
from hailhq.core.internal_webhook import quotes_enabled
from hailhq.core.models import AuditLog, Call, PhoneNumber
from hailhq.core.schemas import CALLER_HIDDEN_META
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ForwardRoute:
    """One target the voicebot may dial now."""

    contact_id: str
    name: str
    to_e164: str
    # The number the ringing phone shows.
    from_e164: str
    trunk_id: str
    headers: dict[str, str] | None
    # The most seconds the balance pays for once this target answers; None
    # when no cap applies (self-host, or the price is unknown).
    max_seconds: int | None
    # The target's country (ISO 3166 alpha-2, upper case) for LiveKit's
    # ``destination``; None for an extension.
    country: str | None
    # The ``forward`` call leg written at dial time (loop guard 2).
    live_leg_id: UUID | None
    hail_number: str = ""
    # Shows the caller's number: on a carrier refusal the voicebot redials
    # once with ``hail_number`` and ``headers`` only.
    shows_caller: bool = False
    # The carrier's own setup for showing the caller's number, added to
    # ``headers`` on the first dial only.
    caller_headers: dict[str, str] | None = None


_E164 = re.compile(r"^\+[1-9][0-9]{6,14}$")


def caller_id(
    number: PhoneNumber, caller_e164: str | None, show: bool
) -> tuple[str, dict[str, str]]:
    """The number a forwarded leg shows, and the carrier setup that needs.

    The caller's number when the flow shows it, the Hail number's carrier is
    in ``CALLER_NUMBER_CARRIERS`` (a real test call showed it there) and the
    caller is a full international number; else the Hail number with no
    setup. Every listed carrier so far passes the caller's number on as the
    leg's ``From`` with no extra header."""
    if (
        show
        and number.provider in CALLER_NUMBER_CARRIERS
        and caller_e164
        and _E164.fullmatch(caller_e164)
    ):
        return caller_e164, {}
    return number.e164, {}


def hail_number_of(call: Call) -> str:
    """The Hail number on the call: inbound rang it, outbound dials from it."""
    return (call.to_e164 if call.direction == "inbound" else call.from_e164) or ""


async def _blocked(call: Call, contact_id: str, reason: str) -> None:
    """Audit a target the ring skips. Never raises."""
    logger.info("call_id=%s forward target skipped: %s", call.id, reason)
    try:
        async with independent_session_scope() as session:
            session.add(
                AuditLog(
                    organization_id=call.organization_id,
                    api_key_id=None,
                    action="call.forward.blocked",
                    resource_type="call",
                    resource_id=call.id,
                    payload={"contact_id": contact_id, "reason": reason},
                    actor_kind="system",
                )
            )
            await session.commit()
    except Exception:
        logger.warning("call_id=%s forward audit failed", call.id, exc_info=True)


async def approve_forward(
    db: AsyncSession,
    call_id: UUID,
    node: SnapNode,
    *,
    show_caller_number: bool,
    skip_forward: bool,
) -> list[ForwardRoute]:
    """The targets of ``node`` Hail may dial now, in saved order. Empty when
    nothing may be dialed: the ring then takes its ``failed`` edge.

    ``skip_forward`` is loop guard 1 (the caller is a Hail number whose own
    flow forwards). Each approved target holds one dial on the call's
    balance hold and has an open ``forward`` leg row (loop guard 2)."""
    if skip_forward or not node.targets:
        return []
    call = await db.get(Call, call_id)
    if call is None or call.status != "in_progress":
        return []
    org = call.organization_id
    billed = bool((call.metadata_ or {}).get(CALL_META_BILLED))
    if billed and not await has_funds(db, org, "call"):
        for wire in node.targets:
            await _blocked(call, wire, "insufficient_funds")
        return []
    number_id = (
        call.to_number_id if call.direction == "inbound" else call.from_number_id
    )
    number = await db.get(PhoneNumber, number_id) if number_id else None
    try:
        if number is None:
            raise ValueError("no Hail number on the call")
        trunk_id, headers = await voice_route(db, number)
    except Exception:  # an unset trunk, a deleted connection, a DB error
        logger.warning("forward route failed for call %s", call.id, exc_info=True)
        for wire in node.targets:
            await _blocked(call, wire, "carrier_route_failed")
        return []
    via_pbx = call.provider == PBX
    caller = call.from_e164 if call.direction == "inbound" else call.to_e164
    hidden = bool((call.metadata_ or {}).get(CALLER_HIDDEN_META))
    hail_number = hail_number_of(call)
    people = await resolve_people(db, org, list(node.targets))
    routes: list[ForwardRoute] = []
    try:
        for wire in node.targets:
            person = people.get(wire)
            if person is None:
                await _blocked(call, wire, "no_contact")
                continue
            # On a connected call the extension wins: the phone system dials it.
            extension = pbx_extension(person.extension) if via_pbx else None
            target = extension or person.phone_e164
            if not target:
                await _blocked(call, wire, "no_phone")
                continue
            if target == caller:
                # It would ring the phone already on the call.
                await _blocked(call, wire, "contact_is_on_call")
                continue
            refused = await dial_check(
                db, org, person, via_pbx=via_pbx, need_phone_check=True
            )
            if refused is not None:
                await _blocked(call, wire, refused)
                continue
            if target.startswith("+"):
                # Loop guard 2: a forward ring of another call rings it now.
                looped = await phone_on_live_forward(db, target)
            else:
                # An extension that forwards back to the Hail number shows the
                # first caller, so guard 1 misses that loop: the same caller
                # back on the same phone system. A hidden caller cannot be
                # compared: any live forward to it there counts (fail closed).
                known = caller if caller and PBX_CALLER_ID.fullmatch(caller) else None
                looped = bool(
                    number.sip_connection_id is not None
                    and await extension_loops_back(
                        db,
                        target,
                        sip_connection_id=number.sip_connection_id,
                        caller=known,
                    )
                )
            if looped:
                await _blocked(call, wire, "on_live_forward")
                continue
            if via_pbx:
                # A connected call shows the person on the line when the flow
                # says so; a withheld or unusable caller ID shows the Hail number
                # instead.
                shown = bool(
                    show_caller_number and caller and PBX_CALLER_ID.fullmatch(caller)
                )
                from_e164 = caller if shown and caller else hail_number
                shows_caller, caller_headers = from_e164 != hail_number, {}
            else:
                shown, caller_headers = caller_id(
                    number, None if hidden else caller, show_caller_number
                )
                shows_caller = shown != number.e164
                from_e164 = shown if shows_caller else hail_number
            max_seconds = None
            if billed and quotes_enabled():
                max_seconds = await dial_cap(
                    db, call, target, hail_number, limit=handover_limit(None)
                )
                if max_seconds == 0:
                    await _blocked(call, wire, "insufficient_funds")
                    continue
            country = country_of(target) if target.startswith("+") else None
            routes.append(
                ForwardRoute(
                    contact_id=wire,
                    name=person.name,
                    to_e164=target,
                    from_e164=from_e164,
                    trunk_id=trunk_id,
                    headers=headers or None,
                    max_seconds=max_seconds,
                    country=country.upper() if country else None,
                    live_leg_id=await open_live_leg(call.id, target),
                    hail_number=hail_number,
                    shows_caller=shows_caller,
                    caller_headers=caller_headers or None,
                )
            )
    except BaseException:
        # A gate raised (or the ring was cancelled) after some targets got
        # their live leg row: close them, so loop guard 2 does not keep
        # refusing those phones while this call goes on.
        for route in routes:
            if route.live_leg_id is not None:
                await close_live_leg(route.live_leg_id)
        raise
    return routes


__all__ = ["ForwardRoute", "approve_forward", "caller_id", "hail_number_of"]
