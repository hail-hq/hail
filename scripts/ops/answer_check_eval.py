"""Measure the ``detect`` answer check on real phones.

A call flow ring step with ``answer_check: detect`` listens to the greeting
of each phone that picks up and connects a person, not a mailbox
(``hailhq.voicebot.answer_check.detect``). It stays refused by the API
(``DETECT_ENABLED`` in ``hailhq.core.call_flows``) until this measurement
meets the bar below.

Run from the repo root of a checkout whose ``.env`` holds the LiveKit
project, the carrier's outbound trunk and the model keys the voicebot uses:

    uv run python scripts/ops/answer_check_eval.py phones.json out.json \\
        --carrier twilio --from +<a Hail number on that carrier> \\
        --i-own-these-phones

``phones.json`` is a local file, never committed: a list of the phones to
call, each marked with what answers it, and how many calls to place::

    [
      {"phone": "+<a phone a person answers>", "expect": "person", "calls": 5},
      {"phone": "+<a phone that goes to voicemail>", "expect": "mailbox", "calls": 5}
    ]

Each call gets its own room. The script dials the phone, waits for the
pickup, runs the same ``detect`` the voicebot runs, then hangs up. A
person should answer and say a short hello, as they would to any call.

It writes ``out.json`` (one row per call: what answered, the verdict, the
seconds from pickup to verdict; never the phone numbers) and prints, per
class: calls, right verdicts, ``no_verdict`` count, median seconds to a
verdict, and whether the bar is met. The report holds no phone numbers or
trunk ids, so it can go in a PR body as it is.

The bar (the call flows plan, open decision 3, option a): at least 40 calls
per class, at least 95% of mailboxes caught (``machine``), and at least 98%
of people connected (``person``, or ``no_verdict``, which connects when the
person speaks).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from hailhq.core.carrier_routing import carrier
from hailhq.core.config import settings
from hailhq.core.handover import country_of
from hailhq.voicebot.answer_check import detect
from livekit import api, rtc

E164 = re.compile(r"^\+[1-9]\d{6,14}$")
CARRIER_NAMES = ("twilio", "telnyx", "didww")
CLASSES = ("person", "mailbox")
# What a right verdict is for each class.
RIGHT = {"person": "person", "mailbox": "machine"}
MIN_CALLS = 40
MAILBOXES_CAUGHT = 0.95
PEOPLE_CONNECTED = 0.98
PICKUP_SECONDS = 45
MAX_CALLS_PER_PHONE = 100

WARNING = (
    "This places real phone calls to the phones in your file, from a Hail "
    "number, and bills the carrier minutes. Use only phones you own or "
    "whose owner agreed."
)


@dataclass(frozen=True)
class Row:
    """One measured call."""

    expect: str
    # person | machine | no_verdict, or not_answered when nobody picked up.
    verdict: str
    seconds: float | None


@dataclass(frozen=True)
class ClassScore:
    calls: int
    right: int
    no_verdict: int
    not_answered: int
    median_seconds: float | None
    # Mailboxes: share caught as machine. People: share connected.
    rate: float | None


def score(rows: Iterable[Row]) -> dict[str, ClassScore]:
    """Counts and rates per class. A call nobody answered is counted apart
    and left out of the rates."""
    out: dict[str, ClassScore] = {}
    rows = list(rows)
    for cls in CLASSES:
        mine = [r for r in rows if r.expect == cls]
        answered = [r for r in mine if r.verdict != "not_answered"]
        right = sum(1 for r in answered if r.verdict == RIGHT[cls])
        no_verdict = sum(1 for r in answered if r.verdict == "no_verdict")
        times = [
            r.seconds
            for r in answered
            if r.verdict != "no_verdict" and r.seconds is not None
        ]
        if cls == "person":
            good = right + no_verdict
        else:
            good = right
        out[cls] = ClassScore(
            calls=len(answered),
            right=right,
            no_verdict=no_verdict,
            not_answered=len(mine) - len(answered),
            median_seconds=round(statistics.median(times), 2) if times else None,
            rate=round(good / len(answered), 4) if answered else None,
        )
    return out


def bar_met(scores: dict[str, ClassScore]) -> bool:
    person, mailbox = scores["person"], scores["mailbox"]
    return (
        person.calls >= MIN_CALLS
        and mailbox.calls >= MIN_CALLS
        and (person.rate or 0) >= PEOPLE_CONNECTED
        and (mailbox.rate or 0) >= MAILBOXES_CAUGHT
    )


def render(scores: dict[str, ClassScore]) -> str:
    lines = []
    for cls in CLASSES:
        s = scores[cls]
        label = "connected" if cls == "person" else "caught"
        rate = f"{s.rate:.1%}" if s.rate is not None else "n/a"
        median = f"{s.median_seconds:.2f} s" if s.median_seconds is not None else "n/a"
        lines.append(
            f"{cls}: {s.calls} calls, {s.right} right, {s.no_verdict} no_verdict, "
            f"{s.not_answered} not answered, {label} {rate}, median {median}"
        )
    met = bar_met(scores)
    lines.append(
        f"bar ({MIN_CALLS}+ calls per class, {MAILBOXES_CAUGHT:.0%} mailboxes "
        f"caught, {PEOPLE_CONNECTED:.0%} people connected): "
        + ("MET" if met else "NOT MET")
    )
    return "\n".join(lines)


class PhonesError(ValueError):
    pass


def load_phones(text: str) -> list[tuple[str, str]]:
    """The calls to place, in order: (phone, expect). Raises PhonesError
    with a message that never repeats a phone number."""
    try:
        entries = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PhonesError(f"the phones file is not JSON: {exc.msg}") from None
    if not isinstance(entries, list) or not entries:
        raise PhonesError("the phones file must be a non-empty list")
    calls: list[tuple[str, str]] = []
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise PhonesError(f"entry {i} must be an object")
        phone, expect = entry.get("phone"), entry.get("expect")
        count = entry.get("calls", 1)
        if not isinstance(phone, str) or not E164.match(phone):
            raise PhonesError(f"entry {i}: phone must be E.164, like +15555550100")
        if expect not in CLASSES:
            raise PhonesError(f"entry {i}: expect must be person or mailbox")
        if not isinstance(count, int) or not 1 <= count <= MAX_CALLS_PER_PHONE:
            raise PhonesError(
                f"entry {i}: calls must be a whole number from 1 to "
                f"{MAX_CALLS_PER_PHONE}"
            )
        calls.extend([(phone, expect)] * count)
    return calls


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Measure the detect answer check on real phones.",
        epilog=WARNING,
    )
    parser.add_argument("phones", type=Path, help="local JSON list of phones")
    parser.add_argument("out", type=Path, help="where to write the rows")
    parser.add_argument("--carrier", required=True, choices=CARRIER_NAMES)
    parser.add_argument(
        "--from",
        dest="from_number",
        required=True,
        help="caller ID: a Hail number on that carrier, E.164",
    )
    parser.add_argument("--language", default="en", help="the flow's language")
    parser.add_argument(
        "--i-own-these-phones",
        dest="confirmed",
        action="store_true",
        help="required: confirms the phones are yours",
    )
    args = parser.parse_args(argv)
    if not E164.match(args.from_number):
        parser.error("--from must be E.164, like +15555550100")
    if not args.confirmed:
        parser.error("add --i-own-these-phones to place the calls.\n" + WARNING)
    return args


async def measure_one(
    phone: str, expect: str, args: argparse.Namespace
) -> Row:  # pragma: no cover - places a real call
    trunk_id, headers = carrier(args.carrier).voice_route()
    lkapi = api.LiveKitAPI(
        settings.livekit_url, settings.livekit_api_key, settings.livekit_api_secret
    )
    run_id = uuid.uuid4().hex[:12]
    room_name = f"eval-detect-{run_id}"
    leg = f"fwd-{run_id}-1"
    room = rtc.Room()
    try:
        await lkapi.room.create_room(api.CreateRoomRequest(name=room_name))
        token = (
            api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
            .with_identity("eval-bot")
            .with_grants(api.VideoGrants(room_join=True, room=room_name))
            .to_jwt()
        )
        await room.connect(settings.livekit_url, token)
        request = api.CreateSIPParticipantRequest(
            sip_trunk_id=trunk_id,
            sip_call_to=phone,
            sip_number=args.from_number,
            room_name=room_name,
            participant_identity=leg,
            headers=headers,
            play_dialtone=False,
            wait_until_answered=True,
        )
        request.ringing_timeout.seconds = PICKUP_SECONDS
        country = country_of(phone)
        if country:
            request.destination.CopyFrom(api.Destination(country=country.upper()))
        try:
            await lkapi.sip.create_sip_participant(request)
        except Exception:
            return Row(expect, "not_answered", None)
        picked_up = time.monotonic()
        verdict = await detect(
            room, uuid.uuid4(), leg, org_cfgs=None, language=args.language
        )
        return Row(expect, verdict, round(time.monotonic() - picked_up, 2))
    finally:
        try:
            await room.disconnect()
        except Exception:
            pass
        try:
            await lkapi.room.delete_room(api.DeleteRoomRequest(room=room_name))
        except Exception:
            pass
        await lkapi.aclose()


async def run(
    calls: list[tuple[str, str]],
    args: argparse.Namespace,
    measure: Callable[..., object] = measure_one,
) -> list[Row]:
    rows: list[Row] = []
    for n, (phone, expect) in enumerate(calls, 1):
        row = await measure(phone, expect, args)
        rows.append(row)
        print(f"call {n}/{len(calls)}: {expect} -> {row.verdict}", flush=True)
    return rows


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        calls = load_phones(args.phones.read_text())
    except (OSError, PhonesError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(WARNING)
    rows = asyncio.run(run(calls, args))
    args.out.write_text(json.dumps([asdict(r) for r in rows], indent=2) + "\n")
    print(render(score(rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
