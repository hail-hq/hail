"""What a new voicebot process reads to go on with a call whose process died."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.core.call_limits import EXTEND_BASE_META
from hailhq.core.call_resume import resume_call
from hailhq.core.models import Call, CallEvent, CallLeg, PhoneNumber


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _call(session, **over) -> Call:
    org = uuid.uuid4()
    number = PhoneNumber(
        organization_id=org,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        provisioning_state="active",
    )
    session.add(number)
    await session.flush()
    values = {
        "organization_id": org,
        "to_number_id": number.id,
        "from_e164": "+33612345678",
        "to_e164": number.e164,
        "direction": "inbound",
        "status": "in_progress",
        "voice_config": {},
        "max_duration_seconds": 600,
        "started_at": _now() - timedelta(seconds=130),
        "answered_at": _now() - timedelta(seconds=120),
        "metadata_": {"recording_enabled": False, "recording_status": "disabled"},
        **over,
    }
    call = Call(**values)
    session.add(call)
    await session.commit()
    return call


def _event(call: Call, kind: str, payload: dict, ago: float = 60) -> CallEvent:
    return CallEvent(
        call_id=call.id,
        kind=kind,
        payload=payload,
        occurred_at=datetime.now(timezone.utc) - timedelta(seconds=ago),
    )


async def test_turns_tools_and_time_used(async_session) -> None:
    call = await _call(async_session)
    async_session.add_all(
        [
            _event(call, "agent_turn", {"text": "How can I help?"}, 100),
            _event(call, "user_turn", {"text": "A table for two."}, 90),
            _event(
                call,
                "tool_call",
                {
                    "tools": ["send_sms", "send_email", "lookup"],
                    "calls": [
                        {"name": "send_sms", "args": {"body": "Hi"}, "ok": True},
                        {"name": "send_email", "args": {}, "ok": False},
                        {"name": "lookup", "args": {}},
                    ],
                },
                80,
            ),
        ]
    )
    await async_session.commit()

    resume = await resume_call(async_session, call.id)

    assert [(t.role, t.text) for t in resume.turns] == [
        ("assistant", "How can I help?"),
        ("user", "A table for two."),
    ]
    assert resume.turns[-1].at < resume.tools[0].at
    assert [(t.name, t.args, t.ok) for t in resume.tools] == [
        ("send_sms", '{"body": "Hi"}', True),
        ("send_email", "{}", False),
        ("lookup", "{}", None),
    ]
    assert resume.limit_seconds == 600
    assert 119 <= resume.used_seconds <= 125
    assert resume.recording_begun is False


async def test_the_limit_before_an_extension_is_kept(async_session) -> None:
    call = await _call(async_session)
    assert (await resume_call(async_session, call.id)).base_limit_seconds is None
    call.max_duration_seconds = 900
    call.metadata_ = {**call.metadata_, EXTEND_BASE_META: 300}
    await async_session.commit()
    resume = await resume_call(async_session, call.id)
    assert (resume.limit_seconds, resume.base_limit_seconds) == (900, 300)


@pytest.mark.parametrize("status", ["ringing", "completed"])
async def test_only_a_call_in_progress_resumes(async_session, status) -> None:
    end = {"end_reason": "normal_hangup"} if status == "completed" else {}
    call = await _call(async_session, status=status, **end)
    assert await resume_call(async_session, call.id) is None


async def test_a_lost_recording_starts_again_as_partial(async_session) -> None:
    """The dead process held the audio: the rest of the call is recorded."""
    call = await _call(
        async_session,
        metadata_={"recording_enabled": True, "recording_status": "recording"},
    )

    resume = await resume_call(async_session, call.id)

    assert resume.recording_begun is True
    await async_session.refresh(call)
    assert call.metadata_["recording_status"] == "requested"
    assert call.metadata_["recording_partial"] is True


async def test_a_second_takeover_knows_the_recording_had_begun(async_session) -> None:
    """The process that took the call over died before it recorded again."""
    call = await _call(
        async_session,
        metadata_={"recording_enabled": True, "recording_status": "recording"},
    )
    await resume_call(async_session, call.id)

    again = await resume_call(async_session, call.id)

    assert again.recording_begun is True
    await async_session.refresh(call)
    assert call.metadata_["recording_status"] == "requested"


async def test_a_livekit_recording_goes_on(async_session) -> None:
    meta = {
        "recording_enabled": True,
        "recording_status": "recording",
        "recording_egress_id": "EG_1",
    }
    call = await _call(async_session, metadata_=meta)

    resume = await resume_call(async_session, call.id)

    assert resume.recording_begun is True
    await async_session.refresh(call)
    assert call.metadata_ == meta


async def test_a_recording_that_never_began_is_left_alone(async_session) -> None:
    meta = {"recording_enabled": True, "recording_status": "requested"}
    call = await _call(async_session, metadata_=meta)
    resume = await resume_call(async_session, call.id)
    assert resume.recording_begun is False
    await async_session.refresh(call)
    assert call.metadata_ == meta


async def test_a_connected_person_and_open_forward_legs(async_session) -> None:
    call = await _call(async_session)
    async_session.add(_event(call, "forward", {"outcome": "answered"}, 40))
    leg = CallLeg(
        call_id=call.id,
        role="forward",
        provider="twilio",
        direction="outbound",
        to_e164="+14155550123",
        joined_at=_now(),
        cost_status="missing",
    )
    closed = CallLeg(
        call_id=call.id,
        role="forward",
        provider="twilio",
        direction="outbound",
        to_e164="+14155550124",
        joined_at=_now(),
        left_at=_now(),
        cost_status="missing",
    )
    async_session.add_all([leg, closed])
    await async_session.commit()

    resume = await resume_call(async_session, call.id)

    assert resume.open_forward_legs == {leg.id: "+14155550123"}
    # 40 of 90 seconds used since the person answered.
    assert 45 <= resume.person_seconds_left(90) <= 50
    assert resume.person_seconds_left(10) == 1


async def test_person_seconds_left_without_an_answer_event(async_session) -> None:
    call = await _call(async_session)
    resume = await resume_call(async_session, call.id)
    assert resume.person_seconds_left(100) == 100
