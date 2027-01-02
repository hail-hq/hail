"""Hail's signup welcome call: POST /internal/welcome-calls and the worker
that dials, retries and emails the summary (hailhq.api.welcome_calls)."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from hailhq.api import welcome_calls as worker
from hailhq.api.routes.internal import welcome_calls as welcome_route
from hailhq.core import welcome_calls as rules
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.call_analysis import CLAIM_LEASE
from hailhq.core.compliance_gate import GateResult
from hailhq.core.config import settings
from hailhq.core.models import (
    Call,
    CallBalanceHold,
    CallEvent,
    OrganizationCallSettings,
    PhoneCheck,
    PhoneNumber,
    SmsTrialPhone,
    UsageEvent,
    WelcomeCall,
)
from hailhq.core.phone_checks import confirm_code, issue_code
from hailhq.core.plans import live_phone_calls
from hailhq.core.pool import CALL_META_FROM_POOL
from hailhq.core.schemas import CallCreate
from pydantic import ValidationError
from sqlalchemy import func, select, update

HMAC_SECRET = "test-internal-secret"
PHONE = "+14155550123"
POOL_E164 = "+14155550100"
OTHER_POOL_E164 = "+14155550101"
# A second line on the same carrier: the welcome call leaves one free.
SPARE_POOL_E164 = "+14155550198"


@pytest.fixture(autouse=True)
def internal_secret_set(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "hail_internal_secret", HMAC_SECRET)


def _signed(body: bytes) -> dict[str, str]:
    sig = hmac.new(HMAC_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Hail-Signature": f"sha256={sig}", "Content-Type": "application/json"}


def _body(**overrides) -> dict:
    return {
        "user_id": str(uuid.uuid4()),
        "organization_id": str(uuid.uuid4()),
        "phone_e164": PHONE,
        "first_name": "Sam",
        "workspace_name": "Northgate Dental",
        "email": "sam@example.com",
        **overrides,
    }


async def _post(client, body: dict):
    raw = json.dumps(body).encode()
    return await client.post(
        "/internal/welcome-calls", content=raw, headers=_signed(raw)
    )


async def _pool(session, e164: str = POOL_E164) -> PhoneNumber:
    number = PhoneNumber(
        organization_id=None,
        e164=e164,
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="twilio",
        provider_resource_id=f"PN_{e164}",
        provisioning_state="active",
        is_pool=True,
    )
    session.add(number)
    await session.commit()
    return number


async def _prove(session, org_id: uuid.UUID, phone: str = PHONE, **check) -> None:
    """The workspace typed back a code Hail sent to ``phone``."""
    values = {
        "method": "sms",
        "verified_at": datetime.now(timezone.utc),
        **check,
    }
    # The row was made before its code was typed back.
    if values["verified_at"] is not None and "created_at" not in values:
        values["created_at"] = values["verified_at"] - timedelta(minutes=2)
    session.add(PhoneCheck(organization_id=org_id, phone_e164=phone, **values))
    await session.commit()


async def _due_row(session, *, proved: bool = True, **overrides) -> WelcomeCall:
    values = {
        "user_id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "phone_e164": PHONE,
        "first_name": "Sam",
        "workspace_name": "Northgate Dental",
        "email": "sam@example.com",
        "due_at": datetime.now(timezone.utc) - timedelta(minutes=1),
        **overrides,
    }
    row = WelcomeCall(**values)
    session.add(row)
    await session.commit()
    if proved:
        # Proved before the row was made: the pool wait counts from the row.
        await _prove(
            session,
            row.organization_id,
            row.phone_e164,
            verified_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
    return row


async def _reload(session, row: WelcomeCall) -> WelcomeCall:
    await session.refresh(row)
    return row


async def _end_call(
    session,
    call_id: uuid.UUID,
    status: str,
    end_reason: str,
    *,
    answered: bool = False,
    ended_ago: timedelta = timedelta(seconds=0),
) -> None:
    now = datetime.now(timezone.utc)
    await session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            status=status,
            end_reason=end_reason,
            answered_at=now - timedelta(seconds=60) if answered else None,
            ended_at=now - ended_ago,
        )
    )
    # The voicebot frees the pool line when it closes the call.
    await session.execute(
        update(PhoneNumber)
        .where(PhoneNumber.reserved_call_id == call_id)
        .values(reserved_call_id=None)
    )
    await session.commit()


async def _make_due(session, row: WelcomeCall) -> None:
    await session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(due_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    )
    await session.commit()


async def _settle(session_factory) -> None:
    async with session_factory() as s:
        await worker.settle_finished_calls(s)


# --------------------------------------------------------------------------- #
# POST /internal/welcome-calls
# --------------------------------------------------------------------------- #


async def test_post_schedules_one_call_per_user(client, async_session) -> None:
    body = _body()
    first = await _post(client, body)
    assert first.status_code == 201, first.text
    created = first.json()
    assert created["status"] == "scheduled"
    assert created["attempts"] == 0
    # A new workspace has not proved the phone: the website sends a code.
    assert created["phone_proved"] is False
    due = datetime.fromisoformat(created["due_at"])
    delay = (due - datetime.fromisoformat(created["created_at"])).total_seconds()
    assert 40 <= delay <= 50

    # Same user again: the first row, no new call.
    again = await _post(client, body)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == created["id"]
    await _prove(async_session, uuid.UUID(body["organization_id"]))
    proved = await _post(client, body)
    assert proved.status_code == 200 and proved.json()["phone_proved"] is True
    # A proved call never moves to another phone.
    other = await _post(client, {**body, "phone_e164": "+14155550199"})
    assert other.status_code == 200 and other.json()["phone_e164"] == PHONE
    rows = (await async_session.execute(select(WelcomeCall))).scalars().all()
    assert len(rows) == 1 and rows[0].phone_e164 == PHONE


async def test_a_call_waiting_for_its_code_moves_to_a_corrected_phone(
    client, async_session
) -> None:
    """A mistyped phone: the next save names the right one, and the call
    that waits for its first code moves there, keeping its request time."""
    body = _body()
    created = (await _post(client, body)).json()
    fixed = await _post(client, {**body, "phone_e164": "+1 (415) 555-0199"})
    assert fixed.status_code == 200, fixed.text
    out = fixed.json()
    assert out["id"] == created["id"] and out["phone_e164"] == "+14155550199"
    assert out["phone_proved"] is False
    assert out["created_at"] == created["created_at"]
    # The old phone is free again for anyone.
    assert (await _post(client, _body())).status_code == 201


@pytest.mark.parametrize(
    "change", [{"attempts": 1}, {"status": "answered"}, {"opted_out_at": "now"}]
)
async def test_a_placed_or_stopped_call_never_moves(
    client, async_session, change
) -> None:
    body = _body()
    created = (await _post(client, body)).json()
    row = await async_session.get(WelcomeCall, uuid.UUID(created["id"]))
    for key, value in change.items():
        setattr(row, key, datetime.now(timezone.utc) if value == "now" else value)
    await async_session.commit()
    again = await _post(client, {**body, "phone_e164": "+14155550199"})
    assert again.status_code == 200 and again.json()["phone_e164"] == PHONE


async def test_a_move_to_a_phone_that_had_a_welcome_call_is_refused(
    client, async_session
) -> None:
    assert (await _post(client, _body(phone_e164="+14155550199"))).status_code == 201
    body = _body()
    created = (await _post(client, body)).json()
    resp = await _post(client, {**body, "phone_e164": "+14155550199"})
    assert resp.status_code == 409, resp.text
    async_session.expire_all()
    row = await async_session.get(WelcomeCall, uuid.UUID(created["id"]))
    assert row.phone_e164 == PHONE


async def test_post_refuses_a_phone_that_had_a_welcome_call(client) -> None:
    assert (await _post(client, _body())).status_code == 201
    # Same phone written another way, another user.
    resp = await _post(client, _body(phone_e164="+1 (415) 555-0123"))
    assert resp.status_code == 409, resp.text


async def test_post_refuses_new_calls_past_the_hourly_cap(client, monkeypatch) -> None:
    monkeypatch.setattr(welcome_route, "HOURLY_CAP", 2)
    for phone in ("+14155550101", "+14155550102"):
        assert (await _post(client, _body(phone_e164=phone))).status_code == 201
    resp = await _post(client, _body(phone_e164="+14155550103"))
    assert resp.status_code == 429, resp.text


async def test_post_checks_phone_and_signature(client) -> None:
    assert (await _post(client, _body(phone_e164="12"))).status_code == 422
    assert (await _post(client, _body(first_name="  "))).status_code == 422
    raw = json.dumps(_body()).encode()
    resp = await client.post(
        "/internal/welcome-calls",
        content=raw,
        headers={"X-Hail-Signature": "sha256=bad", "Content-Type": "application/json"},
    )
    assert resp.status_code == 401


def test_call_api_refuses_the_welcome_metadata_key() -> None:
    """A customer can never mark its own call as one Hail pays for."""
    with pytest.raises(ValidationError, match="reserved"):
        CallCreate(
            to=PHONE,
            system_prompt="hi",
            recipient_consent=True,
            consent_source="test",
            metadata={rules.WELCOME_CALL_META: "x"},
        )


# --------------------------------------------------------------------------- #
# Dialing
# --------------------------------------------------------------------------- #


async def test_dial_places_a_hail_paid_call(async_session, livekit_mock) -> None:
    pool = await _pool(async_session)
    spare = await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session)

    assert await worker.dial_next(livekit_mock)

    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 1
    call = await async_session.get(Call, row.last_call_id)
    await async_session.refresh(call)
    assert call.status == "dialing"
    assert call.organization_id == row.organization_id
    assert call.from_number_id in {pool.id, spare.id} and call.to_e164 == PHONE
    assert call.metadata_["source"] == "welcome"
    assert call.metadata_[CALL_META_BILLED] is False
    assert call.metadata_[CALL_META_FROM_POOL] is True
    assert call.metadata_[rules.WELCOME_CALL_META] == str(row.id)
    assert call.max_duration_seconds == rules.MAX_DURATION_SECONDS
    # Hail's instructions never reach the customer's call record.
    assert call.initial_prompt is None
    # Never billed: no hold and no usage row from the API, and the org has
    # no credits at all. The voicebot side is in voicebot/tests/test_agent.py.
    holds = (await async_session.execute(select(CallBalanceHold))).scalars().all()
    usage = (await async_session.execute(select(UsageEvent))).scalars().all()
    assert holds == [] and usage == []
    # A new user's own first call is not refused while Hail calls them.
    assert await live_phone_calls(async_session, row.organization_id) == 0

    meta = livekit_mock.dispatch_agent.await_args.kwargs["metadata"]
    assert meta["org_name"] == "Hail"
    assert meta["tools"] == []
    assert meta["first_message"] is None and meta["ai_disclosure"] is True
    assert "Sam" in meta["system_prompt"]
    assert "prices" in meta["system_prompt"]
    sip = livekit_mock.create_sip_participant.await_args.kwargs
    line = await async_session.get(PhoneNumber, call.from_number_id)
    await async_session.refresh(line)
    assert sip["to_e164"] == PHONE and sip["from_e164"] == line.e164
    assert line.reserved_call_id == call.id


async def _dialed_call(session, livekit_mock, row: WelcomeCall) -> Call:
    await _pool(session)
    await _pool(session, SPARE_POOL_E164)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(session, row)
    call = await session.get(Call, row.last_call_id)
    await session.refresh(call)
    return call


async def test_welcome_call_is_recorded_by_default(
    async_session, livekit_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workspace with no recording choice records the call, kept for the
    deploy's default period, like its own calls."""
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    monkeypatch.setattr(settings, "hail_recording_retention_days", 30)
    call = await _dialed_call(
        async_session, livekit_mock, await _due_row(async_session)
    )

    assert call.metadata_["recording_enabled"] is True
    assert call.metadata_["recording_status"] == "requested"
    assert call.metadata_["recording_retention_days"] == 30


async def _workspace_row(session, **choice) -> WelcomeCall:
    row = await _due_row(session)
    session.add(OrganizationCallSettings(organization_id=row.organization_id, **choice))
    await session.commit()
    return row


async def test_welcome_call_keeps_the_workspace_recording_period(
    async_session, livekit_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    row = await _workspace_row(async_session, recording_retention_days=7)
    call = await _dialed_call(async_session, livekit_mock, row)

    assert call.metadata_["recording_enabled"] is True
    assert call.metadata_["recording_retention_days"] == 7


async def test_welcome_call_keeps_the_workspace_transcript_period(
    async_session, livekit_mock
) -> None:
    row = await _workspace_row(async_session, transcript_retention_days=7)
    call = await _dialed_call(async_session, livekit_mock, row)

    assert call.metadata_["transcript_retention_days"] == 7


async def test_welcome_call_is_not_recorded_when_the_workspace_turned_it_off(
    async_session, livekit_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    row = await _workspace_row(async_session, recording_enabled=False)
    call = await _dialed_call(async_session, livekit_mock, row)

    assert call.metadata_["recording_enabled"] is False
    assert call.metadata_["recording_status"] == "disabled"


async def test_welcome_call_is_not_recorded_where_the_deploy_records_nothing(
    async_session, livekit_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "hail_recording_enabled", False)
    call = await _dialed_call(
        async_session, livekit_mock, await _due_row(async_session)
    )

    assert call.metadata_["recording_enabled"] is False


async def test_nothing_due_dials_nothing(async_session, livekit_mock) -> None:
    await _pool(async_session)
    row = await _due_row(async_session)
    row.due_at = datetime.now(timezone.utc) + timedelta(seconds=30)
    await async_session.commit()
    assert not await worker.dial_next(livekit_mock)
    livekit_mock.create_room.assert_not_awaited()


async def test_retries_once_after_no_answer_then_stops(
    async_session, session_factory, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session)

    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    first_call = row.last_call_id
    await _end_call(async_session, first_call, "no_answer", "user_unavailable")
    before = datetime.now(timezone.utc)
    await _settle(session_factory)

    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 1
    wait = (row.due_at - before).total_seconds()
    assert 590 <= wait <= 610
    # Not yet due: no second dial.
    assert not await worker.dial_next(livekit_mock)

    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 2
    assert row.last_call_id != first_call

    # Voicemail on the second try: the voicebot closes it no_answer.
    await _end_call(
        async_session,
        row.last_call_id,
        "no_answer",
        "voicemail_reached",
        answered=True,
    )
    await _settle(session_factory)
    row = await _reload(async_session, row)
    assert row.status == "unanswered" and row.attempts == 2
    await _make_due(async_session, row)
    assert not await worker.dial_next(livekit_mock)
    assert livekit_mock.create_sip_participant.await_count == 2


async def test_declined_or_busy_call_is_not_retried(
    async_session, session_factory, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    await _end_call(async_session, row.last_call_id, "busy", "user_rejected")
    await _settle(session_factory)

    row = await _reload(async_session, row)
    assert row.status == "unanswered" and row.attempts == 1
    await _make_due(async_session, row)
    assert not await worker.dial_next(livekit_mock)
    assert livekit_mock.create_sip_participant.await_count == 1


async def test_answered_call_is_not_retried(
    async_session, session_factory, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    await _end_call(
        async_session, row.last_call_id, "completed", "normal_hangup", answered=True
    )
    await _settle(session_factory)
    row = await _reload(async_session, row)
    assert row.status == "answered" and row.attempts == 1


async def test_completed_call_without_answer_stamp_is_not_retried(
    async_session, session_factory, livekit_mock
) -> None:
    """A missed answer signal: the call still completed, so a person was
    reached."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    await _end_call(async_session, row.last_call_id, "completed", "normal_hangup")
    await _settle(session_factory)
    row = await _reload(async_session, row)
    assert row.status == "answered" and row.attempts == 1


async def test_busy_pool_waits_without_counting_a_dial(
    async_session, livekit_mock
) -> None:
    row = await _due_row(async_session)
    before = datetime.now(timezone.utc)

    assert await worker.dial_next(livekit_mock)

    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0
    assert row.due_at >= before + rules.POOL_BUSY_RETRY - timedelta(seconds=5)
    livekit_mock.create_room.assert_not_awaited()

    # A line frees up: the call goes out.
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 1


async def test_busy_pool_gives_up_after_the_wait_limit(
    async_session, livekit_mock
) -> None:
    row = await _due_row(async_session)
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(
            created_at=datetime.now(timezone.utc)
            - rules.POOL_WAIT_LIMIT
            - timedelta(minutes=1),
            step_started_at=datetime.now(timezone.utc)
            - rules.POOL_WAIT_LIMIT
            - timedelta(minutes=1),
        )
    )
    await async_session.commit()
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "unanswered" and row.attempts == 0


async def test_a_phone_not_proved_by_code_waits_for_its_proof(
    async_session, livekit_mock
) -> None:
    """A pool line reaches only a phone the workspace proved with a code:
    the row is not picked, and dials once the phone is proved."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session, proved=False)

    assert not await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0
    livekit_mock.create_room.assert_not_awaited()

    await _prove(async_session, row.organization_id)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 1


async def test_a_phone_never_proved_keeps_its_welcome_call(
    async_session, livekit_mock
) -> None:
    """Waiting for a proof never uses up the one welcome call: past the
    pool wait limit the row is still scheduled, and dials once proved."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session, proved=False)
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(
            created_at=datetime.now(timezone.utc)
            - rules.POOL_WAIT_LIMIT
            - timedelta(hours=2),
            step_started_at=datetime.now(timezone.utc)
            - rules.POOL_WAIT_LIMIT
            - timedelta(hours=2),
        )
    )
    await async_session.commit()
    assert not await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0
    livekit_mock.create_room.assert_not_awaited()

    await _prove(async_session, row.organization_id)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 1


async def test_a_call_never_placed_within_the_proof_wait_ends(
    async_session, livekit_mock
) -> None:
    """A phone proved weeks after signup is not welcomed: the row is not
    picked once the proof wait has passed, and the sweep ends it."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    old = datetime.now(timezone.utc) - rules.PROOF_WAIT - rules.POOL_WAIT_LIMIT
    late = await _due_row(async_session, proved=False)
    placed = await _due_row(
        async_session, proved=False, phone_e164="+14155550177", attempts=1
    )
    fresh = await _due_row(async_session, proved=False, phone_e164="+14155550178")
    for row in (late, placed):
        await async_session.execute(
            update(WelcomeCall)
            .where(WelcomeCall.id == row.id)
            .values(
                created_at=old - timedelta(minutes=1),
                step_started_at=old - timedelta(minutes=1),
            )
        )
    stale = await _due_row(
        async_session, proved=False, phone_e164="+14155550179", attempts=1
    )
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == stale.id)
        .values(
            created_at=old - timedelta(hours=1),
            step_started_at=old - timedelta(hours=1),
            due_at=old - timedelta(minutes=1),
        )
    )
    await async_session.commit()
    await _prove(async_session, late.organization_id)
    await _prove(async_session, stale.organization_id, phone="+14155550179")
    assert not await worker.dial_next(livekit_mock)
    livekit_mock.create_room.assert_not_awaited()

    assert await worker.end_unproved(async_session) == 2
    assert (await _reload(async_session, late)).status == "refused"
    # A retry that waited as long for its proof ends too.
    assert (await _reload(async_session, stale)).status == "unanswered"
    # A retry due just now keeps its wait; a new call keeps waiting.
    assert (await _reload(async_session, placed)).status == "scheduled"
    assert (await _reload(async_session, fresh)).status == "scheduled"


async def test_a_phone_proved_in_time_keeps_its_pool_wait_past_the_proof_wait(
    async_session, livekit_mock
) -> None:
    """Proved just inside the proof wait, a busy pool does not cost the
    call: past the proof wait the row is still picked until its pool wait
    ends."""
    now = datetime.now(timezone.utc)
    created = now - rules.PROOF_WAIT + timedelta(minutes=5)
    row = await _due_row(async_session, proved=False)
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(created_at=created, step_started_at=created)
    )
    await async_session.commit()
    await _prove(
        async_session, row.organization_id, verified_at=now - timedelta(minutes=20)
    )
    # No pool line: the row waits.
    assert await worker.dial_next(livekit_mock)
    assert (await _reload(async_session, row)).attempts == 0

    # The proof wait passes while the pool is busy; then a line frees.
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(
            created_at=created - timedelta(minutes=10),
            step_started_at=created - timedelta(minutes=10),
        )
    )
    await async_session.commit()
    await _make_due(async_session, row)
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 1


async def test_a_phone_proved_after_the_proof_wait_is_not_welcomed(
    async_session, livekit_mock
) -> None:
    """Proved after the proof wait but before the sweep: picked, then
    refused, never dialed."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session, proved=False)
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(
            created_at=datetime.now(timezone.utc)
            - rules.PROOF_WAIT
            - timedelta(minutes=10),
            step_started_at=datetime.now(timezone.utc)
            - rules.PROOF_WAIT
            - timedelta(minutes=10),
        )
    )
    await async_session.commit()
    await _prove(async_session, row.organization_id)
    assert await worker.dial_next(livekit_mock)
    assert (await _reload(async_session, row)).status == "refused"
    livekit_mock.create_room.assert_not_awaited()


async def test_the_pool_wait_counts_from_the_proof(async_session, livekit_mock) -> None:
    """A row proved long after it was made gets the full pool wait: no free
    line on its first try is a wait, not the end of its call."""
    row = await _due_row(async_session, proved=False)
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(
            created_at=datetime.now(timezone.utc)
            - rules.POOL_WAIT_LIMIT
            - timedelta(hours=2),
            step_started_at=datetime.now(timezone.utc)
            - rules.POOL_WAIT_LIMIT
            - timedelta(hours=2),
        )
    )
    await async_session.commit()
    await _prove(async_session, row.organization_id)

    # No pool line at all.
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0
    assert row.due_at > datetime.now(timezone.utc)


async def test_a_phone_stopped_after_the_pick_waits_without_ending(
    async_session, livekit_mock, monkeypatch
) -> None:
    """The proof ends between the due query and the checks: the row waits
    for a new proof, still scheduled."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session)
    monkeypatch.setattr(worker, "phone_proved_by_code", AsyncMock(return_value=False))
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0
    assert row.due_at > datetime.now(timezone.utc)
    livekit_mock.create_room.assert_not_awaited()


@pytest.mark.parametrize(
    "check",
    [
        # Carried over from before phone checks: no code proved it.
        {"method": "existing"},
        # Proved, then stopped.
        {"stopped_at": datetime.now(timezone.utc)},
        # A code sent, never typed back.
        {"verified_at": None},
        # A carried-over row got a code that was never typed back, before
        # issue_code kept ``existing``: the method reads sms, but its
        # verified_at is still the one it was carried over with.
        {
            "verified_at": datetime.now(timezone.utc) - timedelta(days=30),
            "created_at": datetime.now(timezone.utc) - timedelta(days=30),
            "send_log": [{"at": datetime.now(timezone.utc).isoformat()}],
        },
    ],
)
async def test_a_check_without_a_live_code_proof_does_not_count(
    async_session, livekit_mock, check: dict
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session, proved=False)
    await _prove(async_session, row.organization_id, **check)

    assert not await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0
    livekit_mock.create_room.assert_not_awaited()


async def test_a_carried_over_phone_counts_only_once_its_code_is_confirmed(
    async_session, livekit_mock, monkeypatch
) -> None:
    """A code sent to a carried-over phone is not a proof until it is typed
    back; then it is."""
    monkeypatch.setattr(settings, "hail_provider_secret_key", "test-secret-key")
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session, proved=False)
    await _prove(async_session, row.organization_id, method="existing")
    check, code, _ = await issue_code(async_session, row.organization_id, PHONE, "call")
    await async_session.commit()
    assert check.method == "existing" and check.verified_at is not None
    assert not await worker.dial_next(livekit_mock)

    check = await confirm_code(async_session, row.organization_id, check.id, code)
    await async_session.commit()
    assert check.method == "call"
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 1


async def test_a_new_code_to_a_proved_phone_keeps_its_proof(
    async_session, livekit_mock, monkeypatch
) -> None:
    """Sending another code to a phone proved with a code does not end the
    proof: it stays as verified as the API and the console show it."""
    monkeypatch.setattr(settings, "hail_provider_secret_key", "test-secret-key")
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session, proved=False)
    check, code, _ = await issue_code(async_session, row.organization_id, PHONE, "sms")
    await confirm_code(async_session, row.organization_id, check.id, code)
    await issue_code(async_session, row.organization_id, PHONE, "sms")
    await async_session.commit()

    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 1


async def test_a_code_typed_back_after_its_send_counts_as_proved(
    async_session, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session, proved=False)
    sent = datetime.now(timezone.utc) - timedelta(minutes=5)
    await _prove(
        async_session, row.organization_id, send_log=[{"at": sent.isoformat()}]
    )

    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 1


async def test_a_verified_trial_texting_phone_counts_as_proved(
    async_session, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = await _due_row(async_session, proved=False)
    async_session.add(
        SmsTrialPhone(
            organization_id=row.organization_id,
            phone_e164=PHONE,
            status="verified",
            consent_version="test",
            consent_at=datetime.now(timezone.utc),
            verified_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()

    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.attempts == 1


async def test_carrier_failure_retries_from_another_pool_line(
    async_session, session_factory, livekit_mock
) -> None:
    first_line = await _pool(async_session)
    second_line = await _pool(async_session, OTHER_POOL_E164)
    row = await _due_row(async_session)
    answers = livekit_mock.create_sip_participant.side_effect
    livekit_mock.create_sip_participant.side_effect = RuntimeError("trunk down")

    assert await worker.dial_next(livekit_mock)

    row = await _reload(async_session, row)
    failed = await async_session.get(Call, row.last_call_id)
    await async_session.refresh(failed)
    assert failed.status == "failed"
    assert failed.end_reason == "sip_participant_failed"
    # The line is free again.
    lines = (
        (await async_session.execute(select(PhoneNumber).where(PhoneNumber.is_pool)))
        .scalars()
        .all()
    )
    for line in lines:
        await async_session.refresh(line)
        assert line.reserved_call_id is None
    livekit_mock.delete_room.assert_awaited()

    before = datetime.now(timezone.utc)
    await _settle(session_factory)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 1
    assert row.due_at <= before + rules.CARRIER_RETRY + timedelta(seconds=5)

    livekit_mock.create_sip_participant.side_effect = answers
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    retry = await async_session.get(Call, row.last_call_id)
    assert row.attempts == 2
    assert {failed.from_number_id, retry.from_number_id} == {
        first_line.id,
        second_line.id,
    }


async def test_a_row_that_raises_does_not_block_the_queue(
    async_session, livekit_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A due row whose checks raise moves back, so the next row still dials."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    bad = await _due_row(
        async_session, due_at=datetime.now(timezone.utc) - timedelta(minutes=5)
    )
    good = await _due_row(async_session, phone_e164="+14155550124")
    real_refusal = worker._refusal

    async def refusal(db, row):
        if row.id == bad.id:
            raise RuntimeError("gate down")
        return await real_refusal(db, row)

    monkeypatch.setattr(worker, "_refusal", refusal)
    before = datetime.now(timezone.utc)
    with pytest.raises(RuntimeError):
        await worker.dial_next(livekit_mock)
    bad = await _reload(async_session, bad)
    assert bad.status == "scheduled" and bad.attempts == 0
    assert bad.due_at >= before + rules.CARRIER_RETRY - timedelta(seconds=5)

    assert await worker.dial_next(livekit_mock)
    good = await _reload(async_session, good)
    assert good.status == "calling" and good.attempts == 1


async def test_opted_out_row_is_never_dialed(async_session, livekit_mock) -> None:
    await _pool(async_session)
    await _due_row(async_session, opted_out_at=datetime.now(timezone.utc))
    assert not await worker.dial_next(livekit_mock)
    livekit_mock.create_room.assert_not_awaited()


async def test_blocked_destination_is_refused(
    async_session, livekit_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "hail_blocked_e164_prefixes", "+1415555")
    await _pool(async_session)
    row = await _due_row(async_session)

    assert await worker.dial_next(livekit_mock)

    row = await _reload(async_session, row)
    assert row.status == "refused" and row.attempts == 0
    livekit_mock.create_room.assert_not_awaited()


@pytest.mark.parametrize("cause", ["velocity", "catalog"])
async def test_a_passing_refusal_waits_instead_of_refusing(
    async_session, livekit_mock, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """A velocity hit or an unreadable catalog can clear by itself: the row
    waits like a busy pool, and gives up only after POOL_WAIT_LIMIT."""
    if cause == "velocity":

        async def gate(*_args, **_kwargs):
            return GateResult(allowed=False, reason="velocity", checks={})

        monkeypatch.setattr(worker, "check_call_allowed", gate)
    else:

        def unreadable(_country):
            raise FileNotFoundError("catalog")

        monkeypatch.setattr(worker, "sells_in", unreadable)
    await _pool(async_session)
    row = await _due_row(async_session)

    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0
    assert row.due_at > datetime.now(timezone.utc)
    livekit_mock.create_room.assert_not_awaited()

    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(
            created_at=datetime.now(timezone.utc)
            - rules.POOL_WAIT_LIMIT
            - timedelta(minutes=1),
            step_started_at=datetime.now(timezone.utc)
            - rules.POOL_WAIT_LIMIT
            - timedelta(minutes=1),
        )
    )
    await async_session.commit()
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "unanswered" and row.attempts == 0


async def test_hail_number_is_refused(async_session, livekit_mock) -> None:
    await _pool(async_session)
    await _pool(async_session, OTHER_POOL_E164)
    row = await _due_row(async_session, phone_e164=OTHER_POOL_E164)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "refused"


# --------------------------------------------------------------------------- #
# Summary email
# --------------------------------------------------------------------------- #


async def _answered_call(async_session, *, ended_ago: timedelta) -> WelcomeCall:
    pool = await _pool(async_session)
    row = await _due_row(async_session)
    call = Call(
        organization_id=row.organization_id,
        from_number_id=pool.id,
        from_e164=pool.e164,
        to_e164=PHONE,
        voice_config={},
        status="queued",
        metadata_={rules.WELCOME_CALL_META: str(row.id)},
    )
    async_session.add(call)
    await async_session.flush()
    async_session.add_all(
        [
            CallEvent(
                call_id=call.id,
                kind="agent_turn",
                payload={"role": "assistant", "text": "What are you building?"},
            ),
            CallEvent(
                call_id=call.id,
                kind="user_turn",
                payload={"role": "user", "text": "A booking line for my clinic."},
            ),
        ]
    )
    row.status = "answered"
    row.attempts = 1
    row.last_call_id = call.id
    await async_session.commit()
    await _end_call(
        async_session,
        call.id,
        "completed",
        "normal_hangup",
        answered=True,
        ended_ago=ended_ago,
    )
    return row


def _fake_model(answer: dict | None):
    calls: list[dict] = []

    async def read_text(**kwargs):
        calls.append(kwargs)
        return answer

    return read_text, calls


async def test_summary_email_is_sent_once(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _answered_call(async_session, ended_ago=timedelta(seconds=30))
    read_text, model_calls = _fake_model(
        {
            "building": "A booking line for a clinic.",
            "call_feel": "Natural, a little slow.",
            "help": "A guide for calendar booking.",
            "opted_out": False,
        }
    )
    monkeypatch.setattr(worker, "read_text", read_text)
    send = AsyncMock()

    assert await worker.send_next_summary(send)
    assert not await worker.send_next_summary(send)

    send.assert_awaited_once()
    subject, body = send.await_args.args
    assert "Sam" in subject and "Northgate Dental" in subject
    for value in (
        "Sam",
        "sam@example.com",
        "Northgate Dental",
        PHONE,
        str(row.last_call_id),
        "A booking line for a clinic.",
        "Natural, a little slow.",
        "A guide for calendar booking.",
    ):
        assert value in body
    assert "http" not in body
    assert "A booking line for my clinic." in model_calls[0]["prompt"]
    row = await _reload(async_session, row)
    assert row.summary_sent_at is not None and row.opted_out_at is None


async def test_summary_waits_for_the_last_turns(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _answered_call(async_session, ended_ago=timedelta(seconds=0))
    send = AsyncMock()
    assert not await worker.send_next_summary(send)
    send.assert_not_awaited()


async def test_opt_out_is_saved(async_session, monkeypatch: pytest.MonkeyPatch) -> None:
    row = await _answered_call(async_session, ended_ago=timedelta(seconds=30))
    read_text, _ = _fake_model(
        {
            "building": "Not said",
            "call_feel": "Not said",
            "help": "Not said",
            "opted_out": True,
        }
    )
    monkeypatch.setattr(worker, "read_text", read_text)
    send = AsyncMock()
    assert await worker.send_next_summary(send)
    row = await _reload(async_session, row)
    assert row.opted_out_at is not None
    assert "not to call them again" in send.await_args.args[1]


async def test_summary_email_goes_out_when_no_model_is_set_up(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _answered_call(async_session, ended_ago=timedelta(seconds=30))
    read_text, _ = _fake_model(None)
    monkeypatch.setattr(worker, "read_text", read_text)
    monkeypatch.setattr(worker, "text_reader_configured", lambda: False)
    send = AsyncMock()
    assert await worker.send_next_summary(send)
    body = send.await_args.args[1]
    assert "No summary" in body and str(row.last_call_id) in body
    assert "not to call them again" in body


async def _expire_summary_claim(async_session, row: WelcomeCall) -> None:
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(summary_claimed_at=func.now() - CLAIM_LEASE - timedelta(seconds=1))
    )
    await async_session.commit()


async def test_failed_model_is_tried_again_before_the_email(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost model answer would also lose a spoken opt-out: the email
    waits for another try instead of going out without it."""
    row = await _answered_call(async_session, ended_ago=timedelta(seconds=30))
    failing, _ = _fake_model(None)
    monkeypatch.setattr(worker, "read_text", failing)
    monkeypatch.setattr(worker, "text_reader_configured", lambda: True)
    send = AsyncMock()

    assert await worker.send_next_summary(send)
    send.assert_not_awaited()
    row = await _reload(async_session, row)
    assert row.summary_sent_at is None and row.summary_claimed_at is not None
    # The claim holds until its lease runs out.
    assert not await worker.send_next_summary(send)

    await _expire_summary_claim(async_session, row)
    answering, _ = _fake_model(
        {
            "building": "Not said",
            "call_feel": "Not said",
            "help": "Not said",
            "opted_out": True,
        }
    )
    monkeypatch.setattr(worker, "read_text", answering)
    assert await worker.send_next_summary(send)
    send.assert_awaited_once()
    row = await _reload(async_session, row)
    assert row.summary_sent_at is not None and row.opted_out_at is not None


async def test_model_failing_past_the_retry_limit_sends_a_flagged_email(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _answered_call(
        async_session,
        ended_ago=rules.SUMMARY_RETRY_LIMIT + timedelta(minutes=1),
    )
    read_text, _ = _fake_model(None)
    monkeypatch.setattr(worker, "read_text", read_text)
    monkeypatch.setattr(worker, "text_reader_configured", lambda: True)
    send = AsyncMock()

    assert await worker.send_next_summary(send)
    body = send.await_args.args[1]
    assert "No summary" in body and "not to call them again" in body
    row = await _reload(async_session, row)
    assert row.summary_sent_at is not None and row.opted_out_at is None


async def test_failed_send_is_retried_later(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _answered_call(async_session, ended_ago=timedelta(seconds=30))
    read_text, _ = _fake_model(None)
    monkeypatch.setattr(worker, "read_text", read_text)
    monkeypatch.setattr(worker, "text_reader_configured", lambda: False)
    send = AsyncMock(side_effect=RuntimeError("ses down"))
    with pytest.raises(RuntimeError):
        await worker.send_next_summary(send)
    row = await _reload(async_session, row)
    assert row.summary_sent_at is None and row.summary_claimed_at is not None
    # The claim holds until its lease runs out.
    assert not await worker.send_next_summary(AsyncMock())


async def test_no_mail_sender_sends_nothing(async_session) -> None:
    await _answered_call(async_session, ended_ago=timedelta(seconds=30))
    assert not await worker.send_next_summary(None)


async def test_last_free_line_stays_for_customers(async_session, livekit_mock) -> None:
    """With one free line on a carrier, the welcome call waits: a new
    user's own first test call may need it."""
    await _pool(async_session)
    row = await _due_row(async_session)

    assert await worker.dial_next(livekit_mock)

    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0
    livekit_mock.create_room.assert_not_awaited()
