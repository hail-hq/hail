"""A call from the browser runs like a phone call in: the person in the
browser is the caller, and the same close bills it."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from hailhq.core import internal_webhook
from hailhq.core.agent_tools import extend_call
from hailhq.core.browser_calls import browser_identity, close_unanswered
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.models import (
    Call,
    CallBalanceHold,
    CallEvent,
    CallLeg,
    UsageEvent,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot.leg_tracker import LegTracker
from livekit import rtc
from sqlalchemy import select

from ._fakes import FakeJobContext
from .test_agent import _make_call_row
from .test_amd import _FakeAmdCtx, _FakeAmdSession


class _Room:
    """A room whose events the test sends."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.remote_participants: dict[str, Any] = {}
        self.local_participant = SimpleNamespace(set_attributes=AsyncMock())
        self.handlers: dict[str, list] = {}

    def on(self, event: str, fn=None):
        def register(handler):
            self.handlers.setdefault(event, []).append(handler)
            return handler

        return register if fn is None else register(fn)

    def off(self, event: str, fn) -> None:
        self.handlers[event].remove(fn)

    def emit(self, event: str, *args) -> None:
        for fn in list(self.handlers.get(event, [])):
            fn(*args)

    def join(self, identity: str) -> Any:
        person = SimpleNamespace(
            identity=identity,
            kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
            attributes={},
            track_publications={},
            disconnect_reason=None,
        )
        self.remote_participants[identity] = person
        self.emit("participant_connected", person)
        return person

    def leave(self, person: Any, reason: int) -> None:
        self.remote_participants.pop(person.identity, None)
        person.disconnect_reason = reason
        self.emit("participant_disconnected", person)


async def _call(session, *, trial: bool = False) -> Call:
    org = uuid.uuid4()
    session.add(
        WebhookSubscription(
            organization_id=org,
            target_url="https://example.com/hook",
            secret_encrypted="fake",
            status="active",
            event_types=["call.answered", "call.completed", "call.failed"],
        )
    )
    call = Call(
        organization_id=org,
        transport="browser",
        provider="browser",
        direction="inbound",
        status="ringing",
        voice_config={},
        max_duration_seconds=300,
        started_at=datetime.now(timezone.utc),
        metadata_={"billed": not trial, "browser_trial": trial},
    )
    session.add(call)
    await session.commit()
    return call


def _metadata(call: Call, **over) -> dict[str, Any]:
    return {
        "call_id": str(call.id),
        "organization_id": str(call.organization_id),
        "direction": "inbound",
        "transport": "browser",
        "browser_identity": browser_identity(call.id),
        "browser_trial": False,
        "from_e164": None,
        "to_e164": None,
        "pbx": False,
        "tools": [],
        "first_message": "How can I help?",
        "max_duration_seconds": 300,
        **over,
    }


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch):
    """Runs the real entrypoint on a call; returns the context and session."""

    async def no_configs(_org, *, skip_llm=False):
        return {}

    async def no_fit(*_a, **_k):
        return None

    monkeypatch.setattr(agent_mod, "resolve_org_configs", no_configs)
    monkeypatch.setattr(agent_mod, "fit_first_message", no_fit)
    monkeypatch.setattr(agent_mod, "start_call_recording", AsyncMock(return_value=None))
    detect = AsyncMock(side_effect=AssertionError("a person pressed the button"))
    monkeypatch.setattr(agent_mod, "run_amd", detect)
    session = _FakeAmdSession()
    monkeypatch.setattr(agent_mod, "build_session", lambda *a, **k: session)

    def make(call: Call, **over):
        ctx = _FakeAmdCtx(
            metadata=json.dumps(_metadata(call, **over)),
            room_name=f"hail-{call.id}",
        )
        ctx.room = _Room(f"hail-{call.id}")
        return ctx, session

    return make


async def _finish(ctx) -> None:
    for callback in ctx.shutdown_callbacks:
        await callback()


async def _usage(session) -> list[UsageEvent]:
    return list((await session.scalars(select(UsageEvent))).all())


async def test_a_talk_answers_greets_ends_and_is_billed_once(async_session, run):
    call = await _call(async_session)
    ctx, session = run(call)
    person = ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    assert any("How can I help?" in said for said in session.say_calls)
    await async_session.refresh(call)
    assert call.status == "in_progress" and call.answered_at is not None
    call.answered_at -= timedelta(seconds=72)
    await async_session.commit()

    ctx.room.leave(person, rtc.DisconnectReason.CLIENT_INITIATED)
    assert ctx.shutdown_calls == ["caller_left"]
    await _finish(ctx)
    await async_session.refresh(call)
    assert (call.status, call.end_reason) == ("completed", "normal_hangup")
    (usage,) = await _usage(async_session)
    # The phone's raw row: the website prices it.
    assert usage.ref == str(call.id) and usage.priced_at is None
    assert 72_000 <= usage.units < 90_000
    # No phone line ran, so no carrier leg is recorded.
    assert (await async_session.scalars(select(CallLeg))).all() == []
    sent = (await async_session.scalars(select(WebhookDelivery))).all()
    assert {d.event_type for d in sent} == {"call.answered", "call.completed"}
    assert all(d.payload["data"]["transport"] == "browser" for d in sent)
    kinds = [
        e.payload.get("to") for e in await async_session.scalars(select(CallEvent))
    ]
    assert "in_progress" in kinds and "completed" in kinds


class _Recorder:
    def __init__(self) -> None:
        self.log: list[str] = []

    def stop_capture(self) -> None:
        self.log.append("stop")

    async def finish(self, *, told: bool) -> None:
        self.log.append("save" if told else "delete")


@pytest.fixture
def recorder(monkeypatch) -> _Recorder:
    made = _Recorder()

    async def start(*_a):
        made.log.append("start")
        return made

    monkeypatch.setattr(agent_mod, "start_call_recording", start)
    monkeypatch.setattr(agent_mod, "will_record", AsyncMock(return_value=True))
    return made


async def test_a_talk_is_recorded_before_the_agent_speaks(async_session, run, recorder):
    call = await _call(async_session)
    ctx, session = run(call)
    say = session.say

    def logged(text, **kw):
        recorder.log.append("say")
        return say(text, **kw)

    session.say = logged
    person = ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    ctx.room.leave(person, rtc.DisconnectReason.CLIENT_INITIATED)
    await _finish(ctx)
    assert recorder.log == ["start", "say", "stop", "stop", "save"]


async def test_a_person_who_leaves_during_the_notice_leaves_no_audio(
    async_session, run, recorder
):
    """They hung up while the notice played: also when the line then counts
    as played, nobody heard it."""
    call = await _call(async_session)
    ctx, session = run(call)
    person = ctx.room.join(browser_identity(call.id))

    def say(_text, **_kw):
        async def leaves() -> None:
            ctx.room.leave(person, rtc.DisconnectReason.CLIENT_INITIATED)

        return leaves()

    session.say = say
    await agent_mod.entrypoint(ctx)
    await _finish(ctx)
    assert recorder.log[0] == "start" and recorder.log[-1] == "delete"


async def test_a_failed_flow_notice_is_not_made_up_for_by_the_greeting(
    async_session, run, recorder, monkeypatch
):
    monkeypatch.setattr(
        agent_mod, "say_recording_notice", AsyncMock(return_value=False)
    )
    call = await _call(async_session)
    ctx, session = run(call, flow={"recording_enabled": True, "language": "en"})
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    assert any("How can I help?" in said for said in session.say_calls)
    await _finish(ctx)
    assert recorder.log[-1] == "delete"


async def test_an_agent_that_cannot_be_set_up_leaves_no_audio(
    async_session, run, recorder, monkeypatch
):
    def broken(*_a, **_k):
        raise ValueError("no key")

    call = await _call(async_session)
    ctx, _ = run(call)
    monkeypatch.setattr(agent_mod, "build_session", broken)
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    assert ctx.shutdown_calls == ["provider_key_error"]
    assert recorder.log[0] == "start" and recorder.log[-1] == "delete"


async def test_an_agent_whose_setup_crashes_leaves_no_audio(
    async_session, run, recorder
):
    """An error no other path catches: the recording still ends, deleted."""
    call = await _call(async_session)
    ctx, session = run(call)

    async def broken(*_a, **_k):
        raise RuntimeError("no session")

    session.start = broken
    ctx.room.join(browser_identity(call.id))
    with pytest.raises(RuntimeError):
        await agent_mod.entrypoint(ctx)
    await _finish(ctx)
    assert recorder.log[0] == "start" and recorder.log[-1] == "delete"
    assert recorder.log.count("delete") == 1


async def test_numbers_are_read_as_where_the_business_is(async_session, run):
    call = await _call(async_session)
    ctx, session = run(call, business_e164="+442079460000")
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    assert session.start_options["agent"].spell_region == "GB"


async def test_a_free_talk_is_never_billed(async_session, run):
    call = await _call(async_session, trial=True)
    ctx, _ = run(call, browser_trial=True)
    person = ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    ctx.room.leave(person, rtc.DisconnectReason.CLIENT_INITIATED)
    await _finish(ctx)
    await async_session.refresh(call)
    assert call.status == "completed" and call.answered_at and call.ended_at
    assert await _usage(async_session) == []


async def test_a_phone_call_cannot_make_itself_free(async_session):
    """POST /calls metadata may hold any value under the browser's key."""
    call_id = await _make_call_row(async_session)
    call = await async_session.get(Call, call_id)
    call.answered_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    call.metadata_ = {"billed": True, "browser_trial": True}
    await async_session.commit()
    await agent_mod.on_call_end(call.id, room_name="hail-x")
    assert len(await _usage(async_session)) == 1


async def test_the_price_request_is_sent_before_the_job_ends(
    async_session, run, monkeypatch
):
    """The job process exits once its shutdown returns, which would drop a
    request still on its way. The end of the call itself never waits on it."""
    call = await _call(async_session)
    ctx, _ = run(call)
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    await async_session.refresh(call)
    call.answered_at -= timedelta(seconds=72)
    await async_session.commit()
    sent, room_closed = [], []

    async def slow(path, payload):
        await asyncio.sleep(0.2)
        sent.append(path)

    async def close_room(*_args):
        room_closed.append(list(sent))

    monkeypatch.setattr(internal_webhook, "_post", slow)
    monkeypatch.setattr(agent_mod, "finish_room_teardown", close_room)
    await _finish(ctx)
    assert room_closed == [[]]
    assert sent == ["/api/internal/usage-events/rate"]


async def test_the_agent_waits_for_the_person_to_join(async_session, run):
    call = await _call(async_session)
    ctx, session = run(call)
    task = asyncio.create_task(agent_mod.entrypoint(ctx))
    await asyncio.sleep(0.05)
    assert not task.done() and session.say_calls == []
    # Someone else in the room is not the caller.
    ctx.room.join("somebody-else")
    await asyncio.sleep(0.05)
    assert not task.done()
    ctx.room.join(browser_identity(call.id))
    await task
    assert session.say_calls


async def test_nobody_joins(async_session, run, monkeypatch):
    monkeypatch.setattr(agent_mod, "BROWSER_JOIN_SECONDS", 0.01)
    call = await _call(async_session)
    ctx, session = run(call)
    await agent_mod.entrypoint(ctx)
    await async_session.refresh(call)
    assert (call.status, call.answered_at) == ("canceled", None)
    assert ctx.shutdown_calls == ["caller_left"] and session.say_calls == []
    assert await _usage(async_session) == []


async def _stopped(session, call) -> None:
    """What POST /internal/browser-sessions/stop writes."""
    assert await close_unanswered(session, call, failure=None)
    await session.commit()


async def _nothing_ran(async_session, call, ctx, session) -> None:
    assert session.say_calls == [] and not session.started
    assert ctx.delete_room_calls == 1 and ctx.shutdown_calls == ["call_closed"]
    await async_session.refresh(call)
    assert (call.status, call.answered_at) == ("canceled", None)
    assert await _usage(async_session) == []


@pytest.mark.parametrize("trial", [False, True])
async def test_stopped_while_the_agent_connects(async_session, run, trial):
    call = await _call(async_session, trial=trial)
    ctx, session = run(call, browser_trial=trial)
    connect = ctx.connect

    async def slow_connect(*args, **kwargs):
        await connect(*args, **kwargs)
        await _stopped(async_session, call)

    ctx.connect = slow_connect
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    await _nothing_ran(async_session, call, ctx, session)


@pytest.mark.parametrize("trial", [False, True])
async def test_stopped_before_the_person_joins(async_session, run, trial):
    call = await _call(async_session, trial=trial)
    ctx, session = run(call, browser_trial=trial)
    task = asyncio.create_task(agent_mod.entrypoint(ctx))
    await asyncio.sleep(0.05)
    assert not task.done()
    await _stopped(async_session, call)
    ctx.room.join(browser_identity(call.id))
    await task
    await _nothing_ran(async_session, call, ctx, session)


@pytest.mark.parametrize("trial", [False, True])
async def test_stopped_between_join_and_answer(async_session, run, monkeypatch, trial):
    call = await _call(async_session, trial=trial)
    ctx, session = run(call, browser_trial=trial)
    joined = agent_mod._browser_person_joined
    mark = agent_mod.mark_call_answered
    closed = asyncio.Event()

    async def then_stopped(*args):
        here = await joined(*args)
        await _stopped(async_session, call)
        closed.set()
        return here

    async def mark_late(call_id):
        await closed.wait()
        return await mark(call_id)

    monkeypatch.setattr(agent_mod, "_browser_person_joined", then_stopped)
    monkeypatch.setattr(agent_mod, "mark_call_answered", mark_late)
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    await _nothing_ran(async_session, call, ctx, session)


async def test_leaving_before_the_agent_speaks_costs_nothing(
    async_session, run, monkeypatch
):
    call = await _call(async_session)
    ctx, session = run(call)
    mark = agent_mod.mark_call_answered

    async def mark_then_leave(call_id):
        done = await mark(call_id)
        for person in list(ctx.room.remote_participants.values()):
            ctx.room.leave(person, rtc.DisconnectReason.CLIENT_INITIATED)
        return done

    monkeypatch.setattr(agent_mod, "mark_call_answered", mark_then_leave)
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    await async_session.refresh(call)
    assert call.status == "completed" and not session.started
    assert await _usage(async_session) == []
    sent = (await async_session.scalars(select(WebhookDelivery))).all()
    assert {d.event_type for d in sent} == {"call.answered", "call.completed"}


async def test_leaving_while_the_agent_is_set_up_costs_nothing(async_session, run):
    call = await _call(async_session)
    ctx, session = run(call)
    person = ctx.room.join(browser_identity(call.id))
    start = session.start

    async def leave_then_start(**kwargs):
        ctx.room.leave(person, rtc.DisconnectReason.CLIENT_INITIATED)
        await asyncio.sleep(0.01)
        await start(**kwargs)

    session.start = leave_then_start
    await agent_mod.entrypoint(ctx)
    await _finish(ctx)
    await async_session.refresh(call)
    assert (call.status, call.end_reason) == ("completed", "normal_hangup")
    assert await _usage(async_session) == []


async def test_a_broken_provider_key_costs_nothing(async_session, run, monkeypatch):
    call = await _call(async_session)
    ctx, session = run(call)

    def broken(*_a, **_k):
        time.sleep(0.01)  # some billable time has passed since the answer
        raise agent_mod.ProviderKeyError("bad key")

    monkeypatch.setattr(agent_mod, "build_session", broken)
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    await async_session.refresh(call)
    assert (call.status, call.end_reason) == ("failed", "provider_key_error")
    assert not session.started
    assert await _usage(async_session) == []


async def test_leaving_while_the_answer_is_written_still_closes_it(
    async_session, run, monkeypatch
):
    call = await _call(async_session)
    async_session.add(
        CallBalanceHold(
            call_id=call.id,
            cents=500,
            hold_until=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
    )
    await async_session.commit()
    ctx, session = run(call)

    async def gone(*_):
        return False

    monkeypatch.setattr(agent_mod, "_browser_person_joined", gone)
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    await async_session.refresh(call)
    assert call.status == "completed" and not session.started
    assert await _usage(async_session) == []
    assert (await async_session.scalars(select(CallBalanceHold))).all() == []


@pytest.mark.parametrize("step", ["_browser_talk_open", "_browser_talk_answered"])
async def test_a_failed_read_ends_the_room(async_session, run, monkeypatch, step):
    call = await _call(async_session)
    ctx, session = run(call)
    monkeypatch.setattr(agent_mod, step, AsyncMock(side_effect=OSError("gone")))
    ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    await async_session.refresh(call)
    assert call.status == "failed" and not session.started
    assert ctx.delete_room_calls == 1 and ctx.shutdown_calls == ["call_failed"]
    assert await _usage(async_session) == []


async def test_a_stop_after_the_answer_leaves_a_billed_call(async_session, run):
    """The answer wins: the stop route closes nothing, the voicebot bills."""
    call = await _call(async_session)
    ctx, _ = run(call)
    person = ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    assert not await close_unanswered(async_session, call, failure=None)
    ctx.room.leave(person, rtc.DisconnectReason.ROOM_DELETED)
    await _finish(ctx)
    assert len(await _usage(async_session)) == 1


async def test_the_call_ends_when_the_person_leaves_not_when_the_job_does(
    async_session, run
):
    """LiveKit runs the shutdown only after the entrypoint returned, up to 15
    seconds after the hang-up: that wait is not part of the call."""
    call = await _call(async_session)
    ctx, _ = run(call)
    person = ctx.room.join(browser_identity(call.id))
    await agent_mod.entrypoint(ctx)
    ctx.room.leave(person, rtc.DisconnectReason.CLIENT_INITIATED)
    left = datetime.now(timezone.utc)
    await asyncio.sleep(0.5)
    await _finish(ctx)
    await async_session.refresh(call)
    assert call.answered_at <= call.ended_at <= left
    (usage,) = await _usage(async_session)
    assert usage.units <= (left - call.answered_at).total_seconds() * 1000


@pytest.mark.parametrize(
    "reason",
    [
        rtc.DisconnectReason.CLIENT_INITIATED,
        rtc.DisconnectReason.SIGNAL_CLOSE,
        rtc.DisconnectReason.CONNECTION_TIMEOUT,
        rtc.DisconnectReason.STATE_MISMATCH,
        rtc.DisconnectReason.UNKNOWN_REASON,
    ],
)
async def test_every_way_to_leave_is_a_hang_up(reason):
    ctx = FakeJobContext()
    captured: dict[str, str | None] = {"status": None, "end_reason": None}
    person = SimpleNamespace(identity="browser-1", disconnect_reason=reason)
    agent_mod.handle_browser_disconnect(ctx, person, captured, {}, uuid.uuid4())
    await asyncio.sleep(0)
    assert captured == {
        "status": None,
        "end_reason": CallEndReason.NORMAL_HANGUP.value,
    }
    assert ctx.shutdown_calls == ["caller_left"] and ctx.delete_room_calls == 1


async def test_a_reconnect_or_our_own_hang_up_is_not_the_person_leaving():
    ctx = FakeJobContext()
    captured: dict[str, str | None] = {"status": None, "end_reason": None}
    again = SimpleNamespace(
        identity="browser-1", disconnect_reason=rtc.DisconnectReason.DUPLICATE_IDENTITY
    )
    agent_mod.handle_browser_disconnect(ctx, again, captured, {}, uuid.uuid4())
    gone = SimpleNamespace(
        identity="browser-1", disconnect_reason=rtc.DisconnectReason.ROOM_DELETED
    )
    agent_mod.handle_browser_disconnect(
        ctx, gone, captured, {"ending": True}, uuid.uuid4()
    )
    assert ctx.shutdown_calls == [] and captured["end_reason"] is None


def test_the_person_is_on_the_line_but_is_no_carrier_leg():
    legs = LegTracker(True, lambda _i: False, browser_person="browser-1")
    person = SimpleNamespace(
        identity="browser-1",
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD,
        attributes={},
    )
    assert not legs.any_up()
    legs.seen(person)
    assert legs.any_up() and legs.records() == []
    legs.left(person)
    assert not legs.any_up()


@pytest.mark.parametrize("free", [True, False])
async def test_the_agent_knows_who_is_signed_in(free):
    """On every conversation from the browser. Setup help only before the
    first payment: after it a member tests what a caller hears."""
    meta = {
        "transport": "browser",
        "browser_trial": free,
        "signed_in": {"name": "Sam Lee", "email": True},
    }
    known, member = await agent_mod.party_on_line(uuid.uuid4(), meta)
    assert (known.name, known.has_email, member) == ("Sam Lee", True, free)
    text = agent_mod.other_party_text(meta, known, ["send_email"])
    assert '"Sam Lee". They are signed in' in text
    assert ("setting you up" in text) is free
    nobody = await agent_mod.party_on_line(uuid.uuid4(), {"transport": "browser"})
    assert nobody == (None, False)


SETUP = {"transport": "browser", "browser_trial": True, "setup_steps": ["email"]}


def _talked(*items):
    return SimpleNamespace(history=SimpleNamespace(items=items))


def _said(role, text):
    return SimpleNamespace(type="message", role=role, text_content=text)


def _steps_by(way):
    return SimpleNamespace(
        type="function_call", name="send_setup_steps", arguments=f'{{"by": "{way}"}}'
    )


class _Api:
    def __init__(self, fails=False):
        self.posts, self.closed, self.fails = [], 0, fails

    async def post(self, path, payload):
        self.posts.append((path, payload))
        if self.fails:
            raise TimeoutError
        return {"ok": True, "spoken": ""}

    async def aclose(self):
        self.closed += 1


@pytest.mark.parametrize("fails", [True, False])
async def test_the_steps_go_by_email_after_a_talk(fails):
    """One request with an id of the conversation, so a second end sends
    nothing new. A failure never breaks the close."""
    api, call_id = _Api(fails), uuid.uuid4()
    for _ in range(2):
        await agent_mod.send_steps_after(
            api, SETUP, call_id, _talked(_said("user", "Hello"))
        )
    (path, first), (_, second) = api.posts
    assert path == "/internal/agent/setup-steps" and first == second
    assert (first["way"], first["after_call"]) == ("email", True)
    assert api.closed == 2


@pytest.mark.parametrize(
    "meta, items",
    [
        (SETUP, [_said("assistant", "Hello")]),  # they never talked
        (SETUP, [_said("user", "No, thanks"), _steps_by("none")]),
        ({**SETUP, "browser_trial": False}, [_said("user", "Hello")]),
        ({**SETUP, "setup_steps": ["text"]}, [_said("user", "Hello")]),
        ({**SETUP, "transport": "phone"}, [_said("user", "Hello")]),
    ],
)
async def test_no_steps_are_sent_by_hail_alone(meta, items):
    api = _Api()
    await agent_mod.send_steps_after(api, meta, uuid.uuid4(), _talked(*items))
    assert api.posts == []


@pytest.mark.parametrize("trial, kept", [(True, False), (False, True)])
def test_a_free_talk_cannot_be_extended(trial, kept):
    tool = SimpleNamespace(info=SimpleNamespace(name=extend_call.NAME))
    left = agent_mod.without_trial_extend(
        [tool], {"transport": "browser", "browser_trial": trial}
    )
    assert (left == [tool]) is kept
