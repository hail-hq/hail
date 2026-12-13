"""Call legs: recording them at call end, and the cost pass."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from hailhq.core import call_legs, carrier_routing
from hailhq.core.call_legs import (
    LegRecord,
    close_live_leg,
    fetch_leg_costs,
    open_live_leg,
    phone_on_live_forward,
    record_call_legs,
)
from hailhq.core.models import Call, CallLeg, PhoneNumber, SipConnection
from hailhq.core.providers.voice.base import CarrierNotConfigured, LegCost
from sqlalchemy import select, update

NOW = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)


async def _call(
    session, provider: str = "telnyx", e164: str = "+14155550100"
) -> uuid.UUID:
    org = uuid.uuid4()
    extra: dict = {}
    if provider == "pbx":
        conn = SipConnection(
            organization_id=org,
            label="Main office",
            inbound_username="hail-aabbccddeeff",
            encrypted_inbound_password="token",
            default_region="US",
        )
        session.add(conn)
        await session.flush()
        extra = {"sip_connection_id": conn.id, "capabilities": ["voice"]}
    number = PhoneNumber(
        organization_id=org,
        e164=e164,
        country_code="US",
        number_type="local",
        provider=provider,
        provisioning_state="active",
        **extra,
    )
    session.add(number)
    await session.flush()
    call = Call(
        organization_id=org,
        to_number_id=number.id,
        from_e164="+33612345678",
        to_e164=e164,
        direction="inbound",
        status="completed",
        end_reason="normal_hangup",
        provider=provider,
        voice_config={},
    )
    session.add(call)
    await session.commit()
    return call.id


def _leg(**kw) -> LegRecord:
    return LegRecord(
        **{
            "role": "call",
            "direction": "inbound",
            "sip_call_id": "sip-1",
            "carrier_call_id": None,
            "to_e164": "+14155550100",
            "joined_at": NOW - timedelta(minutes=10),
            "answered_at": NOW - timedelta(minutes=10),
            "left_at": NOW - timedelta(minutes=5),
            **kw,
        }
    )


async def _legs(session) -> list[CallLeg]:
    session.expire_all()
    return list(
        (
            await session.execute(
                select(CallLeg).order_by(CallLeg.joined_at, CallLeg.sip_call_id)
            )
        ).scalars()
    )


@pytest.fixture()
def lookups(monkeypatch):
    """Replace each carrier's lookup; returns the per-provider answers."""
    answers: dict[str, object] = {}
    seen: dict[str, list] = {}

    def fake(provider):
        async def lookup(refs):
            seen.setdefault(provider, []).extend(refs)
            answer = answers.get(provider, {})
            if isinstance(answer, Exception):
                raise answer
            result = answer(refs) if callable(answer) else answer
            return await result if inspect.isawaitable(result) else result

        return lookup

    for name, entry in carrier_routing.CARRIERS.items():
        monkeypatch.setitem(
            carrier_routing.CARRIERS, name, replace(entry, leg_costs=fake(name))
        )
    return answers, seen


async def test_record_call_legs_stores_each_leg_once(async_session):
    call_id = await _call(async_session)
    legs = [
        _leg(),
        _leg(
            role="handover",
            direction="outbound",
            sip_call_id="sip-2",
            to_e164="+33698765432",
            answered_at=None,
        ),
    ]
    await record_call_legs(call_id, legs)
    await record_call_legs(call_id, legs)  # a second shutdown path
    rows = await _legs(async_session)
    assert [(r.role, r.direction, r.provider, r.sip_call_id) for r in rows] == [
        ("call", "inbound", "telnyx", "sip-1"),
        ("handover", "outbound", "telnyx", "sip-2"),
    ]
    assert {r.cost_status for r in rows} == {"pending"}
    assert rows[1].answered_at is None


async def test_record_call_legs_fails_open(async_session):
    # An unknown call writes nothing and raises nothing.
    await record_call_legs(uuid.uuid4(), [_leg()])
    assert await _legs(async_session) == []


async def test_pass_stores_found_costs(async_session, lookups):
    answers, seen = lookups
    call_id = await _call(async_session)
    await record_call_legs(call_id, [_leg(), _leg(sip_call_id="sip-2")])
    first = (await _legs(async_session))[0]
    answers["telnyx"] = {first.id: LegCost(Decimal("0.0128"), 240, Decimal("0.0032"))}

    assert await fetch_leg_costs(NOW) == 1
    found, waiting = await _legs(async_session)
    assert (found.cost_status, found.cost_usd, found.billed_seconds) == (
        "found",
        Decimal("0.0128"),
        240,
    )
    assert found.usd_per_minute == Decimal("0.0032")
    assert (waiting.cost_status, waiting.cost_checked_at) == ("pending", NOW)
    assert [r.sip_call_id for r in seen["telnyx"]] == ["sip-1", "sip-2"]


async def test_pass_waits_for_the_carrier_record(async_session, lookups):
    _, seen = lookups
    call_id = await _call(async_session)
    # Ended 1 minute ago: inside the settle window.
    await record_call_legs(call_id, [_leg(left_at=NOW - timedelta(minutes=1))])
    assert await fetch_leg_costs(NOW) == 0
    assert seen == {}


async def test_pass_rechecks_only_after_the_interval(async_session, lookups):
    _, seen = lookups
    call_id = await _call(async_session)
    await record_call_legs(call_id, [_leg()])
    await fetch_leg_costs(NOW)
    await fetch_leg_costs(NOW + timedelta(minutes=5))
    assert len(seen["telnyx"]) == 1
    await fetch_leg_costs(NOW + call_legs.RECHECK_EVERY + timedelta(seconds=1))
    assert len(seen["telnyx"]) == 2


async def test_pass_gives_up_after_the_window(async_session, lookups):
    answers, _ = lookups
    answers["telnyx"] = {}
    call_id = await _call(async_session)
    await record_call_legs(call_id, [_leg()])
    later = NOW + call_legs.GIVE_UP_AFTER
    await fetch_leg_costs(later)
    (leg,) = await _legs(async_session)
    assert (leg.cost_status, leg.cost_usd, leg.cost_checked_at) == (
        "missing",
        None,
        later,
    )


async def test_pass_survives_an_unconfigured_carrier(async_session, lookups):
    answers, _ = lookups
    answers["telnyx"] = CarrierNotConfigured("no key")
    call_id = await _call(async_session)
    await record_call_legs(call_id, [_leg()])
    assert await fetch_leg_costs(NOW) == 0
    (leg,) = await _legs(async_session)
    assert (leg.cost_status, leg.cost_checked_at) == ("pending", NOW)


@pytest.mark.parametrize(
    "answer", [RuntimeError("carrier down"), CarrierNotConfigured("no key")]
)
async def test_an_outage_gives_up_after_the_window_too(async_session, lookups, answer):
    # No cost after the window, for any reason: billing falls back to a rate.
    answers, _ = lookups
    answers["telnyx"] = answer
    await record_call_legs(await _call(async_session), [_leg()])
    await fetch_leg_costs(NOW + call_legs.GIVE_UP_AFTER)
    (leg,) = await _legs(async_session)
    assert leg.cost_status == "missing"


async def test_unpriceable_legs_are_missing_at_record_time(async_session, lookups):
    twilio = await _call(async_session, "twilio")
    didww = await _call(async_session, "didww", "+14155550101")
    telnyx = await _call(async_session, "telnyx", "+14155550102")
    await record_call_legs(twilio, [_leg(sip_call_id="a", carrier_call_id=None)])
    await record_call_legs(didww, [_leg(sip_call_id="b", direction="inbound")])
    await record_call_legs(telnyx, [_leg(sip_call_id=None)])
    assert {leg.cost_status for leg in await _legs(async_session)} == {"missing"}


async def test_pass_groups_legs_by_carrier(async_session, lookups):
    _, seen = lookups
    await record_call_legs(
        await _call(async_session, "twilio"), [_leg(carrier_call_id="CA1")]
    )
    didww = await _call(async_session, "didww", "+14155550101")
    await record_call_legs(didww, [_leg(direction="outbound")])
    await fetch_leg_costs(NOW)
    assert sorted(seen) == ["didww", "twilio"]


async def test_a_second_pass_skips_claimed_legs(async_session, lookups):
    # Another api instance runs a pass while this one waits on the carrier.
    answers, seen = lookups
    nested: list[int] = []

    async def slow_carrier(refs):
        nested.append(await fetch_leg_costs(NOW))
        return {}

    answers["telnyx"] = slow_carrier
    await record_call_legs(await _call(async_session), [_leg()])
    await fetch_leg_costs(NOW)
    assert nested == [0]
    assert len(seen["telnyx"]) == 1


async def test_new_legs_go_before_legs_already_asked(
    async_session, lookups, monkeypatch
):
    # Legs a carrier keeps failing on must not fill every batch.
    monkeypatch.setattr(call_legs, "BATCH", 1)
    _, seen = lookups
    old_call = await _call(async_session)
    await record_call_legs(
        old_call,
        [
            _leg(
                sip_call_id="old",
                joined_at=NOW - timedelta(hours=2),
                left_at=NOW - timedelta(hours=1),
            )
        ],
    )
    await fetch_leg_costs(NOW - call_legs.RECHECK_EVERY * 2)
    assert [ref.sip_call_id for ref in seen["telnyx"]] == ["old"]
    new_call = await _call(async_session, e164="+14155550199")
    await record_call_legs(new_call, [_leg(sip_call_id="new")])
    seen.clear()
    await fetch_leg_costs(NOW)
    assert [ref.sip_call_id for ref in seen["telnyx"]] == ["new"]


async def test_carriers_are_asked_at_the_same_time(async_session, lookups):
    answers, _ = lookups
    both_waiting = asyncio.Event()
    waiting: list[str] = []

    def waits(name):
        async def lookup(_refs):
            waiting.append(name)
            if len(waiting) == 2:
                both_waiting.set()
            await asyncio.wait_for(both_waiting.wait(), timeout=2)
            return {}

        return lookup

    answers["twilio"], answers["telnyx"] = waits("twilio"), waits("telnyx")
    twilio = await _call(async_session, "twilio")
    await record_call_legs(twilio, [_leg(carrier_call_id="CA1")])
    telnyx = await _call(async_session, "telnyx", "+14155550101")
    await record_call_legs(telnyx, [_leg()])
    await fetch_leg_costs(NOW)
    assert sorted(waiting) == ["telnyx", "twilio"]


async def test_pbx_legs_are_found_at_zero(async_session):
    call_id = await _call(async_session, provider="pbx")
    t0 = NOW - timedelta(hours=1)
    leg_call = _leg(
        sip_call_id="SCL_1",
        joined_at=t0,
        answered_at=t0,
        left_at=t0 + timedelta(seconds=180),
    )
    leg_handover = _leg(
        role="handover",
        direction="outbound",
        sip_call_id="SCL_2",
        to_e164="800",
        joined_at=t0 + timedelta(seconds=60),
        answered_at=t0 + timedelta(seconds=70),
        left_at=t0 + timedelta(seconds=130),
    )
    await record_call_legs(call_id, [leg_call, leg_handover])
    rows = {r.role: r for r in await _legs(async_session)}
    assert {(r.provider, r.cost_status, r.cost_usd) for r in rows.values()} == {
        ("pbx", "found", Decimal(0))
    }
    assert {r.usd_per_minute for r in rows.values()} == {Decimal(0)}
    assert all(r.cost_checked_at is not None for r in rows.values())
    assert rows["handover"].answered_at == t0 + timedelta(seconds=70)
    assert rows["handover"].left_at == t0 + timedelta(seconds=130)
    assert rows["handover"].to_e164 == "800"
    # Never asked of a carrier.
    assert await fetch_leg_costs(now=NOW) == 0


# Live forward legs (call flow forward rings) ---------------------------------

TARGET = "+14155550161"


async def _live_call(session, provider: str = "telnyx") -> uuid.UUID:
    call_id = await _call(session, provider)
    await session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(status="in_progress", end_reason=None)
    )
    await session.commit()
    return call_id


async def test_open_live_leg_then_record_updates_same_row(async_session):
    call_id = await _live_call(async_session)
    row_id = await open_live_leg(call_id, TARGET)
    assert row_id is not None
    [row] = await _legs(async_session)
    assert (row.id, row.role, row.direction, row.to_e164) == (
        row_id,
        "forward",
        "outbound",
        TARGET,
    )
    assert row.left_at is None
    await record_call_legs(
        call_id,
        [
            _leg(),
            _leg(
                role="forward",
                direction="outbound",
                sip_call_id="sip-fwd",
                to_e164=TARGET,
                row_id=row_id,
            ),
        ],
    )
    rows = await _legs(async_session)
    assert len(rows) == 2
    forward = next(r for r in rows if r.role == "forward")
    assert forward.id == row_id
    assert forward.sip_call_id == "sip-fwd"
    assert forward.left_at == NOW - timedelta(minutes=5)
    assert forward.cost_status == "pending"


async def test_live_leg_never_priced_while_open(async_session, lookups):
    _, seen = lookups
    call_id = await _live_call(async_session)
    await open_live_leg(call_id, TARGET)
    [row] = await _legs(async_session)
    assert row.cost_status == "missing"
    assert await fetch_leg_costs(datetime.now(timezone.utc) + timedelta(hours=1)) == 0
    assert seen == {}


async def test_open_live_leg_fails_open(async_session):
    assert await open_live_leg(uuid.uuid4(), TARGET) is None
    await close_live_leg(uuid.uuid4())  # no row: no error


async def test_phone_on_live_forward_any_workspace(async_session):
    call_id = await _live_call(async_session)
    await open_live_leg(call_id, TARGET)
    # A call of any workspace finds it.
    assert await phone_on_live_forward(async_session, TARGET) is True
    assert await phone_on_live_forward(async_session, "+14155550162") is False


async def test_phone_on_live_forward_ignores_closed_call(async_session):
    # A worker crashed: its row stays open, the sweeper closes the call.
    call_id = await _live_call(async_session)
    await open_live_leg(call_id, TARGET)
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(status="failed", end_reason="sweeper_timeout")
    )
    await async_session.commit()
    assert await phone_on_live_forward(async_session, TARGET) is False


async def test_phone_on_live_forward_false_after_close_live_leg_while_call_in_progress(
    async_session,
):
    call_id = await _live_call(async_session)
    row_id = await open_live_leg(call_id, TARGET)
    await close_live_leg(row_id)
    assert await phone_on_live_forward(async_session, TARGET) is False
    [row] = await _legs(async_session)
    assert row.left_at is not None
