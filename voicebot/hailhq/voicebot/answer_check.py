"""The answer check of a call flow ring: is a person on the leg that
picked up, not a voicemail box?

A ring step dials its targets into the caller's room. Until a target passes
the check, the 2 lines are held apart with LiveKit track subscriptions
(docs/operations/call-flows.md, "Holding two lines apart"): the target
hears only its own prompt, the caller hears only ringback, and two targets
never hear each other. ``join`` connects the one that passed.

* ``press_1``: the target hears "Call from <caller>. Press 1 to take it."
  (twice at most) and must press 1 within ``ANSWER_KEY_SECONDS`` of the end
  of the first prompt.
* ``detect``: the outbound greeting classifier listens to the target's
  greeting. Refused by the API until it is measured
  (``hailhq.core.call_flows.DETECT_ENABLED``).
"""

from __future__ import annotations

import array
import asyncio
import contextlib
import logging
import math
import time
import weakref
from collections.abc import AsyncIterator, Callable, Collection
from typing import Any, Literal
from uuid import UUID

from hailhq.core.call_flows import ANSWER_KEY_SECONDS, ANSWER_PROMPT_SECONDS
from hailhq.voicebot.amd import (
    GREETING_CLASSIFICATION_PROMPT,
    MACHINE_HANGUP_CATEGORIES,
    MACHINE_IVR_CATEGORY,
    build_leg_classifier,
)
from hailhq.voicebot.pickup import PickupAudio, transcribe_and_classify
from hailhq.voicebot.pipeline import build_tts
from hailhq.voicebot.recording import ring_privacy
from hailhq.voicebot.spoken_lines import say_caller, spoken_lines
from livekit import rtc
from livekit.api import UpdateSubscriptionsRequest

logger = logging.getLogger("hailhq.voicebot")

# How many times a target hears the prompt at most.
PROMPT_TIMES = 2
# How long synthesizing the prompt may take.
PROMPT_TTS_SECONDS = 6.0
# How much of the target's greeting ``detect`` listens to.
DETECT_LISTEN_SECONDS = 6.0
# How long the recording notice to a person found by ``detect`` may take.
NOTICE_SECONDS = 6.0
# Ringback the caller hears while the targets ring: 440 + 480 Hz, 2 s on,
# 4 s off (the North American ring cadence, understood everywhere).
RINGBACK_HZ = (440, 480)
RINGBACK_ON_SECONDS = 2.0
RINGBACK_PERIOD_SECONDS = 6.0
RINGBACK_AMPLITUDE = 6000
SAMPLE_RATE = 48000
FRAME_MS = 20

Verdict = Literal["person", "machine", "no_verdict"]


# Every LegAudio open on a room. The voicebot's track permissions are one
# setting per room, so each update combines the held legs and private tracks
# of all of them: a late leg's hold that ends never opens a ring's prompt.
_OPEN: weakref.WeakKeyDictionary[Any, set[LegAudio]] = weakref.WeakKeyDictionary()


class HoldError(Exception):
    """LiveKit refused a subscription change: the leg cannot be held apart,
    so it must never be joined."""


def ringback_samples(start: int, count: int) -> array.array:
    """``count`` 16-bit samples of ringback from sample ``start``."""
    on = int(RINGBACK_ON_SECONDS * SAMPLE_RATE)
    period = int(RINGBACK_PERIOD_SECONDS * SAMPLE_RATE)
    out = array.array("h", [0] * count)
    for i in range(count):
        n = start + i
        if n % period >= on:
            continue
        t = n / SAMPLE_RATE
        value = sum(math.sin(2 * math.pi * hz * t) for hz in RINGBACK_HZ)
        out[i] = int(RINGBACK_AMPLITUDE * value / len(RINGBACK_HZ))
    return out


async def synthesize(text: str, language: str | None) -> list[rtc.AudioFrame]:
    """``text`` in Hail's house voice for ``language``, as audio frames.
    Raises on a provider error or after ``PROMPT_TTS_SECONDS``."""
    tts = build_tts(language=language)
    frames: list[rtc.AudioFrame] = []
    try:
        async with asyncio.timeout(PROMPT_TTS_SECONDS):
            async with tts.synthesize(text) as stream:
                async for audio in stream:
                    frames.append(audio.frame)
    finally:
        try:
            await tts.aclose()
        except Exception:
            logger.warning("prompt voice did not close")
    return frames


@contextlib.asynccontextmanager
async def answer_track(ctx: Any, call_id: UUID) -> AsyncIterator[None]:
    """Answer the caller's leg: publish a silent audio track while inside.

    LiveKit answers an inbound call only once another participant in the
    room publishes an audio track (the caller's leg goes ``active`` when it
    subscribes to one). A flow that rings first publishes nothing before it
    waits for the answer, and a ring dials only once the call is answered:
    without this track that call is never answered. Best effort: a refused
    publish leaves the wait to its own limits."""
    source = rtc.AudioSource(SAMPLE_RATE, 1)
    track = rtc.LocalAudioTrack.create_audio_track("answer", source)
    options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    sid: str | None = None
    try:
        publication = await ctx.room.local_participant.publish_track(track, options)
        sid = publication.sid
    except Exception:
        logger.warning("call_id=%s could not publish the answer track", call_id)
    try:
        yield
    finally:
        if sid is not None:
            try:
                await ctx.room.local_participant.unpublish_track(sid)
            except Exception:
                logger.warning("call_id=%s could not unpublish a track", call_id)
        with contextlib.suppress(Exception):
            await source.aclose()


class LegAudio:
    """Who hears whom on one call while ring legs are checked.

    ``is_leg`` tells a ring leg's identity. A ring leg is held apart from
    the moment it joins the room (LiveKit subscribes everyone to every
    track by default) until ``join``. The voicebot's own tracks for one
    person (a leg's prompt, the caller's ringback) are kept from everyone
    else with LiveKit track permissions, which the server enforces before
    any subscription: the phone bridge subscribes each line to every new
    audio track, so an unsubscribe alone loses that race. While such a track
    exists, each participant may subscribe only to the voicebot's tracks
    meant for it, plus the shared ones (the agent's voice) unless it is a
    held leg. Every open ``LegAudio`` on a room feeds one setting.

    The call's recording is the voicebot's own (``recording.RECORDED_BY``
    is "hail"): it reads the voicebot's tracks without subscribing, so the
    permissions never cut it. LiveKit Egress, the fallback recorder, is a
    hidden subscriber missing from the list: with it, a recording would
    lose the voicebot's tracks while a ring holds someone.

    The phone lines' own tracks are published by the bridge, so the
    voicebot holds those apart with unsubscribes only.

    Every method raises :class:`HoldError` when LiveKit refuses a change;
    the ring then removes that leg (fail closed).
    """

    def __init__(
        self, ctx: Any, call_id: UUID, caller: str, is_leg: Callable[[str], bool]
    ) -> None:
        self.ctx = ctx
        self.call_id = call_id
        self.caller = caller
        self.is_leg = is_leg
        self.held: set[str] = set()
        # Local track sid -> the one identity that may hear it.
        self.private: dict[str, str] = {}
        self._sources: dict[str, rtc.AudioSource] = {}
        self._prompt_tracks: dict[str, str] = {}
        self._frames: dict[tuple[str, str | None], asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        self._ringback: asyncio.Task | None = None
        self._ringback_sid: str | None = None
        # The local sids that existed when each private publish now in flight
        # started: its new sid is not in ``private`` until the publish
        # returns, so it is shared with nobody until then.
        self._before: list[set[str]] = []
        # The legs a failed background hold must drop; set by the ring.
        self.on_hold_failed: Callable[[str], None] | None = None
        # The call's recording leaves each leg out until it is joined.
        self.privacy = ring_privacy(ctx.room)
        _OPEN.setdefault(ctx.room, set()).add(self)

    # -- subscriptions ----------------------------------------------------

    async def _subscribe(self, identity: str, sids: Collection[str], on: bool) -> None:
        sids = [s for s in sids if s]
        if not sids:
            return
        try:
            await self.ctx.api.room.update_subscriptions(
                UpdateSubscriptionsRequest(
                    room=self.ctx.room.name,
                    identity=identity,
                    track_sids=sids,
                    subscribe=on,
                )
            )
        except Exception as exc:
            logger.warning(
                "call_id=%s subscription change refused (%s)",
                self.call_id,
                type(exc).__name__,
            )
            raise HoldError(identity) from exc

    def _sids(self, identity: str) -> list[str]:
        participant = self.ctx.room.remote_participants.get(identity)
        pubs = getattr(participant, "track_publications", None) or {}
        return list(pubs)

    def _others(self, identity: str) -> list[str]:
        return [i for i in self.ctx.room.remote_participants if i != identity]

    def _local_sids(self) -> list[str]:
        return list(self.ctx.room.local_participant.track_publications)

    def _set_permissions(self, *, explicit: bool = False) -> None:
        """Who may subscribe to the voicebot's own tracks. Everyone, when no
        open ``LegAudio`` on this room holds a leg or has a track meant for
        one person (and not ``explicit``); else each remote participant gets
        its own private tracks, plus the shared ones unless it is a held
        leg. A participant missing from the list (one who joins later) gets
        nothing until the next call."""
        room = self.ctx.room
        local = room.local_participant
        peers = _OPEN.get(room, set()) | {self}
        held = set().union(*(peer.held for peer in peers))
        private: dict[str, str] = {}
        for peer in peers:
            private.update(peer.private)
        before = [snap for peer in peers for snap in peer._before]
        if not private and not held and not explicit and not before:
            local.set_track_subscription_permissions(allow_all_participants=True)
            return
        # A track still being published may be private: nobody gets it yet
        # (``local_track_published`` can fire before the publish returns).
        shared = [
            sid
            for sid in self._local_sids()
            if sid not in private and all(sid in snap for snap in before)
        ]
        permissions = []
        for identity in room.remote_participants:
            mine = [sid for sid, owner in private.items() if owner == identity]
            allowed = mine if identity in held else shared + mine
            permissions.append(
                rtc.ParticipantTrackPermission(
                    participant_identity=identity,
                    allow_all=False,
                    allowed_track_sids=allowed,
                )
            )
        local.set_track_subscription_permissions(
            allow_all_participants=False, participant_permissions=permissions
        )

    def _refresh_permissions(self) -> None:
        """Re-apply the permissions after the room changed; a refusal is
        logged (the private tracks stay denied to anyone not listed)."""
        try:
            self._set_permissions()
        except Exception as exc:
            logger.warning(
                "call_id=%s track permissions not updated (%s)",
                self.call_id,
                type(exc).__name__,
            )

    def expect(self, leg: str) -> None:
        """``leg`` is dialed now: the recording leaves it out from its first
        frame until :meth:`join`."""
        self.privacy.seen.add(leg)

    async def hold_apart(self, leg: str) -> None:
        """``leg`` hears only the voicebot's tracks meant for it; nobody else
        hears ``leg``. Safe to repeat."""
        self.held.add(leg)
        self.privacy.seen.add(leg)
        self._refresh_permissions()
        hear_off = [s for other in self._others(leg) for s in self._sids(other)]
        hear_off += [sid for sid in self._local_sids() if self.private.get(sid) != leg]
        await self._subscribe(leg, hear_off, False)
        mine = self._sids(leg)
        for other in self._others(leg):
            await self._subscribe(other, mine, False)

    async def join(self, leg: str) -> None:
        """Connect ``leg`` and the caller: each hears the other, and the leg
        hears the voicebot's shared tracks (an agent), never a track meant
        for someone else."""
        self.held.discard(leg)
        self._refresh_permissions()
        shared = [sid for sid in self._local_sids() if sid not in self.private]
        await self._subscribe(leg, self._sids(self.caller) + shared, True)
        await self._subscribe(self.caller, self._sids(leg), True)
        # Joined, after the recording notice: the recording takes it now.
        self.privacy.joined.add(leg)

    # -- room events --------------------------------------------------------

    def _spawn(self, leg: str, work: Any) -> None:
        async def _run() -> None:
            try:
                await work
            except HoldError:
                if self.on_hold_failed is not None:
                    self.on_hold_failed(leg)

        task = asyncio.ensure_future(_run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_joined(self, participant: Any) -> None:
        identity = participant.identity
        if self.is_leg(identity):
            self.held.add(identity)
        self._refresh_permissions()
        if self.is_leg(identity):
            self.privacy.seen.add(identity)
            self._spawn(identity, self.hold_apart(identity))
            return
        # Anyone else never hears a held leg or a track meant for another.
        off = [s for leg in self.held for s in self._sids(leg)]
        off += [sid for sid, owner in self.private.items() if owner != identity]
        self._spawn(identity, self._subscribe(identity, off, False))

    def _on_track(self, publication: Any, participant: Any) -> None:
        identity = participant.identity
        sid = publication.sid
        if identity in self.held:
            for other in self._others(identity):
                self._spawn(identity, self._subscribe(other, [sid], False))
            return
        for leg in list(self.held):
            self._spawn(leg, self._subscribe(leg, [sid], False))

    def _on_local_track(self, *_args: Any) -> None:
        # A shared track the agent publishes during a ring: allowed to all
        # but the held legs.
        self._refresh_permissions()

    def watch(self) -> None:
        self.ctx.room.on("participant_connected", self._on_joined)
        self.ctx.room.on("track_published", self._on_track)
        self.ctx.room.on("local_track_published", self._on_local_track)

    async def aclose(self) -> None:
        for event, handler in (
            ("participant_connected", self._on_joined),
            ("track_published", self._on_track),
            ("local_track_published", self._on_local_track),
        ):
            try:
                self.ctx.room.off(event, handler)
            except Exception:
                pass
        await self.stop_ringback()
        for task in list(self._frames.values()):
            task.cancel()
        for sid in list(self._prompt_tracks.values()):
            await self._unpublish(sid)
        self._prompt_tracks.clear()
        # First the background holds: one that ends later would hold its leg
        # again after the permissions below opened the room.
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        # The ring is over: the next speaker (the agent) is heard by all,
        # unless another ring or late leg on this room still holds someone.
        self.held.clear()
        # A track that failed to unpublish has its source closed: it is
        # silent now. Kept private, it would leave the room closed after this
        # ring with nothing left to refresh it, and a later agent track or
        # participant would get nothing.
        self.private.clear()
        peers = _OPEN.get(self.ctx.room)
        if peers is not None:
            peers.discard(self)
        self._refresh_permissions()

    # -- the voicebot's own tracks -------------------------------------------

    async def _publish_private(self, owner: str, name: str, rate: int) -> str:
        """A silent audio track only ``owner`` hears; its sid. Raises
        :class:`HoldError` when the permissions cannot be set first: a
        track published without them reaches every phone line."""
        before = set(self._local_sids())
        self._before.append(before)
        try:
            try:
                # Before the publish: a track nobody is allowed yet.
                self._set_permissions(explicit=True)
            except Exception as exc:
                logger.warning(
                    "call_id=%s track permissions refused (%s)",
                    self.call_id,
                    type(exc).__name__,
                )
                raise HoldError(owner) from exc
            source = rtc.AudioSource(rate, 1)
            track = rtc.LocalAudioTrack.create_audio_track(name, source)
            options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            publication = await self.ctx.room.local_participant.publish_track(
                track, options
            )
            sid = publication.sid
            self.private[sid] = owner
            self._sources[sid] = source
        finally:
            self._before.remove(before)
        try:
            self._set_permissions()
        except Exception as exc:
            # Nobody is allowed it: only the owner misses it.
            logger.warning(
                "call_id=%s track permissions not updated (%s)",
                self.call_id,
                type(exc).__name__,
            )
        if self.is_leg(owner):
            # Played to that leg only: not in the call's recording.
            self.privacy.leg_tracks.update(s for s in (sid, track.sid) if s)
        for other in self._others(owner):
            await self._subscribe(other, [sid], False)
        return sid

    async def _unpublish(self, sid: str) -> None:
        source = self._sources.pop(sid, None)
        try:
            await self.ctx.room.local_participant.unpublish_track(sid)
        except Exception:
            # Still published: it stays private, and denied to the others.
            logger.warning("call_id=%s could not unpublish a track", self.call_id)
        else:
            self.private.pop(sid, None)
        self._refresh_permissions()
        if source is not None:
            try:
                await source.aclose()
            except Exception:
                pass

    async def start_ringback(self) -> None:
        """Ringback for the caller only, until ``stop_ringback``. Best
        effort: a caller who hears silence still waits."""
        if self._ringback is not None:
            return
        try:
            sid = await self._publish_private(self.caller, "ringback", SAMPLE_RATE)
        except Exception:
            logger.warning("call_id=%s no ringback track", self.call_id)
            return
        self._ringback_sid = sid
        source = self._sources[sid]
        per_frame = SAMPLE_RATE * FRAME_MS // 1000

        async def _play() -> None:
            n = 0
            while True:
                frame = rtc.AudioFrame.create(SAMPLE_RATE, 1, per_frame)
                frame.data[:] = ringback_samples(n, per_frame)
                await source.capture_frame(frame)
                n += per_frame

        self._ringback = asyncio.create_task(_play(), name="flow_ringback")

    async def stop_ringback(self) -> None:
        task, self._ringback = self._ringback, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        sid, self._ringback_sid = self._ringback_sid, None
        if sid is not None:
            await self._unpublish(sid)

    def prepare(self, text: str, language: str | None) -> None:
        """Start synthesizing ``text`` now (while the phones ring), so a
        pickup does not wait for the voice."""
        key = (text, language)
        if key not in self._frames:
            self._frames[key] = asyncio.ensure_future(synthesize(text, language))

    async def say_to_leg(
        self, leg: str, text: str, language: str | None, seconds: float
    ) -> None:
        """Say ``text`` to ``leg`` only, at most ``seconds``. Raises
        :class:`HoldError` when the track cannot be kept from the others;
        a voice error is logged and nothing is said."""
        self.prepare(text, language)
        try:
            async with asyncio.timeout(max(0.0, seconds)):
                frames = await asyncio.shield(self._frames[(text, language)])
                if not frames:
                    return
                sid = self._prompt_tracks.get(leg)
                if sid is None:
                    sid = await self._publish_private(
                        leg, f"prompt-{leg}", frames[0].sample_rate
                    )
                    self._prompt_tracks[leg] = sid
                source = self._sources[sid]
                for frame in frames:
                    await source.capture_frame(frame)
                await source.wait_for_playout()
        except HoldError:
            raise
        except TimeoutError:
            logger.info("call_id=%s prompt cut at the key window", self.call_id)
        except Exception as exc:
            logger.warning(
                "call_id=%s prompt not played (%s)", self.call_id, type(exc).__name__
            )

    async def drop_prompt(self, leg: str) -> None:
        sid = self._prompt_tracks.pop(leg, None)
        if sid is not None:
            await self._unpublish(sid)


@contextlib.asynccontextmanager
async def held_apart(ctx: Any, call_id: UUID, leg: str) -> AsyncIterator[None]:
    """Hold ``leg`` apart from everyone while the block runs: it hears
    nobody, nobody hears it, also a track it publishes later. For a ring leg
    that joins after its ring's :class:`LegAudio` closed (it picked up late),
    held until it is removed. Best effort: a refused change is logged and the
    block still runs, since it removes the leg."""
    audio = LegAudio(ctx, call_id, "", lambda identity: identity == leg)
    audio.watch()
    try:
        try:
            await audio.hold_apart(leg)
        except HoldError:
            logger.warning("call_id=%s late leg not held apart", call_id)
        yield
    finally:
        await audio.aclose()


async def notice_to_leg(audio: LegAudio, leg: str, language: str | None) -> None:
    """A person the ``detect`` check found hears that the call is recorded
    before they join it (``press_1`` says it inside the prompt)."""
    await audio.say_to_leg(
        leg, spoken_lines(language).recording_notice, language, NOTICE_SECONDS
    )


def prompt_text(
    caller_e164: str | None,
    language: str | None,
    *,
    recording: bool,
    pbx: bool = False,
) -> tuple[str, str | None]:
    """The prompt, and the recording notice said once before it (or None)."""
    lines = spoken_lines(language)
    prompt = lines.answer_check_prompt.format(
        caller=say_caller(caller_e164, lines, pbx=pbx)
    )
    return prompt, (lines.recording_notice if recording else None)


async def press_1(
    room: Any,
    audio: Any,
    leg: str,
    *,
    caller_e164: str | None,
    language: str | None,
    recording: bool,
    seconds: float = ANSWER_KEY_SECONDS,
    prompt_seconds: float = ANSWER_PROMPT_SECONDS,
    pbx: bool = False,
) -> bool:
    """True when ``leg`` presses 1 while it hears the prompt, or within
    ``seconds`` after the first prompt ends. Called at the leg's pickup.

    The leg hears the recording notice (when ``recording``) and then the
    prompt, at most ``PROMPT_TIMES`` times, on a track only it hears. The
    notice and the first prompt get at most ``prompt_seconds``: the time to
    press starts once the person heard the whole prompt, whatever its
    language and the caller's number. A key from any other participant does
    not count. The silence check does not run: the person is quiet while
    listening."""
    heard_by = time.monotonic() + prompt_seconds
    # Moved to the end of the first prompt once it is said.
    deadline = heard_by + seconds
    pressed = asyncio.Event()
    gone = asyncio.Event()

    def _on_dtmf(event: Any) -> None:
        who = getattr(event, "participant", None)
        if getattr(who, "identity", None) == leg and event.digit == "1":
            pressed.set()

    def _on_leave(participant: Any) -> None:
        if participant.identity == leg:
            gone.set()

    room.on("sip_dtmf_received", _on_dtmf)
    room.on("participant_disconnected", _on_leave)
    prompt, notice = prompt_text(caller_e164, language, recording=recording, pbx=pbx)

    async def _speak() -> None:
        nonlocal deadline
        if notice is not None:
            await audio.say_to_leg(leg, notice, language, heard_by - time.monotonic())
        await audio.say_to_leg(leg, prompt, language, heard_by - time.monotonic())
        # Heard once: the time to press starts now.
        deadline = time.monotonic() + seconds
        for _ in range(PROMPT_TIMES - 1):
            left = deadline - time.monotonic()
            if pressed.is_set() or left <= 0:
                return
            await audio.say_to_leg(leg, prompt, language, left)
        # Said twice: wait for the key until the window ends.
        await asyncio.sleep(max(0.0, deadline - time.monotonic()))

    speaker = asyncio.ensure_future(_speak())
    key = asyncio.ensure_future(pressed.wait())
    left_room = asyncio.ensure_future(gone.wait())
    try:
        # The speaker ends at the deadline; this bounds a stuck one.
        await asyncio.wait(
            {speaker, key, left_room},
            timeout=prompt_seconds + seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        room.off("sip_dtmf_received", _on_dtmf)
        room.off("participant_disconnected", _on_leave)
        for task in (speaker, key, left_room):
            task.cancel()
        await asyncio.gather(key, left_room, return_exceptions=True)
        [spoken] = await asyncio.gather(speaker, return_exceptions=True)
    if pressed.is_set() and not gone.is_set():
        return True
    if isinstance(spoken, HoldError):
        raise spoken
    return False


async def detect(
    room: Any,
    call_id: UUID,
    leg: str,
    *,
    org_cfgs: dict | None,
    language: str | None,
    seconds: float = DETECT_LISTEN_SECONDS,
) -> Verdict:
    """Listen to ``leg``'s greeting and classify it, as outbound calls do.

    A voicemail, a full mailbox or a phone menu is ``machine``; a person is
    ``person``; anything else (no models, nothing heard, an error) is
    ``no_verdict``, and the ring connects the leg with the silence check."""
    models = build_leg_classifier(org_cfgs, language)
    if models is None:
        return "no_verdict"
    stt, llm = models
    audio = PickupAudio(room, leg, seconds=seconds)
    try:
        audio.start()
        await asyncio.sleep(seconds)
        await audio.stop()
        frame = audio.frame()
        if frame is None:
            return "no_verdict"
        transcript, category = await transcribe_and_classify(
            frame, stt=stt, llm=llm, prompt=GREETING_CLASSIFICATION_PROMPT
        )
    except Exception as exc:
        # Provider errors can hold audio or transcripts: the type only.
        logger.warning(
            "call_id=%s answer check unavailable (%s)", call_id, type(exc).__name__
        )
        return "no_verdict"
    finally:
        await audio.aclose()
        for model in (stt, llm):
            try:
                await model.aclose()
            except Exception:
                pass
    value = getattr(category, "value", category)
    if not transcript or value is None:
        return "no_verdict"
    if value in MACHINE_HANGUP_CATEGORIES or value == MACHINE_IVR_CATEGORY:
        return "machine"
    if value == "human":
        return "person"
    return "no_verdict"


__all__ = [
    "ANSWER_KEY_SECONDS",
    "ANSWER_PROMPT_SECONDS",
    "HoldError",
    "LegAudio",
    "detect",
    "held_apart",
    "press_1",
    "prompt_text",
    "ringback_samples",
    "synthesize",
]
