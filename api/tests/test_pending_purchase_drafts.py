# ruff: noqa: F811  (fixtures imported from the sibling test files)
"""A number Hail buys on approval whose papers are saved on hold until a plan
or credit pays for them: the purchase waits, and nothing is lost."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from hailhq.api import number_setup, pending_purchases
from hailhq.api.main import app
from hailhq.api.number_orders import purge_expired_quotes, remind_short_of_funds
from hailhq.api.routes import verifications as routes
from hailhq.core.billing import get_balance_cents
from hailhq.core.carrier_offer import Approval
from hailhq.core.models import CarrierVerification, NumberOffer
from hailhq.core.providers.verification import ProviderStatus

from .conftest import insert_org_and_key
from .test_call_flows_api import _seed_number
from .test_onboarding_number_setup import _setup, _texting_agent
from .test_pending_purchases import (  # noqa: F401  (fixtures)
    OTHER,
    PICKED,
    _approved_with_hold,
    _carrier,
    _file_for,
    _offer,
    _short,
    _usable,
    _waiting,
    no_wait_for_papers,
    quiet,
    reminders,
)
from .test_pending_purchases import _quote as _twilio_quote
from .test_verifications_api import (  # noqa: F401  (fixtures)
    FakeCarrier,
    _approved,
    _auth,
    _set_balance,
    pinned_catalog,
)
from .test_verifications_credit_hold import MONTHLY, NEEDED, SETUP
from .test_verifications_drafts import (  # noqa: F401  (fixtures)
    _get,
    _post,
    _row,
    _submit,
    org,
)
from .test_verifications_kept import store  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("pinned_catalog")


@pytest.fixture()
def carrier():
    """The number's carrier, as far as a registration reads it."""
    fake = FakeCarrier()
    app.dependency_overrides[routes.get_verification_registry] = lambda: (
        lambda name, purpose="number": fake if name == "twilio" else None
    )
    yield fake
    app.dependency_overrides.pop(routes.get_verification_registry, None)


def _priced(e164, **over):
    """An offer that costs NEEDED to buy."""
    return _offer(e164, monthly=MONTHLY, **over).model_copy(
        update={"setup_cents": SETUP}
    )


async def _listed(client, key) -> dict:
    resp = await client.get("/numbers/pending-purchases", headers=_auth(key))
    [item] = resp.json()["items"]
    return item


async def _quote_row(session, quote_id) -> NumberOffer:
    return await session.get(
        NumberOffer, uuid.UUID(str(quote_id)), populate_existing=True
    )


async def _draft(session, org_id, name="Grace Hopper") -> uuid.UUID:
    return await _approved(session, org_id, "person", "BU_draft", name, state="draft")


async def test_the_purchase_waits_for_the_payment_then_buys_on_approval(
    client, org, carrier, store, async_session, monkeypatch, quiet
) -> None:
    org_id, key = org
    quote_id = str(await _twilio_quote(async_session, org_id, _priced(PICKED)))
    await _waiting(client, key, quote_id)
    resp = await _post(client, key, quote_id)
    assert resp.json()["state"] == "draft", resp.text
    vid = resp.json()["id"]
    row = await _row(async_session, vid)
    assert (str(row.filed_quote_id), row.filed_e164) == (quote_id, PICKED)
    item = await _listed(client, key)
    assert (item["state"], item["set_aside_cents"]) == ("waiting", 0)

    # Weeks on hold: the purchase and its quote stay.
    old = datetime.now(timezone.utc) - timedelta(
        days=pending_purchases.UNFILED_DAYS + 1
    )
    quote = await _quote_row(async_session, quote_id)
    quote.buy_when_approved_at = quote.expires_at = old
    await async_session.commit()
    await pending_purchases.buy_one(async_session, uuid.UUID(quote_id))
    await purge_expired_quotes()
    assert (await _listed(client, key))["state"] == "waiting"

    # Paid: the same registration is filed, and the same purchase has it.
    await _set_balance(async_session, org_id, NEEDED)
    assert (await _submit(client, org, vid)).json()["state"] == "submitted"
    row = await _row(async_session, vid)
    assert (str(row.filed_quote_id), row.filed_e164) == (quote_id, PICKED)
    assert (await _listed(client, key))["set_aside_cents"] == NEEDED
    assert await _usable(async_session, uuid.UUID(quote_id)) == []

    carrier.remote_status = ProviderStatus(state="approved")
    routes._last_polled.clear()
    assert (await _get(client, org, vid))["state"] == "approved"
    assert await _usable(async_session, uuid.UUID(quote_id)) == [uuid.UUID(vid)]
    approval = Approval(
        row_id=uuid.UUID(vid),
        subject_type="person",
        verification_id="B1",
        subject_name=(await _row(async_session, vid)).subject_name,
    )
    purchase = _carrier(
        monkeypatch, [_priced(PICKED, ready=True, approvals=[approval])]
    )
    await pending_purchases.buy_one(async_session, uuid.UUID(quote_id))
    purchase.assert_awaited_once()
    assert (await _listed(client, key))["state"] == "bought"
    assert await get_balance_cents(async_session, org_id) == 0


@pytest.mark.parametrize("stored_name", ["Ada Lovelace", None])
async def test_refused_papers_sent_again_stay_the_purchases(
    client, org, carrier, store, async_session, quiet, stored_name
) -> None:
    """Also with a corrected name and the quote of another number."""
    org_id, key = org
    await _set_balance(async_session, org_id, NEEDED)
    quote_id = await _twilio_quote(async_session, org_id, _priced(PICKED))
    await _waiting(client, key, quote_id)
    vid = (await _post(client, key, str(quote_id))).json()["id"]
    carrier.remote_status = ProviderStatus(state="rejected", reason="blurry photo")
    routes._last_polled.clear()
    assert (await _get(client, org, vid))["state"] == "rejected"
    (await _row(async_session, vid)).subject_name = stored_name
    await async_session.commit()
    carrier.remote_status = ProviderStatus(state="pending")
    other = await _twilio_quote(async_session, org_id, _priced(OTHER))
    sent = await _post(
        client, key, str(other), "Adam", f"/verifications/{vid}/resubmit"
    )
    assert sent.status_code == 201, sent.text
    again = await _row(async_session, sent.json()["id"])
    again.state, again.provider_refs = "approved", {"bundle_sid": "BU_c"}
    await async_session.commit()
    assert await _usable(async_session, quote_id) == [again.id]


async def test_a_draft_of_its_kind_never_holds_back_an_approval(
    client, async_session, quiet
) -> None:
    org_id, _, key = await insert_org_and_key(async_session)
    quote_id = await _twilio_quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    approved = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    await _draft(async_session, org_id)
    assert await _usable(async_session, quote_id) == [approved]


async def test_a_draft_ranks_after_one_in_review(client, async_session) -> None:
    org_id, _, key = await insert_org_and_key(async_session)
    quote_id = await _twilio_quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    review = await _approved(
        async_session, org_id, "person", "BU_a", "Sam Lee", state="submitted"
    )
    draft = await _draft(async_session, org_id)
    state = await number_setup.waiting_state(async_session, org_id)
    order = state.order(state.picks[0])
    assert [f.id for f in order] == [review, draft]
    assert number_setup.buys_now(order) == []


async def test_a_purchase_waits_for_its_own_draft(client, async_session, quiet) -> None:
    """It names who the number is registered to: another approval, not filed
    for the number, never takes its place."""
    org_id, _, key = await insert_org_and_key(async_session)
    quote_id = await _twilio_quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    draft = await _draft(async_session, org_id)
    await _file_for(async_session, draft, quote_id=quote_id)
    other, _ = await _approved_with_hold(async_session, org_id, 250)
    assert await _usable(async_session, quote_id) == []
    # Also once the draft ended unpaid: the customer can send papers again.
    row = await async_session.get(CarrierVerification, draft)
    row.state = "cancelled"
    await async_session.commit()
    assert await _usable(async_session, quote_id) == []
    # The same person's approval may buy it.
    (await async_session.get(CarrierVerification, other)).subject_name = (
        row.subject_name
    )
    await async_session.commit()
    assert await _usable(async_session, quote_id) == [other]


async def test_no_top_up_reminder_while_its_draft_waits(
    client, async_session, reminders
) -> None:
    """The registration on hold asks for the payment itself."""
    org_id, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _twilio_quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    draft = await _draft(async_session, org_id)
    await _file_for(async_session, draft, quote_id=quote_id)
    await _short(async_session, quote_id)
    await remind_short_of_funds()
    assert reminders == []
    row = await _quote_row(async_session, quote_id)
    assert (row.reminded_at, row.short_of_funds_at) == (None, None)
    # Filed and approved, then short: the usual reminder.
    check = await async_session.get(CarrierVerification, draft)
    check.state = "approved"
    await async_session.commit()
    await _short(async_session, quote_id)
    await remind_short_of_funds()
    assert reminders == [(str(quote_id), 250)]


async def test_a_hold_smaller_than_the_price_takes_the_rest_from_the_balance(
    client, async_session, monkeypatch, quiet
) -> None:
    """The plan's included number went to another purchase meanwhile."""
    org_id, _, key = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _twilio_quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    _, approval = await _approved_with_hold(async_session, org_id, 100)
    purchase = _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_not_awaited()
    row = await _quote_row(async_session, quote_id)
    assert pending_purchases.waiting(row) and row.short_of_funds_at is not None
    # Topped up with the missing part only: the next pass buys it.
    await _set_balance(async_session, org_id, 150)
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await async_session.commit()
    await pending_purchases.buy_one(async_session, quote_id)
    purchase.assert_awaited_once()
    row = await _quote_row(async_session, quote_id)
    assert row.number_id is not None
    assert await get_balance_cents(async_session, org_id) == 0


async def test_a_plan_that_pays_it_all_files_and_buys_with_no_credit(
    client, org, carrier, store, async_session, monkeypatch
) -> None:
    """Nothing is set aside, and the purchase still waits for the approval."""

    async def allowance(*_a, **_k):
        return SimpleNamespace(included_numbers=1, number_fee_cap_cents=NEEDED)

    org_id, key = org
    quote_id = str(await _twilio_quote(async_session, org_id, _offer(PICKED)))
    await _waiting(client, key, quote_id)
    resp = await _post(client, key, quote_id)
    assert resp.json()["state"] == "draft", resp.text
    monkeypatch.setattr(routes, "current_allowance", allowance)
    resp = await _submit(client, org, resp.json()["id"])
    assert resp.json()["state"] == "submitted", resp.text
    item = await _listed(client, key)
    assert (item["state"], item["set_aside_cents"]) == ("waiting", 0)


async def test_the_onboarding_setup_waits_for_a_number_on_hold(
    client, async_session
) -> None:
    org_id, _, key = await insert_org_and_key(async_session)
    setup = await _setup(
        async_session, org_id, flow_agent=await _texting_agent(async_session, org_id)
    )
    quote_id = await _twilio_quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, quote_id)
    draft = await _draft(async_session, org_id)
    number = await _seed_number(async_session, org_id)
    assert await number_setup._first(async_session, setup) is None
    # Given up: the setup is for the number the workspace has.
    row = await async_session.get(CarrierVerification, draft)
    row.state = "cancelled"
    await async_session.commit()
    found = await number_setup._first(async_session, setup)
    assert found is not None and found.id == number.id
