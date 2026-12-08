"""Check that LiveKit can hold two phone lines apart in one room.

Run from the repo root of a checkout whose ``.env`` holds the LiveKit
project and the carrier's outbound trunk (``Settings`` reads ``.env``):

    uv run python scripts/ops/flow_leg_probe.py --carrier twilio \\
        --from +<a Hail number on that carrier> \\
        --phone +<your phone> [--phone +<a second phone>] \\
        --i-own-these-phones

One phone is enough for a forward ring with one target. A second phone adds
the checks that matter only when a ring step rings 2 phones at once.

The call flow forward ring (docs/operations/call-flows.md, section "Holding
two lines apart") dials every target into the caller's room. Until a target
presses 1, that target must hear only the prompt and the caller only
ringback. This probe proves the LiveKit controls that do it, once per
carrier Hail dials out with.

It dials your phones into one new room as ``fwd-<id>-1`` (and
``fwd-<id>-2``). The probe joins the room twice: ``probe-caller`` stands in
for the caller and plays a steady low tone; ``probe-bot`` stands in for the
voicebot and plays short high beeps to each phone on its own track (the
prompt) and a ringback tone. Answer each phone and follow the prompts in
this terminal. It prints PASS or FAIL for each check:

* ``destination``: each dial with ``destination`` set to the phone's
  country was accepted.
* ``source_call_id`` (2 phones only): the second dial with
  ``sip_source_call_id`` set to the first leg's SIP call id was accepted.
* ``isolation``: after ``UpdateSubscriptions(subscribe=False)`` the caller
  holds no target track, and you confirm each phone hears its own beeps but
  not the low tone, and (2 phones) phone 1 does not hear phone 2.
* ``ringback``: the caller still receives the ringback track after every
  target picked up.
* ``dtmf``: a key pressed on each phone arrives in ``sip_dtmf_received``
  with that leg's identity.
* ``join``: subscribing again joins the caller and phone 1 within 1 second.

A check that needs a second phone prints SKIP on a one-phone run.

Exit code: 0 every check passed or was skipped, 1 a check failed, 2 the probe could not
run (settings, a dial that never started, no pickup). The report never
prints the phone numbers, the trunk id or the room's SIP ids, so it can go
in a PR body as it is. The room is deleted at the end.
"""

from __future__ import annotations

import argparse
import array
import asyncio
import math
import re
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from hailhq.core.carrier_routing import carrier
from hailhq.core.config import settings
from hailhq.core.handover import country_of as iso_country
from livekit import api, rtc

E164 = re.compile(r"^\+[1-9]\d{6,14}$")
CARRIER_NAMES = ("twilio", "telnyx", "didww")
SAMPLE_RATE = 48000
FRAME_MS = 20
# Phone lines carry about 300 to 3400 Hz, so every tone a phone must hear
# sits inside that band (a 220 Hz tone is cut and never reaches the phone).
CALLER_TONE_HZ = 600
PROMPT_TONE_HZ = 1200
RINGBACK_TONE_HZ = 440
PICKUP_SECONDS = 45
DTMF_SECONDS = 20
JOIN_LIMIT_SECONDS = 1.0
LISTEN_SECONDS = 3.0
# Peak of the played tones, about 4 dB under full scale: loud on a phone.
TONE_AMPLITUDE = 20000
# A received frame louder than this (RMS of 16-bit samples) carries a tone.
TONE_RMS = 300.0
CHECKS = ("destination", "source_call_id", "isolation", "ringback", "dtmf", "join")
WARNING = "This probe calls the phones you list. Use only phones you own."


@dataclass
class Result:
    check: str
    passed: bool | None
    detail: str = ""
    skipped: bool = False


class ProbeError(Exception):
    """The probe could not run far enough to test anything more."""


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check that LiveKit can hold two phone lines apart.",
        epilog=WARNING,
    )
    parser.add_argument("--carrier", required=True, choices=CARRIER_NAMES)
    parser.add_argument(
        "--from",
        dest="from_number",
        required=True,
        help="caller ID: a Hail number on that carrier, E.164",
    )
    parser.add_argument(
        "--phone",
        dest="phones",
        action="append",
        default=[],
        help="a phone you own, E.164; give it once, or twice for 2 phones",
    )
    parser.add_argument(
        "--i-own-these-phones",
        dest="confirmed",
        action="store_true",
        help="required: confirms the phones are yours",
    )
    args = parser.parse_args(argv)
    for number in [args.from_number, *args.phones]:
        if not E164.match(number):
            parser.error(f"numbers must be E.164, like +15555550100: {number!r}")
    if len(args.phones) not in (1, 2):
        parser.error("give --phone once or twice")
    if len(args.phones) == 2 and args.phones[0] == args.phones[1]:
        parser.error("the 2 phones must be different")
    if args.from_number in args.phones:
        parser.error("--from must be a Hail number, not one of your phones")
    if not args.confirmed:
        parser.error("add --i-own-these-phones to place the calls.\n" + WARNING)
    return args


def country_of(e164: str) -> str | None:
    """The phone's ISO country, upper case: LiveKit's ``destination``
    refuses lower case with ``invalid_argument``, although its region docs
    show ``fr`` and ``de``. None when the number has no single country."""
    region = iso_country(e164)
    return region.upper() if region else None


def leg_identity(run_id: str, n: int) -> str:
    return f"fwd-{run_id}-{n}"


def rms(samples: memoryview | list[int]) -> float:
    if not len(samples):
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def tone_samples(hz: int, start: int, count: int, *, beep: bool = False) -> list:
    """``count`` 16-bit samples of a sine from sample ``start``. With
    ``beep`` the tone plays 300 ms of every second."""
    out = []
    for i in range(start, start + count):
        on = not beep or (i % SAMPLE_RATE) < SAMPLE_RATE * 3 // 10
        value = math.sin(2 * math.pi * hz * i / SAMPLE_RATE) if on else 0.0
        out.append(int(value * TONE_AMPLITUDE))
    return out


def report(results: list[Result]) -> tuple[str, int]:
    """One line per check, in ``CHECKS`` order, and the exit code. A check
    the probe never reached is reported NOT RUN and fails the run."""
    by_check = {r.check: r for r in results}
    lines, code = [], 0
    for name in CHECKS:
        result = by_check.get(name)
        if result is not None and result.skipped:
            word = "SKIP"
        elif result is None or result.passed is None:
            word, code = "NOT RUN", 1
        elif result.passed:
            word = "PASS"
        else:
            word, code = "FAIL", 1
        detail = f": {result.detail}" if result and result.detail else ""
        lines.append(f"{word:7} {name}{detail}")
    return "\n".join(lines), code


def ask_yes(question: str, read: Callable[[str], str] = input) -> bool:
    while True:
        answer = read(f"{question} [y/n] ").strip().lower()
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


class Probe:
    """One run: a room, 2 probe participants and 1 or 2 dialed legs."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.settings = settings
        self.trunk_id, self.headers = carrier(args.carrier).voice_route()
        self.lkapi = api.LiveKitAPI(
            settings.livekit_url, settings.livekit_api_key, settings.livekit_api_secret
        )
        self.run_id = uuid.uuid4().hex[:12]
        # Not ``hail-<call id>``: no Hail service reads this room.
        self.room_name = f"probe-legs-{self.run_id}"
        self.results: list[Result] = []
        self.rooms: list = []
        self.players: list[asyncio.Task] = []
        self.dtmf: asyncio.Queue = asyncio.Queue()

    async def _join(self, identity: str):
        token = (
            api.AccessToken(
                self.settings.livekit_api_key, self.settings.livekit_api_secret
            )
            .with_identity(identity)
            .with_grants(api.VideoGrants(room_join=True, room=self.room_name))
            .to_jwt()
        )
        room = rtc.Room()
        await room.connect(self.settings.livekit_url, token)
        self.rooms.append(room)
        return room

    async def _publish(self, room, name: str, hz: int, *, beep: bool = False):
        source = rtc.AudioSource(SAMPLE_RATE, 1)
        track = rtc.LocalAudioTrack.create_audio_track(name, source)
        options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        publication = await room.local_participant.publish_track(track, options)
        per_frame = SAMPLE_RATE * FRAME_MS // 1000

        async def play() -> None:
            n = 0
            while True:
                frame = rtc.AudioFrame.create(SAMPLE_RATE, 1, per_frame)
                frame.data[:] = array.array(
                    "h", tone_samples(hz, n, per_frame, beep=beep)
                )
                await source.capture_frame(frame)
                n += per_frame

        self.players.append(asyncio.get_running_loop().create_task(play()))
        return publication.sid

    async def _dial(self, n: int, *, source_call_id: str | None):
        phone = self.args.phones[n - 1]
        request = api.CreateSIPParticipantRequest(
            sip_trunk_id=self.trunk_id,
            sip_call_to=phone,
            sip_number=self.args.from_number,
            room_name=self.room_name,
            participant_identity=leg_identity(self.run_id, n),
            headers=self.headers,
            play_dialtone=False,
            wait_until_answered=False,
        )
        request.ringing_timeout.seconds = PICKUP_SECONDS
        country = country_of(phone)
        if country:
            request.destination.CopyFrom(api.Destination(country=country))
        if source_call_id:
            request.sip_source_call_id = source_call_id
        return await self.lkapi.sip.create_sip_participant(request)

    async def _wait_answered(self, identity: str) -> None:
        deadline = time.monotonic() + PICKUP_SECONDS + 5
        while time.monotonic() < deadline:
            listed = await self.lkapi.room.list_participants(
                api.ListParticipantsRequest(room=self.room_name)
            )
            for p in listed.participants:
                if (
                    p.identity == identity
                    and p.attributes.get("sip.callStatus") == "active"
                ):
                    return
            await asyncio.sleep(0.5)
        raise ProbeError(f"{identity} was not answered in {PICKUP_SECONDS} s")

    async def _subscribe(self, identity: str, sids: list[str], on: bool) -> None:
        await self.lkapi.room.update_subscriptions(
            api.UpdateSubscriptionsRequest(
                room=self.room_name, identity=identity, track_sids=sids, subscribe=on
            )
        )

    def _target_track(self, caller, identity: str) -> str:
        participant = caller.remote_participants.get(identity)
        sids = list(participant.track_publications) if participant else []
        if not sids:
            raise ProbeError(f"{identity} published no audio track")
        return sids[0]

    async def _loud(self, caller, sid: str, seconds: float) -> bool:
        """True when the caller receives a tone on track ``sid`` within
        ``seconds``."""
        for participant in caller.remote_participants.values():
            publication = participant.track_publications.get(sid)
            if publication is None or publication.track is None:
                continue
            stream = rtc.AudioStream(publication.track, sample_rate=SAMPLE_RATE)
            try:
                async with asyncio.timeout(seconds):
                    async for event in stream:
                        if rms(event.frame.data) > TONE_RMS:
                            return True
            except TimeoutError:
                return False
            finally:
                await stream.aclose()
        return False

    async def run(self) -> list[Result]:
        await self.lkapi.room.create_room(api.CreateRoomRequest(name=self.room_name))
        caller = await self._join("probe-caller")
        bot = await self._join("probe-bot")
        bot.on("sip_dtmf_received", lambda ev: self.dtmf.put_nowait(ev))
        caller_sid = await self._publish(caller, "caller-voice", CALLER_TONE_HZ)
        # One prompt track per leg, as the voicebot speaks to one leg only.
        count = len(self.args.phones)
        prompts = [
            await self._publish(bot, f"prompt-{n}", hz, beep=True)
            for n, hz in ((1, PROMPT_TONE_HZ), (2, PROMPT_TONE_HZ * 3 // 2))[:count]
        ]
        ringback_sid = await self._publish(bot, "ringback", RINGBACK_TONE_HZ)
        legs = [leg_identity(self.run_id, n) for n in range(1, count + 1)]

        print("Dialing your phones. Answer each, and stay silent.")
        dialed = []
        for n, identity in enumerate(legs, start=1):
            try:
                source = dialed[0].sip_call_id if dialed else None
                dialed.append(await self._dial(n, source_call_id=source))
            except (api.TwirpError, api.ServerError) as exc:
                check = "source_call_id" if n == 2 else "destination"
                self.results.append(Result(check, False, f"refused: {exc.code}"))
                raise ProbeError(f"dial {n} refused") from exc
        self.results.append(Result("destination", True, "every dial accepted"))
        if count == 2:
            self.results.append(Result("source_call_id", True, "second dial accepted"))
        else:
            self.results.append(
                Result("source_call_id", None, "needs 2 phones", skipped=True)
            )

        # Each leg stops hearing the caller, ringback and the other leg's
        # prompt the moment it joins.
        for n, identity in enumerate(legs):
            await self._wait_answered(identity)
            other_prompts = [sid for i, sid in enumerate(prompts) if i != n]
            await self._subscribe(
                identity, [caller_sid, ringback_sid, *other_prompts], False
            )
        targets = [self._target_track(caller, identity) for identity in legs]
        if count == 2:
            # Neither leg hears the other: two people can pick up at once.
            await self._subscribe(legs[0], [targets[1]], False)
            await self._subscribe(legs[1], [targets[0]], False)
        await self._subscribe("probe-caller", [*targets, *prompts], False)
        await asyncio.sleep(1)

        held = [sid for sid in targets if self._subscribed(caller, sid)]
        heard = ask_yes(
            "Does every phone hear short high beeps, and NOT a steady low tone?"
        )
        crossed = False
        if count == 2:
            print("Speak into phone 2 now.")
            crossed = ask_yes("Does phone 1 hear your voice from phone 2?")
        problem = (
            "caller holds a target track"
            if held
            else (
                "a phone heard the caller"
                if not heard
                else ("phone 1 heard phone 2" if crossed else "")
            )
        )
        self.results.append(Result("isolation", not problem, problem))
        ringback = await self._loud(caller, ringback_sid, LISTEN_SECONDS)
        self.results.append(
            Result("ringback", ringback, "" if ringback else "caller heard no ringback")
        )

        dtmf_ok = True
        for n, identity in enumerate(legs, start=1):
            print(f"Press {n} on phone {n}.")
            try:
                async with asyncio.timeout(DTMF_SECONDS):
                    event = await self.dtmf.get()
            except TimeoutError:
                dtmf_ok = False
                break
            got = event.participant.identity if event.participant else None
            dtmf_ok = dtmf_ok and got == identity and event.digit == str(n)
        self.results.append(
            Result("dtmf", dtmf_ok, "" if dtmf_ok else "key not tied to its leg")
        )

        print("Speak or hum into phone 1 now.")
        started = time.monotonic()
        await self._subscribe(legs[0], [caller_sid], True)
        await self._subscribe("probe-caller", [targets[0]], True)
        while (
            not self._subscribed(caller, targets[0]) and time.monotonic() - started < 5
        ):
            await asyncio.sleep(0.05)
        took = time.monotonic() - started
        joined = ask_yes("Does phone 1 now hear the steady low tone?")
        passed = took <= JOIN_LIMIT_SECONDS and joined
        self.results.append(Result("join", passed, f"{took:.2f} s"))
        return self.results

    @staticmethod
    def _subscribed(room, sid: str) -> bool:
        for participant in room.remote_participants.values():
            publication = participant.track_publications.get(sid)
            if publication is not None and publication.subscribed:
                return True
        return False

    async def close(self) -> None:
        for player in self.players:
            player.cancel()
        for room in self.rooms:
            try:
                await room.disconnect()
            except Exception:
                pass
        try:
            await self.lkapi.room.delete_room(
                api.DeleteRoomRequest(room=self.room_name)
            )
        except Exception:
            pass
        await self.lkapi.aclose()


async def run_probe(
    args: argparse.Namespace, make: Callable[[argparse.Namespace], Probe] = Probe
) -> int:
    probe = make(args)
    try:
        await probe.run()
    except ProbeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        text, _ = report(probe.results)
        print(text)
        return 2
    finally:
        await probe.close()
    text, code = report(probe.results)
    print(text)
    return code


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print(WARNING)
    return asyncio.run(run_probe(args))


if __name__ == "__main__":
    sys.exit(main())
