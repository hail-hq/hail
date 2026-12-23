"""One dial hold for agent handovers and call flow forward rings
(hailhq.core.call_allowance.dial_cap)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hailhq.core import call_allowance
from hailhq.core.call_allowance import (
    CALL_META_DIAL_SECONDS,
    HANDOVER_PICKUP_SECONDS,
    dial_cap,
)
from hailhq.core.internal_webhook import CallQuote
from hailhq.core.models import AccountCredit, Call, CallBalanceHold, PhoneNumber

HAIL_NUMBER = "+14155550100"
TARGETS = ("+14155550161", "+14155550162", "+14155550163")


async def _call(s, cents: int) -> Call:
    org = uuid.uuid4()
    if cents:
        s.add(
            AccountCredit(
                organization_id=org,
                kind="credit",
                channel="credit",
                amount_cents=cents,
                source="test",
                ref="test",
            )
        )
    number = PhoneNumber(
        organization_id=org,
        e164=HAIL_NUMBER,
        country_code="US",
        number_type="local",
        provider="twilio",
        provisioning_state="active",
    )
    s.add(number)
    await s.flush()
    call = Call(
        organization_id=org,
        to_number_id=number.id,
        direction="inbound",
        from_e164="+14155550199",
        to_e164=HAIL_NUMBER,
        status="in_progress",
        provider="twilio",
        voice_config={},
        answered_at=datetime.now(timezone.utc) - timedelta(seconds=20),
    )
    s.add(call)
    await s.commit()
    return call


async def _hold(s, call_id) -> CallBalanceHold | None:
    s.expire_all()
    return await s.get(CallBalanceHold, call_id)


@pytest.fixture()
def quote(monkeypatch):
    """The call alone 10¢ a minute; with a second line 20¢ and a 5¢ fee."""

    class Quote:
        known = True

    async def fake(_org, legs, **_):
        if not Quote.known:
            return None
        if len(legs) == 1:
            return CallQuote(Decimal(10), Decimal(0))
        return CallQuote(Decimal(20), Decimal(5))

    monkeypatch.setattr(call_allowance, "quote_call_price", fake)
    return Quote


async def test_dial_cap_counts_each_dial(async_session, quote) -> None:
    call = await _call(async_session, 10_000)
    seconds = [
        await dial_cap(async_session, call, to, HAIL_NUMBER, limit=1800)
        for to in TARGETS
    ]
    assert all(s and s > 0 for s in seconds)
    hold = await _hold(async_session, call.id)
    assert hold is not None
    assert hold.dials == 3
    # Each dial's 5¢ fee is held.
    assert hold.cents >= Decimal(15)


async def test_dial_cap_respects_the_limit(async_session, quote) -> None:
    call = await _call(async_session, 10_000)
    assert (
        await dial_cap(async_session, call, TARGETS[0], HAIL_NUMBER, limit=120) == 120
    )
    # Kept on the call, for a process that takes it over (call_resume).
    await async_session.refresh(call)
    assert call.metadata_[CALL_META_DIAL_SECONDS] == 120


async def test_dial_cap_unknown_price_uses_limit(async_session, quote) -> None:
    quote.known = False
    call = await _call(async_session, 500)
    assert (
        await dial_cap(async_session, call, TARGETS[0], HAIL_NUMBER, limit=900) is None
    )
    hold = await _hold(async_session, call.id)
    assert hold is not None
    assert hold.dials == 1
    assert hold.cents_per_minute is None
    # The hold counts until the ring, the pickup check and the limit end.
    assert hold.hold_until >= datetime.now(timezone.utc) + timedelta(
        seconds=900 + HANDOVER_PICKUP_SECONDS
    )


async def test_dial_cap_unknown_price_without_credit_is_zero(
    async_session, quote
) -> None:
    quote.known = False
    call = await _call(async_session, 0)
    assert await dial_cap(async_session, call, TARGETS[0], HAIL_NUMBER, limit=900) == 0
