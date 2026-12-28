# ruff: noqa: F811  (fixtures imported from the sibling test files)
"""When a number Hail buys on approval waits, who it is registered to, and
what stops it (hailhq.api.pending_purchases)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from hailhq.api import number_orders, number_setup, pending_purchases
from hailhq.api.number_orders import (
    RetryableError,
    acquire_offer,
    finish_order,
    remind_short_of_funds,
)
from hailhq.api.routes import pending_purchases as purchase_routes
from hailhq.api.routes import verifications as routes
from hailhq.core import verification_hold
from hailhq.core.models import CarrierVerification, NumberOffer, PhoneNumber
from hailhq.core.providers.verification import Problem
from sqlalchemy import update

from .conftest import insert_org_and_key
from .test_onboarding_number_setup import _setup, _texting_agent
from .test_pending_purchases import (  # noqa: F401  (fixtures)
    OTHER,
    PICKED,
    _approval_of,
    _approved_with_hold,
    _carrier,
    _credit,
    _file_for,
    _offer,
    _quote,
    _short,
    _usable,
    _waiting,
    no_wait_for_papers,
    quiet,
    reminders,
)
from .test_verifications_api import (  # noqa: F401  (fixtures)
    _approved,
    _auth,
    _set_balance,
    pinned_catalog,
)
from .test_verifications_credit_hold import NEEDED
from .test_verifications_drafts import (  # noqa: F401  (fixtures)
    _holds,
    _saved,
    _submit,
    _sweep,
    carrier,
    org,
    store,
)


def _ago(**kw) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**kw)


async def _row(session, quote_id) -> NumberOffer:
    return await session.get(NumberOffer, quote_id, populate_existing=True)


async def _purchase(client, session, **org_kw) -> tuple[uuid.UUID, str, uuid.UUID]:
    """A workspace whose purchase of ``PICKED`` waits: (org, key, quote)."""
    org_id, _, key = await insert_org_and_key(session, **org_kw)
    quote_id = await _quote(session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    return org_id, key, quote_id


async def _pass(session, quote_id) -> NumberOffer:
    """One buy pass, with the wait of the last one over."""
    await session.execute(
        update(NumberOffer)
        .where(NumberOffer.id == quote_id)
        .values(expires_at=_ago(minutes=1))
    )
    await session.commit()
    await pending_purchases.buy_one(session, quote_id)
    return await _row(session, quote_id)


async def _set_check(session, vid, **values) -> None:
    await session.execute(
        update(CarrierVerification)
        .where(CarrierVerification.id == vid)
        .values(**values)
    )
    await session.commit()


async def _number(session, org_id, state="pending", e164=PICKED, **over) -> PhoneNumber:
    number = PhoneNumber(
        **{
            "organization_id": org_id,
            "e164": e164,
            "country_code": "GB",
            "number_type": "mobile",
            "provider": "twilio",
            "provisioning_state": state,
            "provisioning_metadata": {
                "offer": _offer(e164).model_dump(mode="json"),
                "billed": False,
            },
            **over,
        }
    )
    session.add(number)
    await session.commit()
    return number


@pytest.mark.parametrize("state", ["rejected", "cancelled"])
async def test_never_registered_to_someone_else_after_its_own_filing_ended(
    client, async_session, quiet, state
) -> None:
    org_id, _, quote_id = await _purchase(client, async_session)
    other = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    own = await _approved(
        async_session, org_id, "person", "BU_b", "Grace Hopper", state=state
    )
    await _file_for(async_session, own, quote_id=quote_id)
    assert await _usable(async_session, quote_id) == []
    # The same person's approval may buy it.
    await _set_check(async_session, other, subject_name="grace hopper")
    assert await _usable(async_session, quote_id) == [other]


async def test_an_older_approval_waits_until_the_papers_had_time_to_come(
    client, async_session, monkeypatch, quiet
) -> None:
    """The purchase is asked for just before its papers are sent: an approval
    the workspace had before must not buy it in between."""
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(hours=24))
    org_id, _, key = await insert_org_and_key(async_session)
    older = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    quote_id = await _quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    assert await _usable(async_session, quote_id) == []
    # No papers came: the approval the workspace has buys it.
    asked = _ago(minutes=1) - number_setup.PAPERS_COME_WITHIN
    (await _row(async_session, quote_id)).buy_when_approved_at = asked
    await _set_check(async_session, older, created_at=asked - timedelta(days=1))
    assert await _usable(async_session, quote_id) == [older]


@pytest.mark.parametrize("newest", [None, "rejected", "draft", "submitted"])
async def test_an_approval_for_the_number_from_before_the_purchase_never_buys(
    client, async_session, monkeypatch, quiet, newest
) -> None:
    """Asked for again, for someone else: the old approval names the wrong
    person, whatever became of the new papers."""
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(hours=24))
    org_id, _, key = await insert_org_and_key(async_session)
    older, _ = await _approved_with_hold(async_session, org_id, 250)
    await _file_for(async_session, older, quote_id=uuid.uuid4(), e164=PICKED)
    quote_id = await _quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    papers = []
    if newest:
        vid = await _approved(
            async_session, org_id, "person", "BU_b", "Grace Hopper", state=newest
        )
        await _file_for(async_session, vid, quote_id=quote_id, e164=PICKED)
        papers = [vid] if newest != "rejected" else []
    assert await _usable(async_session, quote_id) == []
    state = await number_setup.waiting_state(async_session, org_id)
    assert [f.id for f in state.order(state.picks[0])] == papers


async def test_old_ended_papers_for_the_number_block_no_new_purchase(
    client, async_session, quiet
) -> None:
    org_id, _, key = await insert_org_and_key(async_session)
    ended = await _approved(
        async_session, org_id, "person", "BU_a", "Sam Lee", state="cancelled"
    )
    await _file_for(async_session, ended, quote_id=uuid.uuid4(), e164=PICKED)
    approved = await _approved(async_session, org_id, "person", "BU_b", "Grace Hopper")
    quote_id = await _quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    assert await _usable(async_session, quote_id) == [approved]


@pytest.mark.parametrize("state", ["draft", "submitted"])
async def test_papers_already_sent_for_the_number_become_the_purchases(
    client, async_session, quiet, state
) -> None:
    """Sent from another quote before the purchase was asked for: they name
    the person, also once approved or refused."""
    org_id, _, key = await insert_org_and_key(async_session)
    other, _ = await _approved_with_hold(async_session, org_id, 250)
    await _file_for(async_session, other, quote_id=uuid.uuid4(), e164=PICKED)
    papers = await _approved(
        async_session, org_id, "person", "BU_b", "Grace Hopper", state=state
    )
    await _file_for(async_session, papers, quote_id=uuid.uuid4(), e164=PICKED)
    quote_id = await _quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    assert await _usable(async_session, quote_id) == []
    await _set_check(async_session, papers, state="approved")
    assert await _usable(async_session, quote_id) == [papers]
    await _set_check(async_session, papers, state="rejected")
    assert await _usable(async_session, quote_id) == []


async def test_cancelled_newer_papers_leave_the_purchase_to_its_own_approval(
    client, async_session, quiet
) -> None:
    org_id, _, quote_id = await _purchase(client, async_session)
    await _approved_with_hold(async_session, org_id, 250)
    own = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    newer = await _approved(
        async_session, org_id, "person", "BU_b", "Grace Hopper", state="submitted"
    )
    for vid in (own, newer):
        await _file_for(async_session, vid, quote_id=quote_id, e164=PICKED)
    assert await _usable(async_session, quote_id) == []
    await _set_check(async_session, newer, state="cancelled")
    assert await _usable(async_session, quote_id) == [own]


async def test_dismissed_refused_papers_still_name_the_person(
    client, async_session, quiet
) -> None:
    """Dismissing a refused registration makes it cancelled: an older approval
    in another name must not buy the number then."""
    org_id, _, quote_id = await _purchase(client, async_session)
    own = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    newer = await _approved(
        async_session, org_id, "person", "BU_b", "Grace Hopper", state="cancelled"
    )
    for vid in (own, newer):
        await _file_for(async_session, vid, quote_id=quote_id, e164=PICKED)
    await _set_check(async_session, newer, rejection_reason="The photo is blurry.")
    assert await _usable(async_session, quote_id) == []


async def test_a_draft_replaced_by_one_for_another_number_keeps_it_waiting(
    client, async_session, quiet
) -> None:
    org_id, key, first = await _purchase(client, async_session)
    second = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, second)
    replaced = await _approved(
        async_session, org_id, "person", "BU_a", "Sam Lee", state="cancelled"
    )
    await _file_for(async_session, replaced, quote_id=second, e164=OTHER)
    draft = await _approved(
        async_session, org_id, "person", "BU_b", "Sam Lee", state="draft"
    )
    await _file_for(async_session, draft, quote_id=first, e164=PICKED)
    asked = _ago(days=pending_purchases.UNFILED_DAYS + 1)
    (await _row(async_session, second)).buy_when_approved_at = asked
    await async_session.commit()
    assert pending_purchases.waiting(await _pass(async_session, second))


async def test_a_draft_at_another_carrier_is_not_ended_by_the_purchase(
    client, org, carrier, store, async_session, pinned_catalog
) -> None:
    """The purchase bought a number of its own carrier; the draft is for
    another one's."""
    org_id, _ = org
    vid = await _saved(client, async_session, org)
    check = await async_session.get(CarrierVerification, uuid.UUID(vid))
    number = await _number(async_session, org_id, "active", OTHER)
    row = await _row(async_session, check.filed_quote_id)
    row.offer = {**row.offer, "provider": "telnyx"}
    row.buy_when_approved_at, row.number_id = _ago(days=1), number.id
    row.buy_subject_type, row.buy_agreed_cents = "person", NEEDED
    await async_session.commit()
    assert check.provider != "telnyx"
    assert await routes._bought_since(async_session, org_id, [check]) == {}


async def test_papers_left_to_another_purchase_keep_this_one_waiting(
    client, async_session, quiet
) -> None:
    org_id, key, first = await _purchase(client, async_session)
    second = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, second)
    vid = await _approved(
        async_session, org_id, "person", "BU_a", "Sam Lee", state="submitted"
    )
    await _file_for(async_session, vid, quote_id=first, e164=PICKED)
    asked = _ago(days=pending_purchases.UNFILED_DAYS + 1)
    (await _row(async_session, second)).buy_when_approved_at = asked
    await async_session.commit()
    assert pending_purchases.waiting(await _pass(async_session, second))
    await _set_check(async_session, vid, state="cancelled")
    assert (await _pass(async_session, second)).buy_stopped_reason == "expired"


async def test_the_setup_waits_for_a_number_an_approval_buys_after_the_wait(
    client, async_session, monkeypatch, quiet
) -> None:
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(hours=24))
    org_id, _, key = await insert_org_and_key(async_session)
    agent_id = await _texting_agent(async_session, org_id)
    setup = await _setup(async_session, org_id, flow_agent=agent_id)
    await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    quote_id = await _quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    calls = {"capabilities": ["voice"]}
    await _number(async_session, org_id, "active", OTHER, **calls)
    assert await _usable(async_session, quote_id) == []
    assert await number_setup._first(async_session, setup) is None


async def test_the_setup_waits_for_no_purchase_nothing_may_buy(
    client, async_session, quiet
) -> None:
    """Its papers were refused; another person's approval never buys it: a
    number bought meanwhile gets the setup."""
    org_id, _, key = await insert_org_and_key(async_session)
    agent_id = await _texting_agent(async_session, org_id)
    setup = await _setup(async_session, org_id, flow_agent=agent_id)
    quote_id = await _quote(async_session, org_id, _offer(PICKED), expired=True)
    await _waiting(client, key, quote_id)
    await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    own = await _approved(
        async_session, org_id, "person", "BU_b", "Grace Hopper", state="submitted"
    )
    await _file_for(async_session, own, quote_id=quote_id, e164=PICKED)
    calls = {"capabilities": ["voice"]}
    number = await _number(async_session, org_id, "active", OTHER, **calls)
    assert await number_setup._first(async_session, setup) is None
    await _set_check(async_session, own, state="rejected")
    assert (await number_setup._first(async_session, setup)).id == number.id
    # Stopped then: the number the setup found stays the one.
    row = await _row(async_session, quote_id)
    await number_setup.note_purchase_ended(
        async_session, row, datetime.now(timezone.utc)
    )
    assert setup.number_not_before is None


async def test_papers_sent_during_a_buy_stop_it(
    client, async_session, monkeypatch, quiet
) -> None:
    org_id, _, quote_id = await _purchase(client, async_session)
    vid, approval = await _approved_with_hold(async_session, org_id, 250)
    offer = _offer(PICKED, ready=True, approvals=[approval])
    purchase = _carrier(monkeypatch, [offer])
    row = await _row(async_session, quote_id)
    row.offer = {**row.offer, **offer.model_dump(mode="json")}
    row.expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    await async_session.commit()

    async def recheck(*_a, **_k):
        own = await _approved(
            async_session, org_id, "person", "BU_b", "Grace Hopper", state="submitted"
        )
        await _file_for(async_session, own, quote_id=quote_id)
        return ([offer], [])

    monkeypatch.setattr(number_orders, "discover_offers", recheck)
    with pytest.raises(RetryableError):
        await acquire_offer(
            async_session,
            org_id,
            quote_id,
            country="GB",
            kind=None,
            billed=True,
            subject_type="person",
            verification_id=vid,
            pending=True,
        )
    purchase.assert_not_awaited()


async def test_a_refused_filing_keeps_the_purchase_while_it_can_be_sent_again(
    client, async_session, quiet
) -> None:
    """Saved on hold first, paid and refused weeks later: the customer still
    has days to fix it, and the fixed papers must buy the number."""
    org_id, _, quote_id = await _purchase(client, async_session)
    filed = await _approved(
        async_session, org_id, "person", "BU_a", "Sam Lee", state="rejected"
    )
    await _file_for(async_session, filed, quote_id=quote_id, e164=PICKED)
    asked = _ago(days=pending_purchases.UNFILED_DAYS + 1)
    kept = {"application": {"quote_id": str(quote_id)}}
    await _set_check(
        async_session, filed, submitted_at=_ago(days=6), provider_refs=kept
    )
    (await _row(async_session, quote_id)).buy_when_approved_at = asked
    await async_session.commit()
    assert pending_purchases.waiting(await _pass(async_session, quote_id))
    # Its answers are no longer kept: nothing can buy the number any more.
    await _set_check(async_session, filed, submitted_at=_ago(days=31))
    row = await _pass(async_session, quote_id)
    assert row.buy_stopped_reason == "expired"


async def test_another_persons_approval_keeps_no_purchase_waiting(
    client, async_session, quiet
) -> None:
    """It can never buy the number, and the cancelled papers cannot be sent
    again."""
    org_id, _, quote_id = await _purchase(client, async_session)
    await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    own = await _approved(
        async_session, org_id, "person", "BU_b", "Grace Hopper", state="cancelled"
    )
    await _file_for(async_session, own, quote_id=quote_id)
    asked = _ago(days=pending_purchases.UNFILED_DAYS + 1)
    (await _row(async_session, quote_id)).buy_when_approved_at = asked
    await async_session.commit()
    row = await _pass(async_session, quote_id)
    assert row.buy_stopped_reason == "expired"


async def test_a_short_purchase_gets_the_credit_before_a_draft(
    client, org, carrier, store, async_session, monkeypatch, quiet, pinned_catalog
) -> None:
    """The top-up its reminder asked for: the saved registration is newer
    money's business, and says what covers both."""
    org_id, key = org
    quote_id = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, quote_id)
    vid = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    await _file_for(async_session, vid, quote_id=quote_id, e164=OTHER)
    purchase = _carrier(
        monkeypatch, [_offer(OTHER, ready=True, approvals=[_approval_of(vid)])]
    )
    assert (await _pass(async_session, quote_id)).short_of_funds_at is not None
    draft = await _saved(client, async_session, org)
    await _set_balance(async_session, org_id, NEEDED)
    assert NEEDED >= 250
    await _sweep(async_session, carrier, [draft])
    assert await _holds(async_session, org_id) == []
    listed = (await _submit(client, org, draft)).json()
    assert (listed["state"], listed["credit_needed_cents"]) == ("draft", 250)
    await _pass(async_session, quote_id)
    purchase.assert_awaited_once()
    # Bought: what is left counts for the draft.
    await _set_balance(async_session, org_id, NEEDED)
    await _sweep(async_session, carrier, [draft])
    assert await _holds(async_session, org_id) == [-NEEDED]


@pytest.mark.parametrize("number_gone", [True, False])
async def test_the_credit_of_a_failed_order_is_kept_for_the_purchase(
    client, async_session, quiet, number_gone
) -> None:
    """Back in the balance: never for a registration saved on hold."""
    org_id, _, quote_id = await _purchase(client, async_session)
    await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    number = await _number(async_session, org_id)
    (await _row(async_session, quote_id)).number_id = number.id
    await async_session.commit()
    await finish_order(
        async_session,
        number,
        resource_id=None,
        failed=True,
        nothing_ordered=True,
        number_gone=number_gone,
    )
    assert await number_setup.short_purchases_cents(async_session, org_id) == 250


async def test_the_included_number_counts_for_one_short_purchase(
    client, async_session, monkeypatch
) -> None:
    async def cap(*_a, **_k):
        return 250

    monkeypatch.setattr(number_setup, "plan_number_cap_cents", cap)
    org_id, key, first = await _purchase(client, async_session)
    second = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, second)
    await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    for quote_id in (first, second):
        row = await _row(async_session, quote_id)
        row.offer = {**row.offer, "short": True}
    await async_session.commit()
    assert await number_setup.short_purchases_cents(async_session, org_id) == 250


async def test_a_draft_whose_number_is_on_order_takes_no_credit(
    client, org, carrier, store, async_session, pinned_catalog
) -> None:
    org_id, _ = org
    first = await _saved(client, async_session, org)
    second = await _saved(client, async_session, org, "Grace")
    await _set_check(async_session, uuid.UUID(second), filed_e164=OTHER)
    check = await async_session.get(CarrierVerification, uuid.UUID(first))
    await _number(async_session, org_id, e164=check.filed_e164)
    await _set_balance(async_session, org_id, NEEDED)
    await _sweep(async_session, carrier, [first, second])
    check = await async_session.get(
        CarrierVerification, uuid.UUID(second), populate_existing=True
    )
    assert check.state == "submitted"
    assert await _holds(async_session, org_id) == [-NEEDED]


async def test_a_purchases_reminder_drops_no_plain_quote(
    client, async_session, reminders
) -> None:
    org_id, _, quote_id = await _purchase(client, async_session, initial_credit_cents=0)
    await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    plain = await _quote(async_session, org_id, _offer(OTHER))
    (await _row(async_session, plain)).short_of_funds_at = _ago(hours=3)
    await _short(async_session, quote_id)
    await remind_short_of_funds()
    assert reminders == [(str(quote_id), 250)]
    assert (await _row(async_session, plain)).short_of_funds_at is not None


async def test_a_purchase_still_short_is_reminded_once_a_week(
    client, async_session, monkeypatch, quiet, reminders
) -> None:
    org_id, _, quote_id = await _purchase(client, async_session, initial_credit_cents=0)
    await _approved_with_hold(async_session, org_id, 100)
    await _short(async_session, quote_id)
    await remind_short_of_funds()
    assert reminders == [(str(quote_id), 150)]

    async def later(days: int) -> None:
        row = await _row(async_session, quote_id)
        row.reminded_at = _ago(days=days)
        row.short_of_funds_at = _ago(days=days + 1)
        await async_session.commit()
        await remind_short_of_funds()

    await later(6)
    assert len(reminders) == 1
    await later(8)
    assert reminders == [(str(quote_id), 150)] * 2
    await remind_short_of_funds()
    assert len(reminders) == 2
    # Covered by now, or stopped: no other one.
    await _credit(async_session, org_id, 150)
    await later(8)
    await _credit(async_session, org_id, -150)
    row = await _row(async_session, quote_id)
    row.buy_stopped_at, row.buy_stopped_reason = _ago(days=1), "credits"
    await async_session.commit()
    await later(8)
    assert len(reminders) == 2


async def test_a_plain_quote_is_reminded_once(async_session, reminders) -> None:
    org_id, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    quote_id = await _quote(async_session, org_id, _offer(PICKED))
    row = await _row(async_session, quote_id)
    row.reminded_at, row.short_of_funds_at = _ago(days=8), _ago(days=9)
    await async_session.commit()
    await remind_short_of_funds()
    assert reminders == []


async def test_the_customers_own_order_ends_the_purchase_only_once_active(
    client, async_session, monkeypatch, quiet
) -> None:
    org_id, key, quote_id = await _purchase(client, async_session)
    _, approval = await _approved_with_hold(async_session, org_id, 250)
    purchase = _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])
    number = await _number(async_session, org_id)
    assert pending_purchases.waiting(await _pass(async_session, quote_id))
    purchase.assert_not_awaited()
    resp = await client.post(
        "/numbers/pending-purchases",
        json={
            "quote_id": str(await _quote(async_session, org_id, _offer(PICKED))),
            "subject_type": "person",
        },
        headers=_auth(key),
    )
    assert resp.status_code == 409
    assert "still being completed" in resp.json()["detail"]
    number.provisioning_state = "active"
    await async_session.commit()
    row = await _pass(async_session, quote_id)
    assert row.buy_stopped_reason == "owned"


@pytest.mark.parametrize("own", [True, False])
async def test_a_number_the_workspaces_own_order_took_is_not_skipped_for_good(
    client, async_session, monkeypatch, quiet, own
) -> None:
    """The order started during the purchase, and can still fail."""
    org_id, _, quote_id = await _purchase(client, async_session)
    _, approval = await _approved_with_hold(async_session, org_id, 250)
    _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])

    async def taken(*_a, **_k):
        if own:
            await _number(async_session, org_id)
        raise HTTPException(409, number_orders.NUMBER_TAKEN_DETAIL)

    monkeypatch.setattr(pending_purchases, "acquire_offer", taken)
    row = await _pass(async_session, quote_id)
    assert row.offer["refused"] == ([] if own else [PICKED])


async def test_the_days_to_top_up_stop_while_newer_papers_are_in_review(
    client, async_session, quiet
) -> None:
    """Refused after weeks in review: an approval of the same person has the
    whole time to be paid for."""
    org_id, _, quote_id = await _purchase(client, async_session)
    row = await _row(async_session, quote_id)
    row.offer = {**row.offer, "usable_since": _ago(days=20).isoformat()}
    vid = await _approved(
        async_session, org_id, "person", "BU_b", "Grace Hopper", state="submitted"
    )
    await _file_for(async_session, vid, quote_id=quote_id)
    row = await _pass(async_session, quote_id)
    assert "usable_since" not in row.offer
    assert pending_purchases.picked_offer(row)["e164"] == PICKED


async def test_the_purchase_goes_on_when_the_customers_own_order_failed(
    client, async_session, monkeypatch, quiet
) -> None:
    org_id, _, quote_id = await _purchase(client, async_session)
    _, approval = await _approved_with_hold(async_session, org_id, 250)
    purchase = _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])
    number = await _number(async_session, org_id)
    await _pass(async_session, quote_id)
    number.provisioning_state = "failed"
    await async_session.commit()
    await _pass(async_session, quote_id)
    purchase.assert_awaited_once()


async def test_an_unanswered_place_search_waits_before_the_whole_country(
    client, async_session, monkeypatch, quiet
) -> None:
    org_id, _, key = await insert_org_and_key(async_session)
    place = {"number_type": "local", "locality": "Leeds"}
    picked = _offer(PICKED).model_copy(update=place)
    quote_id = await _quote(async_session, org_id, picked, expired=True)
    await _waiting(client, key, quote_id)
    vid = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    await _set_check(async_session, vid, number_type="local")
    far = _offer(OTHER, ready=True, approvals=[_approval_of(vid)]).model_copy(
        update={**place, "locality": "York"}
    )
    _carrier(monkeypatch, [far])

    async def discover(*_a, **kw):
        if kw.get("e164"):
            return ([], [])
        return ([], ["twilio"]) if kw.get("city") else ([far], [])

    monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    for _ in range(pending_purchases.MAX_UNANSWERED_PLACE):
        row = await _pass(async_session, quote_id)
        assert pending_purchases.waiting(row)
        assert row.expires_at > datetime.now(timezone.utc) + timedelta(minutes=30)
        # Not a refusal: the number is not refused, only the place unknown.
        assert not row.offer.get("refusals")
        assert row.offer["e164"] == PICKED
    # It never answered: the country's number is the one to buy.
    row = await _pass(async_session, quote_id)
    assert row.offer["e164"] == OTHER
    assert pending_purchases.picked_offer(row)["e164"] == PICKED


async def test_unanswered_places_are_counted_apart_and_from_the_last_answer(
    monkeypatch,
) -> None:
    place = {"number_type": "local", "locality": "Leeds", "region": "Yorkshire"}
    picked = _offer(PICKED).model_copy(update=place)
    far = _offer(OTHER, ready=True).model_copy(update={"number_type": "local"})
    down = {"city", "region"}

    async def discover(*_a, **kw):
        if kw.get("e164"):
            return ([], [])
        asked = next((p for p in ("city", "region") if kw.get(p)), None)
        return ([], ["twilio"]) if asked in down else ([] if asked else [far], [])

    monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    row = NumberOffer(
        organization_id=uuid.uuid4(),
        offer=picked.model_dump(mode="json"),
        buy_agreed_cents=10_000,
        buy_subject_type="person",
    )
    missed: dict[str, int] = {}

    async def search() -> str | None:
        try:
            found = await pending_purchases._live_offer(row, picked, {}, set(), missed)
        except pending_purchases._PlaceUnanswered:
            return None
        return found.e164

    limit = pending_purchases.MAX_UNANSWERED_PLACE
    assert [await search() for _ in range(2 * limit)] == [None] * 2 * limit
    assert await search() == OTHER
    # An answer starts the count of that search again.
    down.clear()
    await search()
    assert missed == {}


async def test_the_place_count_is_kept_between_passes(
    client, async_session, monkeypatch, quiet
) -> None:
    _, _, quote_id = await _purchase(client, async_session)
    await _approved_with_hold(
        async_session, (await _row(async_session, quote_id)).organization_id, 250
    )
    counts = iter([{"city": 1}, {}])

    async def search(_row, _offer, _approvals, _others, missed):
        missed.clear()
        missed.update(next(counts))

    monkeypatch.setattr(pending_purchases, "_live_offer", search)
    row = await _pass(async_session, quote_id)
    assert row.offer["place_unanswered"] == {"city": 1}
    # Answered, with nothing that fits.
    row = await _pass(async_session, quote_id)
    assert row.offer["place_unanswered"] == {}


async def test_a_replacement_is_searched_with_all_the_pick_does(monkeypatch) -> None:
    picked = _offer(PICKED)
    asked: list[tuple[bool, list[str]]] = []

    async def discover(_org, _country, _kind, caps, **kw):
        asked.append((bool(kw.get("e164")), caps))
        return ([], [])

    monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    row = NumberOffer(
        organization_id=uuid.uuid4(),
        offer={**picked.model_dump(mode="json"), "requested_capabilities": ["voice"]},
        buy_agreed_cents=10_000,
        buy_subject_type="person",
    )
    assert await pending_purchases._live_offer(row, picked, {}) is None
    assert asked == [(True, ["voice"]), (False, ["voice", "sms"])]


async def test_a_replacement_does_all_the_picked_number_does(monkeypatch) -> None:
    """The pick makes calls and texts; the search asked for calls only."""
    picked = _offer(PICKED)
    calls = _offer(OTHER, monthly=100, ready=True).model_copy(
        update={"capabilities": ["voice"]}
    )
    both = _offer("+447700900003", ready=True)
    live = [calls]

    async def discover(*_a, **kw):
        return ([] if kw.get("e164") else live, [])

    monkeypatch.setattr(pending_purchases, "discover_offers", discover)
    row = NumberOffer(
        organization_id=uuid.uuid4(),
        offer={
            **picked.model_dump(mode="json"),
            "requested_capabilities": ["voice"],
        },
        buy_agreed_cents=10_000,
        buy_subject_type="person",
    )
    assert await pending_purchases._live_offer(row, picked, {}) is None
    live.append(both)
    assert (await pending_purchases._live_offer(row, picked, {})).e164 == both.e164


@pytest.mark.parametrize("number_gone", [True, False])
async def test_a_failed_order_of_a_waiting_purchase_is_not_listed(
    client, async_session, quiet, number_gone
) -> None:
    org_id, key, quote_id = await _purchase(client, async_session)
    number = await _number(async_session, org_id)
    (await _row(async_session, quote_id)).number_id = number.id
    await async_session.commit()
    await finish_order(
        async_session,
        number,
        resource_id=None,
        failed=True,
        nothing_ordered=True,
        number_gone=number_gone,
    )
    assert pending_purchases.waiting(await _row(async_session, quote_id))
    assert number.provisioning_state == "failed"
    listed = (await client.get("/numbers", headers=_auth(key))).json()
    assert listed["items"] == []


async def test_a_carrier_busy_at_the_purchase_ends_after_the_same_days(
    client, async_session, monkeypatch, quiet
) -> None:
    org_id, _, quote_id = await _purchase(client, async_session)
    vid, approval = await _approved_with_hold(async_session, org_id, 250)
    _carrier(monkeypatch, [_offer(PICKED, ready=True, approvals=[approval])])

    async def busy(*_a, **_k):
        raise RetryableError("busy")

    monkeypatch.setattr(pending_purchases, "acquire_offer", busy)
    row = await _pass(async_session, quote_id)
    assert pending_purchases.waiting(row)
    # Tried again soon: the number was free a moment ago.
    assert row.expires_at < datetime.now(timezone.utc) + timedelta(minutes=30)
    old = _ago(days=routes.HOLD_AFTER_APPROVAL_DAYS + 1)
    row.buy_when_approved_at = old
    row.offer = {**row.offer, "usable_since": old.isoformat()}
    await _set_check(async_session, vid, approved_at=old)
    row = await _pass(async_session, quote_id)
    assert row.buy_stopped_reason == "unavailable"
    assert quiet == [str(vid)]


@pytest.mark.parametrize(
    "bought_as,subject", [(PICKED, "person"), (OTHER, "person"), (OTHER, "business")]
)
async def test_a_draft_whose_number_is_bought_sets_nothing_aside(
    client, org, carrier, store, async_session, pinned_catalog, bought_as, subject
) -> None:
    """An older approval bought the number, or the closest one, while newer
    papers for it waited for the payment."""
    org_id, _ = org
    vid = await _saved(client, async_session, org)
    check = await async_session.get(CarrierVerification, uuid.UUID(vid))
    quote_id, picked = check.filed_quote_id, check.filed_e164
    number = await _number(
        async_session, org_id, e164=picked if bought_as == PICKED else bought_as
    )
    row = await _row(async_session, quote_id)
    row.buy_when_approved_at, row.number_id = _ago(days=1), number.id
    row.buy_subject_type, row.buy_agreed_cents = subject, NEEDED
    await async_session.commit()
    await _set_balance(async_session, org_id, NEEDED)
    # The order can still fail and need these papers: they are kept.
    await _sweep(async_session, carrier, [vid])
    await async_session.refresh(check)
    assert check.state == "draft"
    assert await _holds(async_session, org_id) == []
    number.provisioning_state = "active"
    await async_session.commit()
    await _sweep(async_session, carrier, [vid])
    await async_session.refresh(check)
    assert check.state == "cancelled"
    assert await _holds(async_session, org_id) == []
    resp = await _submit(client, org, vid)
    assert resp.status_code == 409
    assert "already yours" in resp.json()["detail"]


async def test_papers_with_staff_give_the_credit_back_once_the_number_is_bought(
    client, org, carrier, store, async_session, pinned_catalog
) -> None:
    """Refused on the address after the payment, then another approval bought
    the number."""
    org_id, _ = org
    vid = await _saved(client, async_session, org)
    await _set_balance(async_session, org_id, NEEDED)
    carrier.problems = [Problem(field="address", message="Check it.")]
    assert (await _submit(client, org, vid)).json()["address_check"] is True
    assert await _holds(async_session, org_id) == [-NEEDED]
    check = await async_session.get(CarrierVerification, uuid.UUID(vid))
    await async_session.refresh(check)
    number = await _number(async_session, org_id, e164=check.filed_e164)
    number.provisioning_state = "active"
    await async_session.commit()
    await _sweep(async_session, carrier, [vid])
    await async_session.refresh(check)
    assert check.state == "cancelled"
    assert await verification_hold.open_hold_cents(async_session, org_id, check.id) == 0


async def test_a_draft_saved_after_the_number_was_bought_is_filed(
    client, org, carrier, store, async_session, pinned_catalog
) -> None:
    """Papers for the next number, sent from an old quote."""
    org_id, _ = org
    vid = await _saved(client, async_session, org)
    check = await async_session.get(CarrierVerification, uuid.UUID(vid))
    number = await _number(
        async_session, org_id, "active", check.filed_e164, created_at=_ago(days=2)
    )
    (await _row(async_session, check.filed_quote_id)).number_id = number.id
    await _set_balance(async_session, org_id, NEEDED)
    await _sweep(async_session, carrier, [vid])
    assert await _holds(async_session, org_id) == [-NEEDED]


async def test_a_plain_buy_of_an_ended_purchase_says_so(
    client, async_session, quiet
) -> None:
    _, key, quote_id = await _purchase(client, async_session)
    row = await _row(async_session, quote_id)
    row.offer = {**_offer(OTHER).model_dump(mode="json"), "picked": row.offer}
    row.buy_stopped_at, row.buy_stopped_reason = _ago(days=1), "unavailable"
    await async_session.commit()
    resp = await client.post(
        "/numbers",
        json={"quote_id": str(quote_id), "country_code": "GB", "number_type": "mobile"},
        headers=_auth(key),
    )
    assert resp.status_code == 409
    assert resp.json()["detail"] == number_orders.PURCHASE_ENDED_DETAIL
    assert "held" not in resp.json()["detail"]


async def test_waiting_purchases_come_first_in_the_list(client, async_session) -> None:
    org_id, key, waits = await _purchase(client, async_session)
    ended = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, ended)
    row = await _row(async_session, ended)
    row.buy_stopped_at, row.buy_stopped_reason = _ago(days=1), "unavailable"
    await async_session.commit()
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    assert [p["id"] for p in listed["items"]] == [str(waits), str(ended)]


# What Hail keeps of a refused verification so it can be sent again.
KEPT = {"provider_refs": {"application": {"answers": {}}}}


async def _shown(client, key) -> dict[str, tuple]:
    """Each purchase of the list: its verification and that one's state."""
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    return {
        p["id"]: (p["verification_id"], p["verification_state"])
        for p in listed["items"]
    }


async def test_two_purchases_of_a_kind_each_show_their_own_verification(
    client, async_session
) -> None:
    org_id, key, first = await _purchase(client, async_session)
    second = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, second)
    one = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    two = await _approved(
        async_session, org_id, "person", "BU_b", "Grace Hopper", state="rejected"
    )
    await _file_for(async_session, one, quote_id=first, e164=PICKED)
    await _file_for(async_session, two, quote_id=second, e164=OTHER)
    await _set_check(async_session, two, **KEPT)
    assert await _shown(client, key) == {
        str(first): (str(one), "approved"),
        str(second): (str(two), "rejected"),
    }
    # Another workspace sees none of it.
    _, other_key, other = await _purchase(client, async_session)
    assert await _shown(client, other_key) == {str(other): (None, None)}


async def test_a_verification_at_another_carrier_is_not_shown(
    client, async_session
) -> None:
    org_id, key, quote_id = await _purchase(client, async_session)
    elsewhere = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    await _set_check(async_session, elsewhere, provider="telnyx")
    assert await _shown(client, key) == {str(quote_id): (None, None)}
    own = await _approved(
        async_session, org_id, "person", "BU_b", "Sam Lee", state="submitted"
    )
    assert await _shown(client, key) == {str(quote_id): (str(own), "submitted")}


@pytest.mark.parametrize("name, buys", [("sam lee", True), ("Grace Hopper", False)])
async def test_a_newer_refusal_shows_the_older_approval_only_for_the_same_name(
    client, async_session, name, buys
) -> None:
    org_id, key, quote_id = await _purchase(client, async_session)
    older = await _approved(async_session, org_id, "person", "BU_a", name)
    newer = await _approved(
        async_session, org_id, "person", "BU_b", "Sam Lee", state="rejected"
    )
    await _file_for(async_session, newer, quote_id=quote_id, e164=PICKED)
    await _set_check(async_session, newer, **KEPT)
    want = (str(older), "approved") if buys else (str(newer), "rejected")
    assert await _shown(client, key) == {str(quote_id): want}


@pytest.mark.parametrize(
    "state, reason, shown",
    [
        ("draft", None, True),
        ("submitted", None, True),
        ("rejected", "The photo is blurry.", True),
        ("cancelled", None, False),
        # Refused, then dismissed: it needs new documents.
        ("cancelled", "The photo is blurry.", False),
    ],
)
async def test_the_only_verification_sent_for_a_purchase(
    client, async_session, state, reason, shown
) -> None:
    org_id, key, quote_id = await _purchase(client, async_session)
    vid = await _approved(
        async_session, org_id, "person", "BU_a", "Sam Lee", state=state
    )
    await _file_for(async_session, vid, quote_id=quote_id, e164=PICKED)
    await _set_check(async_session, vid, rejection_reason=reason, **KEPT)
    want = (str(vid), state) if shown else (None, None)
    assert await _shown(client, key) == {str(quote_id): want}


async def _items(client, key) -> dict[str, dict]:
    listed = (await client.get("/numbers/pending-purchases", headers=_auth(key))).json()
    return {p["id"]: p for p in listed["items"]}


async def test_an_older_approval_says_from_when_it_buys(
    client, async_session, monkeypatch, quiet
) -> None:
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(hours=24))
    org_id, _, key = await insert_org_and_key(async_session)
    # The credit it holds is not counted for the purchase yet.
    older, _ = await _approved_with_hold(async_session, org_id, 250)
    quote_id = await _quote(async_session, org_id, _offer(PICKED), expired=True)
    made = await _waiting(client, key, quote_id)
    row = await _row(async_session, quote_id)
    for item in (made, (await _items(client, key))[str(quote_id)]):
        assert item["verification_id"] == str(older)
        assert item["verification_state"] == "approved"
        assert datetime.fromisoformat(item["buys_after"]) == (
            row.buy_when_approved_at + timedelta(hours=24)
        )
        assert item["set_aside_cents"] == 0
    assert await _usable(async_session, quote_id) == []
    row.buy_when_approved_at = _ago(minutes=1) - number_setup.PAPERS_COME_WITHIN
    await async_session.commit()
    item = (await _items(client, key))[str(quote_id)]
    assert (item["verification_id"], item["buys_after"]) == (str(older), None)
    assert item["set_aside_cents"] == 250
    assert await _usable(async_session, quote_id) == [older]


async def test_a_purchase_that_buys_later_takes_no_credit_of_another(
    client, async_session, monkeypatch
) -> None:
    """The approval's credit counts for the one it may buy now only."""
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(hours=24))
    org_id, _, key = await insert_org_and_key(async_session)
    await _approved_with_hold(async_session, org_id, 250)
    now = await _quote(async_session, org_id, _offer(PICKED), expired=True)
    later = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, later)
    await _waiting(client, key, now)
    (await _row(async_session, now)).buy_when_approved_at = _ago(hours=25)
    await async_session.commit()
    items = await _items(client, key)
    assert items[str(now)]["set_aside_cents"] == 250
    assert items[str(now)]["buys_after"] is None
    assert items[str(later)]["set_aside_cents"] == 0
    assert items[str(later)]["buys_after"] is not None


async def test_a_verification_another_number_uses_first_shows_on_both(
    client, async_session, quiet
) -> None:
    """The approval sent for the first number buys the second one once the
    first is bought or stopped: nothing to send for it."""
    org_id, key, first = await _purchase(client, async_session)
    second = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, second)
    approved, _ = await _approved_with_hold(async_session, org_id, 250)
    await _file_for(async_session, approved, quote_id=first, e164=PICKED)
    items = await _items(client, key)
    for quote_id, cents in ((first, 250), (second, 0)):
        item = items[str(quote_id)]
        assert item["verification_id"] == str(approved)
        assert item["verification_state"] == "approved"
        assert item["set_aside_cents"] == cents
        assert item["buys_after"] is None
    assert await _usable(async_session, second) == []
    row = await _row(async_session, first)
    row.buy_stopped_at, row.buy_stopped_reason = _ago(minutes=1), "unavailable"
    await async_session.commit()
    assert await _usable(async_session, second) == [approved]


# Each verification: made for "this" purchase, for the "other" one or for
# "none"; its state; its name. Newest last. ``dismissed``: refused, then
# cancelled.
SAM, GRACE = "Sam Lee", "Grace Hopper"


@pytest.mark.parametrize("hours", [0, 24])
@pytest.mark.parametrize(
    "sent, shown",
    [
        ([], None),
        ([("none", "approved", SAM)], 0),
        ([("none", "draft", SAM)], 0),
        ([("none", "rejected", SAM)], None),
        ([("none", "cancelled", SAM)], None),
        ([("other", "approved", SAM)], 0),
        ([("other", "submitted", SAM)], 0),
        ([("other", "rejected", SAM)], None),
        ([("none", "approved", SAM), ("other", "submitted", GRACE)], 0),
        ([("none", "submitted", SAM), ("other", "approved", GRACE)], 0),
        ([("none", "draft", SAM), ("other", "approved", GRACE)], 0),
        ([("this", "submitted", SAM)], 0),
        ([("this", "cancelled", SAM)], None),
        ([("this", "dismissed", SAM)], None),
        ([("this", "rejected", SAM)], 0),
        ([("none", "approved", SAM), ("this", "rejected", SAM)], 0),
        ([("none", "approved", SAM), ("this", "rejected", GRACE)], 1),
        ([("none", "approved", SAM), ("this", "dismissed", SAM)], 0),
        ([("none", "approved", SAM), ("this", "dismissed", GRACE)], None),
        ([("other", "approved", SAM), ("this", "rejected", SAM)], 0),
        ([("other", "approved", SAM), ("this", "rejected", GRACE)], 1),
        ([("other", "approved", SAM), ("this", "dismissed", SAM)], 0),
        ([("this", "rejected", SAM), ("this", "dismissed", SAM)], 0),
        ([("this", "rejected", SAM), ("this", "cancelled", SAM)], 0),
    ],
)
async def test_no_verification_shows_only_when_none_can_ever_buy(
    client, async_session, monkeypatch, sent, shown, hours
) -> None:
    """Against the rule that stops a purchase nothing can buy any more
    (``_can_still_buy``), within and after the 24 hours."""
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(hours=hours))
    org_id, key, this = await _purchase(client, async_session)
    other = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, other)
    ids = []
    for i, (purchase, state, name) in enumerate(sent):
        dismissed = state == "dismissed"
        vid = await _approved(
            async_session,
            org_id,
            "person",
            f"BU_{i}",
            name,
            state="cancelled" if dismissed else state,
        )
        if purchase != "none":
            quote_id, e164 = (this, PICKED) if purchase == "this" else (other, OTHER)
            await _file_for(async_session, vid, quote_id=quote_id, e164=e164)
        refs = {"bundle_sid": f"BU_{i}", "application": {"answers": {}}}
        await _set_check(
            async_session,
            vid,
            provider_refs=refs,
            submitted_at=_ago(hours=1),
            rejection_reason="Blurry." if dismissed or state == "rejected" else None,
        )
        ids.append(vid)
    item = (await _items(client, key))[str(this)]
    want = None if shown is None else str(ids[shown])
    assert item["verification_id"] == want
    row = await _row(async_session, this)
    assert await pending_purchases._can_still_buy(async_session, row) == bool(want)
    made = any(purchase == "this" for purchase, _, _ in sent)
    assert (item["buys_after"] is not None) == bool(hours and want and not made)
    await _the_wait_ends(async_session, monkeypatch, org_id, this, want)


async def _the_wait_ends(session, monkeypatch, org_id, quote_id, shown) -> None:
    """The 24 hours pass and nothing else changes: the verification shown
    before is the one Hail then tries first, if any may buy."""
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(0))
    state = await number_setup.waiting_state(session, org_id)
    pick = next(p for p in state.picks if p.quote_id == quote_id)
    order = state.order(pick)
    assert not order or str(order[0].id) == shown


@pytest.mark.parametrize(
    "free, others", [("approved", "submitted"), ("submitted", "approved")]
)
async def test_the_free_verification_shows_before_one_left_to_another_number(
    client, async_session, monkeypatch, free, others
) -> None:
    """Hail buys this number with the free one, for its person, also while the
    one sent for the other number is newer or approved first."""
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(hours=24))
    org_id, key, this = await _purchase(client, async_session)
    other = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, other)
    mine = await _approved(async_session, org_id, "person", "BU_a", SAM, state=free)
    newer = await _approved(
        async_session, org_id, "person", "BU_b", GRACE, state=others
    )
    await _file_for(async_session, newer, quote_id=other, e164=OTHER)
    items = await _items(client, key)
    assert items[str(other)]["verification_id"] == str(newer)
    item = items[str(this)]
    assert (item["verification_id"], item["verification_state"]) == (str(mine), free)
    assert item["buys_after"] is not None
    await _the_wait_ends(async_session, monkeypatch, org_id, this, str(mine))


async def test_asking_for_a_purchase_answers_with_the_papers_sent_before(
    client, async_session
) -> None:
    org_id, _, key = await insert_org_and_key(async_session)
    papers = await _approved(
        async_session, org_id, "person", "BU_a", "Sam Lee", state="submitted"
    )
    await _file_for(async_session, papers, quote_id=uuid.uuid4(), e164=PICKED)
    quote_id = await _quote(async_session, org_id, _offer(PICKED), expired=True)
    want = (str(papers), "submitted")
    made = await _waiting(client, key, quote_id)
    assert (made["verification_id"], made["verification_state"]) == want
    # Asked for again, from a new quote of the same number.
    again = await _waiting(
        client, key, await _quote(async_session, org_id, _offer(PICKED))
    )
    assert again["id"] == made["id"]
    assert (again["verification_id"], again["verification_state"]) == want


async def test_a_purchase_that_ended_shows_no_verification(
    client, async_session
) -> None:
    org_id, key, quote_id = await _purchase(client, async_session)
    vid = await _approved(async_session, org_id, "person", "BU_a", "Sam Lee")
    await _file_for(async_session, vid, quote_id=quote_id, e164=PICKED)
    row = await _row(async_session, quote_id)
    row.buy_stopped_at, row.buy_stopped_reason = _ago(days=1), "unavailable"
    await async_session.commit()
    assert await _shown(client, key) == {str(quote_id): (None, None)}


async def test_two_numbers_that_buy_later_show_the_two_hail_uses(
    client, async_session, monkeypatch
) -> None:
    """Each approval's credit pays one number: the second one goes to the
    next approval, before and after the 24 hours."""
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(hours=24))
    org_id, key, _ = await _purchase(client, async_session)
    second = await _quote(async_session, org_id, _offer(OTHER), expired=True)
    await _waiting(client, key, second)
    await _approved_with_hold(async_session, org_id, 250)
    grace = await _approved(async_session, org_id, "person", "BU_g", GRACE)
    await _credit(async_session, org_id, 250)
    await verification_hold.place_hold(
        async_session, org_id, grace, 250, channel="voice"
    )
    await async_session.commit()
    before = await _items(client, key)
    shown = {k: v["verification_id"] for k, v in before.items()}
    assert len(set(shown.values())) == 2
    assert {v["set_aside_cents"] for v in before.values()} == {0}
    monkeypatch.setattr(number_setup, "PAPERS_COME_WITHIN", timedelta(0))
    after = await _items(client, key)
    assert {k: v["verification_id"] for k, v in after.items()} == shown
    assert {v["set_aside_cents"] for v in after.values()} == {250}


@pytest.mark.parametrize("days, shown", [(1, True), (31, False)])
async def test_a_refused_verification_shows_only_while_it_can_be_sent_again(
    client, async_session, days, shown
) -> None:
    org_id, key, quote_id = await _purchase(client, async_session)
    vid = await _approved(
        async_session, org_id, "person", "BU_a", SAM, state="rejected"
    )
    await _file_for(async_session, vid, quote_id=quote_id, e164=PICKED)
    await _set_check(async_session, vid, **KEPT, submitted_at=_ago(days=days))
    want = (str(vid), "rejected") if shown else (None, None)
    assert await _shown(client, key) == {str(quote_id): want}
    row = await _row(async_session, quote_id)
    assert await pending_purchases._can_still_buy(async_session, row) == shown


async def test_a_purchase_that_ends_while_the_list_is_read_is_left_out(
    client, async_session, monkeypatch
) -> None:
    _, key, _ = await _purchase(client, async_session)

    async def ended(db, org):
        return {}

    monkeypatch.setattr(purchase_routes, "papers_by_purchase", ended)
    assert await _items(client, key) == {}
