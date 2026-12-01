"""The number emails the API asks hail.so to send: "number ready" when an
order turns active, and the top-up reminder an hour after a Buy click that
was short of credits."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from hailhq.api import number_orders
from hailhq.api.number_orders import (
    TOP_UP_REMINDER_DELAY,
    TOP_UP_REMINDER_GAP,
    purge_expired_quotes,
    reconcile_order,
    remind_short_of_funds,
)
from hailhq.core.models import AccountCredit, NumberOffer, PhoneNumber
from sqlalchemy import select, update

from .test_didww_orders import DID, ORDER, buy, catalogs, seed_quote  # noqa: F401


@pytest.fixture
def ready(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(number_orders, "notify_number_ready", sent.append)
    return sent


@pytest.fixture
def reminders(monkeypatch):
    sent: list[tuple[str, int]] = []
    monkeypatch.setattr(
        number_orders,
        "notify_number_top_up_reminder",
        lambda quote_id, cents: sent.append((quote_id, cents)),
    )
    return sent


async def _quote(db, quote_id) -> NumberOffer:
    """The quote as the database has it now."""
    return (
        await db.execute(
            select(NumberOffer)
            .where(NumberOffer.id == quote_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _leave_balance(db, org, cents: int) -> None:
    """Debit the test org's 100000-cent balance down to ``cents``."""
    db.add(
        AccountCredit(
            organization_id=org,
            kind="debit",
            channel="voice",
            amount_cents=cents - 100000,
            qty=1,
            ref=f"test:{uuid4()}",
            source="test",
        )
    )
    await db.commit()


async def _short_click(db, org, *, ago: timedelta):
    """A quote whose Buy click was short of credits ``ago``."""
    row, offer = await seed_quote(db, org, address_id=None)
    row.short_of_funds_at = datetime.now(timezone.utc) - ago
    await db.commit()
    return row, offer


async def _didww_order(monkeypatch, state):
    monkeypatch.setattr(
        "hailhq.core.providers.voice.didww.place_didww_order",
        AsyncMock(return_value=ORDER),
    )
    outcome = AsyncMock(return_value=state)
    monkeypatch.setattr(
        "hailhq.core.providers.voice.didww.didww_order_outcome", outcome
    )
    return outcome


async def test_an_order_that_turns_active_pings_ready_once(
    async_session, org_and_key, monkeypatch, ready
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    outcome = await _didww_order(monkeypatch, ("pending", None, ORDER))
    number = await buy(async_session, org, row, monkeypatch, offer)
    assert ready == []
    outcome.return_value = ("active", DID, ORDER)
    await reconcile_order(async_session, number, force=True)
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "active"
    assert ready == [str(number.id)]


async def test_a_failed_order_sends_no_ready_ping(
    async_session, org_and_key, monkeypatch, ready
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    outcome = await _didww_order(monkeypatch, ("pending", None, ORDER))
    number = await buy(async_session, org, row, monkeypatch, offer)
    outcome.return_value = ("failed", None, ORDER)
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "failed"
    assert ready == []


async def test_a_buy_short_of_credits_is_kept_on_the_quote(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    await _leave_balance(async_session, org, 50)
    row, offer = await seed_quote(async_session, org, address_id=None)
    with pytest.raises(HTTPException) as exc:
        await buy(async_session, org, row, monkeypatch, offer)
    assert exc.value.status_code == 402
    first = (await _quote(async_session, row.id)).short_of_funds_at
    assert first is not None
    # A second short click keeps the first moment.
    with pytest.raises(HTTPException):
        await buy(async_session, org, row, monkeypatch, offer)
    assert (await _quote(async_session, row.id)).short_of_funds_at == first


async def test_reminder_goes_out_an_hour_after_the_short_click(
    async_session, org_and_key, reminders
):
    org, _, _ = org_and_key
    await _leave_balance(async_session, org, 50)
    row, _ = await _short_click(
        async_session, org, ago=TOP_UP_REMINDER_DELAY + timedelta(minutes=1)
    )
    await remind_short_of_funds()
    # $3.50 monthly + $3.50 setup, $0.50 in the balance.
    assert reminders == [(str(row.id), 650)]
    assert (await _quote(async_session, row.id)).reminded_at is not None
    await remind_short_of_funds()
    assert len(reminders) == 1


async def test_no_reminder_before_the_hour(async_session, org_and_key, reminders):
    org, _, _ = org_and_key
    row, _ = await _short_click(async_session, org, ago=timedelta(minutes=30))
    await remind_short_of_funds()
    assert reminders == []
    assert (await _quote(async_session, row.id)).short_of_funds_at


async def test_reminder_says_zero_when_the_balance_covers_it_now(
    async_session, org_and_key, reminders
):
    org, _, _ = org_and_key
    row, _ = await _short_click(
        async_session, org, ago=TOP_UP_REMINDER_DELAY + timedelta(minutes=1)
    )
    await remind_short_of_funds()
    assert reminders == [(str(row.id), 0)]


async def test_reminder_counts_the_credit_a_verification_set_aside(
    async_session, org_and_key, reminders, monkeypatch
):
    org, _, _ = org_and_key
    await _leave_balance(async_session, org, 50)
    row, _ = await seed_quote(async_session, org)
    row.short_of_funds_at = datetime.now(timezone.utc) - timedelta(hours=2)
    await async_session.commit()

    async def holds(db, org_id, ids):
        return {i: 350 for i in ids}

    monkeypatch.setattr(number_orders.verification_hold, "open_holds", holds)
    await remind_short_of_funds()
    # $7.00 total, $0.50 balance, $3.50 set aside by the verification.
    assert reminders == [(str(row.id), 300)]


async def test_a_number_not_bought_through_an_order_does_not_cancel_the_reminder(
    async_session, org_and_key, reminders
):
    org, _, _ = org_and_key
    row, _ = await _short_click(
        async_session, org, ago=TOP_UP_REMINDER_DELAY + timedelta(minutes=1)
    )
    async_session.add(
        PhoneNumber(
            id=uuid4(),
            organization_id=org,
            e164="+351300000098",
            country_code="PT",
            number_type="national",
            capabilities=["voice"],
            # Not bought through an order: no "offer" in its metadata.
            provider="twilio",
            provisioning_state="active",
            is_pool=False,
            provisioning_metadata={},
        )
    )
    await async_session.commit()
    await remind_short_of_funds()
    assert reminders == [(str(row.id), 0)]


async def test_no_ready_ping_for_a_closed_org(
    async_session, org_and_key, monkeypatch, ready
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    outcome = await _didww_order(monkeypatch, ("pending", None, ORDER))
    number = await buy(async_session, org, row, monkeypatch, offer)
    monkeypatch.setattr(number_orders, "org_is_closed", AsyncMock(return_value=True))
    outcome.return_value = ("active", DID, ORDER)
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "active"
    assert ready == []


async def test_no_reminder_after_the_org_bought_a_number(
    async_session, org_and_key, reminders
):
    org, _, _ = org_and_key
    row, _ = await _short_click(
        async_session, org, ago=TOP_UP_REMINDER_DELAY + timedelta(minutes=1)
    )
    async_session.add(
        PhoneNumber(
            id=uuid4(),
            organization_id=org,
            e164="+351300000099",
            country_code="PT",
            number_type="national",
            capabilities=["voice"],
            provider="didww",
            provisioning_state="active",
            is_pool=False,
            provisioning_metadata={"offer": {}},
        )
    )
    await async_session.commit()
    await remind_short_of_funds()
    assert reminders == []
    quote = await _quote(async_session, row.id)
    assert quote.short_of_funds_at is None and quote.reminded_at is None


async def test_one_reminder_per_org_per_gap(async_session, org_and_key, reminders):
    org, _, _ = org_and_key
    earlier, _ = await _short_click(async_session, org, ago=timedelta(days=3))
    earlier.reminded_at = datetime.now(timezone.utc) - timedelta(days=2)
    await async_session.commit()
    await _short_click(
        async_session, org, ago=TOP_UP_REMINDER_DELAY + timedelta(minutes=1)
    )
    await remind_short_of_funds()
    assert reminders == []


async def test_only_the_latest_short_click_is_reminded(
    async_session, org_and_key, reminders
):
    org, _, _ = org_and_key
    old, _ = await _short_click(async_session, org, ago=timedelta(hours=5))
    new, _ = await _short_click(async_session, org, ago=timedelta(hours=2))
    await remind_short_of_funds()
    assert [q for q, _ in reminders] == [str(new.id)]
    assert (await _quote(async_session, old.id)).short_of_funds_at is None


async def test_purge_keeps_a_reminded_quote_for_the_gap(async_session, org_and_key):
    org, _, _ = org_and_key
    kept, _ = await _short_click(async_session, org, ago=timedelta(days=3))
    gone, _ = await _short_click(async_session, org, ago=timedelta(days=9))
    for row, reminded in ((kept, 2), (gone, TOP_UP_REMINDER_GAP.days + 1)):
        await async_session.execute(
            update(NumberOffer)
            .where(NumberOffer.id == row.id)
            .values(
                expires_at=datetime.now(timezone.utc) - timedelta(days=3),
                reminded_at=datetime.now(timezone.utc) - timedelta(days=reminded),
            )
        )
    await async_session.commit()
    await purge_expired_quotes()
    left = set(
        (
            await async_session.execute(
                select(NumberOffer.id).where(NumberOffer.organization_id == org)
            )
        )
        .scalars()
        .all()
    )
    assert kept.id in left and gone.id not in left
