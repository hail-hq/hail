"""A call flow ring leg's own room (hailhq.voicebot.ring_room)."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

from hailhq.voicebot import ring_room
from hailhq.voicebot.leg_tracker import LegTracker
from hailhq.voicebot.ring_room import (
    RingRoom,
    close_ring_rooms,
    ring_room_name,
    ring_room_open,
)
from livekit import api, rtc

from ._fakes import FakeJobContext, FakeRoom, fake_room

CALL_ID = uuid.uuid4()
LEG = f"fwd-{CALL_ID}-1"


def _sip(identity: str) -> SimpleNamespace:
    return SimpleNamespace(
        identity=identity,
        kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
        attributes={"sip.callStatus": "active", "sip.callIDFull": identity},
    )


async def _picked_up(ctx, legs=None, state=None) -> RingRoom:
    ring = RingRoom(ctx, CALL_ID, LEG, legs=legs, state=state)
    await ring.connect()
    ring.dialed = True
    leg = _sip(LEG)
    ring.room.remote_participants[LEG] = leg
    ring.room.emit("participant_connected", leg)
    return ring


async def test_a_leg_rings_in_a_room_named_after_the_call_and_leg():
    ctx = FakeJobContext()
    state: dict = {}
    ring = RingRoom(ctx, CALL_ID, LEG, state=state)
    await ring.connect()
    assert ring.name == ring_room_name(ctx.room.name, LEG)
    assert ring.room is fake_room(ring.name)
    assert ring.room is not ctx.room
    assert ring.room.connected
    assert ring_room_open(state)


async def test_a_moved_leg_is_in_the_callers_room_with_one_record():
    ctx = FakeJobContext()
    legs = LegTracker(False, lambda _i: False, lambda i: i == LEG)
    state: dict = {}
    ring = await _picked_up(ctx, legs, state)
    answered = legs._legs[LEG]["answered_at"]
    assert answered is not None
    assert await ring.move()
    assert LEG in ctx.room.remote_participants
    assert LEG not in ring.room.remote_participants
    # The caller's room reports the same leg: one record, still up.
    legs.seen(ctx.room.remote_participants[LEG])
    assert legs._legs[LEG]["left_at"] is None
    assert legs._legs[LEG]["answered_at"] == answered
    # Closing a moved leg's room leaves the leg alone.
    await ring.close()
    assert ctx.deleted_rooms == []
    assert not ring.room.connected
    assert not ring_room_open(state)


async def test_a_refused_move_keeps_the_leg_out_and_hangs_it_up():
    ctx = FakeJobContext()
    legs = LegTracker(False, lambda _i: False, lambda i: i == LEG)
    ctx.api.room.move_participant.side_effect = RuntimeError("refused")
    ring = await _picked_up(ctx, legs)
    assert not await ring.move()
    assert LEG not in ctx.room.remote_participants
    await ring.close()
    assert ctx.deleted_rooms == [ring.name]
    # Hung up: a billed leg that ended in its ring room.
    assert legs._legs[LEG]["left_at"] is not None


async def test_a_move_that_never_arrives_is_not_a_join(monkeypatch):
    monkeypatch.setattr(ring_room, "MOVE_SECONDS", 0.01)
    ctx = FakeJobContext()
    ctx.api.room.move_participant.side_effect = None  # accepted, never arrives
    ring = await _picked_up(ctx)
    assert not await ring.move()
    # Taken out of the call at once (nothing there yet) ...
    (removed,) = ctx.api.room.remove_participant.await_args_list
    assert (removed.args[0].room, removed.args[0].identity) == (ctx.room.name, LEG)
    await ring.close()
    assert ctx.deleted_rooms == [ring.name]
    # ... and again when the move lands after all.
    leg = _sip(LEG)
    ctx.room.remote_participants[LEG] = leg
    ctx.room.emit("participant_connected", leg)
    for _ in range(5):
        await asyncio.sleep(0)
    assert ctx.api.room.remove_participant.await_count == 2
    late = ctx.api.room.remove_participant.await_args_list[1].args[0]
    assert (late.room, late.identity) == (ctx.room.name, LEG)
    assert not ring_room._late_moves


async def test_a_move_whose_request_failed_is_still_watched():
    """A lost answer does not prove LiveKit did not move the leg."""
    ctx = FakeJobContext()
    ctx.api.room.move_participant.side_effect = TimeoutError()
    ring = await _picked_up(ctx)
    assert not await ring.move()
    leg = _sip(LEG)
    ctx.room.remote_participants[LEG] = leg
    ctx.room.emit("participant_connected", leg)
    for _ in range(5):
        await asyncio.sleep(0)
    late = ctx.api.room.remove_participant.await_args_list[-1].args[0]
    assert (late.room, late.identity) == (ctx.room.name, LEG)


async def test_a_landed_move_that_cannot_be_dropped_ends_the_call():
    """A leg the ring reported failed never stays in the call."""
    ctx = FakeJobContext()
    state: dict = {}
    ctx.api.room.move_participant.side_effect = RuntimeError("refused")
    ctx.api.room.remove_participant.side_effect = RuntimeError("down")
    ring = await _picked_up(ctx, state=state)
    assert not await ring.move()
    leg = _sip(LEG)
    ctx.room.remote_participants[LEG] = leg
    ctx.room.emit("participant_connected", leg)
    for _ in range(10):
        await asyncio.sleep(0)
    # One try at the refusal, then two once it landed.
    assert ctx.api.room.remove_participant.await_count == 3
    assert ctx.shutdown_calls == ["ring_leg_stuck"]
    assert state.get("room_delete_task") is not None
    await state["room_delete_task"]
    await ring.close()


async def test_a_close_cancelled_mid_delete_still_ends_the_room():
    ctx = FakeJobContext()
    state: dict = {}
    ring = await _picked_up(ctx, state=state)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_delete(_request) -> None:
        started.set()
        await release.wait()

    ctx.api.room.delete_room.side_effect = slow_delete
    closing = asyncio.ensure_future(ring.close())
    await started.wait()
    closing.cancel()
    await asyncio.gather(closing, return_exceptions=True)
    # Still listed, and the shutdown waits for that same delete.
    assert ring_room_open(state)
    shutdown = asyncio.ensure_future(close_ring_rooms(state))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not shutdown.done()
    release.set()
    await shutdown
    assert ctx.api.room.delete_room.await_count == 1
    assert not ring_room_open(state)


async def test_a_leg_hung_up_with_its_room_is_marked_left():
    """The room's own leave event is not needed: the voicebot leaves the
    room right after deleting it."""
    ctx = FakeJobContext()
    legs = LegTracker(False, lambda _i: False, lambda i: i == LEG)
    ring = await _picked_up(ctx, legs)

    async def silent_delete(_request) -> None:
        return None  # no participant_disconnected reaches the voicebot

    ctx.api.room.delete_room.side_effect = silent_delete
    await ring.close()
    assert legs._legs[LEG]["left_at"] is not None


async def test_shutdown_ends_a_room_whose_close_was_cut_short():
    ctx = FakeJobContext()
    state: dict = {}
    ring = await _picked_up(ctx, state=state)
    ring._closed = True  # a close cancelled before it reached its end
    await close_ring_rooms(state)
    assert ctx.deleted_rooms == [ring.name]
    assert not ring_room_open(state)


async def test_closing_hangs_up_a_leg_that_picked_up():
    ctx = FakeJobContext()
    ring = await _picked_up(ctx)
    await ring.close(70)
    assert ctx.deleted_rooms == [ring.name]
    assert not ring.room.connected
    await ring.close()  # safe to repeat
    assert ctx.deleted_rooms == [ring.name]


async def test_a_late_pickup_is_hung_up_in_its_own_room():
    ctx = FakeJobContext()
    state: dict = {}
    ring = RingRoom(ctx, CALL_ID, LEG, state=state)
    await ring.connect()
    ring.dialed = True
    await ring.close(70)  # still ringing: watched
    assert ctx.deleted_rooms == []
    assert ring_room_open(state)
    leg = _sip(LEG)
    ring.room.remote_participants[LEG] = leg
    ring.room.emit("participant_connected", leg)
    for _ in range(20):
        await asyncio.sleep(0)
    assert ctx.deleted_rooms == [ring.name]
    assert LEG not in ctx.room.remote_participants
    assert not ring_room_open(state)


async def test_a_watch_ends_with_its_time():
    ctx = FakeJobContext()
    ring = RingRoom(ctx, CALL_ID, LEG)
    await ring.connect()
    ring.dialed = True
    await ring.close(0.01)
    await asyncio.sleep(0.05)
    assert ctx.deleted_rooms == [ring.name]


async def test_shutdown_closes_open_and_watched_rooms():
    ctx = FakeJobContext()
    state: dict = {}
    ringing = RingRoom(ctx, CALL_ID, LEG, state=state)
    await ringing.connect()
    ringing.dialed = True
    await ringing.close(70)  # watched; shutdown comes before its task runs
    other = f"fwd-{CALL_ID}-2"
    open_ring = RingRoom(ctx, CALL_ID, other, state=state)
    await open_ring.connect()
    await close_ring_rooms(state)
    assert sorted(ctx.deleted_rooms) == sorted([ringing.name, open_ring.name])
    assert not ring_room_open(state)


async def test_a_room_never_joined_is_closed_without_a_delete_or_watch():
    """A refused join dialed nobody: no room delete (its name is not known
    yet) and no watch for a leg that never rings."""
    ctx = FakeJobContext()
    state: dict = {}
    ring = RingRoom(ctx, CALL_ID, LEG, state=state)
    await ring.close(70)
    assert ctx.deleted_rooms == []
    assert ring._late is None
    assert not ring_room_open(state)


async def test_a_close_during_the_move_still_hangs_up_a_leg_that_stayed():
    ctx = FakeJobContext()
    gate = asyncio.Event()

    async def slow_move(_req):
        await gate.wait()
        raise RuntimeError("refused")

    ctx.api.room.move_participant.side_effect = slow_move
    ring = await _picked_up(ctx)
    move = asyncio.ensure_future(ring.move())
    for _ in range(5):
        await asyncio.sleep(0)
    await ring.close()  # the call's shutdown, while the move is in flight
    gate.set()
    assert not await move
    assert ctx.deleted_rooms == [ring.name]


async def test_a_redial_watches_for_the_new_leg():
    ctx = FakeJobContext()
    ring = await _picked_up(ctx)  # the refused first leg was seen
    ring.room.remote_participants.pop(LEG)
    await ring.redial()
    await ring.close(70)  # the new leg may still pick up: watched
    assert ctx.deleted_rooms == []
    assert ring._late is not None
    ring._late.cancel()


async def test_a_ring_room_never_dialed_is_not_watched():
    ctx = FakeJobContext()
    ring = RingRoom(ctx, CALL_ID, LEG)
    await ring.connect()
    assert await ring.close(70)
    assert ring._late is None


async def test_a_move_that_arrives_just_after_the_wait_joins(monkeypatch):
    monkeypatch.setattr(ring_room, "MOVE_SECONDS", 0.01)
    ctx = FakeJobContext()
    ring = await _picked_up(ctx)

    async def slow(request):
        # Accepted; the leg shows up during the wait, its join event late.
        def land() -> None:
            leg = ring.room.remote_participants.pop(LEG)
            ctx.room.remote_participants[LEG] = leg

        asyncio.get_running_loop().call_later(0.005, land)

    ctx.api.room.move_participant.side_effect = slow
    assert await ring.move()
    ctx.api.room.remove_participant.assert_not_awaited()


async def test_close_reports_an_unconfirmed_hang_up(monkeypatch):
    async def refused(*_a, **_k):
        return False

    monkeypatch.setattr(ring_room, "drop_room", refused)
    ctx = FakeJobContext()
    ring = await _picked_up(ctx)
    assert not await ring.close()


async def test_a_failed_room_delete_is_tried_again_at_shutdown(monkeypatch):
    tries: list[str] = []

    async def flaky(ring, _call_id, *_a):
        tries.append(ring.name)
        return len(tries) > 1

    monkeypatch.setattr(ring_room, "drop_room", flaky)
    ctx = FakeJobContext()
    state: dict = {}
    ring = await _picked_up(ctx, state=state)
    assert not await ring.close()
    # Still listed: the call's shutdown tries again.
    assert ring_room_open(state)
    await close_ring_rooms(state)
    assert len(tries) == 2
    assert not ring_room_open(state)


async def test_a_late_move_keeps_one_billed_leg(monkeypatch):
    monkeypatch.setattr(ring_room, "MOVE_SECONDS", 0.01)
    monkeypatch.setattr(ring_room, "LATE_MOVE_SECONDS", 0.05)
    ctx = FakeJobContext()
    legs = LegTracker(False, lambda _i: False, lambda i: i == LEG)
    ring = await _picked_up(ctx, legs)
    answered = legs._legs[LEG]["answered_at"]
    ctx.api.room.move_participant.side_effect = None  # accepted, slow
    assert not await ring.move()
    # The leg leaves its ring room on the way: not a hang-up.
    ring.room.emit("participant_disconnected", ring.room.remote_participants[LEG])
    assert legs._legs[LEG]["left_at"] is None
    assert legs._legs[LEG]["answered_at"] == answered
    # It never lands: it ended with the ring room.
    await asyncio.sleep(0.1)
    assert legs._legs[LEG]["left_at"] is not None


async def test_a_room_closed_while_it_joins_is_left_at_once(monkeypatch):
    ctx = FakeJobContext()
    ring = RingRoom(ctx, CALL_ID, LEG)
    real = FakeRoom.connect

    async def connect_then_close(self, url, token):
        await real(self, url, token)
        await ring.close()  # the call ends during the join

    monkeypatch.setattr(FakeRoom, "connect", connect_then_close)
    await ring.connect()
    assert not ring.room.connected
    assert ring.closed


async def test_a_leg_left_behind_by_a_move_ends_with_its_room(monkeypatch):
    """A move LiveKit accepted that never arrived: the leg still in its ring
    room ends when the room is deleted, not when the late-move watch ends."""
    monkeypatch.setattr(ring_room, "MOVE_SECONDS", 0.01)
    ctx = FakeJobContext()
    legs = LegTracker(False, lambda _i: False, lambda i: i == LEG)
    ctx.api.room.move_participant.side_effect = None  # accepted, never arrives
    ring = await _picked_up(ctx, legs)
    assert not await ring.move()
    assert legs._legs[LEG]["left_at"] is None
    await ring.close()
    assert legs._legs[LEG]["left_at"] is not None


async def test_a_move_that_never_lands_ends_when_the_leg_left(monkeypatch):
    monkeypatch.setattr(ring_room, "MOVE_SECONDS", 0.01)
    monkeypatch.setattr(ring_room, "LATE_MOVE_SECONDS", 0.2)
    ctx = FakeJobContext()
    legs = LegTracker(False, lambda _i: False, lambda i: i == LEG)
    ring = await _picked_up(ctx, legs)
    ctx.api.room.move_participant.side_effect = None  # accepted, never lands
    assert not await ring.move()
    ring.room.emit("participant_disconnected", ring.room.remote_participants[LEG])
    left = ring._left_at
    await asyncio.sleep(0.3)
    # The record ends when the leg left, not when the watch gave up.
    assert legs._legs[LEG]["left_at"] == left


async def test_a_leg_left_on_the_line_by_a_failed_delete_ends_the_call_once(
    monkeypatch,
):
    async def refused(*_a, **_k):
        return False

    monkeypatch.setattr(ring_room, "drop_room", refused)
    ctx = FakeJobContext()
    state: dict = {}
    ring = await _picked_up(ctx, state=state)
    assert not await ring.close()
    assert ctx.shutdown_calls == ["ring_leg_stuck"]
    # Still joined: the retry's fallback hangs up the phone leg it sees.
    assert ring.room.connected
    await state["room_delete_task"]
    # The shutdown's retry fails again: the call is not ended twice.
    await close_ring_rooms(state)
    assert ctx.shutdown_calls == ["ring_leg_stuck"]


async def test_a_late_leg_already_gone_does_not_end_the_call():
    ctx = FakeJobContext()
    state: dict = {}
    ctx.api.room.move_participant.side_effect = RuntimeError("refused")
    ctx.api.room.remove_participant.side_effect = api.ServerError(
        api.ServerErrorCode.NOT_FOUND, "participant not found", status=404
    )
    ring = await _picked_up(ctx, state=state)
    assert not await ring.move()
    leg = _sip(LEG)
    ctx.room.remote_participants[LEG] = leg
    ctx.room.emit("participant_connected", leg)
    for _ in range(10):
        await asyncio.sleep(0)
    assert ctx.api.room.remove_participant.await_count == 2
    assert ctx.shutdown_calls == []


async def test_a_watch_stopped_at_shutdown_ends_the_leg_when_it_left(monkeypatch):
    monkeypatch.setattr(ring_room, "MOVE_SECONDS", 0.01)
    ctx = FakeJobContext()
    legs = LegTracker(False, lambda _i: False, lambda i: i == LEG)
    state: dict = {}
    ring = await _picked_up(ctx, legs, state)
    ctx.api.room.move_participant.side_effect = None  # accepted, never lands
    assert not await ring.move()
    leg = ring.room.remote_participants.pop(LEG)
    ring.room.emit("participant_disconnected", leg)
    left = ring._left_at
    await close_ring_rooms(state)
    assert legs._legs[LEG]["left_at"] == left
    assert not state["ring_move_watches"]


async def test_a_cancel_during_the_take_out_still_watches_for_the_move():
    ctx = FakeJobContext()
    ctx.api.room.move_participant.side_effect = RuntimeError("refused")
    removing = asyncio.Event()

    async def slow_remove(_request) -> None:
        removing.set()
        await asyncio.Event().wait()

    ctx.api.room.remove_participant.side_effect = slow_remove
    ring = await _picked_up(ctx)
    moving = asyncio.ensure_future(ring.move())
    await removing.wait()
    moving.cancel()
    await asyncio.gather(moving, return_exceptions=True)
    assert ring._watching_move
    assert ring_room._late_moves
    for watch in list(ring_room._late_moves):
        watch.cancel()
    await asyncio.gather(*ring_room._late_moves, return_exceptions=True)


async def test_a_watch_started_during_shutdown_is_stopped(monkeypatch):
    ctx = FakeJobContext()
    state: dict = {}
    ring = await _picked_up(ctx, state=state)
    real_end = RingRoom._end

    async def end_then_watch(self):
        # A move cut short while the rooms close starts its watch late.
        self._watch_late_move()
        return await real_end(self)

    monkeypatch.setattr(RingRoom, "_end", end_then_watch)
    await close_ring_rooms(state)
    assert not state["ring_move_watches"]
    assert not ring._watching_move


async def test_the_prompt_plays_only_once_the_phone_receives_it(monkeypatch):
    order: list[str] = []
    subscribed = asyncio.Event()

    class Source:
        def __init__(self, *_a) -> None:
            pass

        async def capture_frame(self, _frame) -> None:
            order.append("frame")

        async def wait_for_playout(self) -> None:
            pass

        async def aclose(self) -> None:
            pass

    class Publication:
        sid = "TR_prompt"

        async def wait_for_subscription(self) -> None:
            await subscribed.wait()
            order.append("subscribed")

    async def publish_track(_track, _options):
        return Publication()

    class Voice:
        async def frames(self, _text, _language):
            return [SimpleNamespace(sample_rate=24000)]

    monkeypatch.setattr(ring_room.rtc, "AudioSource", Source)
    monkeypatch.setattr(
        ring_room.rtc.LocalAudioTrack, "create_audio_track", lambda *_a: object()
    )
    ctx = FakeJobContext()
    ring = RingRoom(ctx, CALL_ID, LEG, voice=Voice())
    await ring.connect()
    ring.room.local_participant.publish_track = publish_track
    say = asyncio.ensure_future(ring.say_to_leg(LEG, "Call from", "en", 5))
    await asyncio.sleep(0.02)
    assert order == []  # nothing played into a track nobody receives
    subscribed.set()
    await say
    assert order == ["subscribed", "frame"]
