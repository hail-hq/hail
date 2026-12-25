"""Calls at the same time: the per-workspace limit on live phone calls
(hailhq.core.plans.call_limit_reached), on calls out and calls in."""

# The fixtures imported from test_subscription_plans are test arguments here.
# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.core import inbound_calls
from hailhq.core.call_failures import call_failure_message
from hailhq.core.config import settings
from hailhq.core.handover import HANDOVER_ANSWERED, HANDOVER_EVENT_KIND
from hailhq.core.models import (
    AuditLog,
    Call,
    CallEvent,
    OrganizationCallSettings,
    OrganizationPlan,
    PhoneNumber,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.core.phone_checks import CHECK_CALL_KEYS
from hailhq.core.plans import (
    CALLS_PER_CALLER,
    CONCURRENT_CALLS,
    PAY_AS_YOU_GO_CONCURRENT_CALLS,
    call_limit,
    call_limit_reached,
    live_phone_calls,
)
from hailhq.core.testing.numbers import unique_e164
from sqlalchemy import select

from .conftest import insert_org_and_key
from .test_subscription_plans import (  # noqa: F401 (billing_on, inbound, quote: fixtures)
    INBOUND_DIALED,
    _call,
    _inbound_org,
    _plan,
    _ring,
    billing_on,
    inbound,
    quote,
)
from .test_verifications_api import pinned_catalog  # noqa: F401 (autouse fixture)


async def _live(s, org, n, *, status="in_progress", ago=timedelta(0), **over):
    """``n`` phone calls of ``org`` started ``ago``."""
    now = datetime.now(timezone.utc)
    number = PhoneNumber(
        organization_id=org,
        e164=unique_e164(),
        country_code="US",
        number_type="local",
        provider="twilio",
        provisioning_state="active",
    )
    s.add(number)
    await s.flush()
    calls = []
    for i in range(n):
        call = Call(
            organization_id=org,
            from_number_id=number.id,
            from_e164=number.e164,
            to_e164=f"+1415555{i:04d}",
            direction="outbound",
            status=status,
            voice_config={},
            max_duration_seconds=300,
            requested_at=now - ago,
            started_at=now - ago,
            **over,
        )
        if status in ("completed", "failed"):
            call.end_reason = "normal_hangup" if status == "completed" else "unknown"
            call.ended_at = now
        s.add(call)
        calls.append(call)
    await s.commit()
    return calls


# ---------------------------------------------------------------------------
# The limit


async def test_limit_by_tier(async_session, billing_on):
    payg, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    assert await call_limit(async_session, payg) == PAY_AS_YOU_GO_CONCURRENT_CALLS == 2
    for slug, tier, expected in (
        ("p", "pro", 10),
        ("b", "business", 25),
        ("e", "enterprise", 25),
    ):
        org, _, _ = await insert_org_and_key(
            async_session, org_slug=slug, initial_credit_cents=0
        )
        await _plan(async_session, org, tier=tier)
        assert (
            await call_limit(async_session, org) == CONCURRENT_CALLS[tier] == expected
        )


async def test_contract_number_wins_and_must_be_positive(async_session, billing_on):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, tier="enterprise")
    plan = (await async_session.execute(select(OrganizationPlan))).scalar_one()
    plan.concurrent_calls = 60
    await async_session.commit()
    assert await call_limit(async_session, org) == 60
    plan.concurrent_calls = 0
    with pytest.raises(Exception, match="organization_plans_concurrent_calls_check"):
        await async_session.commit()


async def test_unpaid_plan_is_pay_as_you_go(async_session, billing_on):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _plan(async_session, org, tier="business", status="past_due")
    assert await call_limit(async_session, org) == PAY_AS_YOU_GO_CONCURRENT_CALLS


async def test_self_host_has_no_limit(async_session, monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", "")
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _live(async_session, org, 10)
    assert await call_limit(async_session, org) is None
    assert await call_limit_reached(async_session, org) is None


# ---------------------------------------------------------------------------
# What counts as live


async def test_only_live_phone_calls_count(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    other, _, _ = await insert_org_and_key(
        async_session, org_slug="o", initial_credit_cents=0
    )
    await _live(async_session, org, 1, status="queued")
    await _live(async_session, org, 1, status="ringing")
    await _live(async_session, org, 1, status="in_progress")
    await _live(async_session, org, 2, status="completed")
    await _live(async_session, other, 3)
    assert await live_phone_calls(async_session, org) == 3


@pytest.mark.parametrize("check_key", CHECK_CALL_KEYS)
async def test_check_calls_do_not_count(async_session, check_key):
    """Phone system ownership and phone code calls are Hail's own."""
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    await _live(async_session, org, 1, metadata_={check_key: "n-1"})
    await _live(async_session, org, 1)
    assert await live_phone_calls(async_session, org) == 1


async def test_stuck_rows_do_not_count(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    grace = settings.hail_pool_release_grace_seconds
    # Past its limit plus the reconciler's grace: cannot still be running.
    await _live(async_session, org, 2, ago=timedelta(seconds=300 + grace + 60))
    # Inside it: still live.
    await _live(async_session, org, 1, ago=timedelta(seconds=300 + grace - 60))
    assert await live_phone_calls(async_session, org) == 1


async def test_answered_handover_counts_until_the_backstop(async_session):
    org, _, _ = await insert_org_and_key(async_session, initial_credit_cents=0)
    (long_call,) = await _live(async_session, org, 1, ago=timedelta(hours=2))
    (stuck,) = await _live(async_session, org, 1, ago=timedelta(hours=13))
    for call in (long_call, stuck):
        async_session.add(
            CallEvent(
                call_id=call.id,
                kind=HANDOVER_EVENT_KIND,
                payload={"outcome": HANDOVER_ANSWERED},
            )
        )
    await async_session.commit()
    # Two people still talking count; one past the 12 h backstop does not.
    assert await live_phone_calls(async_session, org) == 1


# ---------------------------------------------------------------------------
# Calls out


async def test_call_out_over_the_limit_is_refused(
    client, async_session, livekit_mock, add_phone_number, quote, billing_on
):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=5000)
    async_session.add(
        OrganizationCallSettings(organization_id=org, max_duration_seconds=600)
    )
    await async_session.commit()
    await add_phone_number(async_session, org)
    first = await _call(client, key)
    assert first.status_code == 201, first.text
    assert (await _call(client, key)).status_code == 201
    # Pay as you go: 2 at once.
    refused = await _call(client, key)
    assert refused.status_code == 429
    detail = refused.json()["detail"]
    assert detail.startswith("too many calls at once")
    assert "its plan allows (2)" in detail and "/console/billing#plan" in detail
    blocked = (
        (
            await async_session.execute(
                select(AuditLog).where(AuditLog.action == "call.blocked")
            )
        )
        .scalars()
        .all()
    )
    assert [b.payload["reason"] for b in blocked] == ["too_many_calls"]
    # No call row, and the hold goes nowhere: only the 2 placed calls exist.
    async_session.expire_all()
    rows = (await async_session.execute(select(Call))).scalars().all()
    assert len(rows) == 2
    # One ends: the next call goes through.
    call = await async_session.get(Call, uuid.UUID(first.json()["id"]))
    call.status, call.end_reason = "completed", "normal_hangup"
    call.ended_at = datetime.now(timezone.utc)
    await async_session.commit()
    assert (await _call(client, key)).status_code == 201


async def test_call_out_on_a_plan_uses_the_plan_limit(
    client, async_session, livekit_mock, add_phone_number, quote, billing_on
):
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=5000)
    await _plan(async_session, org, tier="pro", minutes=6000)
    await add_phone_number(async_session, org)
    await _live(async_session, org, CONCURRENT_CALLS["pro"] - 1)
    assert (await _call(client, key)).status_code == 201
    assert (await _call(client, key)).status_code == 429


# ---------------------------------------------------------------------------
# Calls in


async def test_call_in_over_the_limit_is_refused(async_session, inbound, billing_on):
    org = await _inbound_org(async_session, credits=500)
    async_session.add(
        WebhookSubscription(
            organization_id=org,
            target_url="https://example.com/hook",
            secret_encrypted="fake",
            status="active",
            event_types=["call.received", "call.failed"],
        )
    )
    await async_session.commit()
    await _live(async_session, org, 1)
    assert isinstance(await _ring(async_session, 1), inbound_calls.Accepted)
    outcome = await _ring(async_session, 2)
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "too_many_calls"
    call = await async_session.get(Call, outcome.call_id)
    assert (call.status, call.end_reason, call.direction) == (
        "failed",
        "too_many_calls",
        "inbound",
    )
    deliveries = (
        (
            await async_session.execute(
                select(WebhookDelivery).where(
                    WebhookDelivery.event_type == "call.failed"
                )
            )
        )
        .scalars()
        .all()
    )
    assert [d.payload["data"]["end_reason"] for d in deliveries] == ["too_many_calls"]
    assert call_failure_message("failed", {}, "too_many_calls").startswith(
        "Too many calls were in progress"
    )


async def test_call_in_on_business_takes_more(async_session, inbound, billing_on):
    org = await _inbound_org(async_session, credits=500)
    await _plan(async_session, org, tier="business", minutes=6000)
    await _live(async_session, org, 24)
    assert isinstance(await _ring(async_session, 1), inbound_calls.Accepted)
    assert (await _ring(async_session, 2)).reason == "too_many_calls"


async def _ring_from(s, caller, n):
    return await inbound_calls.open_inbound_call(
        s,
        inbound_calls.SipAttributes(
            dialed=INBOUND_DIALED,
            caller=caller,
            trunk_id="ST_in_tw",
            room_name=f"hail-in-from-{n}",
            provider_call_sid=f"sip-call-from-{n}",
        ),
    )


async def test_one_caller_never_takes_every_place(async_session, inbound, billing_on):
    org = await _inbound_org(async_session, credits=500)
    await _plan(async_session, org, tier="business", minutes=6000)
    caller, other = "+14155550123", "+14155550188"
    for n in range(CALLS_PER_CALLER):
        assert isinstance(
            await _ring_from(async_session, caller, n), inbound_calls.Accepted
        )
    refused = await _ring_from(async_session, caller, 9)
    assert isinstance(refused, inbound_calls.Rejected)
    assert refused.reason == "too_many_calls_from_caller"
    # Its own message: the workspace limit is not the cause.
    assert call_failure_message(
        "failed", {}, "too_many_calls_from_caller"
    ) != call_failure_message("failed", {}, "too_many_calls")
    # Another caller still gets through: the workspace has places left.
    assert isinstance(
        await _ring_from(async_session, other, 10), inbound_calls.Accepted
    )
    assert await live_phone_calls(async_session, org) == CALLS_PER_CALLER + 1


async def test_call_in_over_the_limit_is_refused_before_the_price(
    async_session, inbound, billing_on
):
    # Plan minutes only (no credits): a call in is priced first, unless it is
    # over the limit.
    org = await _inbound_org(async_session)
    await _plan(async_session, org, tier="pro", minutes=6000)
    await _live(async_session, org, CONCURRENT_CALLS["pro"])
    outcome = await _ring(async_session, 1)
    assert outcome.reason == "too_many_calls"
    assert inbound.quotes == 0


async def test_call_in_paid_from_credits_is_refused_by_the_locked_check(
    async_session, inbound, billing_on
):
    # Credits pay the call: it is never priced, and the locked check still
    # refuses it over the limit.
    org = await _inbound_org(async_session, credits=500)
    await _live(async_session, org, PAY_AS_YOU_GO_CONCURRENT_CALLS)
    outcome = await _ring(async_session, 1)
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "too_many_calls"
    assert inbound.quotes == 0


async def test_unknown_from_number_is_refused_before_the_limit(
    client, async_session, livekit_mock, quote, billing_on
):
    # livekit_mock and quote: guards, so a regression fails here, not on the network.
    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=5000)
    await _live(async_session, org, PAY_AS_YOU_GO_CONCURRENT_CALLS)
    r = await client.post(
        "/calls",
        json={
            "to": "+2348100000000",
            "from": "+14165550999",  # outside _live's +1415 numbers
            "system_prompt": "hi",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {key}"},
    )
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "from"]
