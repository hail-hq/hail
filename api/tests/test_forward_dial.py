"""Which forward ring targets Hail may dial (hailhq.core.forward_dial)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from hailhq.core import call_allowance, forward_dial
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.config import settings
from hailhq.core.flow_runtime import SnapNode
from hailhq.core.forward_dial import approve_forward
from hailhq.core.internal_webhook import CallQuote
from hailhq.core.models import (
    AccountCredit,
    AuditLog,
    Call,
    CallBalanceHold,
    CallLeg,
    Contact,
    PhoneCheck,
)
from sqlalchemy import select

HAIL_NUMBER = "+14155550100"
CALLER = "+14155550199"


@pytest.fixture(autouse=True)
def _trunk(monkeypatch):
    monkeypatch.setattr(settings, "livekit_twilio_sip_outbound_trunk_id", "ST_out_tw")


@pytest.fixture
def quotes_on(monkeypatch):
    monkeypatch.setattr(settings, "hail_base_url", "https://site.test")
    monkeypatch.setattr(settings, "hail_internal_secret", "secret")

    async def fake(_org, legs):
        if len(legs) == 1:
            return CallQuote(Decimal(10), Decimal(0))
        return CallQuote(Decimal(20), Decimal(5))

    monkeypatch.setattr(call_allowance, "quote_call_price", fake)


@pytest.fixture
def quotes_off(monkeypatch):
    monkeypatch.setattr(settings, "hail_base_url", "")


async def _call(s, add_phone_number, *, cents=10_000, billed=True, e164=HAIL_NUMBER):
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
    number = await add_phone_number(s, org, e164=e164)
    call = Call(
        organization_id=org,
        to_number_id=number.id,
        direction="inbound",
        from_e164=CALLER,
        to_e164=e164,
        status="in_progress",
        provider="twilio",
        voice_config={},
        answered_at=datetime.now(timezone.utc),
        metadata_={CALL_META_BILLED: True} if billed else {},
    )
    s.add(call)
    await s.commit()
    return call


async def _person(s, call, phone, *, checked=True, name="Kai Park"):
    person = Contact(organization_id=call.organization_id, name=name, phone_e164=phone)
    s.add(person)
    if checked:
        s.add(
            PhoneCheck(
                organization_id=call.organization_id,
                phone_e164=phone,
                method="sms",
                verified_at=datetime.now(timezone.utc),
            )
        )
    await s.commit()
    return str(person.id)


def _ring(*targets: str) -> SnapNode:
    return SnapNode(
        key="ring",
        kind="ring",
        ring_kind="forward",
        ring_seconds=20,
        answer_check="press_1",
        targets=tuple(targets),
    )


async def _approve(s, call, node, *, skip=False):
    return await approve_forward(
        s, call.id, node, show_caller_number=False, skip_forward=skip
    )


async def _reasons(s, call) -> list[str]:
    rows = (
        (
            await s.execute(
                select(AuditLog).where(
                    AuditLog.resource_id == call.id,
                    AuditLog.action == "call.forward.blocked",
                )
            )
        )
        .scalars()
        .all()
    )
    return sorted(r.payload["reason"] for r in rows)


async def test_approve_forward_quotes_off_dials_without_cap(
    async_session, add_phone_number, quotes_off
):
    call = await _call(async_session, add_phone_number)
    wire = await _person(async_session, call, "+14155550161")
    [route] = await _approve(async_session, call, _ring(wire))
    assert route.contact_id == wire
    assert route.name == "Kai Park"
    assert route.to_e164 == "+14155550161"
    assert route.from_e164 == HAIL_NUMBER
    assert route.trunk_id == "ST_out_tw"
    assert route.max_seconds is None
    # Upper case: LiveKit refuses a lower case destination country.
    assert route.country == "US"
    leg = await async_session.get(CallLeg, route.live_leg_id)
    assert leg.role == "forward"
    assert leg.to_e164 == "+14155550161"
    assert leg.left_at is None
    assert await async_session.get(CallBalanceHold, call.id) is None


async def test_approve_forward_no_funds_dials_nothing(
    async_session, add_phone_number, quotes_off
):
    call = await _call(async_session, add_phone_number, cents=0)
    wire = await _person(async_session, call, "+14155550161")
    assert await _approve(async_session, call, _ring(wire)) == []
    assert await _reasons(async_session, call) == ["insufficient_funds"]


async def test_approve_forward_skips_unchecked_and_hail_number(
    async_session, add_phone_number, quotes_off
):
    call = await _call(async_session, add_phone_number)
    unchecked = await _person(async_session, call, "+14155550161", checked=False)
    await add_phone_number(async_session, uuid.uuid4(), e164="+14155550162")
    hail = await _person(async_session, call, "+14155550162")
    ok = await _person(async_session, call, "+14155550163")
    routes = await _approve(async_session, call, _ring(unchecked, hail, ok))
    assert [r.contact_id for r in routes] == [ok]
    assert await _reasons(async_session, call) == ["hail_number", "unchecked_phone"]


async def test_approve_forward_skips_the_caller_and_a_removed_contact(
    async_session, add_phone_number, quotes_off
):
    call = await _call(async_session, add_phone_number)
    caller = await _person(async_session, call, CALLER)
    gone = str(uuid.uuid4())
    assert await _approve(async_session, call, _ring(caller, gone)) == []
    assert await _reasons(async_session, call) == ["contact_is_on_call", "no_contact"]


async def test_approve_forward_skips_phone_on_live_forward(
    async_session, add_phone_number, quotes_off
):
    call = await _call(async_session, add_phone_number)
    wire = await _person(async_session, call, "+14155550161")
    # Another workspace's call rings that phone now.
    other = await _call(async_session, add_phone_number, e164="+14155550101")
    async_session.add(
        CallLeg(
            call_id=other.id,
            role="forward",
            provider="twilio",
            direction="outbound",
            to_e164="+14155550161",
            joined_at=datetime.now(timezone.utc),
            cost_status="missing",
        )
    )
    await async_session.commit()
    assert await _approve(async_session, call, _ring(wire)) == []
    assert await _reasons(async_session, call) == ["on_live_forward"]


async def test_approve_forward_holds_one_dial_per_target(
    async_session, add_phone_number, quotes_on
):
    call = await _call(async_session, add_phone_number)
    a = await _person(async_session, call, "+14155550161")
    b = await _person(async_session, call, "+14155550162", name="Sam Lee")
    routes = await _approve(async_session, call, _ring(a, b))
    assert [r.contact_id for r in routes] == [a, b]
    assert all(r.max_seconds and r.max_seconds > 0 for r in routes)
    call_id = call.id
    async_session.expire_all()
    hold = await async_session.get(CallBalanceHold, call_id)
    assert hold is not None
    assert hold.dials == 2


async def test_approve_forward_empty_when_skip_forward(
    async_session, add_phone_number, quotes_off
):
    call = await _call(async_session, add_phone_number)
    wire = await _person(async_session, call, "+14155550161")
    assert await _approve(async_session, call, _ring(wire), skip=True) == []
    legs = (await async_session.execute(select(CallLeg))).scalars().all()
    assert [leg for leg in legs if leg.call_id == call.id] == []


async def test_approve_forward_zero_cap_skips_target(
    async_session, add_phone_number, quotes_on, monkeypatch
):
    call = await _call(async_session, add_phone_number)
    a = await _person(async_session, call, "+14155550161")
    b = await _person(async_session, call, "+14155550162", name="Sam Lee")
    caps = iter([0, 600])

    async def fake_cap(*_a, **_k):
        return next(caps)

    monkeypatch.setattr(forward_dial, "dial_cap", fake_cap)
    routes = await _approve(async_session, call, _ring(a, b))
    assert [(r.contact_id, r.max_seconds) for r in routes] == [(b, 600)]
    assert await _reasons(async_session, call) == ["insufficient_funds"]


async def test_approve_forward_call_not_in_progress(
    async_session, add_phone_number, quotes_off
):
    call = await _call(async_session, add_phone_number)
    wire = await _person(async_session, call, "+14155550161")
    call.status = "completed"
    call.end_reason = "normal_hangup"
    await async_session.commit()
    assert await _approve(async_session, call, _ring(wire)) == []


# --- the caller's number ------------------------------------------------------


async def _approve_showing(s, call, node):
    return await approve_forward(
        s, call.id, node, show_caller_number=True, skip_forward=False
    )


async def test_show_caller_number_presents_caller(
    async_session, add_phone_number, quotes_off, monkeypatch
):
    monkeypatch.setattr(forward_dial, "CALLER_NUMBER_CARRIERS", frozenset({"twilio"}))
    call = await _call(async_session, add_phone_number)
    a = await _person(async_session, call, "+14155550161")
    (route,) = await _approve_showing(async_session, call, _ring(a))
    assert route.from_e164 == CALLER
    assert route.shows_caller is True
    assert route.hail_number == HAIL_NUMBER


async def test_hidden_caller_gets_hail_number(
    async_session, add_phone_number, quotes_off, monkeypatch
):
    from hailhq.core.schemas import CALLER_HIDDEN_META

    monkeypatch.setattr(forward_dial, "CALLER_NUMBER_CARRIERS", frozenset({"twilio"}))
    call = await _call(async_session, add_phone_number)
    call.metadata_ = {**call.metadata_, CALLER_HIDDEN_META: "anonymous"}
    await async_session.commit()
    a = await _person(async_session, call, "+14155550161")
    (route,) = await _approve_showing(async_session, call, _ring(a))
    assert route.from_e164 == HAIL_NUMBER and route.shows_caller is False


async def test_unlisted_carrier_presents_hail_number(
    async_session, add_phone_number, quotes_off
):
    # The list starts empty: no carrier passed its test call yet.
    assert forward_dial.CALLER_NUMBER_CARRIERS == frozenset()
    call = await _call(async_session, add_phone_number)
    a = await _person(async_session, call, "+14155550161")
    (route,) = await _approve_showing(async_session, call, _ring(a))
    assert route.from_e164 == HAIL_NUMBER and route.shows_caller is False


def test_caller_id_needs_a_full_number(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(forward_dial, "CALLER_NUMBER_CARRIERS", frozenset({"twilio"}))
    number = SimpleNamespace(provider="twilio", e164=HAIL_NUMBER)
    assert forward_dial.caller_id(number, CALLER, True) == (CALLER, {})
    assert forward_dial.caller_id(number, CALLER, False) == (HAIL_NUMBER, {})
    assert forward_dial.caller_id(number, "anonymous", True) == (HAIL_NUMBER, {})
    assert forward_dial.caller_id(number, None, True) == (HAIL_NUMBER, {})
