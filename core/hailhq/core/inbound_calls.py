"""Open a ``Call`` row for an inbound SIP call.

LiveKit answers the INVITE, creates the room and dispatches the voicebot with
the dispatch rule's static metadata (``{"direction": "inbound"}``). The
voicebot reads the SIP participant's attributes and calls
:func:`open_inbound_call`, which decides who answers:

* unknown or pool number: dropped, no row (same as inbound SMS);
* an ``unverified`` connected number with an ownership check in flight:
  :class:`CheckArrived` on the connection's trunk, else refused; either way
  a ``pbx_check`` event on the check call and no row for this leg. The
  number turns ``active`` only in :func:`finish_check`, when the code the
  check call sent arrives as key presses;
* a Twilio call without the shared secret (``HAIL_SIP_INBOUND_SECRET``) or
  with a wrong one, on any trunk: dropped, no row and no webhook (logged at
  WARNING), so a forged call never fills a customer's call log. Checked
  before the trunk: a real call on the shared trunk carries no secret
  either, so it cannot be told from a forged one (only a hint to move the
  number). A malformed secret, or no Twilio trunk of its own, turns the
  check off with an ERROR log: it never stops a service. A connected
  (``pbx``) number needs no header: LiveKit checks the digest login of its
  connection's own inbound trunk, the only trunk its calls are accepted on;
* known number on the wrong trunk, or without voice: ``Call`` failed with
  ``end_reason = carrier_route_failed`` (logged at WARNING);
* the number's call flow (:mod:`hailhq.core.flow_runtime`) decides who
  answers first: an ``agent`` step needs a live voice agent, a ``ring`` step
  needs none; an ``end`` step, no flow, or an agent step with no live agent:
  ``Call`` failed with ``end_reason = no_agent``;
* a room whose call is already open (the voicebot process that ran it died
  and LiveKit gave the room to another worker): that call goes on, with no
  second row, webhook, balance check or calls-at-once check
  (:func:`_resume`). A call that is over is refused;
* no credits or voice suspended: ``Call`` failed with ``insufficient_funds``
  (or ``user_rejected`` when the channel is suspended);
* the workspace already has its limit of live calls, or the caller already
  has ``CALLS_PER_CALLER`` of them (``hailhq.core.plans.call_limit_reached``):
  ``Call`` failed with ``too_many_calls`` (or ``too_many_calls_from_caller``);
* otherwise a ``ringing`` ``Call`` plus ``call.received``, and the metadata
  the rest of the voicebot entrypoint already understands, plus the flow
  snapshot (``flow``), its first step (``flow_step``), each agent step's
  block (``agents``) and loop guard 1 (``skip_forward``). A ring-first call
  has no agent yet: ``agent_id`` NULL, ``voice_config`` ``{}``.

Mirrors ``sms_ingest.ingest_inbound_sms`` for the resolution rules and
``api/routes/calls.create_call`` for the dispatch metadata shape.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from hailhq.core.billing import (
    CALL_META_BILLED,
    CALL_META_DOCUMENTS,
    CALL_META_PLAN_ONLY,
    get_balance_cents,
    has_funds,
)
from hailhq.core.call_allowance import (
    available_cents,
    cap_seconds,
    fees_from_plan,
    hold,
    hold_parts,
    hold_until,
    paid_minutes,
    plan_minutes_left,
    plan_split,
    shorter_limit,
)
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.call_limits import default_call_limit_seconds
from hailhq.core.carrier_routing import PBX, inbound_trunk
from hailhq.core.compliance_gate import check_channel_suspended
from hailhq.core.config import SELF_HOSTED_ORG_ID, SIP_SECRET_PATTERN, settings
from hailhq.core.db import org_lock, session_scope
from hailhq.core.disclosure import custom_line_metadata
from hailhq.core.flow_runtime import (
    FlowSnapshot,
    SnapNode,
    caller_forwards,
    first_step,
    handover_ring,
    snapshot_flow,
)
from hailhq.core.handover import handover_limit, handover_targets
from hailhq.core.internal_webhook import (
    fetch_organization_name,
    quote_call_price,
    quotes_enabled,
)
from hailhq.core.knowledge.access import agent_uses_knowledge, agents_use_knowledge
from hailhq.core.models import (
    Agent,
    Call,
    CallEvent,
    Organization,
    OrganizationCallSettings,
    PhoneNumber,
)
from hailhq.core.plans import call_limit_reached
from hailhq.core.recordings import recording_call_metadata
from hailhq.core.schemas import (
    CALLER_HIDDEN_META,
    CALLER_HIDDEN_OWN_NUMBER,
    TERMINAL_CALL_STATUSES,
    blank_to_none,
)
from hailhq.core.sip_connections import (
    CHECK_CODE_META,
    CHECK_EVENT_KIND,
    carrier_caller,
    check_call,
    check_code_matches,
    check_in_flight,
    connection_of,
    looks_like_phone_number,
    read_caller,
)
from hailhq.core.sms_ingest import active_dedicated_number
from hailhq.core.webhook_fanout import call_event_data, fanout_call_event
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = [
    "SIP_SECRET_ATTRIBUTE",
    "SIP_SECRET_HEADER",
    "Accepted",
    "CheckArrived",
    "Rejected",
    "SipAttributes",
    "finish_check",
    "open_inbound_call",
]

# Twilio sends HAIL_SIP_INBOUND_SECRET in this header (set in the Elastic SIP
# trunk's origination URI); the LiveKit Twilio trunk maps it to this
# participant attribute (headers_to_attributes in
# infra/livekit/inbound-trunks.json). Both set by scripts/ops/sip_trunks.py.
SIP_SECRET_HEADER = "X-Hail-Secret"
SIP_SECRET_ATTRIBUTE = "hail.sip_secret"
# Carriers whose calls must carry the secret. Telnyx has no documented way to
# add a fixed header to its inbound INVITEs; DIDWW uses digest auth.
SIP_SECRET_CARRIERS = frozenset({"twilio"})
# Once per process: the ERROR that the check is off, and the hint to move a
# number off the shared trunk (by number).
_secret_off_logged = False
_shared_hint_logged: set[str] = set()


@dataclass(frozen=True)
class SipAttributes:
    """What LiveKit exposes on the SIP participant at join."""

    dialed: str  # sip.trunkPhoneNumber: the org number
    caller: str  # sip.phoneNumber, raw; ``open_inbound_call`` normalizes it
    trunk_id: str  # sip.trunkID
    room_name: str
    provider_call_sid: str | None  # sip.callIDFull
    # The SIP_SECRET_ATTRIBUTE attribute. Never printed.
    sip_secret: str = field(default="", repr=False)
    # Set by Hail, not LiveKit: why ``caller`` was replaced with HIDDEN_CALLER.
    caller_hidden_reason: str | None = None


@dataclass(frozen=True)
class Accepted:
    """Answer the call. ``metadata`` has the dispatch shape ``parse_metadata``
    returns for outbound calls, plus ``direction`` and ``ai_disclosure_line``."""

    metadata: dict[str, Any]


@dataclass(frozen=True)
class Rejected:
    """Hang up without speaking. ``call_id`` is set when a failed row was
    written (known number, refused call)."""

    reason: str
    call_id: UUID | None = None


@dataclass(frozen=True)
class CheckArrived:
    """An ownership check call reached the connection's trunk. No Call row
    for this leg; the check call row (outbound) carries the result. The
    voicebot still has to receive the code before the number turns active."""

    number_id: UUID
    check_call_id: UUID


async def _refuse(
    db: AsyncSession,
    number: PhoneNumber,
    attrs: SipAttributes,
    agent: Agent | None,
    end_reason: CallEndReason,
) -> Rejected:
    now = datetime.now(timezone.utc)
    call = Call(
        organization_id=number.organization_id,
        to_number_id=number.id,
        agent_id=agent.id if agent else None,
        from_e164=attrs.caller,
        to_e164=attrs.dialed,
        direction="inbound",
        status="failed",
        end_reason=end_reason.value,
        provider=number.provider,
        provider_call_sid=attrs.provider_call_sid,
        livekit_room=attrs.room_name,
        voice_config={},
        started_at=now,
        ended_at=now,
        metadata_={CALL_META_BILLED: True, **_caller_meta(attrs)},
    )
    db.add(call)
    await db.flush()
    db.add(
        CallEvent(
            call_id=call.id,
            kind="state_change",
            payload={"from": "queued", "to": "failed", "reason": end_reason.value},
        )
    )
    await fanout_call_event(
        db,
        organization_id=number.organization_id,
        event_type="call.failed",
        event_id=call.id,
        data=call_event_data(call),
    )
    await db.commit()
    # Never the caller's number: the call row keeps it, the log does not.
    logger.info(
        "inbound call_id=%s to %s refused: %s",
        call.id,
        attrs.dialed,
        end_reason.value,
    )
    return Rejected(end_reason.value, call.id)


# What a PBX caller is recorded as when the phone system sends one of the
# workspace's own numbers instead of the real caller (3CX does by default).
HIDDEN_CALLER = "anonymous"


async def _caller_of(
    db: AsyncSession, number: PhoneNumber, raw: str
) -> tuple[str, str | None]:
    """The caller Hail records, and why it was hidden (None when kept). A PBX
    caller that is one of the workspace's active numbers is not the real
    caller: the phone system replaced it (3CX sends its trunk number by
    default). Recorded as hidden, so callers never share call history,
    contacts or a thread. Only active numbers count: a pending order or an
    unproven connected number may belong to someone else. A call the
    workspace places from one of its own numbers to its phone system is
    hidden too: it is not a customer."""
    caller = await _read_caller(db, number, raw)
    if number.provider != PBX or not (
        caller.startswith("+") and looks_like_phone_number(caller)
    ):
        return caller, None
    own = await db.scalar(
        select(PhoneNumber.id)
        .where(
            PhoneNumber.organization_id == number.organization_id,
            PhoneNumber.e164 == caller,
            PhoneNumber.released_at.is_(None),
            PhoneNumber.provisioning_state == "active",
        )
        .limit(1)
    )
    if own is None:
        return caller, None
    logger.info(
        "pbx call to number %s: caller is the workspace's own number; recorded as hidden",
        number.id,
    )
    return HIDDEN_CALLER, CALLER_HIDDEN_OWN_NUMBER


def _caller_meta(attrs: SipAttributes) -> dict[str, str]:
    """The Call.metadata entry that says why the caller was hidden, if it was."""
    if attrs.caller_hidden_reason is None:
        return {}
    return {CALLER_HIDDEN_META: attrs.caller_hidden_reason}


async def _read_caller(db: AsyncSession, number: PhoneNumber, raw: str) -> str:
    """A phone system writes local callers in its country's national form and
    callers from abroad with that country's international prefix. Hail reads
    a PBX caller with the connection's ``default_region`` first when it is set
    (it names the phone system's country), else with the country of the
    number called; when that gives no valid number, with the countries of the
    connection's other numbers. A carrier caller only gets a leading ``+``."""
    if number.provider == PBX:
        try:
            conn = await connection_of(db, number)
        except ValueError:
            # The trunk check refuses this call. An extension stays as given.
            raw = raw.strip()
            if raw.isascii() and raw.isdigit() and len(raw) <= 6:
                return raw
            return carrier_caller(raw)
        tried = [conn.default_region, number.country_code]
        first = read_caller(raw, tried)
        if first.startswith("+") or not looks_like_phone_number(raw):
            # Read, or an extension, "anonymous" or empty: no country changes it.
            return first
        # Not read yet (a phone system in another country than the number):
        # the countries of the connection's other numbers, the country with
        # the most numbers first, then the one added first.
        others = (
            await db.scalars(
                select(PhoneNumber.country_code)
                .where(
                    PhoneNumber.sip_connection_id == conn.id,
                    PhoneNumber.id != number.id,
                    PhoneNumber.provisioning_state.not_in(("released", "failed")),
                    PhoneNumber.country_code.not_in([c for c in tried if c]),
                )
                .group_by(PhoneNumber.country_code)
                .order_by(
                    func.count().desc(),
                    func.min(PhoneNumber.created_at),
                    PhoneNumber.country_code,
                )
            )
        ).all()
        return read_caller(raw, list(others))
    return carrier_caller(raw)


async def open_inbound_call(
    db: AsyncSession, attrs: SipAttributes
) -> Accepted | Rejected | CheckArrived:
    """Decide who answers and write the ``Call`` row. Commits."""
    number = await active_dedicated_number(db, attrs.dialed)
    if number is None:
        return await _check_arrival(db, attrs)
    if number.organization_id is None:
        logger.info("inbound call to unknown/pool number %s dropped", attrs.dialed)
        return Rejected("unknown_number")
    if not _secret_ok(number.provider, attrs):
        # Maybe forged, on any trunk: no Call row, no event, no webhook. A
        # failed row would let a forger write calls (any caller ID) into a
        # customer's log. Only after a valid secret does the trunk check
        # below keep a visible failed row for real misrouting.
        return Rejected("bad_secret")
    caller, hidden = await _caller_of(db, number, attrs.caller)
    attrs = replace(attrs, caller=caller, caller_hidden_reason=hidden)
    # The INVITE must arrive on the LiveKit inbound trunk configured for the
    # number's carrier: its own trunk when its key is set, else the shared
    # one. While the shared trunk exists it is accepted too, so numbers can
    # move to their carrier's trunk with no refused call (LiveKit lists a
    # number on one trunk only). Each trunk keeps a placeholder entry,
    # because a trunk with no numbers matches every dialed number.
    try:
        expected_trunk = await inbound_trunk(db, number)
    except ValueError:
        expected_trunk = None
    shared = settings.livekit_sip_inbound_trunk_id
    if number.provider == PBX:
        # A connected number: only its connection's own trunk, whose digest
        # login authenticates the customer's phone system. Never the shared
        # or a carrier trunk.
        accepted = {expected_trunk} - {None, ""}
    else:
        # The shared trunk counts only for a carrier Hail can route.
        accepted = {expected_trunk, shared} - {None, ""} if expected_trunk else set()
    if (
        number.provider != PBX
        and shared
        and attrs.trunk_id == shared
        and expected_trunk not in (None, shared)
    ):
        # Expected only for a number not moved yet. After the move, a call
        # here means the shared trunk matched a moved number: check that it
        # still lists its placeholder (sip_trunks.py status).
        logger.info(
            "inbound call to %s answered on the shared trunk; its carrier "
            "%s has its own trunk",
            attrs.dialed,
            number.provider,
        )
    if (
        not attrs.trunk_id
        or attrs.trunk_id not in accepted
        or "voice" not in number.capabilities
    ):
        # A real number of a real customer: keep a failed Call (and its event
        # and webhook) so the customer sees the missed call.
        logger.warning(
            "inbound call to %s refused: trunk=%s expected=%s carrier=%s "
            "capabilities=%s",
            attrs.dialed,
            attrs.trunk_id,
            expected_trunk,
            number.provider,
            number.capabilities,
        )
        return await _refuse(
            db, number, attrs, None, CallEndReason.CARRIER_ROUTE_FAILED
        )

    # The caller is already connected and hearing silence: look the name up
    # while the checks and the Call row are written, as POST /calls does.
    org_id = number.organization_id
    org_name = asyncio.create_task(_organization_name(org_id))
    try:
        opened = await _opened_before(db, number, org_id, attrs)
        if opened is not None:
            return await _resume(db, number, org_id, opened, org_name)
        return await _answer_or_refuse(db, number, org_id, attrs, org_name)
    finally:
        org_name.cancel()  # no-op once it has finished (refusals never await it)


async def _check_event(db: AsyncSession, check_call_id: UUID, outcome: str) -> None:
    db.add(
        CallEvent(
            call_id=check_call_id, kind=CHECK_EVENT_KIND, payload={"outcome": outcome}
        )
    )
    await db.commit()


async def _check_arrival(
    db: AsyncSession, attrs: SipAttributes
) -> CheckArrived | Rejected:
    """An INVITE for a number with no ``active`` row: Hail's own ownership
    check call, or nothing. Arrival alone never activates the number: the
    customer's own trunk can send an INVITE for any number."""
    number = (
        await db.execute(
            select(PhoneNumber).where(
                PhoneNumber.e164 == attrs.dialed,
                PhoneNumber.provider == PBX,
                PhoneNumber.provisioning_state == "unverified",
            )
        )
    ).scalar_one_or_none()
    check = (
        await check_in_flight(db, number.id, datetime.now(timezone.utc))
        if number is not None
        else None
    )
    if number is None or check is None:
        logger.info("inbound call to unknown/pool number %s dropped", attrs.dialed)
        return Rejected("unknown_number")
    try:
        expected_trunk = await inbound_trunk(db, number)
    except ValueError:
        expected_trunk = None
    if attrs.trunk_id and attrs.trunk_id == expected_trunk:
        await _check_event(db, check.id, "arrived")
        logger.info(
            "ownership check call %s arrived for number %s", check.id, number.id
        )
        return CheckArrived(number.id, check.id)
    await _check_event(db, check.id, "not_authenticated")
    logger.warning(
        "ownership check call %s for number %s arrived on trunk=%s expected=%s",
        check.id,
        number.id,
        attrs.trunk_id,
        expected_trunk,
    )
    return Rejected("pbx_check_wrong_trunk")


async def finish_check(
    db: AsyncSession, arrived: CheckArrived, digits: str, *, now: datetime | None = None
) -> bool:
    """Count the key presses the check leg received. The right code turns
    the number ``active``; anything else records ``code_not_received``.

    Only for a real check call of this number (``check_call``), under the
    org lock (the stale cleanup takes it too), and only once per check call: a second INVITE during the same check is not a second guess,
    and a number removed meanwhile never turns active. Commits; returns
    whether the code matched. Never logs the digits."""
    now = now or datetime.now(timezone.utc)
    number = await db.get(PhoneNumber, arrived.number_id)
    if number is None or number.organization_id is None:
        await db.commit()  # nothing written; ends the read transaction
        return False
    await org_lock(db, number.organization_id)
    await db.refresh(number)
    check = await check_call(db, arrived.check_call_id, number.id)
    meta = (check.metadata_ or {}) if check is not None else {}
    counted = (
        await db.scalar(
            select(CallEvent.id)
            .where(
                CallEvent.call_id == arrived.check_call_id,
                CallEvent.kind == CHECK_EVENT_KIND,
                CallEvent.payload["outcome"].astext.in_(
                    ("passed", "code_not_received")
                ),
            )
            .limit(1)
        )
        if check is not None
        else None
    )
    if (
        check is None
        or counted is not None
        or number.provider != PBX
        or number.provisioning_state != "unverified"
    ):
        logger.warning(
            "ownership check call %s for number %s not counted (state=%s)",
            arrived.check_call_id,
            number.id,
            number.provisioning_state,
        )
        await db.commit()  # nothing written; ends the transaction and the lock
        return False
    passed = check_code_matches(digits, meta.get(CHECK_CODE_META))
    if passed:
        number.provisioning_state = "active"
        number.acquired_at = now
    await _check_event(db, check.id, "passed" if passed else "code_not_received")
    logger.info(
        "ownership check call %s for number %s: %s",
        check.id,
        number.id,
        "passed" if passed else "code_not_received",
    )
    return passed


def _secret_ok(carrier: str | None, attrs: SipAttributes) -> bool:
    """True unless the carrier must send the shared secret and did not.

    Anyone can send an INVITE to the LiveKit SIP host. LiveKit Cloud checks a
    trunk's allowed addresses only once that check is enabled for the
    project, and Twilio cannot answer a digest challenge, so Twilio sends a
    fixed header instead (docs/operations/inbound-trunk-lockdown.md). Logs
    never hold the secret.
    """
    if carrier not in SIP_SECRET_CARRIERS:
        return True
    sent = attrs.sip_secret
    # Logged with the setting empty too: the rollout's test call checks that
    # the header arrives before Hail starts to refuse calls without it.
    logger.info(
        "inbound %s call to %s: %s header %s",
        carrier,
        attrs.dialed,
        SIP_SECRET_HEADER,
        "present" if sent else "missing",
    )
    secret = _active_secret()
    if not secret:
        return True
    # Bytes: compare_digest raises TypeError on a non-ASCII str.
    if sent and hmac.compare_digest(sent.encode(), secret.encode()):
        return True
    logger.warning(
        "inbound call to %s refused: %s header %s (carrier=%s)",
        attrs.dialed,
        SIP_SECRET_HEADER,
        "wrong" if sent else "missing",
        carrier,
    )
    shared = settings.livekit_sip_inbound_trunk_id
    if shared and attrs.trunk_id == shared and attrs.dialed not in _shared_hint_logged:
        # Only the Twilio trunk maps the header: every call here is refused.
        _shared_hint_logged.add(attrs.dialed)
        logger.info(
            "inbound call to %s: Twilio number still on the shared trunk; move "
            "it (scripts/ops/sip_trunks.py move --carrier twilio)",
            attrs.dialed,
        )
    return False


def _active_secret() -> str:
    """HAIL_SIP_INBOUND_SECRET, or "" (check off) when it cannot work: a
    value unfit for a SIP URI, or no Twilio trunk of its own (only that
    trunk maps the header, so every Twilio call would be refused). Logs an
    ERROR once per process instead of stopping a service. Never logs the
    value."""
    global _secret_off_logged
    secret = settings.hail_sip_inbound_secret
    if not secret:
        return ""
    why = ""
    if not SIP_SECRET_PATTERN.fullmatch(secret):
        why = "is not 20 or more letters, digits, - or _"
    else:
        twilio_trunk = settings.livekit_twilio_sip_inbound_trunk_id
        if not twilio_trunk or twilio_trunk == settings.livekit_sip_inbound_trunk_id:
            why = "is set but no Twilio inbound trunk"
    if not why:
        return secret
    if not _secret_off_logged:
        _secret_off_logged = True
        logger.error("HAIL_SIP_INBOUND_SECRET %s: secret check off", why)
    return ""


async def _organization_name(org_id: UUID) -> str | None:
    """The org's display name from the mirrored ``organizations`` table, in
    its own session so it runs beside the answer checks. Each inbound call is
    a fresh voicebot process, so the hail.so lookup's cache never helps here;
    it is only the fallback for a missing table (self-host) or a blank name."""
    try:
        async with session_scope() as session:
            name = await session.scalar(
                select(Organization.name).where(Organization.id == org_id)
            )
    except Exception:  # a DB connect error is an OSError, not a SQLAlchemyError
        logger.warning("organizations lookup failed for %s", org_id, exc_info=True)
        name = None
    if name and name.strip():
        return name.strip()
    return await fetch_organization_name(str(org_id))


async def _can_hand_over(db: AsyncSession, number: PhoneNumber) -> bool:
    """False for a connected number whose phone system only answers: with no
    outbound trunk, every handover leg would fail, so none is offered."""
    if number.provider != PBX:
        return True
    try:
        conn = await connection_of(db, number)
    except ValueError:
        return False
    return conn.livekit_outbound_trunk_id is not None


async def _plan_cap(
    db: AsyncSession,
    number: PhoneNumber,
    org_id: UUID,
    attrs: SipAttributes,
    max_duration: int,
    documents: bool,
) -> tuple[int, tuple[Decimal, datetime, Decimal, Decimal, Decimal]] | None:
    """The time limit of a call that only the plan pays for (the balance is
    0 or below), and the hold that sets its minutes aside (cents, until,
    the price per minute and per call, plan minutes), as POST /calls does.
    ``documents``: priced as a call answered from documents. Takes the org
    lock, held until the call row is committed. None when the price is
    unknown or the plan and the balance do not pay for one minute."""
    quote = await quote_call_price(
        str(org_id),
        [
            {
                "direction": "inbound",
                "carrier": number.provider,
                "number_e164": attrs.dialed,
                "caller_e164": attrs.caller or "",
            }
        ],
        documents=documents,
    )
    if quote is None:
        logger.warning("inbound call price unknown for org %s; no credits", org_id)
        return None
    per_minute, per_call = quote.cents_per_minute, quote.cents_per_call
    await org_lock(db, org_id)
    now = datetime.now(timezone.utc)
    plan_left = (
        await plan_minutes_left(db, org_id, now=now)
        if quote.plan_minutes_per_minute > 0 or quote.plan_minutes_per_call > 0
        else Decimal(0)
    )
    # The per-call fee first: from the plan when its minutes cover it.
    fee_paid, plan_left, fee_plan = fees_from_plan(
        plan_left, [(per_call, quote.plan_minutes_per_call)]
    )
    fee = per_call - fee_paid
    minutes, on_plan = plan_split(
        await available_cents(db, org_id, now=now), plan_left, quote, fee
    )
    if minutes < 1:
        return None
    seconds = shorter_limit(max_duration, cap_seconds(minutes))
    cents, plan = hold_parts(quote, fee, paid_minutes(seconds), on_plan)
    until = hold_until(now, seconds)
    return seconds, (cents, until, per_minute, per_call, plan + fee_plan)


async def _live_agent(db: AsyncSession, org_id: UUID, node: SnapNode) -> Agent | None:
    """The agent of an ``agent`` step when it can answer a call now."""
    agent = await db.get(Agent, node.agent_id) if node.agent_id else None
    if (
        agent is None
        or agent.organization_id != org_id
        or agent.status != "live"
        or not agent.voice_enabled
    ):
        return None
    return agent


def _ring_meta(ring: SnapNode) -> dict[str, Any]:
    return {
        "key": ring.key,
        "ring_seconds": ring.ring_seconds,
        "answer_check": ring.answer_check,
        "targets": list(ring.targets),
    }


def _agent_metadata(
    agent: Agent,
    workspace: OrganizationCallSettings | None,
    org_name: str | None,
    targets: list[dict],
    ring: SnapNode | None = None,
) -> dict[str, Any]:
    """The dispatch metadata of one agent: what the voicebot needs to run
    it. An agent step with a handover ring also carries ``handover_ring``
    (its targets replace the agent's own handover contacts)."""
    block: dict[str, Any] = {
        "agent_id": str(agent.id),
        "voice_config": dict(agent.voice_config),
        "system_prompt": agent.system_prompt,
        "llm": None,
        "first_message": blank_to_none(agent.first_message),
        "ai_disclosure": agent.ai_disclosure,
        **custom_line_metadata(agent, workspace),
        "tools": agent.tools,
        "handover_targets": targets,
        "handover_max_duration_seconds": handover_limit(agent),
        "org_name": org_name,
    }
    if ring is not None:
        block["handover_ring"] = _ring_meta(ring)
    return block


# The keys of an agent block that come from the call's snapshot, not from a
# fresh read of the agent: the walk keeps them from the job metadata.
_SNAPSHOT_KEYS = ("handover_targets", "handover_ring", "org_name")


# In the call's metadata: the flow step whose agent runs the call, when the
# flow did not start with it. One agent can be in two steps.
CALL_META_FLOW_STEP = "flow_step"


async def start_agent_step(
    db: AsyncSession, call_id: UUID, agent_id: UUID, step_key: str | None = None
) -> dict[str, Any] | None:
    """A call flow walk reached an agent step that is not the first step
    (``ring -> agent``): the agent takes over the call.

    Re-reads the agent (live, voice on, the call's workspace) and sets the
    call's agent, voice settings, prompt and time limit. The limit is the
    agent's, else the workspace's, else the default, counted from the
    call's start; a call the plan alone pays for keeps the shorter limit
    its hold was sized for. Recording turns on when this agent records and
    the call does not yet. ``step_key`` is stored for a process that takes
    the call over (:func:`_resume`). Returns the agent's fresh metadata keys with
    ``max_duration_seconds`` set to the seconds left (at least 1), or None
    when the agent cannot answer (the call ends ``no_agent``). Commits."""
    call = await db.get(Call, call_id, with_for_update=True)
    if call is None or call.status in TERMINAL_CALL_STATUSES:
        return None
    org_id = call.organization_id
    agent = await db.get(Agent, agent_id)
    if (
        agent is None
        or agent.organization_id != org_id
        or agent.status != "live"
        or not agent.voice_enabled
    ):
        return None
    workspace = await db.get(OrganizationCallSettings, org_id)
    limit = (
        agent.max_duration_seconds
        or (workspace.max_duration_seconds if workspace else None)
        or default_call_limit_seconds()
    )
    if (call.metadata_ or {}).get(CALL_META_PLAN_ONLY) and call.max_duration_seconds:
        # Only the plan pays: the call start held plan minutes for the limit
        # set then, and the agent may not run past what they pay for. A
        # balance-paid call's hold row (a forward dial's) does not count.
        limit = min(limit, call.max_duration_seconds)
    now = datetime.now(timezone.utc)
    since = call.answered_at or call.started_at or now
    left = max(1, int(limit - (now - since).total_seconds()))
    call.agent_id = agent.id
    call.voice_config = dict(agent.voice_config)
    call.initial_prompt = agent.system_prompt
    call.max_duration_seconds = limit
    meta = dict(call.metadata_ or {})
    if await agent_uses_knowledge(db, org_id, agent.id):
        # From now on an agent on the call answers from documents. Never
        # cleared: any such agent on the call prices it (CALL_META_DOCUMENTS).
        meta[CALL_META_DOCUMENTS] = True
        call.metadata_ = meta
    if meta.get("recording_status") == "disabled":
        # The agent's own choice; None follows the workspace, as at call
        # start.
        turned_on = recording_call_metadata(
            workspace,
            override=agent.recording_enabled,
            self_hosted=org_id == SELF_HOSTED_ORG_ID,
        )
        if turned_on["recording_enabled"]:
            meta.update(turned_on)
    if step_key is not None:
        meta[CALL_META_FLOW_STEP] = step_key
    call.metadata_ = meta
    await db.commit()
    block = _agent_metadata(agent, workspace, None, [])
    for key in _SNAPSHOT_KEYS:
        block.pop(key, None)
    block["max_duration_seconds"] = left
    return block


async def _agent_blocks(
    db: AsyncSession,
    number: PhoneNumber,
    org_id: UUID,
    snap: FlowSnapshot,
    workspace: OrganizationCallSettings | None,
    org_name: str | None,
    caller: str,
) -> dict[str, dict[str, Any]]:
    """Each agent step's metadata block, by step key. A step whose agent
    cannot answer now is left out: the walk ends that call ``no_agent``."""
    can_hand_over = await _can_hand_over(db, number)
    blocks: dict[str, dict[str, Any]] = {}
    for node in snap.nodes.values():
        if node.kind != "agent":
            continue
        agent = await _live_agent(db, org_id, node)
        if agent is None:
            continue
        ring = handover_ring(snap, node.key)
        targets = (
            await handover_targets(
                db,
                agent.id,
                caller,
                via_pbx=number.provider == PBX,
                flow_targets=list(ring.targets) if ring else None,
            )
            if can_hand_over
            else []
        )
        blocks[node.key] = _agent_metadata(agent, workspace, org_name, targets, ring)
    return blocks


async def _opened_before(
    db: AsyncSession, number: PhoneNumber, org_id: UUID, attrs: SipAttributes
) -> Call | None:
    """The call already open for this caller's SIP leg in this room. The
    carrier's call id is unique, so this is one index lookup; a leg without
    one is found by its room alone (one room per inbound call)."""
    return await db.scalar(
        select(Call).where(
            (
                Call.provider_call_sid == attrs.provider_call_sid
                if attrs.provider_call_sid
                else Call.provider_call_sid.is_(None)
            ),
            Call.livekit_room == attrs.room_name,
            Call.organization_id == org_id,
            Call.to_number_id == number.id,
            Call.direction == "inbound",
        )
    )


async def _resume(
    db: AsyncSession,
    number: PhoneNumber,
    org_id: UUID,
    call: Call,
    org_name: asyncio.Task[str | None],
) -> Accepted | Rejected:
    """Take over a live call. Its agent goes on with the voice and prompt the
    call started with, even when the agent was paused or edited since; the
    flow is read again. A call no agent had reached yet starts its flow
    again, also when that flow now starts with an agent or is gone: a person
    may be on the line with the caller, so only the voicebot, which sees the
    room, can end it. ``max_duration_seconds`` is the call's whole limit: the voicebot
    takes off the time used (:mod:`hailhq.core.call_resume`)."""
    if call.status in TERMINAL_CALL_STATUSES:
        return Rejected("call_over", call.id)
    snap = await snapshot_flow(db, number)
    if snap is not None and not (call.metadata_ or {}).get("recording_enabled"):
        # The flow's recording switch turned on since: this call is not
        # recorded, so nobody is told that it is.
        snap = replace(snap, recording_enabled=False)
    workspace = await db.get(OrganizationCallSettings, org_id)
    name = await org_name
    agent = await db.get(Agent, call.agent_id) if call.agent_id else None
    step: SnapNode | None
    agents: dict[str, dict[str, Any]] = {}
    if agent is not None:
        nodes = snap.nodes.values() if snap is not None else ()
        steps = [n for n in nodes if n.kind == "agent" and n.agent_id == agent.id]
        reached = (call.metadata_ or {}).get(CALL_META_FLOW_STEP)
        # None stored: the flow started with this agent. The steps are in key
        # order, so the first one listed need not be where the flow starts.
        start = first_step(snap) if snap is not None else None
        step = (
            next((n for n in steps if n.key == reached), None)
            or next((n for n in steps if n == start), None)
            # The flow can have changed since: then any step of this agent.
            or next(iter(steps), None)
        )
        ring = handover_ring(snap, step.key) if snap and step else None
        targets = (
            await handover_targets(
                db,
                agent.id,
                call.from_e164,
                via_pbx=number.provider == PBX,
                flow_targets=list(ring.targets) if ring else None,
            )
            if await _can_hand_over(db, number)
            else []
        )
        first = {
            **_agent_metadata(agent, workspace, name, targets, ring),
            "voice_config": dict(call.voice_config),
            "system_prompt": call.initial_prompt,
        }
    else:
        if snap is None:
            # No flow any more: one with no steps ends the call (no_agent).
            snap = FlowSnapshot(0, "en", False, False, {}, {})
        step = first_step(snap)
        agents = await _agent_blocks(
            db, number, org_id, snap, workspace, name, call.from_e164
        )
        first = _no_agent_metadata(workspace, name)
    logger.warning("call_id=%s taken over by another worker", call.id)
    return Accepted(
        {
            **await _call_metadata(db, number, call, snap, step),
            **first,
            "agents": agents,
            "resumed": True,
        }
    )


def _no_agent_metadata(
    workspace: OrganizationCallSettings | None, org_name: str | None
) -> dict[str, Any]:
    """The agent keys of a call no agent has reached yet: the voicebot's walk
    merges an agent step's block in when it reaches one."""
    return {
        "agent_id": None,
        "voice_config": {},
        "system_prompt": None,
        "llm": None,
        "first_message": None,
        "ai_disclosure": False,
        **custom_line_metadata(workspace),
        "tools": [],
        "handover_targets": [],
        "handover_max_duration_seconds": handover_limit(None),
        "org_name": org_name,
    }


async def _call_metadata(
    db: AsyncSession,
    number: PhoneNumber,
    call: Call,
    snap: FlowSnapshot | None,
    step: SnapNode | None,
) -> dict[str, Any]:
    """The dispatch metadata of the call itself, without its agent's."""
    return {
        "call_id": call.id,
        "direction": "inbound",
        "organization_id": str(call.organization_id),
        "from_e164": call.from_e164,
        "to_e164": call.to_e164,
        # A connected phone system call: an extension caller is a
        # colleague, said as its digits.
        "pbx": number.provider == PBX,
        "max_duration_seconds": call.max_duration_seconds,
        "flow": snap.to_meta() if snap is not None else None,
        "flow_step": step.key if step is not None else None,
        "skip_forward": await caller_forwards(db, call.from_e164),
    }


async def _answer_or_refuse(
    db: AsyncSession,
    number: PhoneNumber,
    org_id: UUID,
    attrs: SipAttributes,
    org_name: asyncio.Task[str | None],
) -> Accepted | Rejected:
    snap = await snapshot_flow(db, number)
    step = first_step(snap) if snap is not None else None
    agent: Agent | None = None
    if step is not None and step.kind == "agent":
        agent = await _live_agent(db, org_id, step)
        if agent is None:
            stale = await db.get(Agent, step.agent_id) if step.agent_id else None
            return await _refuse(db, number, attrs, stale, CallEndReason.NO_AGENT)
    elif step is None or step.kind != "ring":
        # No flow, or a flow that hangs up at once.
        return await _refuse(db, number, attrs, None, CallEndReason.NO_AGENT)
    if await check_channel_suspended(db, org_id, "voice"):
        return await _refuse(db, number, attrs, agent, CallEndReason.USER_REJECTED)
    if not await has_funds(db, org_id, "call"):
        return await _refuse(db, number, attrs, agent, CallEndReason.INSUFFICIENT_FUNDS)
    caller = (
        attrs.caller
        if number.provider != PBX
        and attrs.caller_hidden_reason is None
        and attrs.caller.startswith("+")
        else None
    )
    # Only the plan pays (has_funds passed on its minutes): the call is priced
    # below. Calls at once get a quick check without the lock first, so a
    # call over the limit is refused before the price quote, for that reason.
    plan_only = quotes_enabled() and await get_balance_cents(db, org_id) <= 0
    if plan_only:
        over = await call_limit_reached(db, org_id, caller=caller, lock=False)
        if over is not None:
            return await _refuse(db, number, attrs, agent, over.reason)

    workspace = await db.get(OrganizationCallSettings, org_id)
    # Before anyone answers: the agent's limit when an agent answers first,
    # else the workspace's, then the default.
    max_duration = (
        (agent.max_duration_seconds if agent else None)
        or (workspace.max_duration_seconds if workspace else None)
        or default_call_limit_seconds()
    )
    # The flow's switch records the whole call, whatever the agent says.
    # Off: the first agent's own choice (None follows the workspace); a
    # call that rings first records nothing until an agent that records
    # starts.
    if snap is not None and snap.recording_enabled:
        record: bool | None = True
    elif agent is not None:
        record = agent.recording_enabled
    else:
        record = False
    recording_meta = recording_call_metadata(
        workspace,
        override=record,
        # Same rule as outbound: only the shared-key sentinel org is
        # self-hosted, never every org on a deploy that sets the key.
        self_hosted=org_id == SELF_HOSTED_ORG_ID,
    )
    # The first step's agent answers from documents: the call is priced
    # higher from its start (CALL_META_DOCUMENTS).
    documents = agent is not None and await agent_uses_knowledge(db, org_id, agent.id)
    plan_hold = None
    if plan_only:
        # The call is cut at the plan minutes left, and they are set aside,
        # so calls at the same time share them. A call that rings first is
        # held at the higher price when any agent step of its flow answers
        # from documents: that agent may take the call within this hold
        # (start_agent_step keeps the limit), and a hold may only be higher.
        held_documents = documents or (
            snap is not None
            and await agents_use_knowledge(
                db,
                org_id,
                [
                    n.agent_id
                    for n in snap.nodes.values()
                    if n.kind == "agent" and n.agent_id is not None
                ],
            )
        )
        capped = await _plan_cap(
            db,
            number,
            org_id,
            attrs,
            max_duration,
            held_documents,
        )
        if capped is None:
            return await _refuse(
                db, number, attrs, agent, CallEndReason.INSUFFICIENT_FUNDS
            )
        max_duration, plan_hold = capped
    # Calls at once, last, so the lock is never held over the price quote
    # above: under the org lock until the call row is committed, so two
    # calls at the same moment cannot both take the last place. One caller
    # holds at most CALLS_PER_CALLER of them. Only a shown caller on a
    # carrier number: a phone system can send one number for every caller.
    over = await call_limit_reached(db, org_id, caller=caller)
    if over is not None:
        return await _refuse(db, number, attrs, agent, over.reason)
    now = datetime.now(timezone.utc)
    call = Call(
        organization_id=org_id,
        to_number_id=number.id,
        agent_id=agent.id if agent else None,
        from_e164=attrs.caller,
        to_e164=attrs.dialed,
        direction="inbound",
        status="ringing",
        provider=number.provider,
        provider_call_sid=attrs.provider_call_sid,
        livekit_room=attrs.room_name,
        voice_config=dict(agent.voice_config) if agent else {},
        max_duration_seconds=max_duration,
        initial_prompt=agent.system_prompt if agent else None,
        started_at=now,
        metadata_={
            CALL_META_BILLED: True,
            **({CALL_META_PLAN_ONLY: True} if plan_hold is not None else {}),
            **({CALL_META_DOCUMENTS: True} if documents else {}),
            **_caller_meta(attrs),
            **recording_meta,
        },
    )
    db.add(call)
    await db.flush()
    if plan_hold is not None:
        cents, until, per_minute, per_call, plan = plan_hold
        await hold(
            db,
            call.id,
            cents,
            until,
            cents_per_minute=per_minute,
            cents_per_call=per_call,
            plan_minutes=plan,
        )
    db.add(
        CallEvent(
            call_id=call.id,
            kind="state_change",
            payload={"from": "queued", "to": "ringing"},
        )
    )
    await fanout_call_event(
        db,
        organization_id=org_id,
        event_type="call.received",
        event_id=call.id,
        data=call_event_data(call),
    )
    await db.commit()
    logger.info(
        "inbound call_id=%s to %s answered by flow step %s (%s)",
        call.id,
        attrs.dialed,
        step.key,
        step.kind,
    )
    name = await org_name
    blocks = await _agent_blocks(
        db, number, org_id, snap, workspace, name, attrs.caller
    )
    return Accepted(
        {
            **await _call_metadata(db, number, call, snap, step),
            **(blocks.get(step.key) or _no_agent_metadata(workspace, name)),
            "agents": blocks,
        }
    )
