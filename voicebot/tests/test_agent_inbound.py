"""Inbound rooms: static dispatch metadata, SIP attributes, refusals."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from hailhq.core.inbound_calls import (
    SIP_SECRET_ATTRIBUTE,
    Accepted,
    CheckArrived,
    Rejected,
    SipAttributes,
)
from hailhq.core.models import Agent, Call, PhoneNumber, Sms
from hailhq.core.prompts import PRIVACY_REMINDER, call_language_section
from hailhq.core.testing.numbers import unique_e164
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot.agent import (
    collect_check_digits,
    open_inbound_from_room,
    parse_metadata,
    speak_greeting,
)
from hailhq.voicebot.spoken_lines import SPOKEN_LINES
from livekit import rtc
from sqlalchemy.exc import DBAPIError

from ._fakes import FakeAnnouncingSession


def test_parse_metadata_accepts_inbound_without_call_id() -> None:
    md = parse_metadata(json.dumps({"direction": "inbound"}))
    assert md == {"direction": "inbound"}
    with pytest.raises(ValueError, match="call_id"):
        parse_metadata(json.dumps({"direction": "outbound"}))


class _SipParticipant:
    kind = rtc.ParticipantKind.PARTICIPANT_KIND_SIP
    identity = "sip_+33612345678"

    def __init__(self, attributes: dict[str, str]) -> None:
        self.attributes = attributes


# LiveKit's dispatch rule puts the caller's number in an inbound room's name.
_CALLER = "+33612345678"
_ROOM = f"hail-in-_{_CALLER}_abc"


def _no_number_logged(caplog: pytest.LogCaptureFixture) -> None:
    """No log line names the room or the caller's number."""
    # caplog.text holds each line with its traceback.
    assert _ROOM not in caplog.text and _CALLER[1:] not in caplog.text


class _Ctx:
    def __init__(self, participant: _SipParticipant | None) -> None:
        self.room = SimpleNamespace(name=_ROOM)
        self._participant = participant
        self.shutdown_calls: list[str] = []
        self.delete_room_calls = 0

    async def wait_for_participant(self, *, kind=None):
        if self._participant is None:
            await asyncio.sleep(3600)
        return self._participant

    async def delete_room(self) -> None:
        self.delete_room_calls += 1

    def shutdown(self, reason: str = "") -> None:
        self.shutdown_calls.append(reason)


_ATTRS = {
    "sip.trunkPhoneNumber": "+14155550100",
    "sip.phoneNumber": "+33612345678",
    "sip.trunkID": "ST_in_tw",
    "sip.callIDFull": "abc@sip",
    "sip.callStatus": "active",
}


@pytest.fixture()
def no_db(monkeypatch: pytest.MonkeyPatch):
    class _Scope:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(agent_mod, "session_scope", lambda: _Scope())


async def test_accepted_returns_metadata_from_sip_attributes(
    monkeypatch: pytest.MonkeyPatch, no_db
) -> None:
    seen: list[SipAttributes] = []
    call_id = uuid.uuid4()

    async def fake_open(_db, attrs):
        seen.append(attrs)
        return Accepted({"call_id": call_id, "direction": "inbound"})

    monkeypatch.setattr(agent_mod, "open_inbound_call", fake_open)
    ctx = _Ctx(_SipParticipant(_ATTRS))

    md = await agent_mod.open_inbound_from_room(ctx)  # type: ignore[arg-type]

    assert md == {"call_id": call_id, "direction": "inbound"}
    assert seen == [
        SipAttributes(
            dialed="+14155550100",
            caller="+33612345678",
            trunk_id="ST_in_tw",
            room_name=_ROOM,
            provider_call_sid="abc@sip",
        )
    ]
    assert ctx.delete_room_calls == 0
    assert ctx.shutdown_calls == []


async def test_the_twilio_secret_attribute_is_passed_on(
    monkeypatch: pytest.MonkeyPatch, no_db
) -> None:
    """The LiveKit Twilio trunk maps the X-Hail-Secret header to this
    attribute (infra/livekit/inbound-trunks.json); core checks it."""
    seen: list[SipAttributes] = []

    async def fake_open(_db, attrs):
        seen.append(attrs)
        return Accepted({"call_id": uuid.uuid4(), "direction": "inbound"})

    monkeypatch.setattr(agent_mod, "open_inbound_call", fake_open)
    ctx = _Ctx(_SipParticipant({**_ATTRS, SIP_SECRET_ATTRIBUTE: "from-twilio"}))

    await agent_mod.open_inbound_from_room(ctx)  # type: ignore[arg-type]

    assert [a.sip_secret for a in seen] == ["from-twilio"]


async def test_rejected_deletes_room_and_exits(
    monkeypatch: pytest.MonkeyPatch, no_db
) -> None:
    monkeypatch.setattr(
        agent_mod, "open_inbound_call", AsyncMock(return_value=Rejected("no_agent"))
    )
    ctx = _Ctx(_SipParticipant(_ATTRS))

    assert await agent_mod.open_inbound_from_room(ctx) is None  # type: ignore[arg-type]
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == ["no_agent"]


async def test_db_error_is_a_refusal_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, no_db, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        agent_mod, "open_inbound_call", AsyncMock(side_effect=RuntimeError("db down"))
    )
    ctx = _Ctx(_SipParticipant(_ATTRS))
    with caplog.at_level(logging.INFO, logger=agent_mod.logger.name):
        assert await agent_mod.open_inbound_from_room(ctx) is None  # type: ignore[arg-type]
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == ["error"]
    assert "could not open the call" in caplog.text
    _no_number_logged(caplog)


async def test_a_database_error_with_the_number_logs_no_number(
    monkeypatch: pytest.MonkeyPatch, no_db, caplog: pytest.LogCaptureFixture
) -> None:
    """A driver error can echo a row's values (here the caller's number) in
    its text and its traceback: the log line names only its type."""
    error = DBAPIError(
        "INSERT INTO calls ...",
        {"from_e164": _CALLER},
        Exception(f"Key (from_e164)=({_CALLER}) already exists."),
    )
    monkeypatch.setattr(agent_mod, "open_inbound_call", AsyncMock(side_effect=error))
    ctx = _Ctx(_SipParticipant(_ATTRS))
    with caplog.at_level(logging.INFO, logger=agent_mod.logger.name):
        assert await agent_mod.open_inbound_from_room(ctx) is None  # type: ignore[arg-type]
    assert "could not open the call (DBAPIError)" in caplog.text
    _no_number_logged(caplog)


async def test_missing_participant_times_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(agent_mod, "INBOUND_PARTICIPANT_TIMEOUT_SECONDS", 0.01)
    ctx = _Ctx(None)
    with caplog.at_level(logging.INFO, logger=agent_mod.logger.name):
        assert await agent_mod.open_inbound_from_room(ctx) is None  # type: ignore[arg-type]
    assert ctx.shutdown_calls == ["no_sip_participant"]
    assert "no SIP participant" in caplog.text
    _no_number_logged(caplog)


async def test_entrypoint_exits_after_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared session code never runs for a refused inbound call."""
    monkeypatch.setattr(
        agent_mod, "open_inbound_from_room", AsyncMock(return_value=None)
    )
    started = AsyncMock()
    monkeypatch.setattr(agent_mod, "resolve_org_configs", started)

    class _Job:
        metadata = json.dumps({"direction": "inbound"})

    ctx = SimpleNamespace(
        job=_Job(),
        connect=AsyncMock(),
        room=SimpleNamespace(name="r", remote_participants={}),
    )
    await agent_mod.entrypoint(ctx)  # type: ignore[arg-type]
    started.assert_not_awaited()


async def test_ringing_inbound_call_is_answered_once(async_session) -> None:
    """A duplicate attribute event must not write a second call.answered."""
    from hailhq.core.models import (
        Call,
        CallEvent,
        PhoneNumber,
        WebhookDelivery,
        WebhookSubscription,
    )
    from hailhq.voicebot.agent import mark_call_answered
    from sqlalchemy import select

    org = uuid.uuid4()
    pn = PhoneNumber(
        organization_id=org,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        provisioning_state="active",
    )
    async_session.add(pn)
    await async_session.flush()
    call = Call(
        organization_id=org,
        to_number_id=pn.id,
        from_e164="+33612345678",
        to_e164="+14155550100",
        direction="inbound",
        status="ringing",
        voice_config={},
        metadata_={"caller_hidden_reason": "phone_system_sent_own_number"},
    )
    async_session.add(call)
    async_session.add(
        WebhookSubscription(
            organization_id=org,
            target_url="https://example.com/hook",
            secret_encrypted="x",
            status="active",
            event_types=["call.answered"],
        )
    )
    await async_session.commit()
    call_id = call.id

    assert await mark_call_answered(call_id) is True
    assert await mark_call_answered(call_id) is False

    async_session.expire_all()
    row = await async_session.get(Call, call_id)
    assert row.status == "in_progress" and row.answered_at is not None
    events = (
        (
            await async_session.execute(
                select(CallEvent).where(CallEvent.call_id == call_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 1
    assert events[0].payload == {"from": "ringing", "to": "in_progress"}
    deliveries = (await async_session.execute(select(WebhookDelivery))).scalars().all()
    assert len(deliveries) == 1
    assert deliveries[0].payload["data"]["direction"] == "inbound"
    assert deliveries[0].payload["data"]["from"] == "+33612345678"
    assert deliveries[0].payload["data"]["caller_hidden_reason"] == (
        "phone_system_sent_own_number"
    )


async def test_numbers_without_plus_are_normalised(
    monkeypatch: pytest.MonkeyPatch, no_db
) -> None:
    seen: list[SipAttributes] = []

    async def fake_open(_db, attrs):
        seen.append(attrs)
        return Rejected("unknown_number")

    monkeypatch.setattr(agent_mod, "open_inbound_call", fake_open)
    attrs = {
        **_ATTRS,
        "sip.trunkPhoneNumber": "351300509184",
        "sip.phoneNumber": "33612345678",
    }
    await agent_mod.open_inbound_from_room(_Ctx(_SipParticipant(attrs)))  # type: ignore[arg-type]
    assert seen[0].dialed == "+351300509184"
    # The caller goes to core raw; core normalises it per number type.
    assert seen[0].caller == "33612345678"


async def test_sip_attributes_pass_raw_caller_and_plus_dialed(
    monkeypatch: pytest.MonkeyPatch, no_db
) -> None:
    seen: list[SipAttributes] = []

    async def fake_open(_db, attrs):
        seen.append(attrs)
        return Rejected("unknown_number")

    monkeypatch.setattr(agent_mod, "open_inbound_call", fake_open)
    attrs = {
        **_ATTRS,
        "sip.phoneNumber": " 101 ",
        "sip.trunkPhoneNumber": "14155550100",
    }
    await agent_mod.open_inbound_from_room(_Ctx(_SipParticipant(attrs)))  # type: ignore[arg-type]
    assert seen[0].caller == "101"
    assert seen[0].dialed == "+14155550100"


async def test_caller_who_left_before_the_agent_joined_closes_the_row(
    async_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inbound: the room is empty once the Call row exists → the row is
    closed as canceled and no session starts. The carrier billed the
    caller's leg, so it is still recorded."""
    from hailhq.core.models import Call, CallLeg, PhoneNumber
    from livekit import rtc
    from sqlalchemy import select

    org = uuid.uuid4()
    pn = PhoneNumber(
        organization_id=org,
        e164="+14155550100",
        country_code="US",
        number_type="local",
        provisioning_state="active",
    )
    async_session.add(pn)
    await async_session.flush()
    call = Call(
        organization_id=org,
        to_number_id=pn.id,
        from_e164="+33612345678",
        to_e164=pn.e164,
        direction="inbound",
        status="ringing",
        provider="twilio",
        voice_config={},
    )
    async_session.add(call)
    await async_session.commit()
    call_id = call.id

    caller = SimpleNamespace(
        identity="sip_+33612345678",
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
        attributes={"sip.callIDFull": "c89b2bfa", "sip.twilio.callSid": "CA1"},
    )

    async def fake_open(_ctx, on_caller=None):
        on_caller(caller)  # the caller then hangs up
        return {
            "call_id": call_id,
            "direction": "inbound",
            "organization_id": str(org),
        }

    monkeypatch.setattr(
        agent_mod,
        "open_inbound_from_room",
        fake_open,
    )
    started = AsyncMock()
    monkeypatch.setattr(agent_mod, "resolve_org_configs", started)

    class _Room:
        name = "hail-in-x"

        def __init__(self) -> None:
            self.remote_participants: dict = {}

        def on(self, _event):
            return lambda fn: fn

    shutdowns: list[str] = []
    ctx = SimpleNamespace(
        job=SimpleNamespace(metadata=json.dumps({"direction": "inbound"})),
        connect=AsyncMock(),
        room=_Room(),
        shutdown=lambda reason="": shutdowns.append(reason),
        proc=SimpleNamespace(userdata={"vad": object()}),
    )
    await agent_mod.entrypoint(ctx)  # type: ignore[arg-type]

    assert shutdowns == ["caller_left"]
    started.assert_not_awaited()
    async_session.expire_all()
    row = await async_session.get(Call, call_id)
    assert row.status == "canceled"
    assert row.end_reason == "normal_hangup"
    (leg,) = (await async_session.execute(select(CallLeg))).scalars()
    assert (leg.role, leg.direction, leg.carrier_call_id) == ("call", "inbound", "CA1")


def test_inbound_instructions_say_the_agent_answers_the_call() -> None:
    """The outbound preamble tells the model it placed the call and must say it
    is "calling on someone's behalf"; an inbound caller must not hear that."""
    from hailhq.voicebot.agent import (
        VOICE_PREAMBLE,
        VOICE_PREAMBLE_INBOUND,
        build_instructions,
    )

    assert "placing the call" in VOICE_PREAMBLE
    assert "placing the call" not in VOICE_PREAMBLE_INBOUND
    assert "calling on someone's behalf" not in VOICE_PREAMBLE_INBOUND
    assert "answering the call" in VOICE_PREAMBLE_INBOUND
    assert "answering on someone's behalf" in VOICE_PREAMBLE_INBOUND
    assert build_instructions("Book it.", "inbound").startswith(VOICE_PREAMBLE_INBOUND)
    assert build_instructions("Book it.", "outbound").startswith(VOICE_PREAMBLE)
    assert build_instructions("Book it.").startswith(VOICE_PREAMBLE)
    # A call with no language runs in English (call_language_section).
    assert build_instructions(None, "inbound") == (
        f"{VOICE_PREAMBLE_INBOUND}\n\n{call_language_section('English')}"
        f"\n\n{PRIVACY_REMINDER}"
    )


async def test_inbound_without_first_message_waits_for_the_caller() -> None:
    """No generated "say why you are calling" opening on a call the person
    placed: the AI line, then the agent waits (``first_message: null``)."""
    from hailhq.voicebot.agent import speak_greeting

    from ._fakes import FakeAnnouncingSession

    session = FakeAnnouncingSession()
    await speak_greeting(session, {"direction": "inbound", "org_name": "Acme"})
    assert session.say_calls == [
        ("Thanks for calling Acme. I'm an AI assistant.", True)
    ]
    assert session.generate_reply_calls == []

    session = FakeAnnouncingSession()
    await speak_greeting(session, {"direction": "inbound", "ai_disclosure": False})
    assert session.say_calls == []
    assert session.generate_reply_calls == []


@pytest.mark.parametrize("blank", ["", "   ", "\t\n "])
async def test_inbound_blank_first_message_is_no_first_message(blank) -> None:
    """A greeting saved as only spaces is no greeting: the AI line alone,
    with no stray "." before it, then the agent waits."""
    session = FakeAnnouncingSession()
    await speak_greeting(
        session, {"direction": "inbound", "org_name": "Acme", "first_message": blank}
    )
    assert session.say_calls == [
        ("Thanks for calling Acme. I'm an AI assistant.", True)
    ]
    assert session.generate_reply_calls == []


async def _call_row(session, caller="+33612345678", with_agent=True):
    org = uuid.uuid4()
    agent = Agent(organization_id=org, name="a", system_prompt="x")
    session.add(agent)
    number = PhoneNumber(
        organization_id=org,
        e164=unique_e164(),
        country_code="US",
        number_type="local",
        provider="twilio",
        provisioning_state="active",
    )
    session.add(number)
    await session.flush()
    call = Call(
        organization_id=org,
        agent_id=agent.id if with_agent else None,
        to_number_id=number.id,
        voice_config={},
        from_e164=caller,
        to_e164=number.e164,
        direction="inbound",
        status="in_progress",
        provider="twilio",
    )
    session.add(call)
    session.add(
        Sms(
            organization_id=org,
            agent_id=agent.id,
            provider="twilio",
            from_e164=caller,
            to_e164=number.e164,
            direction="inbound",
            status="received",
            body="my order is 4411",
            requested_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()
    return call, agent, number


def test_the_prompt_loader_for_history_is_gone() -> None:
    for name in (
        "load_thread_context",
        "_read_thread",
        "HISTORY_TIMEOUT_SECONDS",
        "HistoryText",
        "has_history_tool",
    ):
        assert not hasattr(agent_mod, name), name


# Ownership check, inbound side.


class _Room(rtc.EventEmitter):
    name = _ROOM


def dtmf(digit: str) -> rtc.SipDTMF:
    return rtc.SipDTMF(code=0, digit=digit)


@pytest.fixture()
def fake_room() -> _Room:
    return _Room()


@pytest.fixture()
def check_ctx(monkeypatch: pytest.MonkeyPatch, fake_room, no_db):
    """A fake ``JobContext`` whose ``open_inbound_call`` returns ``CheckArrived``
    and whose caller sends the code ``482913``."""
    arrived = CheckArrived(uuid.uuid4(), uuid.uuid4())
    monkeypatch.setattr(agent_mod, "open_inbound_call", AsyncMock(return_value=arrived))
    monkeypatch.setattr(
        agent_mod, "collect_check_digits", AsyncMock(return_value="482913")
    )
    ctx = MagicMock()
    ctx.room = fake_room
    ctx.wait_for_participant = AsyncMock(return_value=_SipParticipant(_ATTRS))
    ctx.delete_room = AsyncMock()
    ctx.arrived = arrived
    return ctx


@pytest.fixture()
def session(monkeypatch: pytest.MonkeyPatch):
    sess = MagicMock()
    sess.start = AsyncMock()
    sess.say = AsyncMock()
    sess.aclose = AsyncMock()
    monkeypatch.setattr(agent_mod, "AgentSession", MagicMock(return_value=sess))
    monkeypatch.setattr(agent_mod, "build_tts", MagicMock(return_value=object()))
    return sess


@pytest.fixture()
def finish_check_mock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(agent_mod, "finish_check", mock)
    return mock


async def test_collect_check_digits_returns_first_six(fake_room):
    task = asyncio.create_task(collect_check_digits(fake_room, seconds=1))
    await asyncio.sleep(0)  # let the collector start listening
    for digit in "1482913":
        fake_room.emit("sip_dtmf_received", dtmf(digit))
    assert await task == "148291"


async def test_collect_check_digits_times_out_with_what_it_has(fake_room):
    task = asyncio.create_task(collect_check_digits(fake_room, seconds=0.05))
    await asyncio.sleep(0)
    fake_room.emit("sip_dtmf_received", dtmf("4"))
    assert await task == "4"


async def test_collect_check_digits_stops_listening(fake_room):
    task = asyncio.create_task(collect_check_digits(fake_room, seconds=0.05))
    await asyncio.sleep(0)
    fake_room.emit("sip_dtmf_received", dtmf("4"))
    assert await task == "4"
    assert not fake_room._events.get("sip_dtmf_received")


async def test_check_passed_plays_line_then_deletes_room(
    check_ctx, session, finish_check_mock
):
    finish_check_mock.return_value = True
    assert await open_inbound_from_room(check_ctx) is None
    _db, arrived, digits = finish_check_mock.await_args.args
    assert (arrived, digits) == (check_ctx.arrived, "482913")
    session.start.assert_awaited_once()
    assert session.start.await_args.kwargs["record"] is False
    session.say.assert_awaited_once_with(
        SPOKEN_LINES["en"].pbx_check, allow_interruptions=False
    )
    session.aclose.assert_awaited_once()
    check_ctx.delete_room.assert_awaited_once()
    check_ctx.shutdown.assert_called_once_with(reason="pbx_check")


async def test_check_line_speaks_the_given_language(check_ctx, session):
    await agent_mod.play_check_line(
        check_ctx, check_ctx.arrived.check_call_id, language="fr"
    )
    session.say.assert_awaited_once_with(
        SPOKEN_LINES["fr"].pbx_check, allow_interruptions=False
    )
    assert agent_mod.build_tts.call_args.kwargs == {"language": "fr"}


async def test_check_line_without_language_is_english(check_ctx, session):
    await agent_mod.play_check_line(check_ctx, check_ctx.arrived.check_call_id)
    session.say.assert_awaited_once_with(
        SPOKEN_LINES["en"].pbx_check, allow_interruptions=False
    )


async def test_check_failed_skips_line_and_deletes_room(
    check_ctx, session, finish_check_mock
):
    finish_check_mock.return_value = False
    assert await open_inbound_from_room(check_ctx) is None
    session.say.assert_not_awaited()
    check_ctx.delete_room.assert_awaited_once()
    check_ctx.shutdown.assert_called_once_with(reason="pbx_check")


async def test_check_line_failure_still_deletes_room(
    check_ctx, session, finish_check_mock, caplog: pytest.LogCaptureFixture
):
    finish_check_mock.return_value = True
    session.say.side_effect = RuntimeError("tts down")
    with caplog.at_level(logging.INFO, logger=agent_mod.logger.name):
        assert await open_inbound_from_room(check_ctx) is None
    check_ctx.delete_room.assert_awaited_once()
    check_ctx.shutdown.assert_called_once_with(reason="pbx_check")
    # The check call's id, never the room name.
    assert f"call_id={check_ctx.arrived.check_call_id} fixed line" in caplog.text
    _no_number_logged(caplog)


async def test_check_line_gives_up_after_its_time_limit(
    check_ctx, session, finish_check_mock, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(agent_mod, "PBX_CHECK_LINE_SECONDS", 0.05)
    finish_check_mock.return_value = True

    async def hang(*_a, **_kw):
        await asyncio.sleep(3600)

    session.say.side_effect = hang
    assert await asyncio.wait_for(open_inbound_from_room(check_ctx), 2) is None
    check_ctx.delete_room.assert_awaited_once()


async def test_check_error_still_deletes_room(
    check_ctx, session, finish_check_mock, caplog: pytest.LogCaptureFixture
):
    finish_check_mock.side_effect = RuntimeError("db down")
    with caplog.at_level(logging.INFO, logger=agent_mod.logger.name):
        assert await open_inbound_from_room(check_ctx) is None
    assert f"{check_ctx.arrived.check_call_id}: inbound leg failed" in caplog.text
    _no_number_logged(caplog)
    session.say.assert_not_awaited()
    check_ctx.delete_room.assert_awaited_once()
    check_ctx.shutdown.assert_called_once_with(reason="pbx_check")
