"""How a phone check code can reach a phone, and which ways to offer."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from hailhq.core.carrier_routing import calls_allowed
from hailhq.core.handover import country_of
from hailhq.core.models import PhoneNumber
from hailhq.core.pool import CALL_POOL
from hailhq.core.schemas import CodeMethod
from hailhq.core.voice_rates import call_minute_micros
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# The most one code may cost, in millionths of a US dollar, for its method to
# be offered next to the other one: one text segment, or one call minute.
CHEAP_CODE_MICROS = 200_000


def offered_methods(costs: Mapping[CodeMethod, int | None]) -> list[CodeMethod]:
    """Which methods to offer, in the order of ``costs`` (what one code costs
    by each method that reaches the phone): every cheap one, or the cheapest
    when none is. An unknown cost (None) counts as cheap."""
    cheap = [
        m for m, cost in costs.items() if cost is None or cost <= CHEAP_CODE_MICROS
    ]
    if cheap or not costs:
        return cheap
    return [min(costs, key=costs.__getitem__)]


@dataclass(frozen=True)
class CallReach:
    """The pool lines that can place a code call to one phone: (id, carrier,
    E.164). ``blocked``: lines whose carrier does not let Hail call its
    country."""

    lines: tuple[tuple[UUID, str, str], ...]
    blocked: tuple[UUID, ...]

    @property
    def refused(self) -> bool:
        """No carrier lets Hail call this country. False with no pool line at
        all: that is the operator's set-up, not the phone's country."""
        return bool(self.blocked) and not self.lines


async def call_reach(db: AsyncSession, phone: str) -> CallReach:
    """Which pool lines can call ``phone``, busy ones too. Commits: the
    carrier can be slow to answer, and must not hold a database connection."""
    rows = (
        await db.execute(
            select(PhoneNumber.id, PhoneNumber.provider, PhoneNumber.e164).where(
                *CALL_POOL,
                PhoneNumber.provisioning_state == "active",
                PhoneNumber.capabilities.any("voice"),
            )
        )
    ).all()
    await db.commit()
    country = country_of(phone)
    allowed = {
        provider: country is None or await calls_allowed(provider, country)
        for provider in {row.provider for row in rows}
    }
    return CallReach(
        lines=tuple((r.id, r.provider, r.e164) for r in rows if allowed[r.provider]),
        blocked=tuple(r.id for r in rows if not allowed[r.provider]),
    )


async def call_cost_micros(reach: CallReach, phone: str) -> int | None:
    """The most a one-minute code call can cost: any of the lines may place
    it. None when no rate is known."""

    def read() -> int | None:
        costs = [
            call_minute_micros(provider, e164, phone)
            for _, provider, e164 in reach.lines
        ]
        return max((c for c in costs if c is not None), default=None)

    try:
        return await asyncio.to_thread(read)
    except Exception:  # e.g. a missing rates file
        logger.warning("call rates unreadable for a phone check", exc_info=True)
        return None
