"""Carrier legs of a call and what each carrier charged for them.

The voicebot calls :func:`record_call_legs` when a call ends. A call flow
forward ring also writes a ``forward`` row at each dial
(:func:`open_live_leg`) and closes it when that dial ends
(:func:`close_live_leg`), so loop guard 2 (:func:`phone_on_live_forward`)
sees which phones are on a live forward leg. The api runs
:func:`fetch_leg_costs` every few minutes: it reads each pending leg's call
record at its carrier and stores the cost. Carriers write those records a
few minutes after the call, so a leg is asked about again every
``RECHECK_EVERY`` until ``GIVE_UP_AFTER``, then marked ``missing``.

Legs are internal: carrier costs never reach a customer API.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

from hailhq.core.carrier_routing import PBX, carrier
from hailhq.core.db import session_scope
from hailhq.core.models import Call, CallLeg, PhoneNumber
from hailhq.core.providers.voice.base import CarrierNotConfigured, LegCost, LegRef
from hailhq.core.schemas import TERMINAL_CALL_STATUSES
from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Wait this long after a leg ends before the first look: carriers write the
# record after the call.
SETTLE = timedelta(minutes=2)
RECHECK_EVERY = timedelta(minutes=15)
GIVE_UP_AFTER = timedelta(hours=48)
BATCH = 200


@dataclass(frozen=True)
class LegRecord:
    """One SIP participant of a call, as the voicebot saw it."""

    role: Literal["call", "handover", "forward"]
    direction: Literal["inbound", "outbound"]
    sip_call_id: str | None
    carrier_call_id: str | None
    to_e164: str | None
    joined_at: datetime
    answered_at: datetime | None
    left_at: datetime | None
    # The ``forward`` row :func:`open_live_leg` wrote at dial time: updated,
    # not inserted.
    row_id: UUID | None = None


def _priceable(provider: str, leg: LegRecord) -> bool:
    """False when the carrier cannot look this leg up, so it is never asked."""
    if provider == "twilio":
        return bool(leg.carrier_call_id)
    if provider == "didww":
        return leg.direction == "outbound" and bool(leg.sip_call_id)
    return bool(leg.sip_call_id)


async def record_call_legs(call_id: UUID, legs: list[LegRecord]) -> None:
    """Store a call's legs once. Fails open: a lost leg only loses its cost."""
    if not legs:
        return
    try:
        async with session_scope() as session:
            provider = await session.scalar(
                select(Call.provider).where(Call.id == call_id)
            )
            if provider is None:
                return
            now = datetime.now(timezone.utc)
            rows = []
            live: list[tuple[UUID, dict]] = []
            for leg in legs:
                row = {
                    "call_id": call_id,
                    "role": leg.role,
                    "provider": provider,
                    "direction": leg.direction,
                    "sip_call_id": leg.sip_call_id,
                    "carrier_call_id": leg.carrier_call_id,
                    "to_e164": leg.to_e164,
                    "joined_at": leg.joined_at,
                    "answered_at": leg.answered_at,
                    "left_at": leg.left_at,
                }
                if provider == PBX:
                    # The customer's own phone system carries these legs: no
                    # carrier is asked, and the cost to Hail is 0. A handover
                    # leg is charged by hail-website from answered_at/left_at.
                    row.update(
                        cost_status="found",
                        cost_usd=Decimal(0),
                        usd_per_minute=Decimal(0),
                        cost_checked_at=now,
                    )
                else:
                    row["cost_status"] = (
                        "pending" if _priceable(provider, leg) else "missing"
                    )
                if leg.row_id is not None:
                    live.append((leg.row_id, row))
                else:
                    rows.append(row)
            for row_id, row in live:
                values = {
                    k: v for k, v in row.items() if k not in ("call_id", "provider")
                }
                await session.execute(
                    update(CallLeg)
                    .where(CallLeg.id == row_id, CallLeg.call_id == call_id)
                    .values(**values)
                )
            if rows:
                stmt = insert(CallLeg).values(rows)
                await session.execute(
                    stmt.on_conflict_do_nothing(
                        index_elements=["call_id", "sip_call_id"],
                        index_where=CallLeg.sip_call_id.is_not(None),
                    )
                )
            await session.commit()
    except Exception:
        logger.warning("call_id=%s could not record call legs", call_id, exc_info=True)


async def open_live_leg(call_id: UUID, to_e164: str) -> UUID | None:
    """Write a ``forward`` leg at dial time, open (``left_at`` NULL) and
    never priced (``missing``) until :func:`record_call_legs` fills it in at
    call end. Returns its id; None when it could not be written (fails open:
    the dial goes on, only loop guard 2 misses this phone)."""
    try:
        async with session_scope() as session:
            provider = await session.scalar(
                select(Call.provider).where(Call.id == call_id)
            )
            if provider is None:
                return None
            row = CallLeg(
                call_id=call_id,
                role="forward",
                provider=provider,
                direction="outbound",
                to_e164=to_e164,
                joined_at=datetime.now(timezone.utc),
                cost_status="missing",
            )
            session.add(row)
            await session.commit()
            return row.id
    except Exception:
        logger.warning(
            "call_id=%s could not open a forward leg", call_id, exc_info=True
        )
        return None


async def close_live_leg(row_id: UUID) -> None:
    """Mark a ``forward`` leg ended now, the moment its dial ends (lost the
    race, rang out, refused, hung up), so a later call may ring that phone
    while this call goes on. Fails open."""
    try:
        async with session_scope() as session:
            await session.execute(
                update(CallLeg)
                .where(CallLeg.id == row_id, CallLeg.left_at.is_(None))
                .values(left_at=datetime.now(timezone.utc))
            )
            await session.commit()
    except Exception:
        logger.warning("leg %s could not be closed", row_id, exc_info=True)


def _live_forward_to(target: str) -> list:
    """A ``forward`` leg to ``target`` still ringing or on a live call. A
    row of a call that has ended (a crashed worker's, closed by the sweeper)
    does not count."""
    return [
        CallLeg.role == "forward",
        CallLeg.to_e164 == target,
        CallLeg.left_at.is_(None),
        CallLeg.call_id == Call.id,
        Call.status.not_in(TERMINAL_CALL_STATUSES),
    ]


async def phone_on_live_forward(db: AsyncSession, phone_e164: str) -> bool:
    """Loop guard 2 for a phone number: ``phone_e164`` is on a live forward
    leg of any workspace."""
    return bool(await db.scalar(select(exists().where(*_live_forward_to(phone_e164)))))


async def extension_loops_back(
    db: AsyncSession, extension: str, *, sip_connection_id: UUID, caller: str | None
) -> bool:
    """Loop guard 2 for a phone system extension: this call came back from
    a live forward to ``extension``. That is a forward of a call on the same
    phone system (``sip_connection_id``) from the same ``caller``: the
    extension forwarded the call back to the Hail number, showing its
    caller. Another caller on a shared reception or ring group extension, or
    extension 101 of another phone system, is no loop. ``caller`` None (a
    hidden caller, which cannot be compared): any live forward to that
    extension on the phone system counts, so a loop is never missed."""
    where = [
        *_live_forward_to(extension),
        Call.to_number_id == PhoneNumber.id,
        PhoneNumber.sip_connection_id == sip_connection_id,
    ]
    if caller is not None:
        where.append(Call.from_e164 == caller)
    return bool(await db.scalar(select(exists().where(*where))))


async def fetch_leg_costs(now: datetime | None = None) -> int:
    """One pass: look up pending legs at their carriers. Returns how many
    legs got a cost. Safe to run on several api instances at once: each
    pass claims its legs (``cost_checked_at``) before asking a carrier, so
    no leg is asked about twice in one ``RECHECK_EVERY``."""
    now = now or datetime.now(timezone.utc)
    async with session_scope() as session:
        rows = (
            (
                await session.execute(
                    select(CallLeg)
                    .where(
                        CallLeg.cost_status == "pending",
                        func.coalesce(CallLeg.left_at, CallLeg.joined_at)
                        < now - SETTLE,
                        or_(
                            CallLeg.cost_checked_at.is_(None),
                            CallLeg.cost_checked_at < now - RECHECK_EVERY,
                        ),
                    )
                    # Never-asked legs first: legs a carrier keeps failing
                    # on must not fill every batch and starve new ones.
                    .order_by(
                        CallLeg.cost_checked_at.asc().nulls_first(),
                        CallLeg.joined_at,
                    )
                    .limit(BATCH)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        by_provider: dict[str, list[LegRef]] = {}
        for row in rows:
            by_provider.setdefault(row.provider, []).append(
                LegRef(
                    row.id,
                    row.direction,  # type: ignore[arg-type]
                    row.sip_call_id,
                    row.carrier_call_id,
                    row.joined_at,
                    row.left_at,
                )
            )
        if rows:
            await session.execute(
                update(CallLeg)
                .where(CallLeg.id.in_([row.id for row in rows]))
                .values(cost_checked_at=now)
            )
            await session.commit()

    # Carriers are asked at the same time: a slow one does not hold up
    # the others.
    answers = await asyncio.gather(
        *(_lookup(provider, refs) for provider, refs in by_provider.items())
    )
    priced = 0
    async with session_scope() as session:
        for refs, found in zip(by_provider.values(), answers, strict=True):
            for leg_id, cost in found.items():
                result = await session.execute(
                    update(CallLeg)
                    .where(CallLeg.id == leg_id, CallLeg.cost_status == "pending")
                    .values(
                        cost_status="found",
                        cost_usd=cost.usd,
                        billed_seconds=cost.billed_seconds,
                        usd_per_minute=cost.usd_per_minute,
                        cost_checked_at=now,
                    )
                )
                priced += result.rowcount or 0
            # No cost by GIVE_UP_AFTER, for any reason (no record, outage,
            # missing key): mark it missing so billing falls back to a rate.
            rest = [ref.id for ref in refs if ref.id not in found]
            if rest:
                await session.execute(
                    update(CallLeg)
                    .where(
                        CallLeg.id.in_(rest),
                        CallLeg.cost_status == "pending",
                        func.coalesce(CallLeg.left_at, CallLeg.joined_at)
                        < now - GIVE_UP_AFTER,
                    )
                    .values(cost_status="missing")
                )
        await session.commit()
    return priced


async def _lookup(provider: str, refs: list[LegRef]) -> dict[UUID, LegCost]:
    """One carrier's costs. A failure counts as "not found yet"."""
    try:
        return await carrier(provider).leg_costs(refs)
    except CarrierNotConfigured as exc:
        logger.info("leg costs: %s skipped, %s", provider, exc)
    except Exception:
        logger.warning("leg costs: %s lookup failed", provider, exc_info=True)
    return {}
