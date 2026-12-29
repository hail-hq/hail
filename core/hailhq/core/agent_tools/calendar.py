"""Calendar tools: see when the business is busy, and book an appointment.

One pair of tools per connected calendar (``integrations.calendar.PROVIDERS``):
``<provider>_find_times`` and ``<provider>_book``. Opt-in like every
integration tool: an agent gets one only when ``agents.integration_tools``
names it, and it runs only while the workspace is connected, the plan
includes integrations and Nango is set up (``store.usable_connection``).

Times are shown in the business's time zone: the zone of its phone number in
the conversation (the clock section of the prompt uses the same one), else
the calendar's own zone (Google). The model gives a start in that local
time, so a day the clocks change books the hour it offered. Every time
carries its UTC offset. With neither zone, the times show in UTC, the agent
is told to ask which zone the person means, and a booking needs that zone's
name: Hail works out its offset for the day. A failed read of the calendar's zone fails both tools, so they
never read times in two zones. The booking carries the person's
phone number or email address from the conversation (``store.
conversation_person``), never one the model gives.

A booking needs the person's own phone number or a verified email address. It
holds a lock per calendar, checks the time is still free, and carries a key
made of the conversation, the start and the length: a retried tool call
finds the event it made and never books twice. The key never rests on the
person's number alone (caller ID can be faked): a time booked in another
conversation reads as taken, never as booked or cancelled.

A text or email reply that fails after a booking runs the model again with no
memory of it. Each booking is noted on the message first (``store.
note_booking``), so the new run is told what is already booked for the person
and cannot book them a second time.

``execute`` never raises: a calendar or Nango failure comes back as one short
sentence for the model.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Collection
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hailhq.core.agent_tools.spec import Refusal, ToolContext, ToolSpec
from hailhq.core.db import independent_session_scope, key_lock, session_scope
from hailhq.core.handover import unlink_keep_numbers
from hailhq.core.integrations import calendar, nango
from hailhq.core.integrations.store import (
    Person,
    Where,
    business_numbers,
    conversation_person,
    message_bookings,
    note_booking,
    usable_connection,
)
from hailhq.core.models import IntegrationConnection
from hailhq.core.prompts import number_with_one_zone, number_zone
from hailhq.core.schemas import HTTP_TOOL_TIMEOUT_MAX
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["SPECS", "book_tool", "booked_note", "find_tool", "integration_tool_specs"]

logger = logging.getLogger("hailhq.core.agent_tools")

NAMES: Final[dict[str, str]] = {
    "google_calendar": "Google Calendar",
    "outlook_calendar": "Outlook Calendar",
}
MAX_DAYS: Final = 14
DEFAULT_MINUTES: Final = 30
MIN_MINUTES: Final = 5
MAX_MINUTES: Final = 480
TITLE_CHARS: Final = 120
NOTE_CHARS: Final = 1000
# All of one tool run's calendar requests together, as for a customer API
# tool (the reply budget).
RUN_SECONDS: Final = HTTP_TOOL_TIMEOUT_MAX
# Time a booking request needs at least, so it is never cut off unsent while
# the agent is told it may be saved.
WRITE_SECONDS: Final = 4.0
SIGN_IN_STATUSES: Final = frozenset({401, 403})

FAILED = Refusal("The calendar could not be reached. Try again later.")
SIGN_IN_REFUSED = Refusal(
    "The calendar refused the workspace's sign-in, so nothing was booked. Take "
    "the person's request and say the team will confirm the time."
)
SIGN_IN_REFUSED_READ = Refusal(
    "The calendar refused the workspace's sign-in, so its free times cannot "
    "be shown. Take the person's request and say the team will confirm a time."
)
BAD_DATE = Refusal("Give the first day as YYYY-MM-DD.")
BAD_START = Refusal(
    "Give the start as a local date and time, for example 2027-01-12T10:00."
)
NEEDS_ZONE = Refusal(
    "The business's time zone is not known. Ask which time zone the person "
    "means, then book again with its name in time_zone, for example "
    "America/New_York, and the start in that zone's local time."
)
OTHER_ZONE = Refusal(
    "Nothing was booked: the start is read in the business's local time "
    "({offset} that day), not in the zone in time_zone. Work out that same "
    "moment in the business's local time, then book again without time_zone."
)
UNKNOWN_ZONE_NOTE = (
    "The business's time zone is not known: these times are in UTC. Ask "
    "which time zone the person means before you offer a time. When you "
    "book, give that zone's name in time_zone and the start in its local time."
)
SKIPPED = Refusal(
    "That time does not exist on that day: the clocks move forward then. "
    "Offer another time."
)
BAD_MINUTES = Refusal(f"Give a length from {MIN_MINUTES} to {MAX_MINUTES} minutes.")
PAST = Refusal("That time has already passed. Offer a later time.")
TOO_FAR = Refusal("That time is too far ahead. Offer a time within the next year.")
TOO_MANY = Refusal(
    "The calendar has too many events in these days to read. Check fewer days."
)
TAKEN = Refusal(
    "That time is no longer free. Check the calendar again and offer another time."
)
CANCELLED = Refusal(
    "That time was booked earlier in this conversation and the team then "
    "cancelled it. Offer another time."
)
UNKNOWN_PERSON = Refusal(
    "Nothing was booked: there is no phone number or email address for this "
    "person, so the team could not reach them. Take their request and say the "
    "team will confirm the time."
)
UNVERIFIED_SENDER = Refusal(
    "Nothing was booked: the sender's address could not be confirmed. Take "
    "their request and say the team will confirm the time."
)
REFUSED = Refusal(
    "The calendar did not accept the booking. Take the person's request and "
    "say the team will confirm the time."
)
ALREADY_BOOKED = (
    "You already booked for this person, from this same message: {when}. That "
    "time shows as busy because it is theirs. Do not book again. Tell them it is "
    "booked; if they asked for anything else, say the team will confirm it."
)
MAYBE_BOOKED = (
    "The calendar did not answer in time, so the booking may be saved. Do not "
    "book again. Tell the person the team will confirm the time."
)
# The same two, for a booking an earlier message of the conversation made: a
# reply sees the texts or emails before it, never the tool results.
EARLIER_BOOKED = (
    "Earlier in this conversation you booked for this person: {when}. The "
    "booking is saved. That time shows as taken because it is theirs. Never say "
    "it was not booked. If they want to change or cancel it, do not book again: "
    "unless your instructions say how, take the change and say the team will do "
    "it. Book again only for one more appointment they ask for."
)
# Not every calendar says which: a moved event is looked for at its old time.
EARLIER_GONE = (
    "Earlier in this conversation you tried to book for this person: {when}. It "
    "is not in the calendar at that time now: the team moved or cancelled it, or "
    "it was never saved. If they ask about it, say the team will confirm it."
)
# Kept before the request is sent, so the calendar may also have refused it.
EARLIER_MAYBE_BOOKED = (
    "Earlier in this conversation you tried to book a time for this person. The "
    "calendar does not answer now, so nobody can check if it is saved. Stand by "
    "what you told them then, and do not book that time again. If they ask, say "
    "the team will confirm it."
)


def find_tool(provider: str) -> str:
    return f"{provider}_find_times"


def book_tool(provider: str) -> str:
    return f"{provider}_book"


async def _unbound(_ctx: ToolContext, _args: dict[str, Any]) -> str:
    # Never runs: integration_tool_specs binds each tool to its conversation.
    return FAILED


async def _never(_org: Any, _session: AsyncSession) -> bool:
    return False


async def _connected(_org: Any, _session: AsyncSession) -> bool:
    return True


def _specs(provider: str) -> tuple[ToolSpec, ToolSpec]:
    name = NAMES[provider]
    find = ToolSpec(
        name=find_tool(provider),
        description=(
            f"See when the business's {name} is busy, so you offer only free "
            "times. Give the first day and how many days to check. Returns the "
            "busy times in the business's time zone; every other time is "
            "free. Offer times inside the hours your instructions give."
        ),
        parameters={
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "The first day, YYYY-MM-DD, in the business's time zone.",
                },
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_DAYS,
                    "description": "How many days to check, from the first day. Default 1.",
                },
            },
            "required": ["start_date"],
        },
        risk_tier="customer_api",
        is_available=_never,
        execute=_unbound,
        reads_only=True,
    )
    book = ToolSpec(
        name=book_tool(provider),
        description=(
            f"Book an appointment in the business's {name} for the person you "
            "are talking to, once they agreed to one day and time that is free. "
            "Their phone number or email address is added for you: do not ask "
            "for it."
        ),
        parameters={
            "type": "object",
            "properties": {
                "start": {
                    "type": "string",
                    "description": (
                        "Start in the business's local time, as the busy "
                        "times show it, for example 2027-01-12T10:00. Leave "
                        "out the UTC offset: Hail adds the right one, also on "
                        "a day the clocks change. Only when the busy times "
                        "say the business's time zone is not known: the "
                        "local time of the zone in time_zone."
                    ),
                },
                "time_zone": {
                    "type": "string",
                    "description": (
                        "Only when the busy times say the business's time "
                        "zone is not known: the person's time zone name, for "
                        "example America/New_York. Hail works out its offset "
                        "for that day."
                    ),
                },
                "minutes": {
                    "type": "integer",
                    "minimum": MIN_MINUTES,
                    "maximum": MAX_MINUTES,
                    "description": f"Length in minutes. Default {DEFAULT_MINUTES}.",
                },
                "reason": {
                    "type": "string",
                    "maxLength": TITLE_CHARS,
                    "description": "What the appointment is for, in a few words.",
                },
                "name": {
                    "type": "string",
                    "maxLength": TITLE_CHARS,
                    "description": "The person's name, as they gave it.",
                },
                "note": {
                    "type": "string",
                    "maxLength": NOTE_CHARS,
                    "description": "Anything else the team should know.",
                },
            },
            "required": ["start", "reason"],
        },
        risk_tier="customer_api",
        is_available=_never,
        execute=_unbound,
    )
    return find, book


SPECS: Final[tuple[ToolSpec, ...]] = tuple(
    spec for provider in calendar.PROVIDERS for spec in _specs(provider)
)
_PROVIDER_OF: Final[dict[str, str]] = {
    tool: provider
    for provider in calendar.PROVIDERS
    for tool in (find_tool(provider), book_tool(provider))
}


def _text(args: dict, key: str, chars: int) -> str:
    return " ".join(str(args.get(key) or "").split())[:chars]


def _zone_label(at: datetime) -> str:
    offset = at.strftime("%z")
    return f"UTC{offset[:3]}:{offset[3:]}"


def _when(at: datetime) -> str:
    """``at`` (local) as the model says it: weekday, date, time, offset."""
    return f"{at:%A} {at:%Y-%m-%d} at {at:%H:%M} ({_zone_label(at)})"


def _day_lines(
    busy: list[calendar.Busy], first: date, days: int, zone: tzinfo
) -> list[str]:
    lines = []
    for n in range(days):
        day = first + timedelta(days=n)
        start = datetime.combine(day, time(0), zone)
        end = datetime.combine(day + timedelta(days=1), time(0), zone)
        parts = []
        for b in busy:
            if b.start < end and start < b.end:
                a = max(b.start.astimezone(zone), start)
                z = min(b.end.astimezone(zone), end)
                parts.append(f"{a:%H:%M} to {'24:00' if z == end else f'{z:%H:%M}'}")
        # On a day the clocks change, the offset at its end differs.
        late = (end - timedelta(seconds=1)).astimezone(zone)
        offsets = _zone_label(start)
        if late.utcoffset() != start.utcoffset():
            offsets += f", then {_zone_label(late)}: clocks change this day"
        label = f"{start:%A} {day:%Y-%m-%d} ({offsets})"
        lines.append(f"- {label}: " + (", ".join(parts) or "nothing busy"))
    return lines


@dataclasses.dataclass
class _Run:
    """One tool run: what it acts on, and how far it got."""

    conn: IntegrationConnection
    person: Person
    where: Where
    zone: tzinfo
    deadline: float
    sent: bool = False
    # False: neither the number nor the calendar gave a zone, so ``zone`` is
    # UTC only as a label. A start with no offset is then refused.
    zone_known: bool = True
    # The bookings this reply run sent itself (keys): not news to its model.
    mine: set[str] = dataclasses.field(default_factory=set)

    def time_to_write(self) -> bool:
        return self.deadline - asyncio.get_running_loop().time() >= WRITE_SECONDS


async def _already_booked(
    where: Where,
    zone: tzinfo,
    current: IntegrationConnection | None = None,
    mine: Collection[str] = (),
    told: str = ALREADY_BOOKED,
    gone: set[datetime] | None = None,
    coming: bool = False,
) -> Refusal | None:
    """What an earlier, failed run of this same reply booked, or None: on any
    of the workspace's calendars, since the new run may pick another one. The
    calendar decides: a noted booking it does not hold (never sent, or
    cancelled by the team) does not count. ``current`` is the connection the
    caller already has, ``mine`` the bookings this run made itself, ``told``
    the words for what was found. ``gone`` gets the noted starts a calendar
    was asked for and does not hold. ``coming``: leave out a booking that is
    already over."""
    now = datetime.now(timezone.utc)
    found = []
    held: set[datetime] = set()
    missing: set[datetime] = set()
    for provider in calendar.PROVIDERS:
        # Its own pool: a booking already holds a connection for its lock.
        async with independent_session_scope() as db:
            noted = [
                (start, minutes)
                for start, minutes in await message_bookings(db, where, provider)
                if calendar.booking_key(where.channel, where.id, start, minutes)
                not in mine
            ]
            if not noted:
                continue
            conn = current
            if conn is None or provider != conn.provider:
                conn = await usable_connection(db, where.organization_id, provider)
        if conn is None:
            continue  # disconnected since: nothing left to ask
        for start, minutes in noted:
            key = calendar.booking_key(where.channel, where.id, start, minutes)
            end = start + timedelta(minutes=minutes)
            event = await calendar.booking(conn, key, start, end)
            if event is None or event.cancelled:
                missing.add(start)
                continue
            held.add(start)
            if event.day and event.day != start.astimezone(zone).date():
                if coming and event.day < now.astimezone(zone).date():
                    continue
                found.append(f"{event.day:%A} {event.day:%Y-%m-%d}, with no time set")
                continue
            if event.start and event.end:
                # Where the team has it now, never the time first booked.
                start = event.start
                minutes = int((event.end - event.start).total_seconds() // 60)
            if coming and start <= now:
                continue
            found.append(f"{_when(start.astimezone(zone))}, {minutes} minutes")
    if gone is not None:
        # A start refused at one length can be booked at another.
        gone |= missing - held
    return Refusal(told.format(when="; ".join(found))) if found else None


async def _find(run: _Run, args: dict[str, Any]) -> str:
    try:
        first = date.fromisoformat(str(args.get("start_date") or "").strip())
    except ValueError:
        return BAD_DATE
    try:
        days = int(args.get("days") or 1)
    except (TypeError, ValueError):
        days = 1
    days = max(1, min(MAX_DAYS, days))
    start = datetime.combine(first, time(0), run.zone)
    end = datetime.combine(first + timedelta(days=days), time(0), run.zone)
    try:
        busy = await calendar.busy_times(run.conn, start, end, run.zone)
    except calendar.TooManyEvents:
        return TOO_MANY
    already = await _already_booked(run.where, run.zone, run.conn, run.mine)
    today = datetime.now(run.zone)
    today_zone = "the business's time zone" if run.zone_known else "UTC"
    return "\n".join(
        [
            # The zone can differ from the prompt's clock (no number with one
            # zone): today's date here keeps "tomorrow" on the right day.
            # With no known zone it is the UTC date, and says so.
            f"Today is {today:%A} {today:%Y-%m-%d} in {today_zone}.",
            *([] if run.zone_known else [UNKNOWN_ZONE_NOTE]),
            *([already] if already else []),
            "Busy times on the business's calendar. Every other time is free:",
            *_day_lines(busy, first, days, run.zone),
        ]
    )


def _given(value: object) -> datetime | None:
    """The start as the model wrote it, with its offset if it gave one."""
    text = str(value or "").strip()
    # A date alone would read as midnight: a time nobody agreed to.
    if "T" not in text.upper() and " " not in text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _named_zone(value: object) -> tzinfo | None:
    """A place's time zone by its name (America/New_York), or None. A bare
    abbreviation (EST) or a fixed offset (UTC, Etc/GMT+5) is refused: it
    never moves for summer time, so a summer date would book an hour off."""
    name = str(value or "").strip()
    if not name or len(name) > 64 or "/" not in name or name.startswith("Etc/"):
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _start(value: object, zone: tzinfo) -> datetime | Refusal:
    at = _given(value)
    if at is None:
        return BAD_START
    # A time with no offset is the business's local time. Kept in UTC from
    # here: adding minutes to a local time adds wall-clock minutes, so a
    # booking across a clock change would get the wrong length.
    if at.tzinfo is None:
        local = at
        at = at.replace(tzinfo=zone)
        # A time the clocks skip (02:30 the night they move forward) does
        # not exist: it would book the hour after, a time nobody agreed to.
        if at.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != local:
            return SKIPPED
    return at.astimezone(timezone.utc)


def _description(run: _Run, args: dict[str, Any]) -> str:
    """What Hail knows first, then the person's own words: one labeled line
    each, with no link, since the team trusts its calendar."""
    person = run.person
    phone = person.phone or (person.linked if person.email else None)
    email = person.email or (person.linked if person.phone else None)
    channel = {"call": "a call", "sms": "a text", "email": "an email"}[
        run.where.channel
    ]
    lines = []
    if phone:
        lines.append(f"Phone: {phone}")
    if email:
        lines.append(f"Email: {email}")
    lines += [f"Booked by your AI agent on {channel}.", "", "In their words"]
    for label, key, chars in (
        ("Name", "name", TITLE_CHARS),
        ("Reason", "reason", TITLE_CHARS),
        ("Note", "note", NOTE_CHARS),
    ):
        if words := unlink_keep_numbers(_text(args, key, chars)):
            lines.append(f"{label}: {words}")
    return "\n".join(lines)


def _title(run: _Run, args: dict[str, Any]) -> str:
    who = _text(args, "name", TITLE_CHARS) or run.person.name or run.person.phone
    reason = _text(args, "reason", TITLE_CHARS) or "Appointment"
    title = f"{reason}: {who}" if who else reason
    return unlink_keep_numbers(title)[:TITLE_CHARS]


def _who(person: Person) -> str | None:
    """The person's own phone number or email address from the conversation,
    the detail the team's follow-up uses."""
    return person.phone or person.email


async def _book(run: _Run, args: dict[str, Any]) -> str:
    # With no known business zone, the person's zone by name: Hail works out
    # its offset on that day, so a summer date never gets a winter offset.
    zone = run.zone
    if not run.zone_known:
        named = _named_zone(args.get("time_zone"))
        if named is None:
            return NEEDS_ZONE
        zone = named
    # An offset the model wrote can be the wrong season's (copied from
    # another day's busy times): the start is the zone's local time, and Hail
    # adds the offset of that day. With a known zone as with a named one.
    given = _given(args.get("start"))
    if (
        given is not None
        and given.tzinfo is not None
        and given.astimezone(zone).utcoffset() != given.utcoffset()
    ):
        return BAD_START
    start = _start(args.get("start"), zone)
    if isinstance(start, Refusal):
        return start
    if run.zone_known:
        # The start may be in the zone the model named ("10 Eastern"): read
        # as the business's local time, it would book another hour.
        # A zone Hail cannot read ("EST", "Eastern") may be another one too.
        asked = str(args.get("time_zone") or "").strip()
        named = _named_zone(asked)
        local = start.astimezone(zone)
        if asked and (
            named is None or start.astimezone(named).utcoffset() != local.utcoffset()
        ):
            return Refusal(OTHER_ZONE.format(offset=_zone_label(local)))
    try:
        minutes = int(args.get("minutes") or DEFAULT_MINUTES)
    except (TypeError, ValueError):
        return BAD_MINUTES
    if not MIN_MINUTES <= minutes <= MAX_MINUTES:
        return BAD_MINUTES
    now = datetime.now(timezone.utc)
    if start <= now:
        return PAST
    if start - now > calendar.MAX_AHEAD:
        return TOO_FAR
    if run.person.unverified_email:
        return UNVERIFIED_SENDER
    who = _who(run.person)
    if who is None:
        # Nobody could confirm or move the appointment with them.
        return UNKNOWN_PERSON
    end = start + timedelta(minutes=minutes)
    key = calendar.booking_key(run.where.channel, run.where.id, start, minutes)
    # Read back in the zone the start was given in, never in a UTC label.
    booked = f"Booked: {_when(start.astimezone(zone))}, {minutes} minutes."
    # One booking at a time per calendar, across calls, texts and replicas:
    # two people agreeing to the same free time never both get it.
    async with session_scope() as db:
        await key_lock(db, f"calendar:{run.conn.organization_id}:{run.conn.provider}")
        earlier = await calendar.booking(run.conn, key, start, end)
        if earlier is not None:
            return CANCELLED if earlier.cancelled else booked
        already = await _already_booked(run.where, zone, run.conn, run.mine)
        if already is not None:
            return already
        # The zone the start was given in: an Outlook all-day event then
        # covers the person's whole day, never a UTC day.
        busy = await calendar.busy_times(run.conn, start, end, zone)
        if calendar.overlaps(busy, start, end):
            return TAKEN
        if not run.time_to_write():
            return FAILED
        # Before the request: a run cut off during it must still tell the next.
        async with independent_session_scope() as notes:
            await note_booking(notes, run.where, run.conn.provider, start, minutes)
        run.mine.add(key)
        run.sent = True
        try:
            await calendar.create_event(
                run.conn, key, start, end, _title(run, args), _description(run, args)
            )
        except nango.NangoError as exc:
            if exc.status == 409:
                # Google: an event with this key exists (a retry that crossed).
                earlier = await calendar.booking(run.conn, key, start, end)
                if earlier is not None:
                    return CANCELLED if earlier.cancelled else booked
            if exc.status in SIGN_IN_STATUSES or _unclear(exc):
                raise
            # The calendar turned it down, or it never left: nothing booked.
            run.sent = False
            if 400 <= exc.status < 500 and exc.status != 429:
                logger.warning(
                    "%s: calendar refused the booking (%s)", run.where.id, exc.status
                )
                return REFUSED
            return FAILED
    return booked


def _unclear(exc: nango.NangoError) -> bool:
    """No clear answer after the request may have reached the calendar."""
    return (exc.status == 0 and exc.sent) or exc.status >= 500


_RUNS: Final = {"find": _find, "book": _book}


def _refusal(exc: nango.NangoError, read: bool) -> str:
    if exc.status in SIGN_IN_STATUSES and nango.refused_hail_key(exc):
        logger.error("calendar: Nango refused Hail's key (%s)", exc.status)
        return FAILED
    if exc.status in SIGN_IN_STATUSES:
        logger.warning("calendar: the sign-in was refused (%s): reconnect", exc.status)
        return SIGN_IN_REFUSED_READ if read else SIGN_IN_REFUSED
    return FAILED


async def _number_zone(db: AsyncSession, where: Where) -> tzinfo | None:
    """The zone of the business's number, the one the prompt's clock uses."""
    now = datetime.now(timezone.utc)
    number = number_with_one_zone(await business_numbers(db, where), now)
    return number_zone(number, now)


def earlier_gone(starts: Collection[datetime], zone: tzinfo) -> str | None:
    """``EARLIER_GONE`` with the times still to come it is about, or None:
    another booking of the conversation can still be there."""
    now = datetime.now(timezone.utc)
    coming = sorted(start for start in starts if start > now)
    if not coming:
        return None
    when = "; ".join(_when(start.astimezone(zone)) for start in coming)
    return EARLIER_GONE.format(when=when)


async def booked_note(where: Where, *, earlier: bool = False) -> str | None:
    """What an earlier, failed run of this reply booked, for a new run that
    gets no calendar tools to learn it from (an email reply after a tool
    send). Its times are in the zone the failed run booked in: the number's,
    else the calendar's own. When the calendar cannot say, the note says the
    booking may be saved. Never raises: without the note the reply still
    goes. ``earlier``: ``where`` is an earlier message of the conversation,
    already answered."""
    noted = False
    try:
        async with asyncio.timeout(RUN_SECONDS):
            conns: list[IntegrationConnection] = []
            unread = False
            async with session_scope() as db:
                for provider in calendar.PROVIDERS:
                    if not await message_bookings(db, where, provider):
                        continue
                    noted = True
                    conn = await usable_connection(db, where.organization_id, provider)
                    if conn is None:
                        unread = True
                    else:
                        conns.append(conn)
                if not noted:
                    return None
                zone = await _number_zone(db, where)
            for conn in conns:
                zone = zone or await _calendar_zone(conn)
            if not earlier:
                return await _already_booked(where, zone or timezone.utc)
            gone: set[datetime] = set()
            found = await _already_booked(
                where,
                zone or timezone.utc,
                told=EARLIER_BOOKED,
                gone=gone,
                coming=True,
            )
            # Disconnected since: nobody looked, so it is not known to be gone.
            unknown = EARLIER_MAYBE_BOOKED if unread and found is None else None
            notes = (found, earlier_gone(gone, zone or timezone.utc), unknown)
            return "\n".join(note for note in notes if note) or None
    except Exception:
        logger.warning(
            "%s %s: earlier bookings not read", where.channel, where.id, exc_info=True
        )
        if not noted:
            return None
        return EARLIER_MAYBE_BOOKED if earlier else MAYBE_BOOKED


async def _calendar_zone(conn: IntegrationConnection) -> tzinfo | None:
    """The calendar's own zone, or None when it has none. A failed read
    raises, for finding times as for booking: both tools must read times in
    the same zone, or a booking would land on another hour than the one the
    busy times showed."""
    return await calendar.calendar_zone(conn)


def _bound(spec: ToolSpec, conv: Where, mine: set[str] | None = None) -> ToolSpec:
    """``mine``: the bookings of this reply run, one set for all its tools."""
    mine = set() if mine is None else mine
    provider = _PROVIDER_OF[spec.name]
    read = spec.name == find_tool(provider)
    action = _RUNS["find" if read else "book"]

    async def execute(_ctx: ToolContext, args: dict[str, Any]) -> str:
        run: _Run | None = None
        deadline = asyncio.get_running_loop().time() + RUN_SECONDS
        try:
            async with asyncio.timeout(RUN_SECONDS):
                async with session_scope() as db:
                    conn = await usable_connection(db, conv.organization_id, provider)
                    if conn is None:
                        return FAILED
                    person = await conversation_person(
                        db, conv.organization_id, conv.channel, conv.id
                    )
                    zone = await _number_zone(db, conv)
                if zone is None:
                    zone = await _calendar_zone(conn)
                run = _Run(
                    conn,
                    person,
                    conv,
                    zone or timezone.utc,
                    deadline,
                    zone_known=zone is not None,
                    mine=mine,
                )
                return await action(run, args)
        except TimeoutError:
            logger.warning("%s %s: %s timed out", conv.channel, conv.id, spec.name)
        except nango.NangoError as exc:
            if exc.status in SIGN_IN_STATUSES:
                return _refusal(exc, read)
            logger.warning(
                "%s %s: %s failed (Nango %s)",
                conv.channel,
                conv.id,
                spec.name,
                exc.status,
            )
        except Exception:
            logger.exception("%s %s: %s failed", conv.channel, conv.id, spec.name)
        # The booking request was sent: the calendar may have saved it.
        return MAYBE_BOOKED if run is not None and run.sent else FAILED

    return dataclasses.replace(spec, execute=execute, is_available=_connected)


async def integration_tool_specs(
    session: AsyncSession, conv: Where, allowed: list[str] | None
) -> list[ToolSpec]:
    """The calendar tools ``allowed`` names, bound to ``conv``; only those of
    calendars the workspace may use now."""
    wanted = [s for s in SPECS if allowed is not None and s.name in allowed]
    out: list[ToolSpec] = []
    made: set[str] = set()
    for provider in calendar.PROVIDERS:
        mine = [s for s in wanted if _PROVIDER_OF[s.name] == provider]
        if not mine:
            continue
        if await usable_connection(session, conv.organization_id, provider) is None:
            continue
        out.extend(_bound(s, conv, made) for s in mine)
    return out
