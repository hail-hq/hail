"""The GoHighLevel requests the CRM tools make, through Nango's proxy.

API reference: https://marketplace.gohighlevel.com/docs/llms.txt (version
``v4``). A sign-in covers one business account (a "location"); its id comes
from Nango, which keeps it with the sign-in. An agency-wide sign-in has no
location and none of these requests accept it, so it is never saved
(``location_id``).

A person is found by the exact phone number or email address the CRM holds.
A contact is only ever added, never changed: ``add_contact`` runs after a
search that found nobody.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from html import escape
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hailhq.core.integrations import nango
from hailhq.core.integrations.store import Person
from hailhq.core.models import IntegrationConnection

__all__ = [
    "PROVIDER",
    "Appointment",
    "BookingCalendar",
    "Contact",
    "CrmError",
    "account_name",
    "account_zone",
    "add_contact",
    "add_note",
    "appointments",
    "book",
    "calendars",
    "find_contact",
    "free_slots",
    "location_id",
]

PROVIDER: Final = "highlevel"
# Every request names the API version it was written for.
API_VERSION: Final = "v4"
# Where the CRM shows a contact came from.
SOURCE: Final = "Hail AI agent"


class CrmError(RuntimeError):
    """The CRM answered, but not with what Hail asked for."""


@dataclass(frozen=True)
class Contact:
    id: str
    name: str


@dataclass(frozen=True)
class BookingCalendar:
    id: str
    name: str


@dataclass(frozen=True)
class Appointment:
    calendar_id: str
    title: str
    start: datetime  # UTC


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


async def _send(
    conn: IntegrationConnection,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json: dict | None = None,
) -> dict[str, Any]:
    return _dict(
        await nango.proxy(
            method,
            path,
            connection_id=conn.nango_connection_id,
            integration_key=conn.nango_integration,
            params=params,
            json=json,
            headers={"Version": API_VERSION},
        )
    )


def location_id(connection_config: dict[str, Any]) -> str:
    """The business account a sign-in covers, or "" for an agency-wide one."""
    return str(connection_config.get("locationId") or "").strip()


# A sign-in never changes its business account: a reconnect is a new Nango
# connection. Kept so a tool run does not ask Nango each time.
_locations: dict[str, str] = {}


async def _location(conn: IntegrationConnection) -> str:
    known = _locations.get(conn.nango_connection_id)
    if known:
        return known
    found = await nango.get_connection(conn.nango_connection_id, conn.nango_integration)
    location = location_id(found.connection_config)
    if not location:
        raise CrmError("the sign-in names no business account")
    _locations[conn.nango_connection_id] = location
    return location


async def _account(conn: IntegrationConnection) -> dict[str, Any]:
    data = await _send(conn, "GET", f"/locations/{await _location(conn)}")
    return _dict(data.get("location"))


async def account_name(conn: IntegrationConnection) -> str:
    """The business account's name, as the customer knows it."""
    return str((await _account(conn)).get("name") or "")


async def account_zone(conn: IntegrationConnection) -> tzinfo:
    """The business account's time zone. The CRM shows and books every time
    in it, so without one no time can be read."""
    name = str((await _account(conn)).get("timezone") or "")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CrmError("the business account has no time zone") from exc


# --- Contacts ---------------------------------------------------------------


def _contact(value: object) -> Contact | None:
    data = _dict(value)
    if not data.get("id"):
        return None
    name = data.get("name") or " ".join(
        str(data[k]) for k in ("firstName", "lastName") if data.get(k)
    )
    return Contact(str(data["id"]), " ".join(str(name or "").split()))


async def find_contact(conn: IntegrationConnection, person: Person) -> Contact | None:
    """The person's contact: by this conversation's phone or email, else by
    the other detail the workspace's own contact list has for them."""
    location = await _location(conn)
    for value in (person.phone or person.email, person.linked):
        if not value:
            continue
        data = await _send(
            conn,
            "GET",
            "/contacts/search/duplicate",
            params={
                "locationId": location,
                "email" if "@" in value else "number": value,
            },
        )
        found = _contact(data.get("contact"))
        if found is not None:
            return found
    return None


async def add_contact(
    conn: IntegrationConnection, person: Person, name: str
) -> Contact:
    """Add the person, once ``find_contact`` found nobody. An upsert, so a
    retry or a second conversation at the same moment adds no twin."""
    body = {"source": SOURCE}
    if name:
        body["name"] = name
    for value in (person.phone, person.email, person.linked):
        if value:
            body["email" if "@" in value else "phone"] = value
    found = _contact(
        (await _send(conn, "POST", "/contacts/upsert", json=body)).get("contact")
    )
    if found is None:
        raise CrmError("the CRM did not return the contact")
    return found


async def add_note(conn: IntegrationConnection, contact: Contact, body: str) -> None:
    # The CRM reads a note as HTML: the person's words must show as text.
    await _send(
        conn,
        "POST",
        "/notes/",
        json={
            "body": escape(body, quote=False),
            "relations": [{"objectKey": "contact", "recordId": contact.id}],
        },
    )


# --- Calendars ----------------------------------------------------------------


async def calendars(conn: IntegrationConnection) -> list[BookingCalendar]:
    """The business account's calendars that take bookings, by name."""
    data = await _send(
        conn, "GET", "/calendars/", params={"locationId": await _location(conn)}
    )
    rows = [
        (" ".join(str(c.get("name") or "").split()), c)
        for c in data.get("calendars") or []
        if isinstance(c, dict) and c.get("id") and c.get("isActive") is not False
    ]
    seen = Counter(name.casefold() for name, _ in rows)
    # Two calendars with one name (one for each team member, say) show their
    # booking link's name too, so each can be asked for.
    found = [
        BookingCalendar(
            str(c["id"]),
            (
                name
                if seen[name.casefold()] == 1
                else f"{name} ({c.get('widgetSlug') or c['id']})"
            ),
        )
        for name, c in rows
    ]
    return sorted(found, key=lambda c: c.name.casefold())


def _millis(value: datetime) -> str:
    return str(int(value.timestamp() * 1000))


async def free_slots(
    conn: IntegrationConnection,
    calendar: BookingCalendar,
    start: datetime,
    end: datetime,
    zone: tzinfo,
) -> list[datetime]:
    """The times the calendar can still take between ``start`` and ``end``
    (at most 31 days apart), in ``zone``. The CRM already applied the
    calendar's opening hours, notice period and existing bookings."""
    data = await _send(
        conn,
        "GET",
        f"/calendars/{calendar.id}/free-slots",
        params={"startDate": _millis(start), "endDate": _millis(end)},
    )
    found = set()
    for day in data.values():
        # Besides the days, the answer can hold a trace id.
        for slot in _dict(day).get("slots") or []:
            at = datetime.fromisoformat(str(slot).replace("Z", "+00:00"))
            if at.tzinfo is None:
                raise CrmError("a free time has no offset")
            if start <= at < end:
                found.add(at.astimezone(zone))
    return sorted(found)


async def appointments(
    conn: IntegrationConnection, contact: Contact, zone: tzinfo
) -> list[Appointment]:
    """The contact's booked appointments, earliest first. The CRM sends the
    times with no offset, in the business account's zone."""
    data = await _send(conn, "GET", f"/contacts/{contact.id}/appointments")
    found = []
    for event in data.get("events") or []:
        event = _dict(event)
        if event.get("appointmentStatus") in ("cancelled", "invalid"):
            continue
        at = datetime.fromisoformat(
            str(event.get("startTime") or "").replace("Z", "+00:00")
        )
        if at.tzinfo is None:
            at = at.replace(tzinfo=zone)
        title = " ".join(str(event.get("title") or "").split())
        found.append(
            Appointment(
                str(event.get("calendarId") or ""), title, at.astimezone(timezone.utc)
            )
        )
    return sorted(found, key=lambda a: a.start)


async def book(
    conn: IntegrationConnection,
    calendar: BookingCalendar,
    contact: Contact,
    start: datetime,
    title: str,
    description: str,
) -> None:
    """Book ``start`` for the contact. The calendar sets the length and who
    hosts it, checks the time once more, and runs the workspace's own
    confirmations and reminders. The CRM takes no key of ours: the caller
    looks for the appointment before it asks again."""
    await _send(
        conn,
        "POST",
        "/calendars/events/appointments",
        json={
            "calendarId": calendar.id,
            "locationId": await _location(conn),
            "contactId": contact.id,
            "startTime": start.isoformat(timespec="seconds"),
            # A title shows as plain text, a description can show as HTML. A
            # space, so the words around a bracket never join into a link.
            "title": " ".join(title.replace("<", " ").replace(">", " ").split()),
            "description": escape(description, quote=False),
        },
    )
