"""What a workspace that never paid can try for free: one budget of call
seconds and carrier cost over every kind of free call, and its emails."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.core import free_tests
from hailhq.core.free_tests import (
    FREE_CALL_COST_LIMIT_MICROS,
    FREE_CALL_SECONDS,
    MIN_PHONE_SECONDS,
    FreeCallsLeft,
    free_calls_left,
    free_emails_sent,
)
from hailhq.core.models import Call, Email, EmailDomain, PhoneNumber, WelcomeCall
from hailhq.core.welcome_calls import SAMPLE_CALL_MAX_MINUTE_MICROS, SAMPLE_STEP_META
from sqlalchemy import select

pytestmark = pytest.mark.asyncio

PHONE = "+447911123456"
BROWSER = {"browser_trial": True}
TRIAL = {"call_trial": "dialed"}
RUN = {SAMPLE_STEP_META: "agent"}


@pytest.fixture(autouse=True)
def rate(monkeypatch) -> dict[str, int]:
    """What a minute costs, for every line and phone."""
    kept = {"micros": 100_000}
    for name in ("worst_minute_micros", "call_minute_micros"):
        monkeypatch.setattr(free_tests, name, lambda *_a: kept["micros"])
    return kept


async def _call(session, org, meta, seconds: float | None, **over) -> Call:
    """A finished free call that lasted ``seconds``; None: never answered."""
    now = datetime.now(timezone.utc)
    browser = "browser_trial" in meta
    ended = {
        "status": "completed" if seconds else "no_answer",
        "answered_at": now - timedelta(seconds=seconds) if seconds else None,
        "ended_at": now,
        "end_reason": "normal_hangup" if seconds else "user_unavailable",
    }
    line = None
    if not browser:
        line = await session.scalar(select(PhoneNumber).limit(1)) or PhoneNumber(
            e164="+14155550100",
            country_code="US",
            number_type="local",
            provider="twilio",
            provisioning_state="active",
            is_pool=True,
        )
        session.add(line)
        await session.flush()
    call = Call(
        **{
            "organization_id": org,
            "direction": "inbound" if browser else "outbound",
            "transport": "browser" if browser else "phone",
            "provider": "browser" if browser else "twilio",
            "from_number_id": line.id if line else None,
            "from_e164": None if browser else "+14155550100",
            "to_e164": None if browser else PHONE,
            "max_duration_seconds": FREE_CALL_SECONDS,
            "voice_config": {},
            "metadata_": meta,
            **ended,
            **over,
        }
    )
    session.add(call)
    await session.commit()
    return call


async def _left(session, org) -> FreeCallsLeft:
    return await free_calls_left(session, org, datetime.now(timezone.utc))


async def test_every_kind_of_free_call_uses_one_budget(async_session) -> None:
    org = uuid.uuid4()
    for meta in (BROWSER, RUN, TRIAL):
        await _call(async_session, org, meta, 60)
    # Not free, or of another workspace.
    await _call(async_session, org, {"source": "api"}, 200)
    await _call(async_session, uuid.uuid4(), TRIAL, 200)
    left = await _left(async_session, org)
    assert left.seconds == FREE_CALL_SECONDS - 180
    # Only the phone calls cost the carrier's rate.
    assert left.micros == FREE_CALL_COST_LIMIT_MICROS - 2 * 100_000
    assert left.rate == 100_000 and not left.live and not left.used_up


async def test_a_live_call_counts_its_whole_limit(async_session) -> None:
    org = uuid.uuid4()
    now = datetime.now(timezone.utc)
    live = {"status": "in_progress", "ended_at": None, "end_reason": None}
    await _call(
        async_session, org, RUN, 1, max_duration_seconds=200, answered_at=now, **live
    )
    left = await _left(async_session, org)
    assert left.seconds == 100 and left.live


async def test_a_call_nobody_answered_uses_nothing(async_session) -> None:
    org = uuid.uuid4()
    await _call(async_session, org, TRIAL, None)
    left = await _left(async_session, org)
    assert left == FreeCallsLeft(
        FREE_CALL_SECONDS, FREE_CALL_COST_LIMIT_MICROS, rate=None, live=False
    )


async def test_a_long_call_counts_at_most_its_limit(async_session) -> None:
    org = uuid.uuid4()
    await _call(async_session, org, TRIAL, 5000, max_duration_seconds=120)
    left = await _left(async_session, org)
    assert left.seconds == FREE_CALL_SECONDS - 120
    # The goodbye after the limit can start a new minute.
    assert left.micros == FREE_CALL_COST_LIMIT_MICROS - 3 * 100_000


@pytest.mark.parametrize(
    ("micros", "seconds"),
    [
        (10_000, FREE_CALL_SECONDS),
        (100_000, 290),
        (200_000, 110),
        (300_000, MIN_PHONE_SECONDS),
        (SAMPLE_CALL_MAX_MINUTE_MICROS, MIN_PHONE_SECONDS),
    ],
)
async def test_a_costlier_phone_gets_fewer_minutes(micros, seconds) -> None:
    fresh = FreeCallsLeft(
        FREE_CALL_SECONDS, FREE_CALL_COST_LIMIT_MICROS, rate=None, live=False
    )
    assert fresh.phone_seconds(micros, at_most=FREE_CALL_SECONDS) == seconds
    # A shorter limit of the agent or the request holds.
    assert fresh.phone_seconds(micros, at_most=30) == 30


async def test_after_the_first_call_the_cost_limit_is_the_end() -> None:
    left = FreeCallsLeft(240, 200_000, rate=300_000, live=False)
    assert left.phone_seconds(300_000, at_most=300) == 0 and left.used_up
    assert left.phone_seconds(100_000, at_most=300) == 110


async def test_no_phone_call_under_a_minute() -> None:
    left = FreeCallsLeft(MIN_PHONE_SECONDS - 1, 500_000, rate=None, live=False)
    assert left.phone_seconds(10_000, at_most=300) == 0


@pytest.mark.parametrize(
    ("seconds", "micros", "limit"),
    [(300, 10_000, 240), (150, 10_000, 90), (90, 10_000, 90), (300, 250_000, 60)],
)
async def test_a_minute_stays_for_the_next_step(seconds, micros, limit) -> None:
    left = FreeCallsLeft(seconds, FREE_CALL_COST_LIMIT_MICROS, rate=None, live=False)
    assert left.phone_seconds(micros, at_most=240, keep_one=True) == limit


async def test_free_emails_count_talks_and_test_runs(async_session) -> None:
    org, user = uuid.uuid4(), uuid.uuid4()
    talk = await _call(async_session, org, BROWSER, 30)
    phone = await _call(async_session, org, {"source": "api"}, 30)
    domain = EmailDomain(
        organization_id=org,
        kind="custom",
        domain="mail.a.test",
        verification_status="verified",
    )
    async_session.add(domain)
    await async_session.flush()
    for call, status in ((talk, "sent"), (talk, "queued"), (phone, "sent")):
        async_session.add(
            Email(
                organization_id=org,
                email_domain_id=domain.id,
                direction="outbound",
                status=status,
                from_address="a@example.com",
                to_addresses=["b@example.com"],
                subject="Hi",
                body_text="Hello",
                metadata_={"call_id": str(call.id)},
            )
        )
    async_session.add(
        WelcomeCall(
            organization_id=org,
            user_id=user,
            phone_e164=PHONE,
            first_name="Sam",
            workspace_name="Northgate Dental",
            email="b@example.com",
            kind="sample",
            status="answered",
            email_status="sent",
            due_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()
    assert await free_emails_sent(async_session, org) == 3
    assert await free_emails_sent(async_session, uuid.uuid4()) == 0
