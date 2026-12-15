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
from livekit import rtc

from ._fakes import FakeJobContext, fake_room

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
    # A move that lands after all is taken out of the call again.
    (removed,) = ctx.api.room.remove_participant.await_args_list
    assert (removed.args[0].room, removed.args[0].identity) == (ctx.room.name, LEG)
    await ring.close()
    assert ctx.deleted_rooms == [ring.name]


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
    await ring.close(0.01)
    await asyncio.sleep(0.05)
    assert ctx.deleted_rooms == [ring.name]


async def test_shutdown_closes_open_and_watched_rooms():
    ctx = FakeJobContext()
    state: dict = {}
    ringing = RingRoom(ctx, CALL_ID, LEG, state=state)
    await ringing.connect()
    await ringing.close(70)  # watched; shutdown comes before its task runs
    other = f"fwd-{CALL_ID}-2"
    open_ring = RingRoom(ctx, CALL_ID, other, state=state)
    await open_ring.connect()
    await close_ring_rooms(state)
    assert sorted(ctx.deleted_rooms) == sorted([ringing.name, open_ring.name])
    assert not ring_room_open(state)
