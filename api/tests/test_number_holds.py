"""The number a workspace keeps in its cart (hailhq.core.number_holds):
``/numbers/hold``, the search that leaves it out and the purchase."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from hailhq.api.number_orders import RetryableError, acquire_offer
from hailhq.core.models import NumberHold, NumberOffer, PhoneNumber
from hailhq.core.number_holds import CHECKOUT_HOLD_FOR, HOLD_FOR
from hailhq.core.number_offers import CarrierOffer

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


async def _buy(db, org, quote, monkeypatch):
    offer = CarrierOffer.model_validate(quote.offer)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr(
        "hailhq.core.providers.voice.telnyx.place_number_order",
        AsyncMock(return_value=str(uuid4())),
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
