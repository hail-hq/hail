"""Carrier-side voice provider interface.

A ``VoiceProvider`` covers the **carrier** concerns of an outbound call:
provisioning / releasing E.164 numbers and inspecting / hanging up an
in-flight call by its provider-native call id (e.g. a Twilio Call SID).

Outbound dial itself is **not** here. In v1 the actual SIP outbound is
performed by LiveKit's SIP service (see ``core/hailhq/core/livekit.py``,
Task 4 of the v1 plan), with Twilio as the underlying trunk. Splitting
the abstractions this way keeps the carrier swap-out story honest:
swapping Twilio for another DID provider only touches this interface;
swapping LiveKit for another media server only touches the LiveKit
helpers.
"""

from __future__ import annotations

import asyncio
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from hailhq.core.schemas import NumberType
from pydantic import BaseModel

__all__ = [
    "LEG_LOOKUPS_AT_ONCE",
    "CarrierNotConfigured",
    "CarrierPreOrderError",
    "CarrierRequestError",
    "LegCost",
    "LegCosts",
    "LegRef",
    "NumberType",
    "OrderState",
    "ProviderCallStatus",
    "VoiceProvider",
    "gather_leg_costs",
]


# What a carrier says about a number order. ``missing``: the carrier has no
# record of it. ``rejected_registration``: the number was bought but the
# carrier refused the end-user registration.
OrderState = Literal["active", "failed", "pending", "missing", "rejected_registration"]


# Longest carrier reason kept on a row, in characters.
MAX_REFUSAL_DETAIL = 2000


def refusal_detail(text: str | None) -> str | None:
    """A carrier's reason as it is stored: capped, and without the
    characters Postgres refuses in JSON (NUL, unpaired surrogates), so odd
    carrier text can never stop a refused order from being refunded."""
    if not text:
        return None
    kept = text.replace("\x00", "").encode("utf-8", "ignore").decode("utf-8")
    return kept[:MAX_REFUSAL_DETAIL] or None


class CarrierRequestError(Exception):
    """A carrier rejected a request. ``detail`` is the carrier's own reason:
    it can name the applicant, so it is stored on the row for support and is
    never logged, shown to the customer or put in the message of this error.
    Raise it ``from None`` when ``detail`` is set: a traceback prints the
    chained carrier error, reason included."""

    def __init__(
        self,
        status: int,
        *,
        codes: tuple[str, ...] = (),
        request_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(f"Carrier request failed with HTTP {status}")
        self.status = status
        # Codes are logged, and come from the carrier's body: numbers only.
        self.codes = tuple(c for c in codes if re.fullmatch(r"[0-9]{1,10}", c))
        self.request_id = request_id
        self.detail = refusal_detail(detail)


class CarrierPreOrderError(CarrierRequestError):
    """The request failed before any order was sent to the carrier. Nothing
    was bought, so the caller can fail the purchase and refund at once."""


class CarrierNotConfigured(Exception):
    """The carrier is not configured on this deployment (an operator problem)."""


@dataclass(frozen=True)
class LegRef:
    """One call leg to look up in a carrier's call records."""

    id: UUID
    direction: Literal["inbound", "outbound"]
    sip_call_id: str | None
    carrier_call_id: str | None
    joined_at: datetime
    left_at: datetime | None


@dataclass(frozen=True)
class LegCost:
    """What the carrier charged for one leg, in USD."""

    usd: Decimal
    billed_seconds: int | None = None
    usd_per_minute: Decimal | None = None


# A carrier's cost lookup: the legs found in its records, by leg id. A leg
# left out has no record yet (or never will); the caller asks again later.
LegCosts = Callable[[list[LegRef]], Awaitable[dict[UUID, LegCost]]]

# Calls one carrier looks up at the same time, per pass.
LEG_LOOKUPS_AT_ONCE = 8

logger = logging.getLogger(__name__)


async def gather_leg_costs(
    carrier: str,
    legs: list[LegRef],
    fetch: Callable[[LegRef], Awaitable[LegCost | None]],
) -> dict[UUID, LegCost]:
    """Run ``fetch`` for each leg, ``LEG_LOOKUPS_AT_ONCE`` at a time. One
    failed lookup (refused, timed out, unreadable) does not discard the
    others. When nothing was priced and a lookup failed, it raises: an
    outage or a bad key, not "no record yet"."""
    gate = asyncio.Semaphore(LEG_LOOKUPS_AT_ONCE)

    async def one(leg: LegRef) -> LegCost | Exception | None:
        async with gate:
            try:
                return await fetch(leg)
            except Exception as exc:
                logger.warning(
                    "%s leg %s lookup failed: %s",
                    carrier,
                    leg.carrier_call_id or leg.sip_call_id,
                    exc,
                )
                return exc

    answers = await asyncio.gather(*(one(leg) for leg in legs))
    found = {
        leg.id: cost
        for leg, cost in zip(legs, answers, strict=True)
        if isinstance(cost, LegCost)
    }
    failed = [answer for answer in answers if isinstance(answer, Exception)]
    if failed and not found:
        raise failed[0]
    return found


class ProviderCallStatus(BaseModel):
    """A snapshot of a single in-flight or finished call at the carrier.

    ``status`` is the provider-native string (e.g. Twilio's
    ``"in-progress"``, ``"completed"``, ``"no-answer"``). The mapping to
    Hail's own ``CallStatus`` enum lives in the API layer so the
    provider adapter stays a thin shim.
    """

    provider_call_sid: str
    status: str
    answered_at: datetime | None = None
    ended_at: datetime | None = None
    duration_seconds: int | None = None


class VoiceProvider(ABC):
    """Abstract carrier-side voice provider."""

    # Registry name shared with this carrier's verification plug-in.
    carrier: str

    @abstractmethod
    async def release_number(self, provider_resource_id: str) -> None:
        """Release a previously-acquired number back to the carrier."""

    @abstractmethod
    async def get_call_status(self, provider_call_sid: str) -> ProviderCallStatus:
        """Fetch the carrier's view of a single call."""

    @abstractmethod
    async def hangup_call(self, provider_call_sid: str) -> None:
        """Ask the carrier to terminate an in-flight call."""
