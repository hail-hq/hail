"""The number a workspace keeps in its cart (hailhq.core.number_holds):
``/numbers/hold``, the search that leaves it out and the purchase."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from hailhq.api.number_orders import RetryableError, acquire_offer
from hailhq.core.models import NumberHold, NumberOffer, PhoneNumber, SipConnection
from hailhq.core.number_holds import (
    CHECKOUT_HOLD_FOR,
    HOLD_FOR,
    LONGEST_HOLD,
    _lock_cart,
    current_hold,
    end_hold,
    extend_hold,
    hold_number,
    lock_number,
)
from hailhq.core.number_offers import CarrierOffer
from hailhq.core.providers.voice.base import CarrierPreOrderError

from .conftest import insert_org_and_key

WIRE = "hailhq.core.providers.telnyx.TelnyxClient.request"


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def _quote(db, org, e164="+12025550111", provider="telnyx", **kw) -> NumberOffer:
    expires = kw.pop("expires_at", datetime.now(timezone.utc) + timedelta(minutes=10))
    offer = CarrierOffer(
        provider=provider,
        e164=e164,
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        monthly_cents=100,
        setup_cents=0,
        readiness=kw.pop("readiness", "ready"),
        **kw,
    )
    row = NumberOffer(
        organization_id=org, offer=offer.model_dump(mode="json"), expires_at=expires
    )
    db.add(row)
    await db.commit()
    return row


async def _hold(client, key, quote, status=200):
    r = await client.put(
        "/numbers/hold", json={"quote_id": str(quote.id)}, headers=_auth(key)
    )
    assert r.status_code == status, r.text
    return r.json()


def _reserved(minutes=30, rid="11111111-1111-4111-8111-111111111111"):
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    return {
        "data": {
            "id": rid,
            "phone_numbers": [{"status": "success", "expired_at": until.isoformat()}],
        }
    }


async def _end(db, org) -> NumberHold:
    """The hold's time ran out."""
    db.expire_all()
    hold = await db.get(NumberHold, org)
    hold.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db.commit()
    return hold


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    # A carrier plug-in made with this key must not stay for other tests.
    monkeypatch.setattr("hailhq.core.providers.verification._INSTANCES", {})
    request = AsyncMock(return_value=_reserved())
    monkeypatch.setattr(WIRE, request)
    return request


async def test_hold_is_reserved_at_the_carrier_and_never_starts_over(
    client, async_session, org_and_key, wire
):
    org, _, key = org_and_key
    empty = await client.get("/numbers/hold", headers=_auth(key))
    assert empty.json() == {"hold": None}

    made = await _hold(client, key, await _quote(async_session, org))
    assert made["active"] and made["exclusive"]
    assert HOLD_FOR.seconds - 30 < made["seconds_left"] <= HOLD_FOR.seconds
    method, path = wire.await_args.args
    assert (method, path) == ("POST", "/number_reservations")

    # A newer quote of the same number: the same time, no second reservation.
    again = await _hold(client, key, await _quote(async_session, org))
    assert again["expires_at"] == made["expires_at"]
    read = (await client.get("/numbers/hold", headers=_auth(key))).json()["hold"]
    assert read["expires_at"] == made["expires_at"]
    assert wire.await_count == 1


@pytest.mark.parametrize(
    "answer",
    [
        RuntimeError("carrier is down"),
        {"data": {"id": "x", "phone_numbers": [{"status": "failure"}]}},
        {"data": {"id": "x", "phone_numbers": []}},
    ],
)
async def test_a_carrier_that_does_not_reserve_leaves_hails_hold(
    client, async_session, org_and_key, wire, answer
):
    org, _, key = org_and_key
    if isinstance(answer, Exception):
        wire.side_effect = answer
    else:
        wire.return_value = answer
    made = await _hold(client, key, await _quote(async_session, org))
    assert made["active"] and not made["exclusive"]


async def test_a_carrier_with_no_reservation_is_never_called_exclusive(
    client, async_session, org_and_key, wire
):
    org, _, key = org_and_key
    for provider in ("twilio", "didww"):
        quote = await _quote(
            async_session, org, f"+1202555010{len(provider)}", provider
        )
        made = await _hold(client, key, quote)
        assert made["active"] and not made["exclusive"]
    wire.assert_not_awaited()


async def test_other_workspaces_are_not_offered_a_held_number(
    client, async_session, org_and_key, wire, monkeypatch
):
    org, _, key = org_and_key
    other, _, other_key = await insert_org_and_key(async_session)
    quote = await _quote(async_session, org)
    await _hold(client, key, quote)
    offer = CarrierOffer.model_validate(quote.offer)
    monkeypatch.setattr(
        "hailhq.api.routes.numbers.discover_offers",
        # A fresh copy each time: the route writes on the offers.
        AsyncMock(side_effect=lambda *a, **k: ([offer.model_copy()], [])),
    )

    async def offered(k: str) -> list[str]:
        r = await client.post(
            "/numbers/quotes",
            headers=_auth(k),
            json={
                "country_code": "US",
                "number_type": "local",
                "capabilities": ["voice"],
            },
        )
        assert r.status_code == 200, r.text
        return [o["e164"] for o in r.json()["offers"]]

    assert await offered(key) == [offer.e164]
    assert await offered(other_key) == []
    await _hold(client, other_key, await _quote(async_session, other), 409)
    # Its time is over: on sale for everyone.
    await _end(async_session, org)
    assert await offered(other_key) == [offer.e164]


async def test_the_next_workspace_goes_on_with_the_carriers_reservation(
    client, async_session, org_and_key, wire
):
    """The carrier refuses a second reservation of a number Hail reserved."""
    org, _, key = org_and_key
    other, _, other_key = await insert_org_and_key(async_session)
    await _hold(client, key, await _quote(async_session, org))
    await _end(async_session, org)
    taken = await _hold(client, other_key, await _quote(async_session, other))
    assert taken["active"] and taken["exclusive"]
    assert wire.await_count == 1
    # The first workspace still reads that its own hold ended.
    read = (await client.get("/numbers/hold", headers=_auth(key))).json()["hold"]
    assert read["active"] is False and read["seconds_left"] == 0
    assert read["exclusive"] is False
    await _hold(client, key, await _quote(async_session, org), 409)


async def test_another_pick_gives_the_first_number_back(
    client, async_session, org_and_key, wire
):
    org, _, key = org_and_key
    other, _, other_key = await insert_org_and_key(async_session)
    await _hold(client, key, await _quote(async_session, org))
    await _hold(client, key, await _quote(async_session, org, "+12025550112"))
    await _hold(client, other_key, await _quote(async_session, other))
    await _hold(
        client, other_key, await _quote(async_session, other, "+12025550112"), 409
    )


async def test_release_and_hold_again(client, async_session, org_and_key, wire):
    org, _, key = org_and_key
    await _hold(client, key, await _quote(async_session, org))
    for _ in range(2):
        r = await client.delete("/numbers/hold", headers=_auth(key))
        assert r.status_code == 204
    read = (await client.get("/numbers/hold", headers=_auth(key))).json()["hold"]
    assert read["active"] is False
    again = await _hold(client, key, await _quote(async_session, org))
    assert again["active"] and again["seconds_left"] > HOLD_FOR.seconds - 30


async def test_checkout_keeps_the_number_longer(
    client, async_session, org_and_key, wire
):
    org, _, key = org_and_key
    quote = await _quote(async_session, org)
    e164 = quote.offer["e164"]

    async def extend(number: str, status: int = 200) -> dict:
        r = await client.post(
            "/numbers/hold/extend", json={"e164": number}, headers=_auth(key)
        )
        assert r.status_code == status, r.text
        return r.json()

    await extend(e164, 409)
    await _hold(client, key, quote)
    await extend("+12025550199", 409)
    wire.return_value = _reserved(60)
    kept = await extend(e164)
    assert kept["seconds_left"] > CHECKOUT_HOLD_FOR.seconds - 30
    assert kept["exclusive"]
    assert wire.await_args.args[1].endswith("/actions/extend")
    # Long enough at the carrier already: not asked for more.
    await extend(e164)
    assert wire.await_count == 2
    await _end(async_session, org)
    await extend(e164, 409)


@pytest.mark.parametrize(
    "fields,status",
    [
        ({"readiness": "verification_required", "subject_types": ["person"]}, 422),
        ({"by_request": True}, 422),
        ({"expires_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}, 409),
    ],
)
async def test_only_a_number_for_sale_now_is_held(
    client, async_session, org_and_key, wire, fields, status
):
    org, _, key = org_and_key
    await _hold(client, key, await _quote(async_session, org, **fields), status)
    wire.assert_not_awaited()


async def test_a_quote_of_another_workspace_or_a_bought_number(
    client, async_session, org_and_key, wire
):
    org, _, key = org_and_key
    other, _, _ = await insert_org_and_key(async_session)
    await _hold(client, key, await _quote(async_session, other), 404)
    async_session.add(
        PhoneNumber(
            id=uuid4(),
            organization_id=other,
            e164="+12025550111",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="telnyx",
            provisioning_state="active",
        )
    )
    await async_session.commit()
    await _hold(client, key, await _quote(async_session, org), 409)


async def _buy(db, org, quote, monkeypatch, refused=None):
    offer = CarrierOffer.model_validate(quote.offer)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr(
        "hailhq.core.providers.voice.telnyx.place_number_order",
        AsyncMock(return_value=str(uuid4()), side_effect=refused),
    )
    return await acquire_offer(
        db, org, quote.id, country="US", kind="local", billed=False
    )


async def test_only_the_holder_buys_a_held_number(
    client, async_session, org_and_key, wire, monkeypatch
):
    org, _, key = org_and_key
    other, _, _ = await insert_org_and_key(async_session)
    await _hold(client, key, await _quote(async_session, org))
    # Not kept under the idempotency key, and a purchase that waits for an
    # approval does not skip the number: it is free again in minutes.
    with pytest.raises(RetryableError) as refused:
        await _buy(
            async_session, other, await _quote(async_session, other), monkeypatch
        )
    assert refused.value.status_code == 409
    await async_session.rollback()
    # Bought with a newer quote than the one it was held with.
    bought = await _buy(
        async_session, org, await _quote(async_session, org), monkeypatch
    )
    assert bought.organization_id == org
    read = (await client.get("/numbers/hold", headers=_auth(key))).json()
    assert read == {"hold": None}


@pytest.mark.parametrize("status,kept", [(429, True), (503, True), (410, False)])
async def test_a_failed_order_keeps_the_hold_while_the_number_is_there(
    client, async_session, org_and_key, wire, monkeypatch, status, kept
):
    org, _, key = org_and_key
    await _hold(client, key, await _quote(async_session, org))
    bought = await _buy(
        async_session,
        org,
        await _quote(async_session, org),
        monkeypatch,
        CarrierPreOrderError(status),
    )
    assert bought.provisioning_state == "failed"
    read = (await client.get("/numbers/hold", headers=_auth(key))).json()["hold"]
    assert bool(read) is kept


async def test_buying_needs_no_hold(async_session, org_and_key, wire, monkeypatch):
    org, _, _ = org_and_key
    bought = await _buy(
        async_session, org, await _quote(async_session, org), monkeypatch
    )
    assert bought.e164 == "+12025550111"


@pytest.mark.parametrize("minute,hour", [(2, 100), (100, 2)])
async def test_one_workspace_cannot_go_through_the_stock(
    client, async_session, org_and_key, wire, monkeypatch, minute, hour
):
    monkeypatch.setattr("hailhq.api.routes.number_holds._PER_MINUTE", minute)
    monkeypatch.setattr("hailhq.api.routes.number_holds._PER_HOUR", hour)
    org, _, key = org_and_key
    for n, status in enumerate((200, 200, 429)):
        quote = await _quote(async_session, org, f"+1202555010{n}")
        await _hold(client, key, quote, status)


async def test_picking_does_not_use_up_the_checkout_limit(
    client, async_session, org_and_key, wire, monkeypatch
):
    monkeypatch.setattr("hailhq.api.routes.number_holds._PER_MINUTE", 1)
    org, _, key = org_and_key
    quote = await _quote(async_session, org)
    await _hold(client, key, quote)
    await _hold(client, key, quote, 429)
    r = await client.post(
        "/numbers/hold/extend",
        json={"e164": quote.offer["e164"]},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text


async def test_checkout_reserves_long_enough_after_a_failed_reservation(
    client, async_session, org_and_key, wire
):
    """A new reservation is shorter than a checkout: it is extended at once."""
    org, _, key = org_and_key
    quote = await _quote(async_session, org)
    wire.side_effect = RuntimeError("carrier is down")
    assert not (await _hold(client, key, quote))["exclusive"]
    wire.side_effect = [_reserved(30), _reserved(60)]
    r = await client.post(
        "/numbers/hold/extend",
        json={"e164": quote.offer["e164"]},
        headers=_auth(key),
    )
    assert r.json()["exclusive"]
    assert wire.await_args.args[1].endswith("/actions/extend")


async def test_checkout_extends_a_reservation_about_to_end_twice(
    client, async_session, org_and_key, wire
):
    org, _, key = org_and_key
    quote = await _quote(async_session, org)
    e164 = quote.offer["e164"]
    wire.return_value = _reserved(11)
    await _hold(client, key, quote)
    async_session.expire_all()
    hold = await async_session.get(NumberHold, org)
    hold.reserved_until = datetime.now(timezone.utc) + timedelta(minutes=1)
    await async_session.commit()
    wire.side_effect = [_reserved(31), _reserved(61)]
    r = await client.post(
        "/numbers/hold/extend",
        json={"e164": e164},
        headers=_auth(key),
    )
    assert r.json()["exclusive"]
    assert wire.await_count == 3


async def test_a_hold_cannot_be_made_longer_for_ever(
    client, async_session, org_and_key, wire
):
    org, _, key = org_and_key
    quote = await _quote(async_session, org)
    e164 = quote.offer["e164"]
    await _hold(client, key, quote)
    async_session.expire_all()
    hold = await async_session.get(NumberHold, org)
    hold.created_at = datetime.now(timezone.utc) - LONGEST_HOLD
    await async_session.commit()
    r = await client.post(
        "/numbers/hold/extend", json={"e164": e164}, headers=_auth(key)
    )
    assert r.status_code == 409
    # The time that is left stays.
    read = (await client.get("/numbers/hold", headers=_auth(key))).json()["hold"]
    assert read["active"]


async def test_extend_waits_for_the_numbers_lock(
    async_session, org_and_key, wire, session_factory
):
    """A hold that ends while another workspace takes the number stays ended."""
    org, _, _ = org_and_key
    quote = await _quote(async_session, org)
    e164 = quote.offer["e164"]
    await hold_number(async_session, org, quote)
    async with session_factory() as taking:
        await lock_number(taking, e164)
        extending = asyncio.create_task(extend_hold(async_session, org, e164))
        await asyncio.sleep(0.5)
        assert not extending.done()
        hold = await current_hold(taking, org)
        hold.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await taking.commit()
    assert await extending is None


async def test_extend_refuses_when_another_number_was_picked_meanwhile(
    async_session, org_and_key, wire, session_factory
):
    org, _, _ = org_and_key
    quote = await _quote(async_session, org)
    other = await _quote(async_session, org, "+12025550112", "twilio")
    await hold_number(async_session, org, quote)

    async def pick_another(*_, **__):
        async with session_factory() as picking:
            await hold_number(picking, org, other)
        return _reserved(60)

    wire.side_effect = pick_another
    assert await extend_hold(async_session, org, quote.offer["e164"]) is None


@pytest.mark.parametrize("carrier_answers", [True, False])
async def test_hold_says_when_it_was_given_back_meanwhile(
    client, async_session, org_and_key, wire, session_factory, carrier_answers
):
    org, _, key = org_and_key
    quote = await _quote(async_session, org)

    async def give_back(*_, **__):
        async with session_factory() as ending:
            await end_hold(ending, org)
        if not carrier_answers:
            raise RuntimeError("carrier is down")
        return _reserved()

    wire.side_effect = give_back
    assert (await _hold(client, key, quote))["active"] is False


async def test_an_unchecked_phone_system_claim_does_not_stop_a_hold(
    client, async_session, org_and_key, wire
):
    """A purchase takes the place of such a claim, so a hold is allowed."""
    org, _, key = org_and_key
    other, _, _ = await insert_org_and_key(async_session)
    connection = SipConnection(
        organization_id=other,
        label="Main office",
        inbound_username="hail-aabbccddeeff",
        encrypted_inbound_password="token",
        default_region="US",
    )
    async_session.add(connection)
    await async_session.flush()
    async_session.add(
        PhoneNumber(
            organization_id=other,
            e164="+12025550111",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="pbx",
            sip_connection_id=connection.id,
            provisioning_state="unverified",
        )
    )
    await async_session.commit()
    await _hold(client, key, await _quote(async_session, org))


async def test_a_plain_look_goes_past_a_held_number(
    client, async_session, org_and_key, wire, monkeypatch
):
    org, _, key = org_and_key
    _, _, other_key = await insert_org_and_key(async_session)
    quote = await _quote(async_session, org)
    await _hold(client, key, quote)
    first = CarrierOffer.model_validate(quote.offer)
    stock = [
        first,
        *(first.model_copy(update={"e164": f"+1202555012{n}"}) for n in (0, 1)),
    ]

    async def discover(_org, _country, kind, *_, count=None, **__):
        found = stock if kind == "local" else []
        return [o.model_copy() for o in found[: count or 1]], []

    monkeypatch.setattr("hailhq.api.routes.numbers.discover_offers", discover)
    r = await client.post(
        "/numbers/quotes",
        headers=_auth(other_key),
        json={"country_code": "US", "capabilities": ["voice"]},
    )
    assert [o["e164"] for o in r.json()["offers"]] == ["+12025550120"]


@pytest.mark.parametrize("search", [{}, {"number_type": "local"}])
async def test_held_numbers_never_hide_the_ones_still_for_sale(
    client, async_session, org_and_key, wire, monkeypatch, search
):
    """More numbers on hold than a carrier is asked for in one search."""
    org, _, key = org_and_key
    first = CarrierOffer.model_validate((await _quote(async_session, org)).offer)
    stock = [first.model_copy(update={"e164": f"+120255502{n:02}"}) for n in range(40)]
    for o in stock[:12]:
        async_session.add(
            NumberHold(
                organization_id=uuid4(),
                e164=o.e164,
                country_code="US",
                number_type="local",
                provider="telnyx",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
        )
    await async_session.commit()

    async def discover(_org, _country, kind, *_, count=None, **__):
        found = stock if kind == "local" else []
        return [o.model_copy() for o in found[: count or 1]], []

    monkeypatch.setattr("hailhq.api.routes.numbers.discover_offers", discover)
    r = await client.post(
        "/numbers/quotes",
        headers=_auth(key),
        json={"country_code": "US", "capabilities": ["voice"], **search},
    )
    shown = 10 if search else 1
    assert [o["e164"] for o in r.json()["offers"]] == [
        o.e164 for o in stock[12 : 12 + shown]
    ]


async def test_a_plain_look_says_when_the_further_search_failed(
    client, async_session, org_and_key, wire, monkeypatch
):
    org, _, key = org_and_key
    _, _, other_key = await insert_org_and_key(async_session)
    quote = await _quote(async_session, org)
    await _hold(client, key, quote)
    held = CarrierOffer.model_validate(quote.offer)

    async def discover(_org, _country, kind, *_, count=None, **__):
        if count is not None:
            return [], ["telnyx"]
        return ([held.model_copy()] if kind == "local" else []), []

    monkeypatch.setattr("hailhq.api.routes.numbers.discover_offers", discover)
    r = await client.post(
        "/numbers/quotes",
        headers=_auth(other_key),
        json={"country_code": "US", "capabilities": ["voice"]},
    )
    assert r.json()["offers"] == []
    assert r.json()["incomplete"] is True


async def test_a_purchase_waits_for_the_workspaces_hold_change(
    async_session, org_and_key, wire, monkeypatch, session_factory
):
    """A purchase deletes the hold: never under a request that changes it."""
    org, _, _ = org_and_key
    await hold_number(async_session, org, await _quote(async_session, org))
    quote = await _quote(async_session, org)
    async with session_factory() as changing:
        await _lock_cart(changing, org)
        buying = asyncio.create_task(_buy(async_session, org, quote, monkeypatch))
        await asyncio.sleep(0.5)
        assert not buying.done()
        hold = await current_hold(changing, org)
        hold.expires_at = datetime.now(timezone.utc) + CHECKOUT_HOLD_FOR
        await changing.commit()
    assert (await buying).e164 == "+12025550111"


async def test_a_refused_purchase_leaves_a_phone_system_claim(
    client, async_session, org_and_key, wire, monkeypatch
):
    org, _, key = org_and_key
    other, _, _ = await insert_org_and_key(async_session)
    await _hold(client, key, await _quote(async_session, org))
    gave_way = AsyncMock()
    monkeypatch.setattr("hailhq.api.number_orders._free_unchecked_claim", gave_way)
    with pytest.raises(RetryableError):
        await _buy(
            async_session, other, await _quote(async_session, other), monkeypatch
        )
    gave_way.assert_not_awaited()
