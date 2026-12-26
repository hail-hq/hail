"""The call flow forward ring (hailhq.voicebot.forward_ring)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import uuid
from types import SimpleNamespace

import pytest
from hailhq.core.call_flows import ANSWER_WAIT_SECONDS
from hailhq.core.call_limits import handover_call_backstop
from hailhq.core.flow_runtime import FlowSnapshot, SnapNode
from hailhq.core.forward_dial import ForwardRoute
from hailhq.voicebot import answer_check, forward_ring
from hailhq.voicebot.forward_ring import (
    forward_identity,
    is_forward_leg,
    run_forward_ring,
)
from hailhq.voicebot.leg_tracker import LegTracker
from hailhq.voicebot.ring_room import close_ring_rooms
from hailhq.voicebot.sip_legs import ALLOWED_SECONDS_ATTRIBUTE
from livekit import rtc
from livekit.api import SipCallError

from ._fakes import FakeJobContext, FakeRoom, fake_room

CALL_ID = uuid.uuid4()
CALLER = "sip_caller"
CALLER_E164 = "+15555550199"
A, B = "contact-a", "contact-b"


def _route(contact_id: str, to: str, *, country: str | None = "us", n: int = 1):
    return ForwardRoute(
        contact_id=contact_id,
        name=f"Person {contact_id[-1].upper()}",
        to_e164=to,
        from_e164="+15555550100",
        trunk_id="ST_out",
        headers=None,
        max_seconds=600,
        country=country,
        live_leg_id=uuid.uuid4(),
        hail_number="+15555550100",
    )


ROUTES = {
    A: _route(A, "+15555550161"),
    B: _route(B, "+15555550162"),
}


def _node(*targets: str, check: str = "press_1") -> SnapNode:
    return SnapNode(
        key="ring",
        kind="ring",
        ring_kind="forward",
        ring_seconds=20,
        answer_check=check,
        targets=targets,
    )


def _snap(node: SnapNode, *, recording: bool = False) -> FlowSnapshot:
    return FlowSnapshot(
        version=1,
        language="en",
        show_caller_number=False,
        recording_enabled=recording,
        nodes={"start": SnapNode("start", "start"), node.key: node},
        edges={("start", "next"): node.key},
    )


class World:
    """The ring's outside: DB calls, the answer check and the API."""

    def __init__(self, monkeypatch) -> None:
        self.recorded: list[tuple[str, str]] = []
        self.closed: list[uuid.UUID] = []
        self.posts: list[tuple[str, dict]] = []
        self.keys: dict[str, float | None] = {}
        self.checked: list[str] = []

        @contextlib.asynccontextmanager
        async def scope():
            yield None

        async def record(_db, _call_id, *, contact_id, outcome, **_k):
            self.recorded.append((contact_id, outcome))

        async def close(row_id):
            self.closed.append(row_id)

        async def press_1(room, audio, leg, **_k):
            self.checked.append(leg)
            delay = self.keys.get(leg)
            if delay is None:
                return False
            await asyncio.sleep(delay)
            return True

        async def synthesize(_text, _language):
            return []

        monkeypatch.setattr(forward_ring, "session_scope", scope)
        monkeypatch.setattr(forward_ring, "record_forward", record)
        monkeypatch.setattr(forward_ring, "close_live_leg", close)
        monkeypatch.setattr(answer_check, "press_1", press_1)
        monkeypatch.setattr(answer_check, "synthesize", synthesize)

    def approve(self, *contact_ids: str):
        async def _approve(_db, _call_id, _node, **_k):
            return [ROUTES[c] for c in contact_ids]

        return _approve

    async def post(self, path: str, body: dict) -> dict:
        self.posts.append((path, body))
        return {}


@pytest.fixture
def world(monkeypatch) -> World:
    return World(monkeypatch)


def _ctx(dial=None) -> FakeJobContext:
    ctx = FakeJobContext()
    ctx.room.remote_participants[CALLER] = SimpleNamespace(
        identity=CALLER, track_publications={"TR_caller": object()}
    )
    if dial is not None:
        ctx.api.sip.create_sip_participant.side_effect = dial
    return ctx


def _sip_error(status: int) -> SipCallError:
    return SipCallError(
        "unavailable", "fail", status=200, metadata={"sip_status_code": str(status)}
    )


async def _ring(ctx, world, node, *, approved, state=None, **kw):
    state = {} if state is None else state
    result = await run_forward_ring(
        ctx,
        CALL_ID,
        _snap(node, recording=kw.pop("recording", False)),
        node,
        state,
        caller_e164=CALLER_E164,
        skip_forward=kw.pop("skip_forward", False),
        api=world,
        approve=world.approve(*approved),
        **kw,
    )
    return result, state


def _joins(ctx) -> list[str]:
    """The legs moved into the caller's room."""
    return [c.args[0].identity for c in ctx.api.room.move_participant.call_args_list]


def _removed(ctx) -> list[str]:
    """The legs hung up with their ring room."""
    return [name[len(ctx.room.name) + 1 :] for name in ctx.deleted_rooms]


def test_forward_identity():
    assert forward_identity(CALL_ID, 2) == f"fwd-{CALL_ID}-2"
    assert is_forward_leg(f"fwd-{CALL_ID}-2", CALL_ID)
    assert not is_forward_leg(f"human-{CALL_ID}-1", CALL_ID)
    assert not is_forward_leg(f"fwd-{uuid.uuid4()}-1", CALL_ID)


async def test_forward_answered_first_wins_other_removed(world):
    ctx = _ctx()
    leg1, leg2 = forward_identity(CALL_ID, 1), forward_identity(CALL_ID, 2)
    # Both press 1 within the same second; leg 2 is a hair faster.
    world.keys = {leg1: 0.02, leg2: 0.01}
    result, state = await _ring(ctx, world, _node(A, B), approved=(A, B))
    assert result.outcome == "answered"
    assert result.identity == leg2
    assert result.route is ROUTES[B]
    assert result.max_seconds == 600
    assert state["forward"]["bridged"] == leg2
    # Only the winner is joined; the other is hung up and never joined.
    assert leg2 in _joins(ctx)
    assert leg1 not in _joins(ctx)
    assert _removed(ctx) == [leg1]
    assert sorted(world.recorded) == [(A, "no_answer"), (B, "answered")]
    # The loser's leg row is closed; the winner's stays open until the end.
    assert world.closed == [ROUTES[A].live_leg_id]


async def test_forward_no_answer_when_nobody_picks_up(world):
    ctx = _ctx(dial=asyncio.TimeoutError())
    result, _ = await _ring(ctx, world, _node(A, B), approved=(A, B))
    assert result.outcome == "no_answer"
    assert sorted(world.recorded) == [(A, "no_answer"), (B, "no_answer")]
    assert world.checked == []


async def test_forward_busy_is_failed(world):
    ctx = _ctx(dial=_sip_error(486))
    result, _ = await _ring(ctx, world, _node(A), approved=(A,))
    assert result.outcome == "failed"
    assert world.recorded == [(A, "busy")]


async def test_forward_busy_and_no_answer_is_no_answer(world):
    calls = iter([_sip_error(486), _sip_error(480)])

    def dial(_req):
        raise next(calls)

    ctx = _ctx(dial=dial)
    result, _ = await _ring(ctx, world, _node(A, B), approved=(A, B))
    assert result.outcome == "no_answer"


async def test_forward_silent_mailbox_fails_press_1(world):
    ctx = _ctx()
    result, _ = await _ring(ctx, world, _node(A), approved=(A,))
    assert result.outcome == "no_answer"
    leg = forward_identity(CALL_ID, 1)
    assert world.checked == [leg]
    assert _removed(ctx) == [leg]
    assert _joins(ctx) == []


async def test_forward_pickup_then_hangup_before_key(world, monkeypatch):
    ctx = _ctx()
    leg1, leg2 = forward_identity(CALL_ID, 1), forward_identity(CALL_ID, 2)

    async def press_1(room, audio, leg, **_k):
        if leg == leg1:
            # Picks up, then hangs up before pressing 1.
            room.remote_participants.pop(leg, None)
            return False
        await asyncio.sleep(0.05)
        return True

    monkeypatch.setattr(answer_check, "press_1", press_1)
    result, _ = await _ring(ctx, world, _node(A, B), approved=(A, B))
    # The other target kept ringing and won.
    assert result.outcome == "answered"
    assert result.identity == leg2
    assert (A, "no_answer") in world.recorded


async def test_forward_pickup_then_hangup_last_target_is_no_answer(world, monkeypatch):
    ctx = _ctx()

    async def press_1(room, audio, leg, **_k):
        room.remote_participants.pop(leg, None)
        return True  # a key arrived, but the leg is gone

    monkeypatch.setattr(answer_check, "press_1", press_1)
    result, _ = await _ring(ctx, world, _node(A), approved=(A,))
    assert result.outcome == "no_answer"


async def test_forward_all_targets_refused_dials_nothing(world):
    ctx = _ctx()
    result, state = await _ring(ctx, world, _node(A, B), approved=())
    assert result.outcome == "failed"
    ctx.api.sip.create_sip_participant.assert_not_called()
    assert sorted(world.recorded) == [(A, "failed"), (B, "failed")]
    assert world.posts == []
    assert not state.get("forward", {}).get("open")


async def test_forward_sets_destination_country(world):
    ctx = _ctx(dial=asyncio.TimeoutError())
    await _ring(ctx, world, _node(A), approved=(A,))
    [req] = [c.args[0] for c in ctx.api.sip.create_sip_participant.call_args_list]
    # Upper case even when the route carries lower case.
    assert req.destination.country == "US"
    assert req.ringing_timeout.seconds == 20
    assert req.play_dialtone is False
    assert req.wait_until_answered is True
    assert req.participant_identity == forward_identity(CALL_ID, 1)


async def test_forward_leg_has_native_limit(world):
    # Ring (20 s) plus the key window, then the handover limit: the carrier
    # ends the leg even if the worker is gone.
    ctx = _ctx(dial=asyncio.TimeoutError())
    await _ring(ctx, world, _node(A), approved=(A,), handover_seconds=1800)
    [req] = [c.args[0] for c in ctx.api.sip.create_sip_participant.call_args_list]
    assert req.max_call_duration.seconds == handover_call_backstop(
        1800, 20 + ANSWER_WAIT_SECONDS
    )


async def test_forward_without_country_sets_no_destination(world, monkeypatch):
    monkeypatch.setitem(ROUTES, A, _route(A, "101", country=None))
    ctx = _ctx(dial=asyncio.TimeoutError())
    await _ring(ctx, world, _node(A), approved=(A,))
    [req] = [c.args[0] for c in ctx.api.sip.create_sip_participant.call_args_list]
    assert not req.HasField("destination")


async def test_each_leg_rings_in_its_own_room(world, monkeypatch):
    started = []

    async def ringback(self) -> None:
        started.append(self.ctx.room.name)

    monkeypatch.setattr(answer_check.LegAudio, "start_ringback", ringback)
    ctx = _ctx()
    leg1, leg2 = forward_identity(CALL_ID, 1), forward_identity(CALL_ID, 2)
    await _ring(ctx, world, _node(A, B), approved=(A, B))
    # The caller hears ringback in the caller's room.
    assert started == [ctx.room.name]
    rooms = {
        c.args[0].participant_identity: c.args[0].room_name
        for c in ctx.api.sip.create_sip_participant.call_args_list
    }
    # Never the caller's room, never a room another target is in.
    assert rooms == {leg1: f"{ctx.room.name}-{leg1}", leg2: f"{ctx.room.name}-{leg2}"}
    assert leg1 not in ctx.room.remote_participants
    assert leg2 not in ctx.room.remote_participants


async def test_forward_notices_use_forward_words(world):
    ctx = _ctx(dial=asyncio.TimeoutError())
    await _ring(ctx, world, _node(A, B), approved=(A,))
    await forward_ring.finish_forward({"forward": {"tasks": set()}}, CALL_ID)
    await asyncio.sleep(0)
    paths = sorted(p for p, _ in world.posts)
    assert paths == [
        "/internal/agent/handover-email",
        "/internal/agent/handover-sms",
    ]
    for _, body in world.posts:
        assert body["kind"] == "forward"
        assert body["contact_id"] == A
        assert body["flow_targets"] == [A, B]


async def test_every_ended_dial_closes_its_live_leg(world):
    calls = iter([_sip_error(486), asyncio.TimeoutError()])

    def dial(_req):
        raise next(calls)

    ctx = _ctx(dial=dial)
    await _ring(ctx, world, _node(A, B), approved=(A, B))
    assert sorted(world.closed, key=str) == sorted(
        [ROUTES[A].live_leg_id, ROUTES[B].live_leg_id], key=str
    )


async def test_refused_ring_room_is_never_dialed(world, monkeypatch):
    async def refused(self, url, token):
        raise RuntimeError("refused")

    monkeypatch.setattr(FakeRoom, "connect", refused)
    ctx = _ctx()
    world.keys = {forward_identity(CALL_ID, 1): 0}
    result, _ = await _ring(ctx, world, _node(A), approved=(A,))
    assert result.outcome == "failed"
    assert ctx.api.sip.create_sip_participant.await_count == 0
    assert world.checked == []


async def test_refused_move_never_joins(world):
    ctx = _ctx()
    leg = forward_identity(CALL_ID, 1)
    world.keys = {leg: 0}
    ctx.api.room.move_participant.side_effect = RuntimeError("refused")
    result, _ = await _ring(ctx, world, _node(A), approved=(A,))
    assert result.outcome == "failed"
    assert world.recorded == [(A, "failed")]
    # Still in its ring room: hung up with it, never in the caller's room.
    assert _removed(ctx) == [leg]
    assert leg not in ctx.room.remote_participants


@pytest.mark.parametrize("ending", [False, True])
async def test_ringback_resumes_after_a_refused_move(world, monkeypatch, ending):
    """The next step may take seconds to talk to the caller: no silence. A
    call that is ending rings no more."""
    log = []
    state: dict = {}

    async def start(_audio) -> None:
        log.append("start")

    async def stop(_audio) -> None:
        pass

    async def refused(*_a, **_k):
        state["ending"] = ending
        raise RuntimeError("refused")

    monkeypatch.setattr(answer_check.LegAudio, "start_ringback", start)
    monkeypatch.setattr(answer_check.LegAudio, "stop_ringback", stop)
    ctx = _ctx()
    world.keys = {forward_identity(CALL_ID, 1): 0}
    ctx.api.room.move_participant.side_effect = refused
    await _ring(ctx, world, _node(A), approved=(A,), state=state)
    assert len(log) == (1 if ending else 2)
    assert ("ringback" in state) is not ending


async def test_winner_is_moved_into_the_callers_room(world):
    ctx = _ctx()
    leg = forward_identity(CALL_ID, 1)
    world.keys = {leg: 0}
    result, state = await _ring(ctx, world, _node(A), approved=(A,))
    assert result.outcome == "answered"
    (move,) = [c.args[0] for c in ctx.api.room.move_participant.call_args_list]
    assert (move.room, move.identity, move.destination_room) == (
        f"{ctx.room.name}-{leg}",
        leg,
        ctx.room.name,
    )
    assert leg in ctx.room.remote_participants
    # The moved leg is not hung up, and its ring room is no longer open.
    assert _removed(ctx) == []
    assert state["ring_rooms"] == {}


async def test_a_ring_room_leg_is_one_billed_leg_across_the_move(world):
    ctx = _ctx()
    leg1, leg2 = forward_identity(CALL_ID, 1), forward_identity(CALL_ID, 2)
    legs = LegTracker(False, lambda _i: False, lambda i: is_forward_leg(i, CALL_ID))
    state = {"legs": legs}

    def dial(req):
        identity = req.participant_identity
        participant = SimpleNamespace(
            identity=identity,
            kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
            attributes={"sip.callStatus": "active", "sip.callIDFull": identity},
        )
        room = fake_room(req.room_name)
        room.remote_participants[identity] = participant
        room.emit("participant_connected", participant)

    ctx.api.sip.create_sip_participant.side_effect = dial
    # Leg 1 picks up and never presses 1 (a voicemail box); leg 2 passes.
    world.keys = {leg2: 0.01}
    result, _ = await _ring(ctx, world, _node(A, B), approved=(A, B), state=state)
    assert result.identity == leg2
    records = {r.sip_call_id: r for r in legs.records()}
    # The carrier answered both: both are billed legs, the mailbox included.
    assert set(records) == {leg1, leg2}
    assert records[leg1].answered_at is not None
    assert records[leg2].answered_at is not None
    # The mailbox left with its ring room; the moved leg is still up, and
    # its record keeps the time it picked up.
    assert legs._legs[leg1]["left_at"] is not None
    assert legs._legs[leg2]["left_at"] is None
    assert legs._legs[leg2]["answered_at"] == records[leg2].answered_at


async def test_cancelled_ring_hangs_up_every_leg(world):
    ctx = _ctx()
    leg1, leg2 = forward_identity(CALL_ID, 1), forward_identity(CALL_ID, 2)
    world.keys = {leg1: 30, leg2: 30}
    task = asyncio.ensure_future(_ring(ctx, world, _node(A, B), approved=(A, B)))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(_removed(ctx)) == sorted([leg1, leg2])
    assert len(world.closed) == 2
    assert ctx.api.room.move_participant.await_count == 0
    assert sorted(world.recorded) == [(A, "no_answer"), (B, "no_answer")]


async def test_a_cancel_before_any_dial_frees_every_phone(world, monkeypatch):
    """Cancelled while the ringback starts: nothing rings, and every
    target may ring for another call at once."""
    started = asyncio.Event()

    async def slow_ringback(_self) -> None:
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(answer_check.LegAudio, "start_ringback", slow_ringback)
    ctx = _ctx()
    state: dict = {}
    task = asyncio.ensure_future(
        _ring(ctx, world, _node(A, B), approved=(A, B), state=state)
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.api.sip.create_sip_participant.await_count == 0
    assert sorted(world.closed, key=str) == sorted(
        [ROUTES[A].live_leg_id, ROUTES[B].live_leg_id], key=str
    )
    assert not forward_ring.forward_leg_open(state)
    assert state["ring_rooms"] == {}


# --- detect -------------------------------------------------------------------


def _detect(monkeypatch, verdict: str) -> None:
    async def fake(*_a, **_k):
        return verdict

    monkeypatch.setattr(answer_check, "detect", fake)


async def test_detect_voicemail_is_no_answer(world, monkeypatch):
    _detect(monkeypatch, "machine")
    ctx = _ctx()
    result, _ = await _ring(ctx, world, _node(A, check="detect"), approved=(A,))
    assert result.outcome == "no_answer"
    assert world.checked == []


async def test_detect_person_connects(world, monkeypatch):
    _detect(monkeypatch, "person")
    ctx = _ctx()
    result, _ = await _ring(ctx, world, _node(A, check="detect"), approved=(A,))
    assert result.outcome == "answered"


async def test_detect_no_verdict_connects_and_silence_check_runs(world, monkeypatch):
    _detect(monkeypatch, "no_verdict")
    heard = []

    async def speaks(room, identity, vad, seconds):
        heard.append((identity, seconds))
        return True

    monkeypatch.setattr(forward_ring, "contact_speaks", speaks)
    ctx = _ctx()
    result, _ = await _ring(
        ctx, world, _node(A, check="detect"), approved=(A,), vad=object()
    )
    assert result.outcome == "answered"
    assert heard == [(forward_identity(CALL_ID, 1), 15.0)]


async def test_detect_no_verdict_silent_is_no_answer(world, monkeypatch):
    _detect(monkeypatch, "no_verdict")

    async def silent(*_a):
        return False

    monkeypatch.setattr(forward_ring, "contact_speaks", silent)
    ctx = _ctx()
    result, _ = await _ring(
        ctx, world, _node(A, check="detect"), approved=(A,), vad=object()
    )
    assert result.outcome == "no_answer"


# --- recording notice -----------------------------------------------------------


@pytest.mark.parametrize("recording", [True, False])
async def test_target_hears_notice_before_join(world, monkeypatch, recording):
    """A person the detect check found hears that the call is recorded
    before the caller and they hear each other. press_1 says it inside its
    prompt instead."""
    _detect(monkeypatch, "person")
    order: list[str] = []

    async def notice(_audio, leg, language):
        order.append(f"notice:{leg}:{language}")

    monkeypatch.setattr(answer_check, "notice_to_leg", notice)
    ctx = _ctx()

    async def move(request):
        order.append(f"join:{request.identity}")
        await ctx._move(request)

    ctx.api.room.move_participant.side_effect = move
    result, _ = await _ring(
        ctx, world, _node(A, check="detect"), approved=(A,), recording=recording
    )
    assert result.outcome == "answered"
    leg = forward_identity(CALL_ID, 1)
    expected = [f"notice:{leg}:en", f"join:{leg}"] if recording else [f"join:{leg}"]
    assert order == expected


# --- the caller's number on forwarded legs ---------------------------------------


SHOWS = "contact-shows"


@pytest.fixture
def shows_caller():
    import dataclasses

    ROUTES[SHOWS] = dataclasses.replace(
        _route(SHOWS, "+15555550163"), from_e164=CALLER_E164, shows_caller=True
    )
    yield
    ROUTES.pop(SHOWS, None)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


async def test_show_caller_number_presents_caller(world, shows_caller):
    ctx = _ctx()
    world.keys = {forward_identity(CALL_ID, 1): 0}
    result, _ = await _ring(ctx, world, _node(SHOWS), approved=(SHOWS,))
    assert result.outcome == "answered"
    (call,) = ctx.api.sip.create_sip_participant.await_args_list
    assert call.args[0].sip_number == CALLER_E164


async def test_carrier_refusal_redials_with_hail_number_same_hold(world, shows_caller):
    dials = []

    async def dial(req):
        dials.append((req.sip_number, req.ringing_timeout.seconds))
        if len(dials) == 1:
            raise _sip_error(403)
        fake_room(req.room_name).remote_participants[req.participant_identity] = (
            SimpleNamespace(identity=req.participant_identity)
        )

    ctx = _ctx(dial=dial)
    approved = []
    approve = world.approve(SHOWS)

    async def counted(*a, **k):
        approved.append(1)
        return await approve(*a, **k)

    world.approve = lambda *_c: counted
    world.keys = {forward_identity(CALL_ID, 1): 0}
    result, state = await _ring(ctx, world, _node(SHOWS), approved=(SHOWS,))
    assert result.outcome == "answered"
    assert [d[0] for d in dials] == [CALLER_E164, "+15555550100"]
    # One approval, one dial hold, one leg: the redial is the same target.
    assert approved == [1]
    assert state["forward"]["dials"] == 1
    assert world.recorded == [(SHOWS, "answered")]


async def test_redial_rings_only_remaining_time(world, shows_caller, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(forward_ring, "time", clock)
    dials = []

    async def dial(req):
        dials.append(req.ringing_timeout.seconds)
        if len(dials) == 1:
            clock.now += 7  # the carrier refused after 7 s
            raise _sip_error(403)
        raise asyncio.TimeoutError

    ctx = _ctx(dial=dial)
    result, _ = await _ring(ctx, world, _node(SHOWS), approved=(SHOWS,))
    assert dials == [20, 13]
    assert result.outcome == "no_answer"


async def test_other_refusal_is_not_redialed(world, shows_caller):
    ctx = _ctx(dial=_sip_error(486))
    result, _ = await _ring(ctx, world, _node(SHOWS), approved=(SHOWS,))
    assert ctx.api.sip.create_sip_participant.await_count == 1
    assert result.outcome == "failed"


async def test_hail_number_leg_is_not_redialed(world):
    ctx = _ctx(dial=_sip_error(403))
    await _ring(ctx, world, _node(A), approved=(A,))
    assert ctx.api.sip.create_sip_participant.await_count == 1


async def test_declined_leg_is_not_redialed(world, shows_caller):
    """603 Decline: the person pressed decline. Dialing them again with the
    Hail number would ring a phone its owner just refused."""
    ctx = _ctx(dial=_sip_error(603))
    result, _ = await _ring(ctx, world, _node(SHOWS), approved=(SHOWS,))
    assert ctx.api.sip.create_sip_participant.await_count == 1
    assert result.outcome == "failed"


# --- a leg that joins after the ring ended ------------------------------------


async def test_late_leg_is_hung_up_with_its_ring_room(world):
    leg_a, leg_b = forward_identity(CALL_ID, 1), forward_identity(CALL_ID, 2)

    async def dial(req):
        if req.participant_identity == leg_b:
            await asyncio.Event().wait()  # still ringing when A takes it
        fake_room(req.room_name).remote_participants[req.participant_identity] = (
            SimpleNamespace(identity=req.participant_identity)
        )

    ctx = _ctx(dial=dial)
    world.keys = {leg_a: 0}
    result, state = await _ring(ctx, world, _node(A, B), approved=(A, B))
    assert result.identity == leg_a
    # B's room is still watched for a late pickup.
    assert list(state["ring_rooms"]) == [leg_b]
    assert _removed(ctx) == []
    # B's phone picks up after the ring ended: it joins its own room only.
    room_b = fake_room(f"{ctx.room.name}-{leg_b}")
    joined = SimpleNamespace(identity=leg_b)
    room_b.remote_participants[leg_b] = joined
    room_b.emit("participant_connected", joined)
    for _ in range(20):
        await asyncio.sleep(0)
    assert _removed(ctx) == [leg_b]
    assert leg_b not in ctx.room.remote_participants
    assert state["ring_rooms"] == {}


async def test_shutdown_closes_a_watched_ring_room(world):
    leg_a, leg_b = forward_identity(CALL_ID, 1), forward_identity(CALL_ID, 2)

    async def dial(req):
        if req.participant_identity == leg_b:
            await asyncio.Event().wait()
        fake_room(req.room_name).remote_participants[req.participant_identity] = (
            SimpleNamespace(identity=req.participant_identity)
        )

    ctx = _ctx(dial=dial)
    world.keys = {leg_a: 0}
    _, state = await _ring(ctx, world, _node(A, B), approved=(A, B))
    await close_ring_rooms(state)
    assert _removed(ctx) == [leg_b]
    assert state["ring_rooms"] == {}


async def test_a_call_that_ends_while_the_room_joins_dials_nobody(world, monkeypatch):
    state: dict = {}

    async def slow_connect(self, url, token):
        # The caller hangs up while the voicebot joins the ring room.
        state["ending"] = True

    monkeypatch.setattr(FakeRoom, "connect", slow_connect)
    ctx = _ctx()
    result, _ = await _ring(ctx, world, _node(A), approved=(A,), state=state)
    assert result.outcome == "no_answer"
    assert ctx.api.sip.create_sip_participant.await_count == 0


async def test_a_slow_hang_up_never_holds_up_the_winner(world):
    ctx = _ctx()
    leg1, leg2 = forward_identity(CALL_ID, 1), forward_identity(CALL_ID, 2)
    order: list[str] = []
    real_delete = ctx.api.room.delete_room.side_effect

    async def slow_delete(request):
        if request.room.endswith(leg1):
            await asyncio.sleep(0.2)
            order.append("hung up 1")
        await real_delete(request)

    async def move(request):
        order.append("moved 2")
        await ctx._move(request)

    ctx.api.room.delete_room.side_effect = slow_delete
    ctx.api.room.move_participant.side_effect = move
    # Leg 1 fails its check at once; leg 2 presses 1 a moment later.
    world.keys = {leg2: 0.02}
    result, _ = await _ring(ctx, world, _node(A, B), approved=(A, B))
    assert result.identity == leg2
    assert order == ["moved 2", "hung up 1"]


async def test_a_winner_who_hangs_up_while_moving_in_is_not_joined(world):
    ctx = _ctx()
    leg = forward_identity(CALL_ID, 1)
    world.keys = {leg: 0}

    async def move_then_hang_up(request):
        await ctx._move(request)
        ctx.room.remote_participants.pop(request.identity)

    ctx.api.room.move_participant.side_effect = move_then_hang_up
    result, state = await _ring(ctx, world, _node(A), approved=(A,))
    assert result.outcome == "failed"
    assert state["forward"]["bridged"] is None


async def test_each_leg_carries_its_own_allowed_time(world, monkeypatch):
    """Two targets of one ring can cost different amounts a minute: a process
    that takes the call over reads the limit from the leg that is connected."""
    monkeypatch.setitem(ROUTES, A, dataclasses.replace(ROUTES[A], max_seconds=250))
    monkeypatch.setitem(ROUTES, B, dataclasses.replace(ROUTES[B], max_seconds=None))
    ctx = _ctx()
    world.keys = {forward_identity(CALL_ID, 1): 0}
    await _ring(ctx, world, _node(A, B), approved=(A, B), handover_seconds=1800)
    allowed = {
        c.args[0]
        .sip_call_to: c.args[0]
        .participant_attributes[ALLOWED_SECONDS_ATTRIBUTE]
        for c in ctx.api.sip.create_sip_participant.await_args_list
    }
    assert allowed == {ROUTES[A].to_e164: "250", ROUTES[B].to_e164: "1800"}
