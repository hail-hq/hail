"""Stale-call reconciler — backstop that force-closes stuck non-terminal calls.

The hot path closes a call via the voicebot's ``on_call_end`` shutdown
callback. When that never runs (worker crash, dropped LiveKit teardown), the
call pins at a non-terminal status forever. :func:`sweep_stale_calls` is the
deterministic backstop, mirroring :func:`sweep_pool_reservations`'s bounds
(``COALESCE(started_at, requested_at) + max_duration_seconds + grace``).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.core import recordings
from hailhq.core.models import (
    Call,
    CallEvent,
    PhoneNumber,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.core.phone_checks import CHECK_CALL_KEYS
from hailhq.core.reconcile import sweep_stale_calls
from hailhq.core.testing.numbers import unique_e164
from sqlalchemy import select, update


async def _make_call(
    session,
    *,
    status: str = "dialing",
    started_at: datetime | None = None,
    requested_at: datetime | None = None,
    max_duration_seconds: int | None = 300,
    end_reason: str | None = None,
    metadata: dict | None = None,
) -> Call:
    pn = PhoneNumber(
        organization_id=uuid.uuid4(),
        e164=unique_e164(),
        country_code="US",
        number_type="local",
        provider="twilio",
        provider_resource_id=f"PN-{uuid.uuid4()}",
        provisioning_state="active",
    )
    session.add(pn)
    await session.flush()

    call = Call(
        organization_id=pn.organization_id,
        from_number_id=pn.id,
        from_e164=pn.e164,
        to_e164="+14155551234",
        voice_config={"stt": "deepgram", "tts": "cartesia"},
        status=status,
        max_duration_seconds=max_duration_seconds,
        end_reason=end_reason,
        metadata_=metadata or {},
    )
    session.add(call)
    await session.commit()
    await session.refresh(call)

    # started_at / requested_at are set post-insert so we can backdate them.
    values: dict = {}
    if started_at is not None:
        values["started_at"] = started_at
    if requested_at is not None:
        values["requested_at"] = requested_at
    if values:
        await session.execute(update(Call).where(Call.id == call.id).values(**values))
        await session.commit()
        await session.refresh(call)
    return call


async def _state_change_events(session, call_id: uuid.UUID) -> list[CallEvent]:
    return list(
        (
            await session.execute(
                select(CallEvent).where(
                    CallEvent.call_id == call_id, CallEvent.kind == "state_change"
                )
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_sweep_force_closes_stale_nonterminal_call(async_session):
    """A dialing call past max_duration + grace is failed with sweeper_timeout."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="dialing",
        started_at=now - timedelta(seconds=600),  # 10 min ago
        max_duration_seconds=300,  # +120 grace = 420s bound, well exceeded
    )

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    assert call.id in swept
    await async_session.refresh(call)
    assert call.status == "failed"
    assert call.end_reason == "sweeper_timeout"
    assert call.ended_at is not None

    events = await _state_change_events(async_session, call.id)
    assert len(events) == 1
    assert events[0].payload == {
        "from": "dialing",
        "to": "failed",
        "reason": "sweeper_timeout",
    }


@pytest.mark.asyncio
async def test_sweep_uses_requested_at_when_never_started(async_session):
    """A queued call that never dialed (started_at NULL) bounds off requested_at."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="queued",
        started_at=None,
        requested_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
    )

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    assert call.id in swept
    await async_session.refresh(call)
    assert call.status == "failed"
    assert call.end_reason == "sweeper_timeout"
    events = await _state_change_events(async_session, call.id)
    assert events[0].payload["from"] == "queued"


@pytest.mark.asyncio
async def test_sweep_leaves_live_call_alone(async_session):
    """A fresh in_progress call within its bound is untouched."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="in_progress",
        started_at=now,
        max_duration_seconds=300,
    )

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    assert call.id not in swept
    await async_session.refresh(call)
    assert call.status == "in_progress"
    assert await _state_change_events(async_session, call.id) == []


@pytest.mark.asyncio
async def test_sweep_ignores_already_terminal_call(async_session):
    """A completed call is never re-closed (no double-write, no extra event)."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="completed",
        started_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
        end_reason="normal_hangup",
    )

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    assert call.id not in swept
    await async_session.refresh(call)
    assert call.status == "completed"
    assert call.end_reason == "normal_hangup"
    assert await _state_change_events(async_session, call.id) == []


@pytest.mark.asyncio
async def test_sweep_respects_max_duration_snapshot(async_session):
    """A large snapshot max_duration keeps a long call alive past short bounds."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="in_progress",
        started_at=now - timedelta(seconds=400),
        max_duration_seconds=1800,  # 30 min — still well within bound
    )

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()
    assert call.id not in swept


@pytest.mark.asyncio
async def test_sweep_noop_when_nothing_stuck(async_session):
    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    assert swept == []


@pytest.mark.asyncio
async def test_sweep_emits_call_failed_webhook(async_session):
    """Each force-closed call fans out a call.failed webhook delivery."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="dialing",
        started_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
    )
    async_session.add(
        WebhookSubscription(
            organization_id=call.organization_id,
            target_url="https://example.com/firehose",
            secret_encrypted="hash",
            event_types=["call.failed"],
        )
    )
    await async_session.commit()

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    assert call.id in swept

    rows = (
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
    assert len(rows) == 1
    assert rows[0].payload["data"]["id"] == str(call.id)
    assert rows[0].payload["data"]["end_reason"] == "sweeper_timeout"


@pytest.mark.asyncio
async def test_sweep_webhook_says_why_the_caller_was_hidden(async_session):
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="ringing",
        started_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
        metadata={"caller_hidden_reason": "phone_system_sent_own_number"},
    )
    # An inbound call links the number it reached, not the one it came from.
    call.direction = "inbound"
    call.to_number_id, call.from_number_id = call.from_number_id, None
    async_session.add(
        WebhookSubscription(
            organization_id=call.organization_id,
            target_url="https://example.com/firehose",
            secret_encrypted="hash",
            event_types=["call.failed"],
        )
    )
    await async_session.commit()

    await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    (row,) = (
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
    assert row.payload["data"]["caller_hidden_reason"] == (
        "phone_system_sent_own_number"
    )


@pytest.mark.asyncio
async def test_sweep_handles_multiple_calls_in_one_pass(async_session):
    now = datetime.now(timezone.utc)
    a = await _make_call(
        async_session,
        status="dialing",
        started_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
    )
    b = await _make_call(
        async_session,
        status="ringing",
        started_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
    )

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()
    assert set(swept) == {a.id, b.id}


async def _add_handover(
    session, call_id: uuid.UUID, outcome: str, kind: str = "handover"
) -> None:
    session.add(
        CallEvent(
            call_id=call_id,
            kind=kind,
            payload={"contact_id": str(uuid.uuid4()), "outcome": outcome},
        )
    )
    await session.commit()


@pytest.mark.asyncio
async def test_answered_forward_lifts_time_limit_in_sweeps(async_session):
    """A connected call flow forward ring lifts the time limit too."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="in_progress",
        started_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
    )
    await _add_handover(async_session, call.id, "answered", kind="forward")
    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()
    assert call.id not in swept


@pytest.mark.asyncio
async def test_sweep_skips_answered_handover_past_max_duration(async_session):
    """Once the contact answers a handover the time limit no longer applies:
    the call is not swept at max_duration + grace."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="in_progress",
        started_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
    )
    await _add_handover(async_session, call.id, "answered")

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    assert call.id not in swept
    await async_session.refresh(call)
    assert call.status == "in_progress"
    assert await _state_change_events(async_session, call.id) == []


@pytest.mark.asyncio
async def test_sweep_closes_answered_handover_past_backstop(async_session):
    """A handed-over call still open 12 h after start is a crashed worker's row."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="in_progress",
        started_at=now - timedelta(hours=13),
        max_duration_seconds=300,
    )
    await _add_handover(async_session, call.id, "answered")

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    assert call.id in swept
    await async_session.refresh(call)
    assert call.status == "failed"
    assert call.end_reason == "sweeper_timeout"


@pytest.mark.asyncio
async def test_sweep_closes_unanswered_handover_past_max_duration(async_session):
    """Only an answered handover lifts the limit; a no_answer one does not."""
    now = datetime.now(timezone.utc)
    call = await _make_call(
        async_session,
        status="in_progress",
        started_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
    )
    await _add_handover(async_session, call.id, "no_answer")

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    assert call.id in swept


@pytest.mark.asyncio
@pytest.mark.parametrize("check_key", CHECK_CALL_KEYS)
async def test_sweep_closes_a_check_call_without_a_webhook(async_session, check_key):
    """A check call (phone system ownership, phone code) is Hail's own:
    closed, but no customer webhook. A normal stuck call in the same pass
    still gets call.failed."""
    now = datetime.now(timezone.utc)
    check = await _make_call(
        async_session,
        status="ringing",
        requested_at=now - timedelta(seconds=600),
        max_duration_seconds=90,
        metadata={check_key: str(uuid.uuid4())},
    )
    normal = await _make_call(
        async_session,
        status="dialing",
        started_at=now - timedelta(seconds=600),
        max_duration_seconds=300,
    )
    for org in (check.organization_id, normal.organization_id):
        async_session.add(
            WebhookSubscription(
                organization_id=org,
                target_url="https://example.com/firehose",
                secret_encrypted="hash",
                event_types=["call.failed"],
            )
        )
    await async_session.commit()

    swept = await sweep_stale_calls(async_session, grace_seconds=120)
    await async_session.commit()

    assert set(swept) == {check.id, normal.id}
    await async_session.refresh(check)
    assert (check.status, check.end_reason) == ("failed", "sweeper_timeout")
    assert len(await _state_change_events(async_session, check.id)) == 1
    rows = (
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
    assert [r.payload["data"]["id"] for r in rows] == [str(normal.id)]


@pytest.mark.parametrize(
    "answered, age_seconds, closed",
    [
        (False, 60, False),  # may still be joining
        (False, 80, True),  # nobody came
        (True, 80, False),
        (True, 95, True),  # past its limit, like a phone call
    ],
)
async def test_sweep_closes_a_stuck_browser_call(
    async_session, answered, age_seconds, closed
):
    start = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    call = Call(
        organization_id=uuid.uuid4(),
        transport="browser",
        direction="inbound",
        provider="browser",
        voice_config={},
        max_duration_seconds=60,
        status="in_progress" if answered else "ringing",
        requested_at=start,
        started_at=start,
        answered_at=start if answered else None,
    )
    async_session.add(call)
    await async_session.commit()
    swept = await sweep_stale_calls(async_session, grace_seconds=30)
    await async_session.commit()
    await async_session.refresh(call)
    assert swept == ([call.id] if closed else [])
    assert call.status == (
        "failed" if closed else ("in_progress" if answered else "ringing")
    )


# --- sweep_stale_recordings ---------------------------------------------------


async def _ended_call(session, minutes_ago: int, meta: dict) -> Call:
    call = await _make_call(
        session, status="completed", end_reason="normal_hangup", metadata=meta
    )
    ended = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    await session.execute(update(Call).where(Call.id == call.id).values(ended_at=ended))
    await session.commit()
    return call


async def test_unfinished_voicebot_recordings_are_failed_and_their_files_removed(
    async_session, monkeypatch
) -> None:
    deleted: list[str] = []

    async def delete(key: str) -> None:
        deleted.append(key)

    monkeypatch.setattr(recordings, "_delete_object", delete)
    key = "recordings/30d/org/call/audio.ogg"
    stuck = await _ended_call(
        async_session,
        30,
        {"recording_status": "processing", "recording_object_key": key},
    )
    dead = await _ended_call(async_session, 30, {"recording_status": "recording"})
    # Still in its upload window, made by LiveKit, or already done: untouched.
    recent = await _ended_call(async_session, 1, {"recording_status": "processing"})
    egress = await _ended_call(
        async_session,
        30,
        {"recording_status": "recording", "recording_egress_id": "EG_1"},
    )
    ready = await _ended_call(async_session, 30, {"recording_status": "ready"})
    # Taken over from a dead process, and over before it recorded again.
    lost = await _ended_call(
        async_session, 30, {"recording_status": "requested", "recording_partial": True}
    )
    never = await _ended_call(async_session, 30, {"recording_status": "requested"})

    swept = await recordings.sweep_stale_recordings(async_session)
    await async_session.commit()

    assert set(swept) == {stuck.id, dead.id, lost.id}
    assert deleted == [key]
    for call, status in [
        (stuck, "failed"),
        (dead, "failed"),
        (recent, "processing"),
        (egress, "recording"),
        (ready, "ready"),
        (lost, "failed"),
        (never, "requested"),
    ]:
        await async_session.refresh(call)
        assert call.metadata_["recording_status"] == status


async def test_a_storage_error_leaves_the_recording_for_the_next_sweep(
    async_session, monkeypatch
) -> None:
    async def delete(key: str) -> None:
        raise RuntimeError("storage down")

    monkeypatch.setattr(recordings, "_delete_object", delete)
    call = await _ended_call(
        async_session,
        30,
        {"recording_status": "processing", "recording_object_key": "k"},
    )
    assert await recordings.sweep_stale_recordings(async_session) == []
    await async_session.commit()
    await async_session.refresh(call)
    assert call.metadata_["recording_status"] == "processing"
