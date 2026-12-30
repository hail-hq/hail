"""extend_call adds minutes only within the balance and the per-call total."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import ClassVar

import pytest
from hailhq.api.routes.internal.call_time import EXTEND_BASE_META
from hailhq.core import hmac_signing
from hailhq.core.billing import CALL_META_BILLED, CALL_META_DOCUMENTS
from hailhq.core.call_limits import EXTEND_MAX_TOTAL_SECONDS
from hailhq.core.config import settings
from hailhq.core.handover import HANDOVER_ANSWERED, HANDOVER_EVENT_KIND
from hailhq.core.internal_webhook import CallQuote
from hailhq.core.models import AccountCredit, Call, CallBalanceHold, CallEvent
from hailhq.core.schemas import CALL_TRIAL_META
from hailhq.core.welcome_calls import SAMPLE_STEP_META
from sqlalchemy import select

SECRET = "test-internal-secret"
MODULE = "hailhq.api.routes.internal.call_time"


@pytest.fixture()
def quote(monkeypatch):
    class Quote:
        price: tuple[Decimal, ...] | None = (Decimal(20), Decimal(0))
        legs: ClassVar[list] = []
        documents: ClassVar[list] = []

    async def fake(org, legs, documents=False):
        Quote.legs.append(legs)
        Quote.documents.append(documents)
        return CallQuote(*Quote.price) if Quote.price else None

    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)
    monkeypatch.setattr(f"{MODULE}.quote_call_price", fake)
    monkeypatch.setattr(f"{MODULE}.quotes_enabled", lambda: True)
    return Quote


async def _call(
    s,
    add_phone_number,
    *,
    cents=10_000,
    limit=300,
    hold_cents=None,
    status="in_progress",
    transport="phone",
    billed=True,
    documents=False,
):
    org = uuid.uuid4()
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
    number = await add_phone_number(s, org)
    now = datetime.now(timezone.utc)
    call = Call(
        organization_id=org,
        from_number_id=number.id,
        from_e164=number.e164,
        to_e164="+14155550199",
        status=status,
        provider="twilio",
        voice_config={},
        max_duration_seconds=limit,
        started_at=now - timedelta(seconds=200),
        answered_at=now - timedelta(seconds=190),
        metadata_={
            CALL_META_BILLED: billed,
            **({CALL_META_DOCUMENTS: True} if documents else {}),
        },
    )
    if status == "completed":
        call.end_reason = "normal_hangup"
        call.ended_at = now
    if transport == "browser":
        call.transport = "browser"
        call.from_number_id = None
        call.from_e164 = None
        call.to_e164 = None
        call.provider = "browser"
        call.direction = "inbound"
    s.add(call)
    await s.flush()
    if hold_cents is not None:
        s.add(
            CallBalanceHold(
                call_id=call.id,
                cents=hold_cents,
                hold_until=now + timedelta(minutes=10),
                cents_per_minute=Decimal(20),
                cents_per_call=Decimal(0),
            )
        )
    await s.commit()
    return call


async def _extend(client, call_id, limit_seconds):
    body = json.dumps({"call_id": str(call_id), "limit_seconds": limit_seconds})
    r = await client.post(
        "/internal/agent/extend-call",
        content=body.encode(),
        headers={
            "Content-Type": "application/json",
            "X-Hail-Signature": hmac_signing.sign(body.encode(), SECRET),
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _fresh(s, model, key):
    s.expire_all()
    return await s.get(model, key)


async def test_extension_grows_limit_and_hold(
    client, async_session, add_phone_number, quote
):
    call = await _call(async_session, add_phone_number, hold_cents=Decimal(100))
    call_id = call.id
    data = await _extend(client, call_id, 600)
    assert data == {
        "ok": True,
        "reason": None,
        "max_duration_seconds": 600,
        "extend_left_seconds": EXTEND_MAX_TOTAL_SECONDS - 300,
    }
    row = await _fresh(async_session, Call, call_id)
    # The sweepers read the new limit.
    assert row.max_duration_seconds == 600
    assert row.metadata_[EXTEND_BASE_META] == 300
    # The hold pays for the whole call: 600 s is 11 billed minutes at 20.
    held = await _fresh(async_session, CallBalanceHold, call_id)
    assert held.cents == Decimal(220)
    event = (
        await async_session.execute(
            select(CallEvent).where(
                CallEvent.call_id == call_id, CallEvent.kind == "time_extended"
            )
        )
    ).scalar_one()
    assert event.payload == {"from_seconds": 300, "to_seconds": 600}


async def test_resent_request_adds_nothing(
    client, async_session, add_phone_number, quote
):
    call = await _call(async_session, add_phone_number, hold_cents=Decimal(100))
    await _extend(client, call.id, 600)
    again = await _extend(client, call.id, 600)
    assert again["ok"] is True and again["max_duration_seconds"] == 600
    held = await _fresh(async_session, CallBalanceHold, call.id)
    assert held.cents == Decimal(220)


async def test_total_extension_is_capped(
    client, async_session, add_phone_number, quote
):
    call = await _call(async_session, add_phone_number)
    data = await _extend(client, call.id, 300 + EXTEND_MAX_TOTAL_SECONDS + 600)
    assert data["ok"] is True
    assert data["max_duration_seconds"] == 300 + EXTEND_MAX_TOTAL_SECONDS
    assert data["extend_left_seconds"] == 0
    more = await _extend(client, call.id, 300 + EXTEND_MAX_TOTAL_SECONDS + 60)
    assert more["ok"] is False and more["reason"] == "max_total"


async def test_extension_stops_at_the_balance(
    client, async_session, add_phone_number, quote
):
    # 160 cents pay for 8 minutes of the whole call; this call's own
    # hold is part of those 160, not extra.
    call = await _call(
        async_session, add_phone_number, cents=160, hold_cents=Decimal(100)
    )
    data = await _extend(client, call.id, 900)
    assert data["ok"] is True
    # 8 billed minutes, less the goodbye.
    assert data["max_duration_seconds"] == 8 * 60 - 10
    held = await _fresh(async_session, CallBalanceHold, call.id)
    assert held.cents == Decimal(160)


async def test_extension_refused_without_a_minute_of_balance(
    client, async_session, add_phone_number, quote
):
    call = await _call(
        async_session, add_phone_number, cents=110, hold_cents=Decimal(100)
    )
    data = await _extend(client, call.id, 600)
    assert data["ok"] is False and data["reason"] == "balance"
    assert data["max_duration_seconds"] == 300
    row = await _fresh(async_session, Call, call.id)
    assert row.max_duration_seconds == 300


async def test_unknown_price_adds_nothing(
    client, async_session, add_phone_number, quote
):
    quote.price = None
    call = await _call(async_session, add_phone_number)
    data = await _extend(client, call.id, 600)
    assert data["ok"] is False and data["reason"] == "price_unknown"
    row = await _fresh(async_session, Call, call.id)
    assert row.max_duration_seconds == 300


async def test_unbilled_call_extends_without_a_hold(
    client, async_session, add_phone_number, quote
):
    call = await _call(async_session, add_phone_number, billed=False)
    data = await _extend(client, call.id, 600)
    assert data["ok"] is True and data["max_duration_seconds"] == 600
    assert await _fresh(async_session, CallBalanceHold, call.id) is None


@pytest.mark.parametrize("kind", ["ended", "free_browser", "handover"])
async def test_extension_refused(client, async_session, add_phone_number, quote, kind):
    call = await _call(
        async_session,
        add_phone_number,
        status="completed" if kind == "ended" else "in_progress",
        transport="browser" if kind == "free_browser" else "phone",
    )
    if kind == "free_browser":
        call.metadata_ = {**call.metadata_, "browser_trial": True}
    if kind == "handover":
        async_session.add(
            CallEvent(
                call_id=call.id,
                kind=HANDOVER_EVENT_KIND,
                payload={"outcome": HANDOVER_ANSWERED},
            )
        )
    await async_session.commit()
    data = await _extend(client, call.id, 600)
    assert data["ok"] is False
    assert data["reason"] == ("handover" if kind == "handover" else "unavailable")


async def test_a_paid_browser_conversation_extends_at_its_own_price(
    client, async_session, add_phone_number, quote
):
    call = await _call(async_session, add_phone_number, transport="browser")
    data = await _extend(client, call.id, 600)
    assert data["ok"] is True
    assert quote.legs[-1] == [
        {
            "direction": "inbound",
            "carrier": "browser",
            "number_e164": "",
            "caller_e164": "",
        }
    ]


async def test_call_without_a_hold_holds_its_whole_limit(
    client, async_session, add_phone_number, quote
):
    # No hold at the start (inbound on a positive balance): the 160 cents
    # must pay for the whole new limit, not only the added minutes.
    call = await _call(async_session, add_phone_number, cents=160)
    data = await _extend(client, call.id, 900)
    assert data["ok"] is True
    # 8 billed minutes, less the goodbye.
    assert data["max_duration_seconds"] == 8 * 60 - 10
    held = await _fresh(async_session, CallBalanceHold, call.id)
    assert held.cents == Decimal(160)


async def test_less_than_a_minute_of_allowance_is_max_total(
    client, async_session, add_phone_number, quote
):
    call = await _call(async_session, add_phone_number)
    await _extend(client, call.id, 300 + EXTEND_MAX_TOTAL_SECONDS - 30)
    data = await _extend(client, call.id, 300 + EXTEND_MAX_TOTAL_SECONDS + 60)
    assert data["ok"] is False and data["reason"] == "max_total"


async def test_plan_pays_the_call_fee(
    client, async_session, add_phone_number, quote, monkeypatch
):
    # 20 cents a minute and a 5 cent call fee, all paid by plan minutes:
    # a 3 cent balance does not block the extension.
    quote.price = (Decimal(20), Decimal(5), Decimal(1), Decimal(20), Decimal(1))

    async def plan_left(*_args, **_kwargs):
        return Decimal(100)

    monkeypatch.setattr(f"{MODULE}.plan_minutes_left", plan_left)
    call = await _call(async_session, add_phone_number, cents=3)
    data = await _extend(client, call.id, 600)
    assert data["ok"] is True and data["max_duration_seconds"] == 600
    held = await _fresh(async_session, CallBalanceHold, call.id)
    # 11 billed minutes plus the fee's minute, all from the plan.
    assert held.plan_minutes == Decimal(12)
    assert held.cents == Decimal(0)


async def test_extension_refused_after_a_handover_dial(
    client, async_session, add_phone_number, quote
):
    # The hold also pays for a contact's line: the extension leaves it and
    # the limit alone, ringing or given back.
    call = await _call(async_session, add_phone_number, hold_cents=Decimal(300))
    call_id = call.id
    held = await _fresh(async_session, CallBalanceHold, call_id)
    held.dials = 1
    await async_session.commit()
    data = await _extend(client, call_id, 900)
    assert data["ok"] is False and data["reason"] == "handover"
    held = await _fresh(async_session, CallBalanceHold, call_id)
    assert held.cents == Decimal(300) and held.dials == 1
    row = await _fresh(async_session, Call, call_id)
    assert row.max_duration_seconds == 300


async def test_hold_moves_from_the_balance_to_the_plan(
    client, async_session, add_phone_number, quote, monkeypatch
):
    # Started on the balance; the plan now pays every minute. The hold is
    # replaced as one pair, so the old cents are not kept as well.
    quote.price = (Decimal(20), Decimal(0), Decimal(1), Decimal(20))

    async def plan_left(*_args, **_kwargs):
        return Decimal(100)

    monkeypatch.setattr(f"{MODULE}.plan_minutes_left", plan_left)
    call = await _call(async_session, add_phone_number, hold_cents=Decimal(120))
    call_id = call.id
    data = await _extend(client, call_id, 600)
    assert data["ok"] is True
    held = await _fresh(async_session, CallBalanceHold, call_id)
    assert held.cents == Decimal(0)
    assert held.plan_minutes == Decimal(11)


async def test_under_a_minute_left_reports_none(
    client, async_session, add_phone_number, quote
):
    # 30 s of the per-call allowance left: the tool must say no more time.
    call = await _call(async_session, add_phone_number)
    data = await _extend(client, call.id, 300 + EXTEND_MAX_TOTAL_SECONDS - 30)
    assert data["ok"] is True and data["extend_left_seconds"] == 0


@pytest.mark.parametrize("key", [CALL_TRIAL_META, SAMPLE_STEP_META])
async def test_a_free_call_is_never_extended(
    client, async_session, add_phone_number, quote, key
):
    """A free trial call or a call of the test run keeps its length."""
    call = await _call(async_session, add_phone_number, billed=False)
    call.metadata_ = {CALL_META_BILLED: False, key: True}
    await async_session.commit()
    data = await _extend(client, call.id, 600)
    assert data["ok"] is False
    assert data["reason"] == "unavailable"
    assert (await _fresh(async_session, Call, call.id)).max_duration_seconds == 300


@pytest.mark.parametrize("documents", [True, False])
async def test_extension_quote_carries_the_documents_flag(
    client, async_session, add_phone_number, quote, documents
):
    call = await _call(async_session, add_phone_number, documents=documents)
    await _extend(client, call.id, 600)
    assert quote.documents[-1] is documents
