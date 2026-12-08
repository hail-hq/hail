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
    PhoneNumber,
    SipConnection,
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


# --- connected phone systems --------------------------------------------------


async def _pbx_call(
    s, *, e164, caller=CALLER, extension="101", org=None, conn=None, number=None
):
    """An inbound call to ``e164`` on a connected phone system, from
    ``caller``, and one contact on extension ``extension``. ``org``,
    ``conn`` and ``number`` reuse a workspace, a phone system and a number."""
    org = org or uuid.uuid4()
    if conn is None:
        conn = SipConnection(
            organization_id=org,
            label="Main office",
            inbound_username="hail-" + uuid.uuid4().hex[:12],
            encrypted_inbound_password="token",
            default_region="US",
            pbx_host="pbx.example.com",
            livekit_outbound_trunk_id="ST_out_pbx",
        )
        s.add(conn)
        await s.flush()
    if number is None:
        number = PhoneNumber(
            organization_id=org,
            e164=e164,
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="pbx",
            provisioning_state="active",
            sip_connection_id=conn.id,
        )
        s.add(number)
        await s.flush()
    call = Call(
        organization_id=org,
        to_number_id=number.id,
        direction="inbound",
        from_e164=caller,
        to_e164=number.e164,
        status="in_progress",
        provider="pbx",
        voice_config={},
        answered_at=datetime.now(timezone.utc),
        metadata_={},
    )
    person = Contact(organization_id=org, name="Front desk", extension=extension)
    s.add_all([call, person])
    await s.commit()
    return call, str(person.id), conn, number


async def _forwarding_to(s, call, extension="101"):
    """``call``'s forward ring rings ``extension`` now (its live leg row)."""
    s.add(
        CallLeg(
            call_id=call.id,
            role="forward",
            provider="pbx",
            direction="outbound",
            to_e164=extension,
            joined_at=datetime.now(timezone.utc),
            cost_status="missing",
        )
    )
    await s.commit()


async def test_same_extension_in_two_workspaces_is_not_a_loop(
    async_session, add_phone_number, quotes_off
):
    """Loop guard 2 for an extension: another workspace's extension 101 is
    a different phone, even for the same caller."""
    other, *_ = await _pbx_call(async_session, e164="+14155550102")
    await _forwarding_to(async_session, other)
    call, wire, *_ = await _pbx_call(async_session, e164="+14155550103")
    (route,) = await _approve(async_session, call, _ring(wire))
    assert route.to_e164 == "101"
    assert await _reasons(async_session, call) == []


async def test_two_callers_ring_the_same_group_extension(
    async_session, add_phone_number, quotes_off
):
    """A reception or ring group extension takes a second caller while the
    first one is still forwarded there."""
    first, _, conn, number = await _pbx_call(async_session, e164="+14155550106")
    await _forwarding_to(async_session, first)
    second, wire, *_ = await _pbx_call(
        async_session,
        e164=number.e164,
        caller="+14155550198",
        org=first.organization_id,
        conn=conn,
        number=number,
    )
    (route,) = await _approve(async_session, second, _ring(wire))
    assert route.to_e164 == "101"


async def test_extension_101_on_two_phone_systems_of_one_workspace(
    async_session, add_phone_number, quotes_off
):
    first, *_ = await _pbx_call(async_session, e164="+14155550107")
    await _forwarding_to(async_session, first)
    second, wire, *_ = await _pbx_call(
        async_session, e164="+14155550108", org=first.organization_id
    )
    (route,) = await _approve(async_session, second, _ring(wire))
    assert route.to_e164 == "101"


async def test_extension_that_forwards_back_is_a_loop(
    async_session, add_phone_number, quotes_off
):
    """Extension 101 forwards back to the Hail number and shows the first
    caller: the same caller comes back on the same phone system. Loop
    guard 1 misses it (the caller is no Hail number); guard 2 refuses it."""
    first, _, conn, number = await _pbx_call(async_session, e164="+14155550105")
    await _forwarding_to(async_session, first)
    back, wire, *_ = await _pbx_call(
        async_session,
        e164=number.e164,
        org=first.organization_id,
        conn=conn,
        number=number,
    )
    assert await _approve(async_session, back, _ring(wire)) == []
    assert await _reasons(async_session, back) == ["on_live_forward"]


@pytest.mark.parametrize("busy", [True, False])
async def test_hidden_caller_extension_loop_guard_fails_closed(
    async_session, add_phone_number, quotes_off, busy
):
    """A hidden caller cannot be compared with the first call's: an
    extension already on a live forward of the same phone system is
    refused; a free one rings."""
    first, _, conn, number = await _pbx_call(
        async_session, e164="+14155550109", caller="+14155550198"
    )
    if busy:
        await _forwarding_to(async_session, first)
    hidden, wire, *_ = await _pbx_call(
        async_session,
        e164=number.e164,
        caller="anonymous",
        org=first.organization_id,
        conn=conn,
        number=number,
    )
    routes = await _approve(async_session, hidden, _ring(wire))
    if busy:
        assert routes == []
        assert await _reasons(async_session, hidden) == ["on_live_forward"]
    else:
        assert [r.to_e164 for r in routes] == ["101"]


@pytest.mark.parametrize("show", [True, False])
async def test_pbx_forward_shows_caller_only_when_the_flow_says(
    async_session, add_phone_number, quotes_off, show
):
    call, wire, *_ = await _pbx_call(async_session, e164="+14155550104")
    (route,) = await approve_forward(
        async_session,
        call.id,
        _ring(wire),
        show_caller_number=show,
        skip_forward=False,
    )
    assert route.from_e164 == (CALLER if show else "+14155550104")
    # The voicebot dials with ``from_e164`` only for a route that shows the
    # caller.
    assert route.shows_caller is show
    assert route.hail_number == "+14155550104"


async def test_approve_forward_failure_closes_the_legs_it_opened(
    async_session, add_phone_number, quotes_on, monkeypatch
):
    call = await _call(async_session, add_phone_number)
    a = await _person(async_session, call, "+14155550161")
    b = await _person(async_session, call, "+14155550162", name="Sam Lee")
    caps = iter([600])

    async def fake_cap(*_a, **_k):
        try:
            return next(caps)
        except StopIteration:
            raise RuntimeError("price check broke") from None

    monkeypatch.setattr(forward_dial, "dial_cap", fake_cap)
    with pytest.raises(RuntimeError):
        await _approve(async_session, call, _ring(a, b))
    call_id = call.id
    await async_session.rollback()
    legs = (
        (await async_session.execute(select(CallLeg).where(CallLeg.call_id == call_id)))
        .scalars()
        .all()
    )
    # A's leg was opened before B failed: it is closed again.
    assert [leg.to_e164 for leg in legs] == ["+14155550161"]
    assert legs[0].left_at is not None
