"""The calendar requests the booking tools make, through Nango's proxy.

One small adapter per calendar, each on the account's main calendar:

* Google Calendar (Nango ``google-calendar``): ``POST /calendar/v3/freeBusy``
  for busy times, ``POST /calendar/v3/calendars/primary/events`` to book.
  Reference: https://developers.google.com/workspace/calendar/api/v3/reference
* Outlook Calendar (Nango ``outlook``, Microsoft Graph): ``GET
  /v1.0/me/calendarView`` for busy times, ``POST /v1.0/me/events`` to book.
  Reference: https://learn.microsoft.com/en-us/graph/api/user-post-events

Times go to and come from the calendars in UTC. A booking carries Hail's own
key (Google: the event ``id``; Graph: ``transactionId``), so a retried
booking finds the event it made instead of booking twice. No attendee is
added: the calendar would email an address nobody proved.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from html import escape
from typing import Final, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hailhq.core.integrations import nango
from hailhq.core.integrations.tool_types import ToolError
from hailhq.core.models import IntegrationConnection

__all__ = [
    "MAX_AHEAD",
    "PROVIDERS",
    "Booking",
    "Busy",
    "CalendarError",
    "TooManyEvents",
    "account_name",
    "booking",
    "booking_key",
    "busy_times",
    "calendar_zone",
    "create_event",
    "event_id",
    "overlaps",
]

CalendarProvider = Literal["google_calendar", "outlook_calendar"]
PROVIDERS: Final[tuple[CalendarProvider, ...]] = ("google_calendar", "outlook_calendar")

# Graph pages through calendarView; this many pages of PAGE_SIZE events is
# more than a two-week range holds.
PAGE_SIZE: Final = 100
MAX_PAGES: Final = 5
GRAPH_HOST: Final = "graph.microsoft.com"
# Graph's showAs values that leave the time free for a booking.
FREE_SHOW_AS: Final = frozenset({"free", "workingElsewhere"})


class CalendarError(ToolError):
    """The calendar answered, but not with what Hail asked for."""


class TooManyEvents(CalendarError):
    """The range holds more events than Hail reads (MAX_PAGES pages)."""


@dataclass(frozen=True)
class Busy:
    start: datetime  # UTC
    end: datetime  # UTC


@dataclass(frozen=True)
class Booking:
    """An event Hail booked earlier with the same key."""

    cancelled: bool
    # When the event is now, UTC: the team may have moved it since. None when
    # the calendar gives no time of day (an all-day event).
    start: datetime | None = None
    end: datetime | None = None
    # The first day of an all-day event, else None.
    day: date | None = None


def event_id(key: str) -> str:
    """Hail's id for the booking with ``key``. Google's event ids allow only
    the letters a to v and digits (base32hex), 5 to 1024 characters: a hex
    digest fits. Graph's ``transactionId`` takes any string."""
    return "hail" + hashlib.sha256(key.encode()).hexdigest()[:40]


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


def _rfc3339(value: datetime) -> str:
    return _utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _graph_time(value: datetime) -> str:
    # Graph's dateTimeTimeZone: a local time with no offset, and its zone.
    return _utc(value).strftime("%Y-%m-%dT%H:%M:%S")


def _parse(value: object, *, graph: bool = False) -> datetime:
    """A time from the calendar, in UTC. Graph sends UTC with no offset and
    up to seven decimals (``2027-01-12T15:00:00.0000000``)."""
    if not isinstance(value, str) or not value:
        raise CalendarError("a time is missing")
    text = value.replace("Z", "+00:00")
    if graph and "." in text:
        head, _, tail = text.partition(".")
        digits = "".join(c for c in tail if c.isdigit())
        text = f"{head}.{digits[:6]}{tail[len(digits):]}"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return _utc(parsed)


async def _send(
    conn: IntegrationConnection,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json: dict | None = None,
) -> object:
    return await nango.proxy(
        method,
        path,
        connection_id=conn.nango_connection_id,
        integration_key=conn.nango_integration,
        params=params,
        json=json,
    )


# --- Google Calendar ------------------------------------------------------


async def _google_busy(
    conn: IntegrationConnection, start: datetime, end: datetime, _zone: tzinfo
) -> list[Busy]:
    data = await _send(
        conn,
        "POST",
        "/calendar/v3/freeBusy",
        json={
            "timeMin": _rfc3339(start),
            "timeMax": _rfc3339(end),
            "items": [{"id": "primary"}],
        },
    )
    calendars = data.get("calendars") if isinstance(data, dict) else None
    primary = calendars.get("primary") if isinstance(calendars, dict) else None
    if not isinstance(primary, dict) or primary.get("errors"):
        raise CalendarError("Google did not return the calendar's busy times")
    return [
        Busy(_parse(b.get("start")), _parse(b.get("end")))
        for b in primary.get("busy") or []
        if isinstance(b, dict)
    ]


async def _google_booking(conn: IntegrationConnection, key: str) -> Booking | None:
    try:
        data = await _send(
            conn, "GET", f"/calendar/v3/calendars/primary/events/{event_id(key)}"
        )
    except nango.NangoError as exc:
        if exc.status in (404, 410):
            return None
        raise
    if not isinstance(data, dict):
        return None
    times = [(data.get(k) or {}).get("dateTime") for k in ("start", "end")]
    start, end = map(_parse, times) if all(times) else (None, None)
    day = (data.get("start") or {}).get("date")
    return Booking(
        data.get("status") == "cancelled",
        start,
        end,
        date.fromisoformat(day) if day else None,
    )


async def _google_create(
    conn: IntegrationConnection,
    key: str,
    start: datetime,
    end: datetime,
    title: str,
    description: str,
) -> None:
    await _send(
        conn,
        "POST",
        "/calendar/v3/calendars/primary/events",
        json={
            "id": event_id(key),
            "summary": title,
            # Google reads a description as HTML: the person's own words must
            # show as text, never as a link or markup in the team's calendar.
            "description": escape(description, quote=False),
            "start": {"dateTime": _rfc3339(start)},
            "end": {"dateTime": _rfc3339(end)},
        },
    )


async def _google_account(conn: IntegrationConnection) -> str:
    data = await _send(conn, "GET", "/oauth2/v2/userinfo")
    return str(data.get("email") or "") if isinstance(data, dict) else ""


# --- Outlook Calendar (Microsoft Graph) ------------------------------------


async def _graph_events(
    conn: IntegrationConnection, start: datetime, end: datetime
) -> list[dict]:
    """The events in the range, from every page. Raises TooManyEvents past
    MAX_PAGES: a time never reads as free when its page was not read."""
    path = "/v1.0/me/calendarView"
    params: dict[str, str] | None = {
        "startDateTime": _rfc3339(start),
        "endDateTime": _rfc3339(end),
        "$select": "start,end,showAs,isCancelled,isAllDay,transactionId",
        "$top": str(PAGE_SIZE),
    }
    events: list[dict] = []
    for _ in range(MAX_PAGES):
        data = await _send(conn, "GET", path, params=params)
        if not isinstance(data, dict):
            raise CalendarError("Microsoft did not return the calendar's events")
        events.extend(e for e in data.get("value") or [] if isinstance(e, dict))
        link = data.get("@odata.nextLink")
        if not isinstance(link, str):
            break
        parts = urlsplit(link)
        # Only ever Graph itself: the proxy adds the host.
        if parts.hostname != GRAPH_HOST:
            raise CalendarError("Microsoft sent a page link to another host")
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        params = None
    else:
        raise TooManyEvents("the calendar holds too many events in this range")
    return events


def _graph_span(event: dict, zone: tzinfo) -> Busy:
    """An event's busy time. An all-day event is a whole local day (or
    days): Graph sends its dates as midnight with no zone, which read as UTC
    would shift the day by the business's offset."""
    start = _parse((event.get("start") or {}).get("dateTime"), graph=True)
    end = _parse((event.get("end") or {}).get("dateTime"), graph=True)
    if event.get("isAllDay"):
        start = datetime.combine(start.date(), time(0), zone)
        end = datetime.combine(end.date(), time(0), zone)
    return Busy(_utc(start), _utc(end))


async def _graph_busy(
    conn: IntegrationConnection, start: datetime, end: datetime, zone: tzinfo
) -> list[Busy]:
    # An all-day event can start before the range in UTC and still cover it
    # locally: ask for a day more on each side, then keep what overlaps.
    events = await _graph_events(
        conn, start - timedelta(days=1), end + timedelta(days=1)
    )
    spans = [
        _graph_span(e, zone)
        for e in events
        if not e.get("isCancelled") and e.get("showAs") not in FREE_SHOW_AS
    ]
    return [b for b in spans if b.start < end and start < b.end]


async def _graph_booking(
    conn: IntegrationConnection, key: str, start: datetime, end: datetime
) -> Booking | None:
    mine = [
        e
        for e in await _graph_events(conn, start, end)
        if e.get("transactionId") == event_id(key)
    ]
    if not mine:
        return None
    held = [e for e in mine if not e.get("isCancelled")]
    if not held:
        return Booking(cancelled=True)
    span = _graph_span(held[0], timezone.utc)
    if held[0].get("isAllDay"):
        return Booking(False, day=span.start.date())
    return Booking(False, span.start, span.end)


async def _graph_create(
    conn: IntegrationConnection,
    key: str,
    start: datetime,
    end: datetime,
    title: str,
    description: str,
) -> None:
    await _send(
        conn,
        "POST",
        "/v1.0/me/events",
        json={
            "subject": title,
            "body": {"contentType": "text", "content": description},
            "start": {"dateTime": _graph_time(start), "timeZone": "UTC"},
            "end": {"dateTime": _graph_time(end), "timeZone": "UTC"},
            "transactionId": event_id(key),
        },
    )


async def _graph_account(conn: IntegrationConnection) -> str:
    data = await _send(
        conn, "GET", "/v1.0/me", params={"$select": "mail,userPrincipalName"}
    )
    if not isinstance(data, dict):
        return ""
    return str(data.get("mail") or data.get("userPrincipalName") or "")


# --- One interface ----------------------------------------------------------


def _google(conn: IntegrationConnection) -> bool:
    return conn.provider == "google_calendar"


async def busy_times(
    conn: IntegrationConnection, start: datetime, end: datetime, zone: tzinfo
) -> list[Busy]:
    """The busy times on the main calendar between ``start`` and ``end``,
    sorted. ``zone`` is the business's: Outlook's all-day events are its
    local days (Google's free/busy places them itself)."""
    busy = _google_busy if _google(conn) else _graph_busy
    found = await busy(conn, start, end, zone)
    return sorted(found, key=lambda b: (b.start, b.end))


async def booking(
    conn: IntegrationConnection, key: str, start: datetime, end: datetime
) -> Booking | None:
    """The event booked earlier with ``key``, or None."""
    if _google(conn):
        return await _google_booking(conn, key)
    return await _graph_booking(conn, key, start, end)


async def create_event(
    conn: IntegrationConnection,
    key: str,
    start: datetime,
    end: datetime,
    title: str,
    description: str,
) -> None:
    """Book ``start`` to ``end`` on the main calendar. Google refuses a
    second event with the same key (409)."""
    create = _google_create if _google(conn) else _graph_create
    await create(conn, key, start, end, title, description)


async def calendar_zone(conn: IntegrationConnection) -> tzinfo | None:
    """The main calendar's own time zone, for a business with no number
    whose zone is known (a US toll-free number, an email-only agent). Google
    gives it with any event list (``timeZone``), under the scope the tools
    already have. Outlook is not asked: its mailbox setting needs another
    scope and usually holds a Windows zone name."""
    if not _google(conn):
        return None
    data = await _send(
        conn,
        "GET",
        "/calendar/v3/calendars/primary/events",
        params={"maxResults": "1"},
    )
    name = data.get("timeZone") if isinstance(data, dict) else None
    if not isinstance(name, str) or not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


async def account_name(conn: IntegrationConnection) -> str:
    """The calendar account's email address, as the customer knows it."""
    return await (_google_account if _google(conn) else _graph_account)(conn)


def booking_key(
    channel: str, conversation_id: uuid.UUID, start: datetime, minutes: int
) -> str:
    """One booking per conversation (the call, or the text or email being
    answered), start and length: a retried tool call has the same key.
    Never the person's number or address alone: caller ID can be faked, and
    a match would tell a stranger that someone booked that time."""
    return f"{channel}:{conversation_id}:{_rfc3339(start)}:{minutes}"


def overlaps(busy: list[Busy], start: datetime, end: datetime) -> bool:
    return any(b.start < end and start < b.end for b in busy)


# Anything later than this is not a real appointment request.
MAX_AHEAD: Final = timedelta(days=366)
