"""Numbers Hail buys once their verification is approved
(hailhq.api.pending_purchases), and their routes."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from hailhq.api import number_orders, number_setup, pending_purchases
from hailhq.api.number_orders import (
    RetryableError,
    acquire_offer,
    finish_order,
    purge_expired_quotes,
    remind_short_of_funds,
)
from hailhq.core import verification_hold
from hailhq.core.billing import get_balance_cents
from hailhq.core.carrier_offer import Approval
from hailhq.core.models import (
    AccountCredit,
    CarrierVerification,
    NumberHold,
    NumberOffer,
    OnboardingSetup,
    PhoneNumber,
    SipConnection,
)
from hailhq.core.number_offers import CarrierOffer
from sqlalchemy import select

from .conftest import insert_org_and_key
from .test_verifications_api import (  # noqa: F401 (autouse fixture)
    _approved,
    _auth,
    pinned_catalog,
)

PICKED = "+447700900001"
OTHER = "+447700900002"


async def _credit(session, org, cents: int) -> None:
    session.add(
        AccountCredit(
            organization_id=org,
            kind="credit" if cents > 0 else "debit",
            channel="credit",
            amount_cents=cents,
            qty=1,
            ref=f"test:{uuid.uuid4()}",
            source="test",
        )
    )
    await session.commit()


def _offer(
    e164: str, *, monthly: int = 250, ready: bool = False, approvals=()
) -> CarrierOffer:
    return CarrierOffer(
        provider="twilio",
        e164=e164,
        country_code="GB",
        number_type="mobile",
        capabilities=["voice", "sms"],
        monthly_cents=monthly,
        setup_cents=0,
        readiness="ready" if ready else "verification_required",
        regulatory_friction="documents",
        subject_types=["person"],
        approvals=list(approvals),
    )


async def _quote(
    session, org, offer: CarrierOffer, *, expired: bool = False
) -> uuid.UUID:
    row = NumberOffer(
        organization_id=org,
        offer={**offer.model_dump(mode="json"), "requested_capabilities": ["voice"]},
        expires_at=datetime.now(timezone.utc)
        + (timedelta(days=-3) if expired else timedelta(minutes=10)),
    )
    session.add(row)
    await session.commit()
    return row.id


class _Twilio:
    """The verification plug-in, as far as a purchase reads it."""

    async def purchase_handle(self, refs: dict) -> dict:
        return {"verification_id": refs.get("bundle_sid")}


@pytest.fixture(autouse=True)
def no_wait_for_papers(monkeypatch):
    """The papers had their time to come: an approval the workspace has may
    buy at once. The wait has its own test."""
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(0))


@pytest.fixture()
def quiet(monkeypatch):
    """No pings to the website; the carrier's verification plug-in answers."""
    monkeypatch.setattr(
        pending_purchases,
        "get_verification_provider",
        lambda name, purpose="number": _Twilio(),
    )
    decided: list[str] = []
    monkeypatch.setattr(
        pending_purchases, "notify_verification_decided", decided.append
    )
    monkeypatch.setattr(
        "hailhq.api.number_orders.notify_balance_debited", lambda _o: None
    )
    monkeypatch.setattr("hailhq.api.number_orders.notify_number_ready", lambda _n: None)
    return decided


def _carrier(monkeypatch, live: list[CarrierOffer], at_purchase=None):
    """The carrier's live stock: every search sees ``live``; an exact search
    only that number. ``at_purchase``: what the purchase's own re-check sees
    instead. ``purchase.searches`` counts the pass's searches."""
    searches: list[dict] = []

    async def discover(org, country, kind, caps, e164=None, **kw):
        searches.append({"e164": e164, **kw})
        return ([o for o in live if e164 is None or o.e164 == e164], [])

    async def recheck(org, country, kind, caps, e164=None, **_kw):
        stock = live if at_purchase is None else at_purchase
        return ([o for o in stock if e164 is None or o.e164 == e164], [])

    monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    monkeypatch.setattr("hailhq.api.number_orders.discover_offers", recheck)
    purchase = AsyncMock(return_value="PN_gb_1")
    purchase.searches = searches
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.purchase_ordered_number", purchase
    )
    return purchase


async def _waiting(client, key, quote_id) -> dict:
    resp = await client.post(
        "/numbers/pending-purchases",
        json={"quote_id": str(quote_id), "subject_type": "person"},
        headers=_auth(key),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_create_list_cancel(client, async_session) -> None:
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    made = await _waiting(client, key, quote_id)
    assert made["state"] == "waiting"
    assert made["e164"] == PICKED
    assert made["agreed_cents"] == 250
    # Asking again, also from a new quote of the same number, returns it.
    again = await _waiting(
        client, key, await _quote(async_session, org, _offer(PICKED))
    )
    assert again["id"] == made["id"]
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    assert [p["id"] for p in listed["items"]] == [made["id"]]
    resp = await client.delete(
        f"/numbers/pending-purchases/{made['id']}", headers=_auth(key)
    )
    assert resp.status_code == 204
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    assert listed["items"] == []


async def test_create_refuses_wrong_subject(client, async_session) -> None:
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    resp = await client.post(
        "/numbers/pending-purchases",
        json={"quote_id": str(quote_id), "subject_type": "business"},
        headers=_auth(key),
    )
    assert resp.status_code == 422


async def test_waiting_quote_is_not_purged(client, async_session) -> None:
    org, _, key = await insert_org_and_key(async_session)
    kept = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, kept)
    gone = await _quote(async_session, org, _offer(OTHER), expired=True)
    await purge_expired_quotes()
    async_session.expire_all()
    assert await async_session.get(NumberOffer, kept) is not None
    assert await async_session.get(NumberOffer, gone) is None


async def test_a_bought_quote_stays_while_its_order_is_pending(
    client, async_session
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    kept = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, kept)
    number = PhoneNumber(
        organization_id=org,
        e164=PICKED,
        country_code="GB",
        number_type="mobile",
        provider="twilio",
        provisioning_state="pending",
    )
    async_session.add(number)
    await async_session.flush()
    row = await async_session.get(NumberOffer, kept)
    row.number_id = number.id
    row.expires_at = datetime.now(timezone.utc) - timedelta(days=30)
    await async_session.commit()
    await purge_expired_quotes()
    async_session.expire_all()
    assert await async_session.get(NumberOffer, kept) is not None


async def test_a_bought_quote_stays_while_the_setup_waits(
    client, async_session
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    kept = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, kept)
    number = PhoneNumber(
        organization_id=org,
        e164=PICKED,
        country_code="GB",
        number_type="mobile",
        provider="twilio",
        provisioning_state="active",
    )
    async_session.add(number)
    async_session.add(OnboardingSetup(organization_id=org, choices={}))
    await async_session.flush()
    row = await async_session.get(NumberOffer, kept)
    row.number_id = number.id
    row.expires_at = datetime.now(timezone.utc) - timedelta(days=30)
    await async_session.commit()
    await purge_expired_quotes()
    async_session.expire_all()
    # The setup still finds the number through it.
    assert await async_session.get(NumberOffer, kept) is not None
    setup = await async_session.get(OnboardingSetup, org)
    setup.applied_at = datetime.now(timezone.utc)
    await async_session.commit()
    await purge_expired_quotes()
    async_session.expire_all()
    assert await async_session.get(NumberOffer, kept) is None


async def test_never_a_number_another_waiting_purchase_picked(monkeypatch) -> None:
    picked = _offer(PICKED)
    theirs = _offer(OTHER, ready=True)

    async def discover(org, country, kind, caps, **kw):
        return ([] if kw.get("e164") else [theirs], [])

    monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    row = NumberOffer(
        organization_id=uuid.uuid4(),
        offer=picked.model_dump(mode="json"),
        buy_agreed_cents=10_000,
        buy_subject_type="person",
    )
    assert await pending_purchases._live_offer(row, picked, {}, {OTHER}) is None
    assert (await pending_purchases._live_offer(row, picked, {})).e164 == OTHER


async def test_a_carrier_down_for_the_hold_days_stops_the_purchase(
    client, async_session, monkeypatch, quiet
) -> None:
    decided: list[str] = []
    monkeypatch.setattr(
        pending_purchases, "notify_verification_decided", decided.append
    )
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    vid, _ = await _approved_with_hold(async_session, org, 250)
    long_ago = datetime.now(timezone.utc) - timedelta(days=31)
    (await async_session.get(CarrierVerification, vid)).approved_at = long_ago
    row = await async_session.get(NumberOffer, quote_id)
    row.buy_when_approved_at = long_ago
    row.offer = {**row.offer, "usable_since": long_ago.isoformat()}
    await async_session.commit()

    async def down(org, country, kind, caps, **kw):
        return ([], ["twilio"])

    monkeypatch.setattr(pending_purchases, "discover_offers", down)
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.buy_stopped_reason == "unavailable"
    assert decided == [str(vid)]


async def test_waits_until_approved(client, async_session, monkeypatch, quiet) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    purchase = _carrier(monkeypatch, [])
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_not_awaited()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)


def _approval_of(vid: uuid.UUID) -> Approval:
    return Approval(
        row_id=vid,
        subject_type="person",
        verification_id="BU_person",
        subject_name="Ada Lovelace",
    )


async def _approved_with_hold(session, org, hold: int) -> tuple[uuid.UUID, Approval]:
    vid = await _approved(session, org, "person", "BU_person", "Ada Lovelace")
    await _credit(session, org, hold)
    await verification_hold.place_hold(session, org, vid, hold, channel="voice")
    await session.commit()
    return vid, Approval(
        row_id=vid,
        subject_type="person",
        verification_id="BU_person",
        subject_name="Ada Lovelace",
    )


async def test_the_list_shows_the_credit_set_aside(client, async_session) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    await _approved_with_hold(async_session, org, 250)
    listed = await client.get("/numbers/pending-purchases", headers=_auth(key))
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["set_aside_cents"] == 250
    # A check with another carrier never pays for it.
    row = await async_session.get(NumberOffer, quote_id)
    row.offer = {**row.offer, "provider": "telnyx"}
    await async_session.commit()
    listed = await client.get("/numbers/pending-purchases", headers=_auth(key))
    assert listed.json()["items"][0]["set_aside_cents"] == 0


async def test_buys_picked_number_on_approval(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    vid, approval = await _approved_with_hold(async_session, org, 250)
    purchase = _carrier(
        monkeypatch,
        [
            _offer(OTHER, monthly=200, ready=True, approvals=[approval]),
            _offer(PICKED, ready=True, approvals=[approval]),
        ],
    )
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_awaited_once()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    number = await async_session.get(PhoneNumber, row.number_id)
    # The picked number, not the cheaper one beside it.
    assert number.e164 == PICKED
    assert number.provisioning_metadata["offer"]["verification_row_id"] == str(vid)
    # The hold paid for it: nothing more, nothing less.
    assert await verification_hold.open_hold_cents(async_session, org, vid) == 0
    assert await get_balance_cents(async_session, org) == 0
    # A second pass buys nothing more.
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_awaited_once()


async def test_buys_closest_when_picked_is_gone(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    _, approval = await _approved_with_hold(async_session, org, 250)
    _carrier(
        monkeypatch,
        [
            _offer("+447700900003", monthly=900, ready=True, approvals=[approval]),
            _offer(OTHER, monthly=240, ready=True, approvals=[approval]),
        ],
    )
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    number = await async_session.get(PhoneNumber, row.number_id)
    # Never above the agreed price.
    assert number.e164 == OTHER


async def test_closest_is_never_one_another_workspace_holds(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    _, approval = await _approved_with_hold(async_session, org, 250)
    held = "+447700900003"
    async_session.add(
        NumberHold(
            organization_id=uuid.uuid4(),
            e164=held,
            country_code="GB",
            number_type="mobile",
            provider="twilio",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
    )
    await async_session.commit()
    _carrier(
        monkeypatch,
        [
            _offer(held, monthly=200, ready=True, approvals=[approval]),
            _offer(OTHER, monthly=240, ready=True, approvals=[approval]),
        ],
    )
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    number = await async_session.get(PhoneNumber, row.number_id)
    assert number.e164 == OTHER


async def test_picked_not_found_again_after_approval_charges_nothing(
    client, async_session, monkeypatch, quiet
) -> None:
    """Approved, but the carrier does not show the picked number any more,
    or not to the purchase's own check: nothing is bought, no money moves,
    and it still waits."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    picked = _offer(PICKED).model_copy(update={"locality": "Leeds"})
    quote_id = await _quote(async_session, org, picked, expired=True)
    await _waiting(client, key, quote_id)
    vid, approval = await _approved_with_hold(async_session, org, 250)
    ready = _offer(PICKED, ready=True, approvals=[approval])
    for live in ([], [ready]):
        purchase = _carrier(monkeypatch, live, at_purchase=[])
        row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
        row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        await async_session.commit()
        await pending_purchases.buy_one(async_session, quote_id)
        row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
        assert row.number_id is None
        assert pending_purchases.waiting(row)
        purchase.assert_not_awaited()
        held = await verification_hold.open_hold_cents(async_session, org, vid)
        assert held == 250
        # The number's own place helps the carrier find it again.
        exact = [s for s in purchase.searches if s["e164"]]
        assert [(s["e164"], s["city"]) for s in exact] == [(PICKED, "Leeds")]


async def test_never_a_close_number_that_needs_no_documents(
    client, async_session, monkeypatch, quiet
) -> None:
    """The approval's hold pays for the number: one that needs no documents
    would be paid in full beside it."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    await _approved_with_hold(async_session, org, 250)
    plain = _offer(OTHER, monthly=240, ready=True).model_copy(
        update={"subject_types": []}
    )
    purchase = _carrier(monkeypatch, [plain])
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.number_id is None
    purchase.assert_not_awaited()


async def test_stops_when_nothing_at_the_price(
    client, async_session, monkeypatch, quiet
) -> None:
    """Nothing at the agreed price: it searches again an hour later, and
    stops only after MAX_REFUSALS such passes."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    vid, approval = await _approved_with_hold(async_session, org, 250)
    purchase = _carrier(
        monkeypatch, [_offer(OTHER, monthly=900, ready=True, approvals=[approval])]
    )
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    assert row.expires_at > datetime.now(timezone.utc) + timedelta(minutes=30)
    for _ in range(pending_purchases.MAX_REFUSALS - 1):
        row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await async_session.commit()
        await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_not_awaited()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.buy_stopped_reason == "unavailable"
    # The website then emails the approval with the next step.
    assert quiet == [str(vid)]
    # The hold stays until the usual return (unused after approval).
    assert await verification_hold.open_hold_cents(async_session, org, vid) == 250


async def test_a_refused_number_is_skipped_next_time(
    client, async_session, monkeypatch, quiet
) -> None:
    """The picked number's offer changed at the purchase (a dearer monthly
    fee): the next pass, which sees the new price, buys the closest one."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    _, approval = await _approved_with_hold(async_session, org, 250)
    stock = [
        _offer(PICKED, ready=True, approvals=[approval]),
        _offer(OTHER, monthly=240, ready=True, approvals=[approval]),
    ]
    purchase = _carrier(
        monkeypatch,
        stock,
        at_purchase=[stock[0].model_copy(update={"monthly_cents": 260}), stock[1]],
    )
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_not_awaited()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    # A changed offer is not skipped: one lookup may have missed it.
    assert PICKED not in row.offer.get("refused", [])
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await async_session.commit()
    stock[0] = stock[0].model_copy(update={"monthly_cents": 260})
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_awaited_once()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    number = await async_session.get(PhoneNumber, row.number_id)
    assert number.e164 == OTHER


async def test_plain_buy_of_a_held_quote_is_refused(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED, ready=True))
    await _waiting(client, key, quote_id)
    _carrier(monkeypatch, [_offer(PICKED, ready=True)])
    with pytest.raises(HTTPException) as refused:
        await acquire_offer(
            async_session, org, quote_id, country="GB", kind=None, billed=False
        )
    assert refused.value.status_code == 409


async def test_a_stopped_purchase_holding_the_pick_is_a_plain_quote_again(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED, ready=True))
    await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id)
    row.buy_stopped_at = datetime.now(timezone.utc)
    row.buy_stopped_reason = "credits"
    row.expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    await async_session.commit()
    _carrier(monkeypatch, [_offer(PICKED, ready=True)])
    try:
        await acquire_offer(
            async_session, org, quote_id, country="GB", kind=None, billed=False
        )
    except HTTPException as exc:
        assert exc.detail != number_orders.PURCHASE_HELD_DETAIL


async def test_short_credits_wait_for_top_up(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(
        async_session, org, _offer(PICKED, monthly=250), expired=True
    )
    await _waiting(client, key, quote_id)
    # The verification set aside less than the price (filed for a cheaper offer).
    _, approval = await _approved_with_hold(async_session, org, 100)
    purchase = _carrier(
        monkeypatch, [_offer(PICKED, monthly=250, ready=True, approvals=[approval])]
    )
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_not_awaited()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    # Marked for the top-up reminder email.
    assert row.short_of_funds_at is not None
    # No new carrier search until the live offer's time is over.
    searched = len(purchase.searches)
    await pending_purchases.buy_one(async_session, quote_id)
    assert len(purchase.searches) == searched
    await _credit(async_session, org, 150)
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await async_session.commit()
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_awaited_once()


async def test_expires_with_no_verification(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id)
    row.buy_when_approved_at = datetime.now(timezone.utc) - timedelta(
        days=pending_purchases.UNFILED_DAYS + 1
    )
    await async_session.commit()
    _carrier(monkeypatch, [])
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.buy_stopped_reason == "expired"


async def test_buys_with_the_approval_that_holds_the_credit(
    client, async_session, monkeypatch, quiet
) -> None:
    """Two approvals of the same buyer: the one whose filing set credit
    aside pays, so the purchase never stalls on 'more than one'."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    vid, approval = await _approved_with_hold(async_session, org, 250)
    other = await _approved(async_session, org, "person", "BU_other", "Grace Hopper")
    second = Approval(
        row_id=other,
        subject_type="person",
        verification_id="BU_other",
        subject_name="Grace Hopper",
    )
    purchase = _carrier(
        monkeypatch, [_offer(PICKED, ready=True, approvals=[second, approval])]
    )
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_awaited_once()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    number = await async_session.get(PhoneNumber, row.number_id)
    assert number.provisioning_metadata["offer"]["verification_row_id"] == str(vid)


async def test_a_place_the_carrier_cannot_read_goes_on_to_the_country(
    monkeypatch,
) -> None:
    picked = _offer(PICKED).model_copy(
        update={"number_type": "local", "locality": "Leeds", "region": "ENG"}
    )
    close = picked.model_copy(update={"e164": OTHER, "readiness": "ready"})

    async def discover(org, country, kind, caps, **kw):
        if kw.get("e164"):
            return ([], [])
        if kw.get("city"):
            return ([], ["twilio"])
        return ([close], [])

    monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    row = NumberOffer(
        organization_id=uuid.uuid4(),
        offer=picked.model_dump(mode="json"),
        buy_agreed_cents=10_000,
        buy_subject_type="person",
    )
    missed = {"city": pending_purchases.MAX_UNANSWERED_PLACE}
    found = await pending_purchases._live_offer(row, picked, {}, set(), missed)
    assert found.e164 == OTHER


async def test_an_unanswered_lookup_of_the_picked_number_waits(monkeypatch) -> None:
    picked = _offer(PICKED)
    close = _offer(OTHER, ready=True)

    async def discover(org, country, kind, caps, **kw):
        if kw.get("e164"):
            return ([], ["twilio"])
        return ([close], [])

    monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    row = NumberOffer(
        organization_id=uuid.uuid4(),
        offer=picked.model_dump(mode="json"),
        buy_agreed_cents=10_000,
        buy_subject_type="person",
    )
    # Never a different number while the picked one may still be free.
    assert await pending_purchases._live_offer(row, picked, {}) is False


async def test_an_unchecked_phone_system_claim_never_blocks_the_purchase(
    client, async_session
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    conn = SipConnection(
        organization_id=org, label="Office", inbound_username="office-1"
    )
    async_session.add(conn)
    await async_session.flush()
    async_session.add(
        PhoneNumber(
            organization_id=org,
            e164=PICKED,
            country_code="GB",
            number_type="mobile",
            provider="pbx",
            sip_connection_id=conn.id,
            provisioning_state="unverified",
        )
    )
    await async_session.commit()
    resp = await client.post(
        "/numbers/pending-purchases",
        json={
            "quote_id": str(await _quote(async_session, org, _offer(PICKED))),
            "subject_type": "person",
        },
        headers=_auth(key),
    )
    assert resp.status_code == 201, resp.text
    assert await pending_purchases.held_state(async_session, org, PICKED) is None


async def test_a_carrier_that_does_not_answer_waits_uncounted(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    await _approved_with_hold(async_session, org, 250)

    async def down(org, country, kind, caps, **kw):
        return ([], ["twilio"])

    monkeypatch.setattr(pending_purchases, "discover_offers", down)
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.expires_at > datetime.now(timezone.utc)
    assert not (row.offer or {}).get("refusals")


async def _file_for(session, vid, **ref) -> None:
    check = await session.get(CarrierVerification, vid, populate_existing=True)
    check.filed_quote_id = ref.get("quote_id")
    check.filed_e164 = ref.get("e164")
    await session.commit()


async def _usable(session, quote_id) -> list[uuid.UUID]:
    row = await session.get(NumberOffer, quote_id, populate_existing=True)
    picked = CarrierOffer.model_validate(pending_purchases.picked_offer(row))
    found = await pending_purchases._usable_approvals(session, row, picked)
    return [a.row_id for a in found]


@pytest.mark.parametrize("by", ["quote_id", "e164"])
async def test_only_the_approval_filed_for_the_number_buys_it(
    client, async_session, quiet, by
) -> None:
    """It names who the number is registered to: another approval, also one
    with credit set aside, never takes its place."""
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    filed = await _approved(async_session, org, "person", "BU_a", "Sam Lee")
    await _file_for(
        async_session, filed, **{by: quote_id if by == "quote_id" else PICKED}
    )
    await _approved_with_hold(async_session, org, 250)
    assert await _usable(async_session, quote_id) == [filed]


async def test_a_purchase_waits_for_its_own_filing(
    client, async_session, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    filed = await _approved(
        async_session, org, "person", "BU_a", "Sam Lee", state="submitted"
    )
    await _file_for(async_session, filed, e164=PICKED)
    await _approved_with_hold(async_session, org, 250)
    assert await _usable(async_session, quote_id) == []
    # Also once its own filing is refused: never in another person's name.
    check = await async_session.get(CarrierVerification, filed)
    check.state = "rejected"
    await async_session.commit()
    assert await _usable(async_session, quote_id) == []


async def test_an_approval_filed_for_another_waiting_purchase_is_not_taken(
    client, async_session, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    first = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, first)
    second = await _quote(async_session, org, _offer(OTHER), expired=True)
    await _waiting(client, key, second)
    vid, _ = await _approved_with_hold(async_session, org, 250)
    await _file_for(async_session, vid, e164=OTHER)
    assert await _usable(async_session, first) == []
    assert await _usable(async_session, second) == [vid]
    # That purchase is over: its approval is free for the other one.
    await client.delete(f"/numbers/pending-purchases/{second}", headers=_auth(key))
    assert await _usable(async_session, first) == [vid]


@pytest.mark.parametrize("newer_on_the_quote", [True, False])
async def test_the_newest_filing_for_the_number_buys_it(
    client, async_session, quiet, newer_on_the_quote
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    older = await _approved(async_session, org, "person", "BU_a", "Sam Lee")
    quotes = [quote_id, uuid.uuid4()]
    if newer_on_the_quote:
        quotes.reverse()
    await _file_for(async_session, older, quote_id=quotes[0], e164=PICKED)
    newer = await _approved(
        async_session, org, "person", "BU_b", "Grace Hopper", state="submitted"
    )
    await _file_for(async_session, newer, quote_id=quotes[1], e164=PICKED)
    assert await _usable(async_session, quote_id) == []
    check = await async_session.get(CarrierVerification, newer)
    check.state = "approved"
    await async_session.commit()
    assert await _usable(async_session, quote_id) == [newer]


async def test_a_purchase_of_another_subject_claims_no_approval(
    client, async_session, quiet
) -> None:
    """Filed on the quote of a purchase for a person, but for a business: it
    can never buy that one, so another purchase for a business has it."""
    org, _, key = await insert_org_and_key(async_session)
    offer = _offer(OTHER).model_copy(update={"subject_types": ["person", "business"]})
    person = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, person)
    business = await _quote(async_session, org, offer, expired=True)
    resp = await client.post(
        "/numbers/pending-purchases",
        json={"quote_id": str(business), "subject_type": "business"},
        headers=_auth(key),
    )
    assert resp.status_code == 201, resp.text
    vid = await _approved(async_session, org, "business", "BU_c", "Northgate Dental")
    await _file_for(async_session, vid, quote_id=person, e164=PICKED)
    assert await _usable(async_session, business) == [vid]
    assert await _usable(async_session, person) == []


async def test_one_hold_counts_for_one_purchase(client, async_session) -> None:
    """Filed for neither number: the purchase Hail buys first uses it."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    first = await _quote(async_session, org, _offer(PICKED))
    await _waiting(client, key, first)
    second = await _quote(async_session, org, _offer(OTHER))
    await _waiting(client, key, second)
    await _approved_with_hold(async_session, org, 250)
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    assert {p["id"]: p["set_aside_cents"] for p in listed["items"]} == {
        str(first): 250,
        str(second): 0,
    }


@pytest.mark.parametrize("down", [False, True])
async def test_an_approval_freed_late_gives_time(
    client, async_session, monkeypatch, quiet, down
) -> None:
    """The approval belonged to another purchase until now: the days to top
    up, or to reach the carrier, start at the first pass that can use it."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    vid = await _approved(async_session, org, "person", "BU_person", "Ada Lovelace")
    old = datetime.now(timezone.utc) - timedelta(days=31)
    (await async_session.get(CarrierVerification, vid)).approved_at = old
    row = await async_session.get(NumberOffer, quote_id)
    row.buy_when_approved_at = old
    await async_session.commit()
    _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[_approval_of(vid)])])
    if down:

        async def discover(*_a, **_k):
            return ([], ["twilio"])

        monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    # The same days later, it ends.
    row.offer = {**row.offer, "usable_since": old.isoformat()}
    row.expires_at = old
    await async_session.commit()
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.buy_stopped_reason == ("unavailable" if down else "credits")


async def test_a_number_the_plan_pays_is_bought_below_zero(
    client, async_session, monkeypatch, quiet
) -> None:
    async def plan_pays(_db, _org, monthly, *_a, **_k):
        return monthly

    monkeypatch.setattr(number_orders, "plan_number_cents", plan_pays)
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _credit(async_session, org, -50)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    vid = await _approved(async_session, org, "person", "BU_person", "Ada Lovelace")
    purchase = _carrier(
        monkeypatch, [_offer(PICKED, ready=True, approvals=[_approval_of(vid)])]
    )
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_awaited_once()
    assert await get_balance_cents(async_session, org) == -50


async def test_set_aside_and_reminder_count_the_purchases_own_filing(
    client, async_session, monkeypatch, quiet
) -> None:
    sent: list[tuple[str, int]] = []
    monkeypatch.setattr(
        "hailhq.api.number_orders.notify_number_top_up_reminder",
        lambda q, cents: sent.append((q, cents)),
    )
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    first = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, first)
    second = await _quote(async_session, org, _offer(OTHER), expired=True)
    await _waiting(client, key, second)
    # The first one's filing set nothing aside; the second one's set 200.
    bare = await _approved(async_session, org, "person", "BU_a", "Sam Lee")
    await _file_for(async_session, bare, quote_id=first, e164=PICKED)
    held, _ = await _approved_with_hold(async_session, org, 200)
    await _file_for(async_session, held, quote_id=second, e164=OTHER)
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    assert {p["id"]: p["set_aside_cents"] for p in listed["items"]} == {
        str(first): 0,
        str(second): 200,
    }
    row = await async_session.get(NumberOffer, first, populate_existing=True)
    row.short_of_funds_at = datetime.now(timezone.utc) - timedelta(hours=2)
    await async_session.commit()
    await remind_short_of_funds()
    assert sent == [(str(first), 250)]


@pytest.fixture()
def reminders(monkeypatch):
    sent: list[tuple[str, int]] = []
    monkeypatch.setattr(
        number_orders,
        "notify_number_top_up_reminder",
        lambda q, cents: sent.append((q, cents)),
    )
    return sent


async def _short(session, quote_id) -> None:
    row = await session.get(NumberOffer, quote_id, populate_existing=True)
    row.short_of_funds_at = datetime.now(timezone.utc) - timedelta(hours=2)
    await session.commit()


async def test_the_reminder_asks_what_the_purchase_lacked(
    client, async_session, monkeypatch, quiet, reminders
) -> None:
    """A hold that also belongs to an earlier purchase still paid for this
    one when it was refused for credits: the email asks for the same rest."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    first = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, first)
    second = await _quote(async_session, org, _offer(OTHER), expired=True)
    await _waiting(client, key, second)
    _, approval = await _approved_with_hold(async_session, org, 200)
    _carrier(monkeypatch, [_offer(OTHER, ready=True, approvals=[approval])])
    await pending_purchases.buy_one(async_session, second)
    await _short(async_session, second)
    await remind_short_of_funds()
    assert reminders == [(str(second), 50)]


async def test_no_reminder_for_a_number_the_plan_pays(
    client, async_session, monkeypatch, reminders
) -> None:
    async def plan_pays(_db, _org, monthly, *_a, **_k):
        return monthly

    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _credit(async_session, org, -50)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    await _short(async_session, quote_id)
    monkeypatch.setattr(number_orders, "plan_number_cents", plan_pays)
    await remind_short_of_funds()
    assert reminders == []
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.reminded_at is None and row.short_of_funds_at is None


async def test_an_ordinary_purchase_below_zero_is_refused(
    async_session, monkeypatch, quiet
) -> None:
    """Only a purchase that waited for an approval goes on below zero."""

    async def plan_pays(_db, _org, monthly, *_a, **_k):
        return monthly

    monkeypatch.setattr(number_orders, "plan_number_cents", plan_pays)
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _credit(async_session, org, -50)
    vid = await _approved(async_session, org, "person", "BU_person", "Ada Lovelace")
    offer = _offer(PICKED, ready=True, approvals=[_approval_of(vid)])
    quote_id = await _quote(async_session, org, offer)
    purchase = _carrier(monkeypatch, [offer])
    with pytest.raises(HTTPException) as refused:
        await acquire_offer(
            async_session, org, quote_id, country="GB", kind=None, billed=True
        )
    assert refused.value.status_code == 402
    purchase.assert_not_awaited()


async def test_the_reminder_counts_the_approval_the_carrier_accepts(
    client, async_session, monkeypatch, quiet, reminders
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    await _approved_with_hold(async_session, org, 100)
    other = await _approved(async_session, org, "person", "BU_b", "Grace Hopper")
    accepted = _offer(PICKED, ready=True, approvals=[_approval_of(other)])
    _carrier(monkeypatch, [accepted])
    await pending_purchases.buy_one(async_session, quote_id)
    await _short(async_session, quote_id)
    await remind_short_of_funds()
    assert reminders == [(str(quote_id), 250)]
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    assert listed["items"][0]["set_aside_cents"] == 0


@pytest.mark.parametrize("filed", [True, False])
async def test_the_list_shows_the_hold_the_purchase_will_use(
    client, async_session, filed
) -> None:
    """Not the largest one: the newest filing for the number, or an approval
    before a filing in review."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    await _waiting(client, key, quote_id)
    held, _ = await _approved_with_hold(async_session, org, 200)
    if filed:
        await _file_for(async_session, held, quote_id=quote_id, e164=PICKED)
    else:
        (await async_session.get(CarrierVerification, held)).state = "submitted"
        await async_session.commit()
    used = await _approved(async_session, org, "person", "BU_b", "Grace Hopper")
    if filed:
        await _file_for(async_session, used, quote_id=quote_id, e164=PICKED)
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    assert listed["items"][0]["set_aside_cents"] == 0


async def test_a_number_that_is_gone_keeps_the_days_to_top_up(
    client, async_session
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    number = PhoneNumber(
        organization_id=org,
        e164=PICKED,
        country_code="GB",
        number_type="mobile",
        capabilities=["voice"],
        provider="twilio",
        provisioning_state="pending",
        provisioning_metadata={
            "offer": _offer(PICKED).model_dump(mode="json"),
            "billed": False,
        },
    )
    async_session.add(number)
    await async_session.flush()
    row = await async_session.get(NumberOffer, quote_id)
    since = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    row.offer = {**row.offer, "picked": row.offer, "usable_since": since}
    row.number_id = number.id
    await async_session.commit()
    await finish_order(
        async_session,
        number,
        resource_id=None,
        failed=True,
        reason="gone",
        nothing_ordered=True,
    )
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    assert row.offer["refused"] == [PICKED]
    assert row.offer["usable_since"] == since


@pytest.mark.parametrize("country,region", [("IT", "Lombardy"), ("US", "AZ")])
async def test_a_close_number_is_in_the_same_place(
    monkeypatch, country, region
) -> None:
    """Outside the US and Canada the region is a name a carrier may ignore:
    the city is searched alone, and the region checked on the answers."""
    picked = _offer(PICKED).model_copy(
        update={
            "country_code": country,
            "number_type": "local",
            "locality": "Springfield",
            "region": region,
            "readiness": "ready",
        }
    )
    far = picked.model_copy(
        update={"e164": "+390000000", "region": "Sicily", "monthly_cents": 100}
    )
    near = picked.model_copy(update={"e164": OTHER})
    asked: list[dict] = []

    async def discover(org, c, kind, caps, **kw):
        place = {k: kw[k] for k in ("city", "region") if k in kw}
        asked.append(place)
        if kw.get("e164") or "city" in place:
            return ([], [])
        return ([far, near] if country == "IT" else [near], [])

    monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    row = NumberOffer(
        organization_id=uuid.uuid4(),
        offer=picked.model_dump(mode="json"),
        buy_agreed_cents=10_000,
        buy_subject_type="person",
    )
    assert (await pending_purchases._live_offer(row, picked, {})).e164 == OTHER
    city = {"city": "Springfield"}
    assert asked[1] == (city if country == "IT" else {**city, "region": region})


@pytest.mark.parametrize("days,kept", [(30, False), (2, True)])
async def test_asking_again_can_remind_again(client, async_session, days, kept) -> None:
    """A recent reminder stays: one per workspace a week."""
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED))
    await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id)
    old = datetime.now(timezone.utc) - timedelta(days=days)
    row.reminded_at = row.short_of_funds_at = row.buy_stopped_at = old
    row.buy_stopped_reason = "credits"
    await async_session.commit()
    await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.short_of_funds_at is None
    assert (row.reminded_at is not None) == kept


async def test_buys_with_an_approval_the_carrier_accepts_for_the_number(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=250)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    await _approved_with_hold(async_session, org, 250)
    other = await _approved(async_session, org, "person", "BU_other", "Grace Hopper")
    accepted = Approval(
        row_id=other,
        subject_type="person",
        verification_id="BU_other",
        subject_name="Grace Hopper",
    )
    purchase = _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[accepted])])
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_awaited_once()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    number = await async_session.get(PhoneNumber, row.number_id)
    assert number.provisioning_metadata["offer"]["verification_row_id"] == str(other)
    # A search beyond the picked number asks for more than a carrier's few.
    assert "count" in purchase.searches[0]


async def test_asking_for_another_subject_starts_fresh(client, async_session) -> None:
    """Also from a new quote of the same number: the purchase counts from
    now, with no earlier refusals."""
    org, _, key = await insert_org_and_key(async_session)
    offer = _offer(PICKED).model_copy(update={"subject_types": ["person", "business"]})
    quote_id = await _quote(async_session, org, offer)
    made = await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id)
    old = datetime.now(timezone.utc) - timedelta(days=29)
    row.buy_when_approved_at = old
    row.offer = {**row.offer, "picked": row.offer, "refusals": 3, "refused": [OTHER]}
    await async_session.commit()
    resp = await client.post(
        "/numbers/pending-purchases",
        json={
            "quote_id": str(await _quote(async_session, org, offer)),
            "subject_type": "business",
        },
        headers=_auth(key),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["id"] == made["id"]
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.buy_subject_type == "business"
    assert row.buy_when_approved_at > old + timedelta(days=28)
    assert "refusals" not in row.offer and "refused" not in row.offer


async def test_the_ready_email_goes_out_when_the_setup_note_fails(
    client, async_session, monkeypatch, quiet
) -> None:
    ready: list[str] = []
    monkeypatch.setattr("hailhq.api.number_orders.notify_number_ready", ready.append)

    async def broken(db, *_a):
        await db.rollback()
        raise RuntimeError("no connection")

    monkeypatch.setattr("hailhq.api.number_orders.note_purchase_ended", broken)
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    _, approval = await _approved_with_hold(async_session, org, 250)
    _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert ready == [str(row.number_id)]


async def test_number_bought_another_way_ends_the_purchase(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    async_session.add(
        OnboardingSetup(
            organization_id=org,
            choices={},
            number_flow={"nodes": []},
            created_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
    )
    await async_session.commit()
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    async_session.add(
        PhoneNumber(
            organization_id=org,
            e164=PICKED,
            country_code="GB",
            number_type="mobile",
            provider="twilio",
            provisioning_state="active",
        )
    )
    await async_session.commit()
    await _approved_with_hold(async_session, org, 250)
    purchase = _carrier(monkeypatch, [_offer(OTHER, ready=True)])
    await pending_purchases.buy_one(async_session, quote_id)
    # Never a second, similar number.
    purchase.assert_not_awaited()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.buy_stopped_reason == "owned"
    # A setup waiting for it counts from the number the workspace bought.
    setup = await async_session.get(OnboardingSetup, org, populate_existing=True)
    owned = await async_session.scalar(
        select(PhoneNumber).where(PhoneNumber.e164 == PICKED)
    )
    assert setup.number_not_before == owned.created_at
    # Asking to buy a number the workspace holds is refused.
    resp = await client.post(
        "/numbers/pending-purchases",
        json={
            "quote_id": str(await _quote(async_session, org, _offer(PICKED))),
            "subject_type": "person",
        },
        headers=_auth(key),
    )
    assert resp.status_code == 409


async def test_a_refused_attempt_keeps_the_pick_and_waits(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    made = await _waiting(client, key, quote_id)
    _, approval = await _approved_with_hold(async_session, org, 250)
    # The picked number is gone; the closest one's price moved by the purchase.
    purchase = _carrier(
        monkeypatch,
        [_offer(OTHER, monthly=240, ready=True, approvals=[approval])],
        at_purchase=[_offer(OTHER, monthly=245, ready=True, approvals=[approval])],
    )
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_not_awaited()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    assert pending_purchases.picked_offer(row)["e164"] == PICKED
    # It waits before it searches again.
    assert row.expires_at > datetime.now(timezone.utc) + timedelta(minutes=30)
    searched = len(purchase.searches)
    await pending_purchases.buy_one(async_session, quote_id)
    assert len(purchase.searches) == searched
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    assert listed["items"][0]["e164"] == PICKED
    # The same number asked for again: the one purchase.
    again = await client.post(
        "/numbers/pending-purchases",
        json={
            "quote_id": str(await _quote(async_session, org, _offer(PICKED))),
            "subject_type": "person",
        },
        headers=_auth(key),
    )
    assert again.json()["id"] == made["id"]


async def test_cancelled_purchase_is_never_bought(
    client, async_session, monkeypatch, quiet
) -> None:
    """A cancel that lands while the buy pass runs its carrier check."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED, ready=True))
    made = await _waiting(client, key, quote_id)
    purchase = _carrier(monkeypatch, [_offer(PICKED, ready=True)])
    resp = await client.delete(
        f"/numbers/pending-purchases/{made['id']}", headers=_auth(key)
    )
    assert resp.status_code == 204
    with pytest.raises(HTTPException) as refused:
        await acquire_offer(
            async_session,
            org,
            quote_id,
            country="GB",
            kind=None,
            billed=False,
            pending=True,
        )
    assert refused.value.status_code == 409
    purchase.assert_not_awaited()


async def test_cancel_drops_the_top_up_reminder(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    made = await _waiting(client, key, quote_id)
    vid = await _approved(async_session, org, "person", "BU_person", "Ada Lovelace")
    _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[_approval_of(vid)])])
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.short_of_funds_at is not None
    await client.delete(f"/numbers/pending-purchases/{made['id']}", headers=_auth(key))
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.short_of_funds_at is None


async def test_failed_order_waits_again_then_stops(
    client, async_session, monkeypatch, quiet
) -> None:
    """A carrier order that surely placed nothing puts the purchase back to
    waiting for the closest number; any other failed order stops it."""
    decided: list[str] = []
    monkeypatch.setattr(
        "hailhq.api.number_orders.notify_verification_decided", decided.append
    )
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    vid = uuid.uuid4()
    offer = _offer(PICKED, ready=True).model_copy(update={"verification_row_id": vid})

    async def order(e164: str, **finish) -> None:
        number = PhoneNumber(
            organization_id=org,
            e164=e164,
            country_code="GB",
            number_type="mobile",
            provider="twilio",
            provisioning_state="pending",
            provisioning_metadata={
                "offer": offer.model_dump(mode="json"),
                "billed": False,
            },
        )
        async_session.add(number)
        await async_session.flush()
        row = await async_session.get(NumberOffer, quote_id)
        row.number_id = number.id
        await async_session.commit()
        await finish_order(
            async_session, number, resource_id=None, failed=True, **finish
        )

    # The carrier unreachable or rate limited: the same number later, not
    # counted as a failed order.
    await order(PICKED, nothing_ordered=True, number_gone=False)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    assert not row.offer.get("refused") and not row.offer.get("failed_orders")
    assert row.offer["refusals"] == 1

    # Refused before any order: it waits again.
    await order(PICKED, nothing_ordered=True)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    assert row.number_id is None
    assert pending_purchases.picked_offer(row)["e164"] == PICKED
    # The next pass searches without the number that failed.
    assert row.offer["refused"] == [PICKED]
    assert decided == []

    # A result the carrier never confirmed: stopped, so never two numbers.
    await order(OTHER)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.buy_stopped_reason == "failed"
    assert decided == [str(vid)]
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    assert listed["items"][0]["state"] == "stopped"
    # A stopped purchase stays listed, past the quote's own retention.
    await purge_expired_quotes()
    async_session.expire_all()
    assert await async_session.get(NumberOffer, quote_id) is not None


async def test_hail_account_refused_stops_at_once_with_nothing_ordered(
    client, async_session, monkeypatch, quiet
) -> None:
    monkeypatch.setattr(
        "hailhq.api.number_orders.notify_verification_decided", lambda _v: None
    )
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    offer = _offer(PICKED, ready=True).model_copy(
        update={"verification_row_id": uuid.uuid4()}
    )
    number = PhoneNumber(
        organization_id=org,
        e164=PICKED,
        country_code="GB",
        number_type="mobile",
        provider="twilio",
        provisioning_state="pending",
        provisioning_metadata={"offer": offer.model_dump(mode="json"), "billed": False},
    )
    async_session.add(number)
    await async_session.flush()
    row = await async_session.get(NumberOffer, quote_id)
    row.number_id = number.id
    await async_session.commit()
    await finish_order(
        async_session,
        number,
        resource_id=None,
        failed=True,
        nothing_ordered=True,
        stop_pending=True,
    )
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.buy_stopped_reason == "failed"
    # Nothing was ordered: asking again with this quote may order afresh.
    assert row.number_id is None


async def test_old_approval_gives_time_to_top_up(
    client, async_session, monkeypatch, quiet
) -> None:
    """An approval older than the hold window: the purchase still waits for
    a top-up, counted from the request."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    vid = await _approved(async_session, org, "person", "BU_person", "Ada Lovelace")
    old = await async_session.get(CarrierVerification, vid)
    old.approved_at = datetime.now(timezone.utc) - timedelta(days=60)
    await async_session.commit()
    _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[_approval_of(vid)])])
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    assert row.short_of_funds_at is not None


async def test_offer_with_no_document_step_is_refused(client, async_session) -> None:
    org, _, key = await insert_org_and_key(async_session)
    plain = _offer(PICKED, ready=True).model_copy(update={"subject_types": []})
    resp = await client.post(
        "/numbers/pending-purchases",
        json={
            "quote_id": str(await _quote(async_session, org, plain)),
            "subject_type": "person",
        },
        headers=_auth(key),
    )
    assert resp.status_code == 422


async def test_cancel_gives_back_the_picked_quote(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    made = await _waiting(client, key, quote_id)
    _, approval = await _approved_with_hold(async_session, org, 250)
    _carrier(
        monkeypatch,
        [_offer(OTHER, monthly=240, ready=True, approvals=[approval])],
        at_purchase=[_offer(OTHER, monthly=245, ready=True, approvals=[approval])],
    )
    await pending_purchases.buy_one(async_session, quote_id)
    await client.delete(f"/numbers/pending-purchases/{made['id']}", headers=_auth(key))
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.offer["e164"] == PICKED
    assert "picked" not in row.offer


async def test_top_up_reminder_counts_the_set_aside_credit(
    client, async_session, monkeypatch, quiet
) -> None:
    """The reminder asks only for what the set-aside credit does not cover."""
    sent: list[tuple[str, int]] = []
    monkeypatch.setattr(
        "hailhq.api.number_orders.notify_number_top_up_reminder",
        lambda q, cents: sent.append((q, cents)),
    )
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    _, approval = await _approved_with_hold(async_session, org, 100)
    _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    row.short_of_funds_at = datetime.now(timezone.utc) - timedelta(hours=2)
    await async_session.commit()
    await remind_short_of_funds()
    # $2.50 for the number, $1.00 set aside.
    assert sent == [(str(quote_id), 150)]


async def test_refused_again_and_again_stops(
    client, async_session, monkeypatch, quiet
) -> None:
    """A purchase the carrier or a Hail rule keeps refusing ends, and the
    approval email says so."""
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    vid, approval = await _approved_with_hold(async_session, org, 250)
    purchase = _carrier(
        monkeypatch,
        [_offer(PICKED, ready=True, approvals=[approval])],
        at_purchase=[_offer(PICKED, monthly=260, ready=True, approvals=[approval])],
    )
    for _ in range(pending_purchases.MAX_REFUSALS):
        row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await async_session.commit()
        await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_not_awaited()
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.buy_stopped_reason == "unavailable"
    assert quiet == [str(vid)]


async def test_busy_carrier_neither_counts_nor_skips_the_number(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    _, approval = await _approved_with_hold(async_session, org, 250)
    _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])

    async def busy(*_a, **_k):
        raise RetryableError("busy")

    monkeypatch.setattr(pending_purchases, "acquire_offer", busy)
    await pending_purchases.buy_one(async_session, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    assert not row.offer.get("refused") and not row.offer.get("refusals")


async def test_asking_again_starts_fresh(
    client, async_session, monkeypatch, quiet
) -> None:
    """A stopped purchase asked for again forgets its refusals."""
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED, ready=True))
    await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id)
    row.offer = {
        **_offer(OTHER).model_dump(mode="json"),
        "picked": _offer(PICKED, ready=True).model_dump(mode="json"),
        "refusals": pending_purchases.MAX_REFUSALS,
        "refused": [PICKED],
    }
    row.buy_stopped_at = datetime.now(timezone.utc)
    row.buy_stopped_reason = "unavailable"
    await async_session.commit()
    await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert pending_purchases.waiting(row)
    assert row.offer["e164"] == PICKED
    assert "refusals" not in row.offer and "refused" not in row.offer
    assert row.expires_at <= datetime.now(timezone.utc)


async def test_an_order_whose_result_is_unknown_is_never_ordered_again(
    client, async_session, monkeypatch, quiet
) -> None:
    """A failed stop that keeps its number id (the carrier may still complete
    the order): asking again is refused, a cancel keeps the quote spent."""
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED, ready=True))
    await _waiting(client, key, quote_id)
    failed = PhoneNumber(
        organization_id=org,
        e164=PICKED,
        country_code="GB",
        number_type="mobile",
        provider="twilio",
        provisioning_state="failed",
    )
    async_session.add(failed)
    await async_session.flush()
    row = await async_session.get(NumberOffer, quote_id)
    row.number_id = failed.id
    row.buy_stopped_at = datetime.now(timezone.utc)
    row.buy_stopped_reason = "failed"
    await async_session.commit()
    again = await client.post(
        "/numbers/pending-purchases",
        json={"quote_id": str(quote_id), "subject_type": "person"},
        headers=_auth(key),
    )
    assert again.status_code == 409, again.text
    gone = await client.delete(
        f"/numbers/pending-purchases/{quote_id}", headers=_auth(key)
    )
    assert gone.status_code == 204, gone.text
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert row.number_id == failed.id


async def test_a_failed_purchase_with_nothing_ordered_can_start_again(
    client, async_session, monkeypatch, quiet
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED, ready=True))
    await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id)
    row.buy_stopped_at = datetime.now(timezone.utc)
    row.buy_stopped_reason = "failed"
    await async_session.commit()
    again = await _waiting(client, key, quote_id)
    assert again["state"] == "waiting"


async def test_asking_again_forgets_counters_with_no_live_offer(
    client, async_session, monkeypatch, quiet
) -> None:
    """Stopped after empty searches only (no live offer written): the
    counters still go."""
    org, _, key = await insert_org_and_key(async_session)
    quote_id = await _quote(async_session, org, _offer(PICKED, ready=True))
    await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id)
    row.offer = {
        **row.offer,
        "refusals": pending_purchases.MAX_REFUSALS,
        "refused": [OTHER],
    }
    row.buy_stopped_at = datetime.now(timezone.utc)
    row.buy_stopped_reason = "unavailable"
    await async_session.commit()
    await _waiting(client, key, quote_id)
    row = await async_session.get(NumberOffer, quote_id, populate_existing=True)
    assert "refusals" not in row.offer and "refused" not in row.offer


async def test_create_refuses_a_price_the_caller_did_not_agree_to(
    client, async_session
) -> None:
    org, _, key = await insert_org_and_key(async_session)
    first = await _quote(async_session, org, _offer(PICKED))

    async def ask(quote_id, cents):
        return await client.post(
            "/numbers/pending-purchases",
            json={
                "quote_id": str(quote_id),
                "subject_type": "person",
                "expected_total_cents": cents,
            },
            headers=_auth(key),
        )

    refused = await ask(first, 249)
    assert refused.status_code == 409
    assert "$2.50" in refused.json()["detail"]
    listed = await client.get("/numbers/pending-purchases", headers=_auth(key))
    assert listed.json()["items"] == []

    made = await ask(first, 250)
    assert made.status_code == 201, made.text
    # A second quote of the number returns the first purchase, at its price:
    # one agreed at another price is refused.
    dearer = await _quote(async_session, org, _offer(PICKED, monthly=300))
    refused = await ask(dearer, 300)
    assert refused.status_code == 409
    # The refusal names the purchase that still waits, to cancel or keep.
    assert made.json()["id"] in refused.json()["detail"]
    assert "already waits at $2.50" in refused.json()["detail"]
    again = await ask(dearer, 250)
    assert again.status_code == 201
    assert again.json()["id"] == made.json()["id"]
