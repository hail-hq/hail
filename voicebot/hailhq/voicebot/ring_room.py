"""A call flow ring leg's own LiveKit room.

A ring step (a forward ring or an agent's handover ring with an answer
check) dials each target into a room of its own, and the voicebot joins that
room too. The person who picks up hears the recording notice and the prompt
there, and presses 1 there. Until then the leg never shares a room with the
caller or with another target, so nobody hears anybody. A leg that passes
the check is moved into the caller's room (LiveKit ``MoveParticipant``);
every other leg is hung up with its room.

The ring room feeds the call's :class:`~hailhq.voicebot.leg_tracker.LegTracker`,
so a leg that picks up and never passes is still a billed carrier leg. The
moved leg keeps its one record: its exit from the ring room is not a hang-up.

Duck-types the job context for :func:`hailhq.voicebot.sip_legs.remove_leg`
and :func:`hailhq.voicebot.sip_legs.drop_room` (``room`` and ``api``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from hailhq.core.config import settings
from hailhq.voicebot.sip_legs import drop_room, remove_leg, start_room_teardown
from livekit import api, rtc

logger = logging.getLogger("hailhq.voicebot")

# How long the moved leg may take to show up in the caller's room.
MOVE_SECONDS = 5.0
# How long a move LiveKit accepted but that did not arrive in time is still
# watched for: if it lands after all, it is taken out of the call.
LATE_MOVE_SECONDS = 30.0
# How long LiveKit keeps a ring room after its last participant left, and
# one nobody joined.
RING_ROOM_DEPARTURE_SECONDS = 5
RING_ROOM_EMPTY_SECONDS = 120


def ring_room_name(caller_room: str, identity: str) -> str:
    """The ring room of one leg: the leg identity is unique per dial."""
    return f"{caller_room}-{identity}"


def _new_room(name: str) -> rtc.Room:
    """The voicebot's connection to the ring room ``name``. LiveKit names it
    at connect; the tests' fake rooms are found by ``name``."""
    return rtc.Room()


def _token(room_name: str, identity: str) -> str:
    return (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity(identity)
        .with_kind("agent")
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True,
            )
        )
        .with_room_config(
            api.RoomConfiguration(
                empty_timeout=RING_ROOM_EMPTY_SECONDS,
                departure_timeout=RING_ROOM_DEPARTURE_SECONDS,
            )
        )
        .to_jwt()
    )


def ring_rooms(state: dict[str, Any]) -> dict[str, RingRoom]:
    """Every ring room of the call still open, by leg identity."""
    return state.setdefault("ring_rooms", {})


class RingRoom:
    """One ring leg's room, with the voicebot in it.

    ``voice`` gives the prompt audio (:class:`~hailhq.voicebot.answer_check.LegAudio`).
    ``legs`` is the call's leg tracker. ``state`` (the call's bridge state)
    lists the room until it is closed, so the call's shutdown can close it.
    """

    def __init__(
        self,
        ctx: Any,
        call_id: UUID,
        identity: str,
        *,
        voice: Any = None,
        legs: Any = None,
        state: dict[str, Any] | None = None,
    ) -> None:
        self._ctx = ctx
        self.api = ctx.api
        self.caller_room = ctx.room
        self.call_id = call_id
        self.identity = identity
        self.name = ring_room_name(ctx.room.name, identity)
        self.room = _new_room(self.name)
        self.voice = voice
        self._legs = legs
        self._state = state
        # Joined by the voicebot: before that, ``room.name`` is empty and no
        # leg was dialed into it.
        self._connected = False
        # A move is in flight: the leg leaving this room is not a hang-up.
        self._moving = False
        # LiveKit accepted the move: the leg may still be on its way.
        self._move_sent = False
        self._moved = False
        self._closed = False
        # The hang-up with the room, run once at a time (see _end).
        self._ending: asyncio.Task[bool] | None = None
        # The dial into this room started (set by the ring).
        self.dialed = False
        # The leg was in the room once: gone now, it never comes back.
        self._seen_leg = False
        # The leg's participant, to tell the leg tracker it was hung up.
        self._leg: Any = None
        # When the leg left this room while a move was on its way.
        self._left_at: datetime | None = None
        self._source: rtc.AudioSource | None = None
        self._track_sid: str | None = None
        self._late: asyncio.Task | None = None
        # A refused move is watched for (_watch_late_move): the leg leaving
        # this room may be that move landing late, not a hang-up.
        self._watching_move = False
        if state is not None:
            ring_rooms(state)[identity] = self

    # -- the room -----------------------------------------------------------

    async def connect(self) -> None:
        """Join the ring room before the dial. Raises when LiveKit refuses:
        the leg is then not dialed."""
        self.room.on("participant_connected", self._seen)
        self.room.on("participant_attributes_changed", self._attrs)
        self.room.on("participant_disconnected", self._left)
        local = self.caller_room.local_participant.identity
        await self.room.connect(settings.livekit_url, _token(self.name, local))
        if self._closed:
            # Closed while it joined (the call ended): leave at once.
            with contextlib.suppress(Exception):
                await self.room.disconnect()
            return
        self._connected = True

    def _seen(self, participant: Any) -> None:
        if participant.identity == self.identity:
            self._seen_leg = True
            self._leg = participant
        if self._legs is not None:
            self._legs.seen(participant)

    def _attrs(self, _changed: Any, participant: Any) -> None:
        self._seen(participant)

    def _left(self, participant: Any) -> None:
        if (
            self._moving or self._move_sent or self._moved or self._watching_move
        ) and participant.identity == self.identity:
            # Moved, or on its way, into the caller's room: still the same
            # leg. A move that never lands ends it at this time
            # (_watch_late_move).
            self._left_at = datetime.now(timezone.utc)
            return
        if self._legs is not None:
            self._legs.left(participant)

    async def redial(self) -> None:
        """Before a new dial under the same identity: hang up the refused
        leg. The new leg has not joined yet, so a late pickup is watched."""
        await remove_leg(self, self.identity, self.call_id)
        self._seen_leg = False

    @property
    def closed(self) -> bool:
        """Closed (also by the call's shutdown): never dial into it."""
        return self._closed

    @property
    def moved(self) -> bool:
        """Moved into the caller's room: hung up there, not with this room."""
        return self._moved

    def joined(self) -> bool:
        """The leg picked up and is in this room."""
        return self.identity in self.room.remote_participants

    # -- the prompt -----------------------------------------------------------

    async def say_to_leg(
        self, leg: str, text: str, language: str | None, seconds: float
    ) -> None:
        """Say ``text`` in this room (only the leg hears it), at most
        ``seconds``. A voice error is logged and nothing is said."""
        if self.voice is None:
            return
        try:
            async with asyncio.timeout(max(0.0, seconds)):
                frames = await self.voice.frames(text, language)
                if not frames:
                    return
                if self._source is None:
                    source = rtc.AudioSource(frames[0].sample_rate, 1)
                    track = rtc.LocalAudioTrack.create_audio_track("prompt", source)
                    options = rtc.TrackPublishOptions(
                        source=rtc.TrackSource.SOURCE_MICROPHONE
                    )
                    try:
                        publication = await self.room.local_participant.publish_track(
                            track, options
                        )
                    except BaseException:
                        # Not kept: the next prompt publishes again instead of
                        # playing into a track nobody hears.
                        with contextlib.suppress(Exception):
                            await source.aclose()
                        raise
                    self._source = source
                    self._track_sid = publication.sid
                    # Played only once the phone receives the track: frames
                    # sent before would be lost, and the person would hear
                    # the prompt from its middle.
                    await publication.wait_for_subscription()
                for frame in frames:
                    await self._source.capture_frame(frame)
                await self._source.wait_for_playout()
        except TimeoutError:
            logger.info("call_id=%s prompt cut at the key window", self.call_id)
        except Exception as exc:
            logger.warning(
                "call_id=%s prompt not played (%s)", self.call_id, type(exc).__name__
            )

    async def drop_prompt(self) -> None:
        sid, self._track_sid = self._track_sid, None
        if sid is not None:
            with contextlib.suppress(Exception):
                await self.room.local_participant.unpublish_track(sid)
        source, self._source = self._source, None
        if source is not None:
            with contextlib.suppress(Exception):
                await source.aclose()

    # -- the end ----------------------------------------------------------------

    async def move(self) -> bool:
        """Move the leg into the caller's room. True once it is there; False
        when LiveKit refused or it did not arrive (the caller then never
        hears an unchecked line: the leg stays here and is hung up)."""
        await self.drop_prompt()
        arrived = asyncio.Event()

        def _on_join(participant: Any) -> None:
            if participant.identity == self.identity:
                arrived.set()

        self.caller_room.on("participant_connected", _on_join)
        self._moving = True
        try:
            await self.api.room.move_participant(
                api.MoveParticipantRequest(
                    room=self.name,
                    identity=self.identity,
                    destination_room=self.caller_room.name,
                )
            )
            self._move_sent = True
            if self.identity not in self.caller_room.remote_participants:
                await asyncio.wait_for(arrived.wait(), MOVE_SECONDS)
            # Set only once it arrived: a close meanwhile still hangs up a
            # leg that stayed here.
            self._moved = True
            return True
        except Exception as exc:
            logger.warning(
                "call_id=%s leg not moved to the call (%s)",
                self.call_id,
                type(exc).__name__,
            )
            if self.identity in self.caller_room.remote_participants:
                # Arrived after all (just after the wait, or despite an error
                # answer): the leg passed, so it joins.
                self._moved = True
                return True
            # It may still arrive, also when the move request itself failed
            # (an error or a lost answer does not prove LiveKit did not
            # move it): the ring reports a failure, so the leg must not stay
            # in the call, also when it lands later. Watched also when a
            # cancel cuts the take-out short.
            try:
                await self._take_out_of_call()
            finally:
                self._watch_late_move()
            return False
        except asyncio.CancelledError:
            if not self._moved:
                # Cut short (the ring or the call ended): the move may still
                # land, so it is watched for like a refused one.
                self._watch_late_move()
            raise
        finally:
            self._moving = False
            self.caller_room.off("participant_connected", _on_join)

    async def _take_out_of_call(self) -> bool:
        """One try to hang up the leg in the caller's room. False when
        LiveKit did not confirm it."""
        try:
            await self.api.room.remove_participant(
                api.RoomParticipantIdentity(
                    room=self.caller_room.name, identity=self.identity
                )
            )
        except api.ServerError as exc:
            # Not in the caller's room: nothing to hang up there.
            return exc.code == api.ServerErrorCode.NOT_FOUND
        except Exception:
            return False
        return True

    def _out_of_call(self) -> bool:
        """The leg is not in the caller's room (as far as room events say)."""
        return self.identity not in self.caller_room.remote_participants

    def _end_call(self) -> None:
        """A leg that never passed is in the caller's room and could not be
        hung up: end the whole call, so it never stays on it."""
        if self._state is None or self._state.get("ending"):
            return
        # Published before the shutdown: the shutdown joins this teardown and
        # retries it when the hang-up is unconfirmed.
        start_room_teardown(self._ctx, self._state, self.call_id)
        self._ctx.shutdown(reason="ring_leg_stuck")

    def _report_left(self) -> None:
        """Tell the leg tracker the leg left at the time it left this room."""
        if self._leg is not None and self._legs is not None:
            self._legs.left(self._leg, at=self._left_at)

    def _watch_late_move(self) -> None:
        """Take the leg out of the caller's room if the refused move lands
        there within ``LATE_MOVE_SECONDS``."""

        landed = asyncio.Event()

        async def _watch() -> None:
            def _on_join(participant: Any) -> None:
                if participant.identity == self.identity:
                    landed.set()

            self.caller_room.on("participant_connected", _on_join)
            try:
                if self.identity not in self.caller_room.remote_participants:
                    await asyncio.wait_for(landed.wait(), LATE_MOVE_SECONDS)
                logger.warning(
                    "call_id=%s a refused move landed in the call; dropping it",
                    self.call_id,
                )
                # Two tries, as for any second leg; then the call ends. A leg
                # already gone (it hung up, or a lost answer hid a removal)
                # counts as taken out.
                if not (
                    await self._take_out_of_call()
                    or self._out_of_call()
                    or await self._take_out_of_call()
                    or self._out_of_call()
                ):
                    logger.error(
                        "call_id=%s refused move not dropped; ending the call",
                        self.call_id,
                    )
                    self._end_call()
            except TimeoutError:
                # Never landed: it ended when it left the ring room.
                self._report_left()
            finally:
                self.caller_room.off("participant_connected", _on_join)

        def _done(task: asyncio.Task) -> None:
            self._watching_move = False
            # Stopped by the call's end, also before it started: a leg that
            # never landed ended when it left the ring room.
            if task.cancelled() and not landed.is_set() and self._out_of_call():
                self._report_left()

        self._watching_move = True
        task = asyncio.ensure_future(_watch())
        task.add_done_callback(_done)
        _late_moves.add(task)
        task.add_done_callback(_late_moves.discard)
        if self._state is not None:
            # The call's shutdown stops it (close_ring_rooms), so the leg's
            # leave time is noted before the call's legs are recorded.
            watches = self._state.setdefault("ring_move_watches", set())
            watches.add(task)
            task.add_done_callback(watches.discard)

    async def close(self, late_seconds: float = 0) -> bool:
        """Hang up the leg with its room, and leave it. A leg that never
        joined and may still pick up (its dial was cancelled while ringing)
        is watched for up to ``late_seconds`` and hung up when it joins. A
        moved leg is not touched. Safe to repeat. False when LiveKit did not
        confirm the hang-up (the room stays listed and the call's end tries
        again)."""
        if self._closed:
            return True
        self._closed = True
        await self.drop_prompt()
        if (
            not self._connected
            or not self.dialed
            or self._moved
            or self._seen_leg
            or self.joined()
            or late_seconds <= 0
        ):
            return await self._end()
        # In the background: the call's shutdown ends it (close_ring_rooms).
        self._late = asyncio.ensure_future(self._end_when_it_joins(late_seconds))
        return True

    async def _end_when_it_joins(self, seconds: float) -> None:
        joined = asyncio.Event()

        def _on_join(participant: Any) -> None:
            if participant.identity == self.identity:
                joined.set()

        self.room.on("participant_connected", _on_join)
        try:
            if not self.joined():
                await asyncio.wait_for(joined.wait(), seconds)
            logger.info("call_id=%s dropping a leg that rang on", self.call_id)
        except TimeoutError:
            pass
        finally:
            self.room.off("participant_connected", _on_join)
            await self._end()

    async def _end(self) -> bool:
        """Hang up the leg with its room. Its own task, shielded: a cancel
        of the caller (the ring's or the call's end) never cuts a room
        delete in the middle and drops the room from the list, and a second
        caller waits for the same delete. One that failed runs again."""
        task = self._ending
        if task is None or (
            task.done()
            and (task.cancelled() or task.exception() is not None or not task.result())
        ):
            task = self._ending = asyncio.ensure_future(self._end_once())
        return await asyncio.shield(task)

    async def _end_once(self) -> bool:
        done = True
        try:
            # Deleting the room hangs up the leg in it. A room never joined
            # was never dialed: nothing to hang up.
            if not self._connected or self._moved:
                return True
            # Read before the delete: a leg still here after a move that
            # never arrived ends with this room, not when the late-move
            # watch gives up.
            stayed = self.joined()
            if not await drop_room(self, self.call_id):
                # Kept listed: the call's shutdown (close_ring_rooms) tries
                # again, since a leg without a time limit never ends alone.
                done = False
                logger.error(
                    "call_id=%s ring room not closed; the call's end tries again",
                    self.call_id,
                )
                if stayed:
                    # A leg still on the line: end the call now, so that
                    # retry runs at once and the leg is not billed on.
                    self._end_call()
                return False
            if (
                self._leg is not None
                and self._legs is not None
                and (stayed or self._left_at is None)
            ):
                # Hung up with its room. The room's own leave event can be
                # lost once the voicebot leaves the room, so tell the leg
                # tracker here (a leg that left already keeps its time). A
                # leg that left during a move, also one whose move request
                # failed, may still land in the caller's room: the late-move
                # watch reports it, so it is never counted as 2 legs.
                self._legs.left(self._leg)
            return True
        finally:
            if done:
                # Kept joined after a failed delete: the retry's fallback
                # hangs up the phone legs it sees in this room.
                with contextlib.suppress(Exception):
                    await self.room.disconnect()
            if done and self._state is not None:
                rooms = ring_rooms(self._state)
                if rooms.get(self.identity) is self:
                    del rooms[self.identity]


# Watches for refused moves that may still land (strong references).
_late_moves: set[asyncio.Task] = set()


def ring_room_open(state: dict[str, Any]) -> bool:
    """A ring leg may still ring, be checked or be watched for."""
    return bool(state.get("ring_rooms"))


async def close_ring_rooms(state: dict[str, Any]) -> None:
    """At the call's end: hang up every ring leg still open (the caller's
    room going away does not end them)."""

    async def _close(room: RingRoom) -> None:
        if not room._closed:
            await room.close()
            return
        if room._late is not None and not room._late.done():
            room._late.cancel()
            await asyncio.gather(room._late, return_exceptions=True)
        # Still listed: its end never ran (a watch cancelled before it
        # started, or a close cut short before it reached its end).
        await room._end()

    # Refused moves still watched for: the caller's room goes away now, and
    # each leg's leave time is noted before the call's legs are recorded.
    watches = list(state.get("ring_move_watches", ()))
    for watch in watches:
        watch.cancel()
    # All at once: one slow room delete never keeps the others ringing.
    await asyncio.gather(
        *(_close(room) for room in list(ring_rooms(state).values())),
        *watches,
        return_exceptions=True,
    )
    # A move cut short during those closes starts its watch now: stop it too.
    late = [watch for watch in state.get("ring_move_watches", ()) if not watch.done()]
    for watch in late:
        watch.cancel()
    await asyncio.gather(*late, return_exceptions=True)


__all__ = [
    "LATE_MOVE_SECONDS",
    "MOVE_SECONDS",
    "RingRoom",
    "close_ring_rooms",
    "ring_room_name",
    "ring_room_open",
    "ring_rooms",
]
