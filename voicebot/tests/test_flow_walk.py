"""The call flow walk before any agent (hailhq.voicebot.flow_walk)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from hailhq.core.call_limits import default_call_limit_seconds
from hailhq.core.flow_runtime import FlowSnapshot, SnapNode
from hailhq.core.forward_dial import ForwardRoute
from hailhq.voicebot import agent as agent_mod
from hailhq.voicebot import answer_check, flow_walk, forward_ring
from hailhq.voicebot import recording as call_recording
from hailhq.voicebot.agent import (
    finish_call_recording,
    handle_sip_disconnect,
    record_answered_call,
    recording_role,
    start_call_recording,
    stop_recording_capture,
)
from hailhq.voicebot.flow_walk import walk_until_agent
from hailhq.voicebot.forward_ring import RingResult, forward_identity
from hailhq.voicebot.recording import recording_told
from hailhq.voicebot.spoken_lines import spoken_lines
from livekit import rtc

from ._fakes import FakeJobContext, FakeParticipant, fake_room, until

CALL_ID = uuid.uuid4()
CALLER = "sip_caller"
AGENT_ID = uuid.uuid4()


def _snapshot(*, no_answer=None, failed=None, targets=("contact-a",)) -> dict:
    nodes = {
        "start": SnapNode("start", "start"),
        "ring": SnapNode(
            "ring",
            "ring",
            ring_kind="forward",
            ring_seconds=20,
            answer_check="press_1",
            targets=targets,
        ),
        "desk": SnapNode("desk", "agent", agent_id=AGENT_ID),
        "end": SnapNode("end", "end"),
    }
    edges = {("start", "next"): "ring"}
    if no_answer:
        edges[("ring", "no_answer")] = no_answer
    if failed:
        edges[("ring", "failed")] = failed
    return FlowSnapshot(1, "en", False, False, nodes, edges).to_meta()


def _metadata(flow: dict, **over) -> dict:
    md = {
        "call_id": CALL_ID,
        "direction": "inbound",
        "from_e164": "+15555550199",
        "to_e164": "+15555550100",
        "max_duration_seconds": 300,
        "handover_max_duration_seconds": 1800,
        "agent_id": None,
        "flow": flow,
        "flow_step": "ring",
        "agents": {
            "desk": {
                "agent_id": str(AGENT_ID),
                "system_prompt": "Book appointments.",
                "handover_targets": [],
                "org_name": "Northgate Dental",
            }
        },
        "skip_forward": False,
    }
    md.update(over)
    return md


class Walk:
    """The walk's outside world, recorded."""

    def __init__(self, outcomes: list[RingResult]) -> None:
        self.outcomes = list(outcomes)
        self.rung: list[tuple[str, tuple[str, ...], bool]] = []
        self.said: list[str] = []
        self.started: list[uuid.UUID] = []
        self.fresh: dict | None = {"max_duration_seconds": 250, "voice_config": {}}

    async def ring(self, ctx, call_id, snap, node, state, **kw) -> RingResult:
        self.rung.append((node.key, node.targets, kw["skip_forward"]))
        self.kw = kw
        return self.outcomes.pop(0)

    async def say(self, line, language, seconds) -> bool:
        self.said.append(line)
        return True

    async def start_agent(self, call_id, agent_id):
        self.started.append(agent_id)
        return self.fresh


async def _walk(ctx, md, w: Walk, state=None, captured=None):
    state = {} if state is None else state
    captured = {"status": None, "end_reason": None} if captured is None else captured
    out = await walk_until_agent(
        ctx,
        md,
        state,
        captured=captured,
        say=w.say,
        ring=w.ring,
        start_agent=w.start_agent,
    )
    return out, state, captured


async def _drain(state) -> None:
    await flow_walk.cancel_flow_cap(state)


async def test_ring_no_answer_then_agent_starts_session():
    ctx = FakeJobContext()
    w = Walk([RingResult("no_answer")])
    md = _metadata(_snapshot(no_answer="desk"))
    out, state, _captured = await _walk(ctx, md, w)
    assert out is not None
    assert out["agent_id"] == str(AGENT_ID)
    assert out["system_prompt"] == "Book appointments."
    assert out["org_name"] == "Northgate Dental"
    # The agent's limit counts what already rang.
    assert out["max_duration_seconds"] == 250
    assert out["flow_step"] == "desk"
    assert w.started == [AGENT_ID]
    # The walk's own time limit is gone: the agent's takes over.
    assert "flow_cap" not in state
    assert ctx.shutdown_calls == []


@pytest.mark.parametrize("pbx", [True, False])
async def test_ring_knows_a_phone_system_call(pbx):
    ctx = FakeJobContext()
    w = Walk([RingResult("no_answer")])
    md = _metadata(_snapshot(no_answer="desk"), pbx=pbx)
    await _walk(ctx, md, w)
    assert w.kw["caller_pbx"] is pbx


async def test_ring_failed_then_end_hangs_up():
    ctx = FakeJobContext()
    w = Walk([RingResult("failed")])
    out, state, captured = await _walk(
        ctx, _metadata(_snapshot(failed="end", no_answer="desk")), w
    )
    assert out is None
    assert captured["end_reason"] == "normal_hangup"
    # The shutdown can join (and retry) this teardown.
    assert await state["room_delete_task"] is True
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == ["normal_hangup"]
    await _drain(state)


async def test_ring_without_edges_ends_user_unavailable():
    ctx = FakeJobContext()
    w = Walk([RingResult("no_answer")])
    out, state, captured = await _walk(ctx, _metadata(_snapshot()), w)
    assert out is None
    assert captured == {"status": "no_answer", "end_reason": "user_unavailable"}
    assert ctx.shutdown_calls == ["user_unavailable"]
    await _drain(state)


async def test_answered_forward_arms_handover_limit(monkeypatch):
    armed = []
    real = flow_walk.arm_flow_cap

    def spy(ctx, call_id, seconds, **kw):
        armed.append(seconds)
        real(ctx, call_id, seconds, **kw)

    monkeypatch.setattr(flow_walk, "arm_flow_cap", spy)
    ctx = FakeJobContext()
    w = Walk([RingResult("answered", "fwd-x-1", None, 4000, None)])
    out, state, _ = await _walk(ctx, _metadata(_snapshot()), w)
    assert out is None
    # Before the answer: the call's limit; after: the handover limit.
    assert armed == [300, 1800]
    assert not state["flow_cap"].done()
    assert ctx.shutdown_calls == []
    await _drain(state)


async def test_bridged_forward_cut_at_route_max_seconds():
    ctx = FakeJobContext()
    w = Walk([RingResult("answered", "fwd-x-1", None, 4000, 0.05)])
    md = _metadata(_snapshot(), max_duration_seconds=600)
    _out, state, captured = await _walk(ctx, md, w)
    await asyncio.wait_for(state["flow_cap"], 2)
    assert captured["end_reason"] == "soft_cap_reached"
    assert w.said == [spoken_lines("en").soft_cap]
    assert ctx.shutdown_calls == ["soft_cap_reached"]


@pytest.mark.parametrize("limit", [None, 0, -5])
async def test_walk_always_has_a_time_limit(monkeypatch, limit):
    """A call with no limit of its own still ends: the walk arms the
    default limit, as every other call does."""
    armed = []
    monkeypatch.setattr(
        flow_walk, "arm_flow_cap", lambda _c, _i, seconds, **_k: armed.append(seconds)
    )
    md = _metadata(_snapshot(no_answer="desk"), max_duration_seconds=limit)
    await _walk(FakeJobContext(), md, Walk([RingResult("no_answer")]))
    assert armed[0] == default_call_limit_seconds() > 0


async def test_no_agent_call_cut_at_max_duration(monkeypatch):
    # A limit far below a second, to keep the test quick.
    monkeypatch.setattr(flow_walk, "call_limit_seconds", lambda _md: 0.05)
    ctx = FakeJobContext()

    class Slow(Walk):
        async def ring(self, *a, **k):
            await asyncio.sleep(5)
            return RingResult("no_answer")

    w = Slow([])
    md = _metadata(_snapshot(), max_duration_seconds=0.05)
    task = asyncio.ensure_future(_walk(ctx, md, w))
    await until(lambda: ctx.delete_room_calls and ctx.shutdown_calls)
    assert ctx.shutdown_calls == ["soft_cap_reached"]
    assert ctx.delete_room_calls == 1
    assert len(w.said) == 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_save_during_call_does_not_change_walk():
    # The walk reads the snapshot in the job metadata only: a flow saved
    # meanwhile (other targets) changes nothing for this call.
    ctx = FakeJobContext()
    w = Walk([RingResult("no_answer")])
    await _walk(ctx, _metadata(_snapshot(targets=("contact-old",))), w)
    assert w.rung == [("ring", ("contact-old",), False)]


async def test_agent_deleted_after_save_ends_no_agent():
    ctx = FakeJobContext()
    w = Walk([RingResult("no_answer")])
    w.fresh = None
    out, _, captured = await _walk(ctx, _metadata(_snapshot(no_answer="desk")), w)
    assert out is None
    assert captured == {"status": "failed", "end_reason": "no_agent"}
    assert ctx.shutdown_calls == ["no_agent"]


async def test_agent_step_missing_from_metadata_ends_no_agent():
    ctx = FakeJobContext()
    w = Walk([RingResult("no_answer")])
    md = _metadata(_snapshot(no_answer="desk"), agents={})
    out, _, captured = await _walk(ctx, md, w)
    assert out is None and captured["end_reason"] == "no_agent"
    assert w.started == []


async def test_skip_forward_takes_failed_edge(monkeypatch):
    # Loop guard 1: approve_forward dials nothing; the real ring fails.
    async def approve(_db, _call_id, _node, *, skip_forward, **_k):
        assert skip_forward is True
        return []

    recorded = []

    async def record(*_a, **k):
        recorded.append(k["outcome"])

    class _Scope:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(forward_ring, "approve_forward", approve)
    monkeypatch.setattr(forward_ring, "session_scope", _Scope)
    monkeypatch.setattr(forward_ring, "record_forward", record)
    ctx = FakeJobContext()
    w = Walk([])
    out = await walk_until_agent(
        ctx,
        _metadata(_snapshot(failed="desk"), skip_forward=True),
        {},
        captured={"status": None, "end_reason": None},
        say=w.say,
        start_agent=w.start_agent,
    )
    assert out is not None and out["flow_step"] == "desk"
    ctx.api.sip.create_sip_participant.assert_not_called()
    assert recorded == ["failed"]


@pytest.mark.parametrize(
    ("result", "step"),
    [
        (RingResult("failed", dialed=False), "desk"),
        # A phone that was dialed and is busy: no ``failed`` arrow, hang up.
        (RingResult("failed"), None),
    ],
)
async def test_nobody_to_ring_without_failed_arrow_takes_no_answer(result, step):
    w = Walk([result])
    out, _, captured = await _walk(
        FakeJobContext(), _metadata(_snapshot(no_answer="desk")), w
    )
    assert (out["flow_step"] if out else None) == step
    assert captured["end_reason"] == (None if step else "user_unavailable")


async def test_nobody_to_ring_before_an_end_step_stays_no_answer():
    """The ``no_answer`` arrow only hangs up: a call that rang nobody is
    not recorded as completed."""
    w = Walk([RingResult("failed", dialed=False)])
    out, _, captured = await _walk(
        FakeJobContext(), _metadata(_snapshot(no_answer="end")), w
    )
    assert out is None
    assert captured == {"status": "no_answer", "end_reason": "user_unavailable"}


async def test_walk_waits_for_the_caller_leg_to_be_answered():
    ctx = FakeJobContext()
    answered = asyncio.Event()
    w = Walk([RingResult("no_answer")])
    task = asyncio.ensure_future(
        walk_until_agent(
            ctx,
            _metadata(_snapshot(no_answer="desk")),
            {},
            captured={"status": None, "end_reason": None},
            say=w.say,
            answered=answered,
            ring=w.ring,
            start_agent=w.start_agent,
        )
    )
    await asyncio.sleep(0.05)
    assert w.rung == []
    answered.set()
    assert await asyncio.wait_for(task, 1) is not None
    assert len(w.rung) == 1


async def test_ring_waits_past_the_first_answer_wait(monkeypatch):
    # The answer comes after the walk's first wait ran out: the ring still
    # dials only once the call is answered (approve_forward needs that).
    monkeypatch.setattr(flow_walk, "ANSWER_WAIT_SECONDS", 0.01)
    ctx = FakeJobContext()
    answered = asyncio.Event()
    w = Walk([RingResult("no_answer")])
    task = asyncio.ensure_future(
        walk_until_agent(
            ctx,
            _metadata(_snapshot(no_answer="desk")),
            {},
            captured={"status": None, "end_reason": None},
            say=w.say,
            answered=answered,
            ring=w.ring,
            start_agent=w.start_agent,
        )
    )
    await asyncio.sleep(0.1)
    assert w.rung == []
    answered.set()
    assert await asyncio.wait_for(task, 1) is not None
    assert len(w.rung) == 1


async def test_ring_first_walk_publishes_audio_until_answered():
    # LiveKit answers the caller's leg only once the voicebot publishes an
    # audio track, and the ring dials only once the call is answered: the
    # walk publishes one while it waits and takes it away once answered.
    ctx = FakeJobContext()
    answered = asyncio.Event()
    w = Walk([RingResult("no_answer")])
    published: list[str] = []
    unpublished: list[str] = []

    async def publish_track(track, _options):
        published.append(track.name)
        return SimpleNamespace(sid="TR_answer")

    async def unpublish_track(sid):
        unpublished.append(sid)

    ctx.room.local_participant.publish_track = publish_track
    ctx.room.local_participant.unpublish_track = unpublish_track
    task = asyncio.ensure_future(
        walk_until_agent(
            ctx,
            _metadata(_snapshot(no_answer="desk")),
            {},
            captured={"status": None, "end_reason": None},
            say=w.say,
            answered=answered,
            ring=w.ring,
            start_agent=w.start_agent,
        )
    )
    await until(lambda: published)
    assert published == ["answer"]
    assert unpublished == []
    assert w.rung == []
    answered.set()
    assert await asyncio.wait_for(task, 1) is not None
    assert unpublished == ["TR_answer"]
    assert len(w.rung) == 1


async def test_answer_track_refused_still_waits_for_the_answer():
    # Best effort: a refused publish leaves the walk waiting, and it still
    # rings once the call is answered.
    ctx = FakeJobContext()
    answered = asyncio.Event()
    w = Walk([RingResult("no_answer")])

    async def refuse(_track, _options):
        raise RuntimeError("publish refused")

    ctx.room.local_participant.publish_track = refuse
    task = asyncio.ensure_future(
        walk_until_agent(
            ctx,
            _metadata(_snapshot(no_answer="desk")),
            {},
            captured={"status": None, "end_reason": None},
            say=w.say,
            answered=answered,
            ring=w.ring,
            start_agent=w.start_agent,
        )
    )
    await asyncio.sleep(0.05)
    answered.set()
    assert await asyncio.wait_for(task, 1) is not None
    assert len(w.rung) == 1


async def test_end_first_walk_hangs_up_without_answering():
    # A flow that only ends the call publishes nothing, so LiveKit never
    # answers (and never bills) the caller's leg.
    ctx = FakeJobContext()
    w = Walk([])
    published: list[str] = []

    async def publish_track(track, _options):
        published.append(track.name)
        return SimpleNamespace(sid="TR_answer")

    ctx.room.local_participant.publish_track = publish_track
    md = _metadata(_snapshot())
    md["flow_step"] = "end"
    out = await asyncio.wait_for(
        walk_until_agent(
            ctx,
            md,
            {},
            captured={"status": None, "end_reason": None},
            say=w.say,
            answered=asyncio.Event(),
            ring=w.ring,
            start_agent=w.start_agent,
        ),
        1,
    )
    assert out is None
    assert published == []
    assert w.rung == []


# --- the disconnect handler with forward legs --------------------------------


def _captured() -> dict:
    return {"status": None, "end_reason": None}


async def test_bridged_target_hangup_ends_normal_hangup():
    ctx = FakeJobContext()
    leg = forward_identity(CALL_ID, 1)
    state = {"forward": {"open": {leg}, "bridged": leg}}
    captured = _captured()
    handle_sip_disconnect(
        ctx,
        FakeParticipant(leg, rtc.DisconnectReason.CLIENT_INITIATED),
        captured,
        state,
        CALL_ID,
    )
    await asyncio.sleep(0)
    assert captured["end_reason"] == "normal_hangup"
    assert ctx.shutdown_calls == ["forward_ended"]
    assert ctx.delete_room_calls == 1
    # The shutdown can join (and retry) this teardown.
    assert state["room_delete_task"] is not None
    assert state["ending"] is True


async def test_ringing_target_leaving_is_left_to_the_ring():
    ctx = FakeJobContext()
    leg = forward_identity(CALL_ID, 1)
    state = {"forward": {"open": {leg}, "bridged": None}}
    captured = _captured()
    handle_sip_disconnect(
        ctx,
        FakeParticipant(leg, rtc.DisconnectReason.USER_REJECTED),
        captured,
        state,
        CALL_ID,
    )
    # A declined target is not the caller being busy.
    assert captured == _captured()
    assert ctx.shutdown_calls == []


async def test_caller_hangup_while_ringing_removes_all_legs(monkeypatch):
    """Review Focus 1: the caller hangs up while 2 targets ring. The room is
    deleted, the ring is stopped, every leg is hung up and recorded, and the
    call ends normal_hangup."""

    class _Scope:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    routes = [
        ForwardRoute(
            contact_id=c,
            name=c,
            to_e164=to,
            from_e164="+15555550100",
            trunk_id="ST",
            headers=None,
            max_seconds=None,
            country="US",
            live_leg_id=uuid.uuid4(),
        )
        for c, to in (("a", "+15555550161"), ("b", "+15555550162"))
    ]

    async def approve(*_a, **_k):
        return routes

    recorded, closed = [], []

    async def record(*_a, **k):
        recorded.append((k["contact_id"], k["outcome"]))

    async def close(row_id):
        closed.append(row_id)

    async def never(*_a, **_k):
        await asyncio.sleep(60)
        return []

    async def ring_on(req):
        # Both phones ring in their own rooms and nobody picks up.
        fake_room(req.room_name).remote_participants[req.participant_identity] = (
            SimpleNamespace(identity=req.participant_identity)
        )
        await asyncio.sleep(60)

    monkeypatch.setattr(forward_ring, "approve_forward", approve)
    monkeypatch.setattr(forward_ring, "session_scope", _Scope)
    monkeypatch.setattr(forward_ring, "record_forward", record)
    monkeypatch.setattr(forward_ring, "close_live_leg", close)
    monkeypatch.setattr(answer_check, "synthesize", never)
    ctx = FakeJobContext()
    ctx.api.sip.create_sip_participant.side_effect = ring_on
    state: dict = {}
    captured = _captured()
    w = Walk([])
    walk = asyncio.ensure_future(
        walk_until_agent(
            ctx,
            _metadata(_snapshot(targets=("a", "b"), no_answer="desk")),
            state,
            captured=captured,
            say=w.say,
            start_agent=w.start_agent,
        )
    )
    await until(lambda: ctx.api.sip.create_sip_participant.call_count == 2)
    assert len(state["forward"]["open"]) == 2
    handle_sip_disconnect(
        ctx,
        FakeParticipant(CALLER, rtc.DisconnectReason.CLIENT_INITIATED),
        captured,
        state,
        CALL_ID,
    )
    await asyncio.sleep(0)
    assert ctx.delete_room_calls == 1
    assert ctx.shutdown_calls == ["caller_left"]
    assert captured["end_reason"] == "normal_hangup"
    # The walk's shutdown stops the ring.
    walk.cancel()
    await asyncio.gather(walk, return_exceptions=True)
    # Each leg rang in its own room: hung up with that room.
    assert sorted(ctx.deleted_rooms) == sorted(
        f"{ctx.room.name}-{forward_identity(CALL_ID, n)}" for n in (1, 2)
    )
    assert sorted(closed, key=str) == sorted((r.live_leg_id for r in routes), key=str)
    assert sorted(recorded) == [("a", "no_answer"), ("b", "no_answer")]
    await _drain(state)


async def test_live_legs_known_before_the_dial(monkeypatch):
    """The leg tracker reads a leg's row id at join, which can come before
    create_sip_participant returns."""

    class _Scope:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    row = uuid.uuid4()
    route = ForwardRoute(
        "a", "A", "+15555550161", "+15555550100", "ST", None, None, "US", row
    )

    async def approve(*_a, **_k):
        return [route]

    seen = {}

    async def dial(req):
        seen["row"] = state["live_legs"].get(req.participant_identity)
        raise asyncio.TimeoutError

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(forward_ring, "approve_forward", approve)
    monkeypatch.setattr(forward_ring, "session_scope", _Scope)
    monkeypatch.setattr(forward_ring, "record_forward", noop)
    monkeypatch.setattr(forward_ring, "close_live_leg", noop)
    ctx = FakeJobContext()
    ctx.api.sip.create_sip_participant.side_effect = dial
    state: dict = {}
    w = Walk([])
    await walk_until_agent(
        ctx,
        _metadata(_snapshot(no_answer="desk")),
        state,
        captured=_captured(),
        say=w.say,
        start_agent=w.start_agent,
    )
    assert seen["row"] == row


# --- loop guard 2 across two workspaces --------------------------------------


async def test_loop_across_two_workspaces_stops(async_session, monkeypatch):
    """Workspace 1 forwards to a phone that forwards back into Hail as
    workspace 2's number, and workspace 2 forwards to that same phone. The
    carrier shows the phone's own number, so loop guard 1 cannot see it.
    The second ring finds the phone on the first ring's live leg and dials
    nothing."""
    from hailhq.core.config import settings
    from hailhq.core.models import AccountCredit, Call, Contact, PhoneCheck, PhoneNumber

    monkeypatch.setattr(settings, "livekit_twilio_sip_outbound_trunk_id", "ST_out")
    monkeypatch.setattr(settings, "hail_base_url", "")
    phone = "+14155550161"

    async def workspace(e164: str):
        org = uuid.uuid4()
        number = PhoneNumber(
            organization_id=org,
            e164=e164,
            country_code="US",
            number_type="local",
            provider="twilio",
            provisioning_state="active",
        )
        person = Contact(organization_id=org, name="Kai Park", phone_e164=phone)
        async_session.add_all(
            [
                number,
                person,
                AccountCredit(
                    organization_id=org,
                    kind="credit",
                    channel="credit",
                    amount_cents=10_000,
                    source="test",
                    ref="test",
                ),
                PhoneCheck(
                    organization_id=org,
                    phone_e164=phone,
                    method="sms",
                    verified_at=datetime.now(timezone.utc),
                ),
            ]
        )
        await async_session.flush()
        call = Call(
            organization_id=org,
            to_number_id=number.id,
            direction="inbound",
            from_e164="+14155550199",
            to_e164=e164,
            status="in_progress",
            provider="twilio",
            voice_config={},
            answered_at=datetime.now(timezone.utc),
            metadata_={"billed": True},
        )
        async_session.add(call)
        await async_session.commit()
        return call.id, str(person.id)

    first_call, first_target = await workspace("+14155550100")
    second_call, second_target = await workspace("+14155550101")

    async def synthesize(*_a):
        return []

    monkeypatch.setattr(answer_check, "synthesize", synthesize)

    def room(call_id):
        ctx = FakeJobContext()

        async def ring_on(req):
            ctx.room.remote_participants[req.participant_identity] = SimpleNamespace(
                identity=req.participant_identity, track_publications={}
            )
            await asyncio.sleep(60)

        ctx.api.sip.create_sip_participant.side_effect = ring_on
        return ctx

    def snap_of(target):
        return FlowSnapshot.from_meta(_snapshot(targets=(target,)))

    ctx1, ctx2 = room(first_call), room(second_call)
    snap1, snap2 = snap_of(first_target), snap_of(second_target)
    ring1 = asyncio.ensure_future(
        forward_ring.run_forward_ring(
            ctx1,
            first_call,
            snap1,
            snap1.nodes["ring"],
            {},
            caller_e164="+14155550199",
            skip_forward=False,
        )
    )
    await until(lambda: ctx1.api.sip.create_sip_participant.called)
    ctx1.api.sip.create_sip_participant.assert_called_once()
    result = await forward_ring.run_forward_ring(
        ctx2,
        second_call,
        snap2,
        snap2.nodes["ring"],
        {},
        caller_e164="+14155550199",
        skip_forward=False,
    )
    assert result.outcome == "failed"
    ctx2.api.sip.create_sip_participant.assert_not_called()
    ring1.cancel()
    await asyncio.gather(ring1, return_exceptions=True)


# --- the flow's recording switch ----------------------------------------------


def _recording_snapshot(on: bool) -> dict:
    meta = _snapshot(no_answer="desk")
    meta["recording_enabled"] = on
    meta["language"] = "de"
    return meta


@pytest.mark.parametrize(
    ("said", "ending", "told"),
    [(True, False, True), (False, False, False), (True, True, False)],
)
async def test_recording_starts_before_the_notice(said, ending, told):
    """Recorded from the answer on. The caller counts as told only once the
    notice played to its end on a call that still runs."""
    ctx = FakeJobContext()
    order: list[str] = []
    w = Walk([RingResult("no_answer")])
    state: dict = {}

    async def say(line, language, seconds):
        await asyncio.sleep(0)
        order.append(f"say:{language}:{line}")
        if ending:
            state["ending"] = True
        return said

    async def record():
        order.append("record")

    async def ring(*a, **k):
        order.append("ring")
        return RingResult("no_answer")

    await walk_until_agent(
        ctx,
        _metadata(_recording_snapshot(True)),
        state,
        captured={"status": None, "end_reason": None},
        say=say,
        ring=ring,
        start_agent=w.start_agent,
        record=record,
    )
    await state["recording_task"]
    notice = spoken_lines("de").recording_notice
    # A notice that did not play is said once more before the phone rings.
    says = [f"say:de:{notice}"] * (1 if said else 2)
    assert order == ["record", *says] + ([] if ending else ["ring"])
    assert recording_told(state).is_set() is told


async def test_switch_off_no_agent_records_nothing():
    ctx = FakeJobContext()
    w = Walk([RingResult("no_answer")])
    recorded: list[str] = []

    async def record():
        recorded.append("record")

    state: dict = {}
    await walk_until_agent(
        ctx,
        _metadata(_recording_snapshot(False)),
        state,
        captured={"status": None, "end_reason": None},
        say=w.say,
        ring=w.ring,
        start_agent=w.start_agent,
        record=record,
    )
    assert recorded == [] and w.said == []
    assert "recording_task" not in state


async def test_flow_recording_records_agent_with_recording_off():
    """An agent-first flow call that the flow records: the agent says the
    notice in the flow's language before its greeting
    (agent.say_recording_notice)."""
    from hailhq.voicebot.agent import flow_language, flow_records, say_recording_notice

    md = _metadata(_recording_snapshot(True))
    assert flow_records(md) is True and flow_language(md) == "de"
    assert flow_records(_metadata(_recording_snapshot(False))) is False
    assert flow_records({"agent_id": "x"}) is False

    said: list[tuple[str, bool]] = []

    class Session:
        def say(self, text, allow_interruptions=True):
            said.append((text, allow_interruptions))
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(None)
            return fut

    assert await say_recording_notice(Session(), "de") is True
    assert said == [(spoken_lines("de").recording_notice, False)]


# --- the walk's recording (the in-process recorder) ---------------------------


class FakeRecorder:
    def __init__(self) -> None:
        self.events: list[str] = []

    def stop_capture(self) -> None:
        self.events.append("stop_capture")

    async def finish(self, *, told: bool) -> None:
        self.events.append("finish" if told else "delete")


def test_recording_role_names_ring_legs():
    assert recording_role(forward_identity(CALL_ID, 1), CALL_ID) == "handover_contact"
    assert recording_role(f"human-{CALL_ID}-1", CALL_ID) == "handover_contact"
    assert recording_role("sip_caller", CALL_ID) == "caller"


async def test_walk_records_in_process(monkeypatch):
    """A flow that records the call: the walk starts this voicebot's own
    recorder (main's design), which names each ring leg on the timeline."""
    seen = {}
    recorder = FakeRecorder()

    async def start(call_id, room, role_of):
        seen["role"] = role_of(forward_identity(CALL_ID, 1))
        return recorder

    async def egress(*_a):
        raise AssertionError("LiveKit Egress must not start")

    monkeypatch.setattr(call_recording, "RECORDED_BY", "hail")
    monkeypatch.setattr(agent_mod.CallRecorder, "start", start)
    monkeypatch.setattr(agent_mod, "start_recording", egress)
    told = asyncio.Event()
    assert await start_call_recording(FakeJobContext(), CALL_ID, told) is recorder
    assert seen["role"] == "handover_contact"


async def _finish(task, *, answered: bool = True, told: bool = True) -> None:
    await finish_call_recording(
        FakeJobContext(), CALL_ID, task, answered=answered, told=told
    )


@pytest.mark.parametrize(("told", "end"), [(True, "finish"), (False, "delete")])
async def test_the_recording_ends_with_the_call(monkeypatch, told, end):
    """The shutdown stops the capture at once, and saves the file after the
    call row, or deletes it when nobody was told."""
    monkeypatch.setattr(call_recording, "RECORDED_BY", "hail")
    recorder = FakeRecorder()
    task = asyncio.ensure_future(asyncio.sleep(0, result=recorder))
    await task
    stop_recording_capture(task)
    assert recorder.events == ["stop_capture"]
    await _finish(task, told=told)
    assert recorder.events == ["stop_capture", "stop_capture", end]


async def test_an_unanswered_call_records_nothing(monkeypatch):
    started = []

    async def start(*_a):
        started.append(True)

    monkeypatch.setattr(agent_mod, "start_call_recording", start)
    task = asyncio.ensure_future(
        record_answered_call(
            FakeJobContext(), CALL_ID, asyncio.Event(), asyncio.Event()
        )
    )
    await asyncio.sleep(0)
    stop_recording_capture(task)
    # At once: the shutdown does not wait for an answer that never comes.
    await asyncio.wait_for(_finish(task, answered=False, told=False), 1)
    assert task.cancelled() and started == []


async def test_both_tries_of_the_notice_share_one_time_limit(monkeypatch):
    """A voice that hangs does not hold the caller for a second full wait."""
    limits: list[float] = []
    clock = [0.0]
    monkeypatch.setattr(flow_walk, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def say(line, language, seconds):
        limits.append(seconds)
        clock[0] += spent
        return False

    for spent, expected in ((flow_walk.CAP_LINE_SECONDS, [10.0]), (1.0, [10.0, 9.0])):
        limits.clear()
        clock[0] = 0.0
        w = Walk([RingResult("no_answer")])
        await walk_until_agent(
            FakeJobContext(),
            _metadata(_recording_snapshot(True)),
            {},
            captured={"status": None, "end_reason": None},
            say=say,
            ring=w.ring,
            start_agent=w.start_agent,
            record=lambda: asyncio.sleep(0),
        )
        assert limits[: len(expected)] == expected
        assert len(limits) == len(expected)


async def test_an_egress_starts_once_told_and_is_stopped(monkeypatch):
    """LiveKit uploads by itself, also when this process is gone: it starts
    only once the person was told."""
    log = []

    async def start(call_id, _room, _api):
        log.append("start")

    async def stop(call_id, _api, _room):
        log.append("stop")

    monkeypatch.setattr(call_recording, "RECORDED_BY", "livekit")
    monkeypatch.setattr(agent_mod, "start_recording", start)
    monkeypatch.setattr(agent_mod, "stop_recording", stop)
    told = asyncio.Event()
    untold = asyncio.ensure_future(
        start_call_recording(FakeJobContext(), CALL_ID, told)
    )
    await asyncio.sleep(0)
    await asyncio.wait_for(_finish(untold, told=False), 1)
    assert log == []
    told.set()
    task = asyncio.ensure_future(start_call_recording(FakeJobContext(), CALL_ID, told))
    await task
    await _finish(task)
    assert log == ["start", "stop"]


async def test_capture_stops_when_a_slow_start_returns(monkeypatch):
    """The call ended while the walk's recorder was still starting: its
    capture stops the moment the start returns, not at the upload."""
    recorder = FakeRecorder()
    start = asyncio.get_running_loop().create_future()
    stop_recording_capture(start)
    assert recorder.events == []
    start.set_result(recorder)
    await asyncio.sleep(0)
    assert recorder.events == ["stop_capture"]


async def test_agent_takeover_closes_api_after_ring_notices():
    # A ring with no answer hands the call to an agent while its text and
    # email posts still run on the walk's API client: the client closes
    # only once they end.
    release = asyncio.Event()
    notice = asyncio.ensure_future(release.wait())
    api = SimpleNamespace(aclosed=False)

    async def aclose() -> None:
        api.aclosed = True

    api.aclose = aclose
    closing = asyncio.ensure_future(
        agent_mod._close_after_notices(api, {"forward": {"tasks": {notice}}})
    )
    await asyncio.sleep(0)
    assert not api.aclosed
    release.set()
    await asyncio.wait_for(closing, 1.0)
    assert api.aclosed


# --- the caller's ringback ----------------------------------------------------


class Ringback:
    """``LegAudio``'s ringback, recorded."""

    def __init__(self, monkeypatch) -> None:
        self.log: list[str] = []
        self.on = False

        async def start(_audio) -> None:
            if not self.on:
                self.log.append("start")
            self.on = True

        async def stop(_audio) -> None:
            if self.on:
                self.log.append("stop")
            self.on = False

        monkeypatch.setattr(answer_check.LegAudio, "start_ringback", start)
        monkeypatch.setattr(answer_check.LegAudio, "stop_ringback", stop)


@pytest.mark.parametrize(
    "result", [RingResult("no_answer"), RingResult("failed", dialed=False)]
)
async def test_ringback_goes_on_until_the_agent_speaks(monkeypatch, result):
    """The agent takes seconds to set up after a ring: the caller hears
    ringing, also when Hail had nobody to dial."""
    ringback = Ringback(monkeypatch)
    out, state, _ = await _walk(
        FakeJobContext(), _metadata(_snapshot(no_answer="desk")), Walk([result])
    )
    assert out is not None
    assert ringback.log == ["start"] and ringback.on
    await answer_check.stop_caller_ringback(state)
    assert not ringback.on
    # A second stop (the end of the greeting, the shutdown) does nothing.
    await answer_check.stop_caller_ringback(state)
    assert ringback.log == ["start", "stop"]


async def test_ringback_plays_before_the_ring_checks(monkeypatch):
    ringback = Ringback(monkeypatch)
    heard = []

    class Slow(Walk):
        async def ring(self, *args, **kw) -> RingResult:
            heard.append(ringback.on)
            return await super().ring(*args, **kw)

    await _walk(
        FakeJobContext(),
        _metadata(_snapshot(no_answer="desk")),
        Slow([RingResult("no_answer")]),
    )
    assert heard == [True]


@pytest.mark.parametrize("no_answer", [None, "end"])
async def test_ringback_ends_with_a_flow_that_hangs_up(monkeypatch, no_answer):
    ringback = Ringback(monkeypatch)
    out, state, _ = await _walk(
        FakeJobContext(),
        _metadata(_snapshot(no_answer=no_answer)),
        Walk([RingResult("no_answer")]),
    )
    assert out is None
    assert not ringback.on and "ringback" not in state


async def test_ringback_ends_when_the_walk_is_cancelled(monkeypatch):
    """The caller hung up while a phone rang."""
    ringback = Ringback(monkeypatch)
    ringing = asyncio.Event()

    class Waits(Walk):
        async def ring(self, *_a, **_k) -> RingResult:
            ringing.set()
            await asyncio.sleep(30)

    state: dict = {}
    task = asyncio.ensure_future(
        _walk(FakeJobContext(), _metadata(_snapshot()), Waits([]), state=state)
    )
    await ringing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not ringback.on
    await _drain(state)


async def test_a_stuck_ringback_stop_never_holds_the_call(monkeypatch):
    class Stuck:
        async def aclose(self) -> None:
            await asyncio.sleep(30)

    monkeypatch.setattr(answer_check, "RINGBACK_STOP_SECONDS", 0.01)
    await asyncio.wait_for(
        answer_check.stop_caller_ringback({"ringback": Stuck()}), 1.0
    )


async def test_ringback_stops_at_the_agents_first_word(monkeypatch):
    ringback = Ringback(monkeypatch)
    handlers = {}

    class Session:
        def on(self, event):
            return lambda fn: handlers.setdefault(event, fn)

    state: dict = {}
    tasks: set = set()
    await answer_check.start_caller_ringback(FakeJobContext(), CALL_ID, state)
    agent_mod.stop_ringback_at_speech(Session(), state, tasks)
    on_state = handlers["agent_state_changed"]
    on_state(SimpleNamespace(new_state="listening"))
    assert ringback.on and not tasks
    on_state(SimpleNamespace(new_state="speaking"))
    await asyncio.gather(*tasks)
    assert not ringback.on
    # Later turns have nothing to stop.
    on_state(SimpleNamespace(new_state="speaking"))
    assert not tasks and ringback.log == ["start", "stop"]
