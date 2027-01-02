"""The GoHighLevel requests the CRM tools make, through Nango's proxy.

API reference: https://marketplace.gohighlevel.com/docs/llms.txt (version
``v4``). The tools work in one business account (a "location"), the
connection's ``account_id``. A sign-in covers either that one account or a
whole agency; Nango keeps which with the sign-in. The requests below refuse
an agency's token, so for an agency each goes out with a token for the one
account, swapped for the agency's (``_account_token``) and kept only in
memory.

A person is found by the exact phone number or email address the CRM holds.
A contact is only ever added, never changed: ``add_contact`` runs after a
search that found nobody.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from html import escape
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hailhq.core.integrations import nango
from hailhq.core.integrations.tool_types import Account, ToolError
from hailhq.core.models import IntegrationConnection

if TYPE_CHECKING:
    # ``store`` imports this module (a disconnect uninstalls the app).
    from hailhq.core.integrations.store import Person

__all__ = [
    "APP_ID",
    "PROVIDER",
    "Account",
    "Appointment",
    "BookingCalendar",
    "Contact",
    "CrmError",
    "account_name",
    "account_zone",
    "accounts",
    "add_contact",
    "add_note",
    "appointments",
    "book",
    "calendars",
    "find_contact",
    "free_slots",
    "location_id",
    "sign_in_known",
    "uninstall",
]

PROVIDER: Final = "highlevel"
# The id of Hail's app there: its client id in Nango, up to the dash. Lists
# the accounts an agency's sign-in covers, and uninstalls the app from one.
# Not a secret: every sign-in address shows it. Nango gives a client id only
# to a key that may read secrets, which Hail's does not need.
APP_ID: Final = "6b321f1b66a740dbdfc4225d"
# Every request names the API version it was written for.
API_VERSION: Final = "v4"
# Where the CRM shows a contact came from.
SOURCE: Final = "Hail AI agent"


class CrmError(ToolError):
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


# --- Signing in -----------------------------------------------------------------


def location_id(connection_config: dict[str, Any]) -> str:
    """The business account a sign-in covers, or "" for an agency-wide one."""
    return str(connection_config.get("locationId") or "").strip()


def sign_in_known(connection_config: dict[str, Any]) -> bool:
    """Whether Nango has written what the sign-in covers."""
    return bool(connection_config.get("companyId") or location_id(connection_config))


@dataclass(frozen=True)
class _SignIn:
    company: str
    location: str  # "" for an agency's sign-in.


# A sign-in never changes what it covers: a reconnect is a new Nango
# connection. Kept so a tool run does not ask Nango each time.
_sign_ins: dict[str, _SignIn] = {}


async def _sign_in(conn: IntegrationConnection) -> _SignIn:
    known = _sign_ins.get(conn.nango_connection_id)
    if known:
        return known
    found = await nango.get_connection(conn.nango_connection_id, conn.nango_integration)
    config = found.connection_config
    sign_in = _SignIn(str(config.get("companyId") or "").strip(), location_id(config))
    if not (sign_in.company or sign_in.location):
        raise CrmError("the sign-in names no account")
    _sign_ins[conn.nango_connection_id] = sign_in
    return sign_in


# Tokens for one business account of an agency, by Nango connection and
# account, each with when to stop using it (monotonic). In memory only:
# never logged, never stored.
_tokens: dict[tuple[str, str], tuple[str, float]] = {}
# Seconds before its end a token is swapped for a new one.
TOKEN_MARGIN_SECONDS: Final = 300.0


async def _proxy(
    conn: IntegrationConnection,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json: dict | None = None,
    form: dict[str, str] | None = None,
    token: str = "",
) -> dict[str, Any]:
    headers = {"Version": API_VERSION}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return _dict(
        await nango.proxy(
            method,
            path,
            connection_id=conn.nango_connection_id,
            integration_key=conn.nango_integration,
            params=params,
            json=json,
            form=form,
            headers=headers,
        )
    )


async def _account_token(conn: IntegrationConnection, company: str) -> str:
    """A token for the connection's business account, from the agency's
    sign-in. A failure here means the caller's own request never left."""
    location = _location(conn)
    key = (conn.nango_connection_id, location)
    now = time.monotonic()
    kept = _tokens.get(key)
    if kept is not None and kept[1] > now:
        return kept[0]
    try:
        data = await _proxy(
            conn,
            "POST",
            "/oauth/location-token",
            form={"companyId": company, "locationId": location},
        )
    except nango.NangoError as exc:
        if exc.status in (400, 404, 422):
            # The agency removed the app from this account, or the account.
            raise nango.NangoError(401, "no access to the business account") from exc
        if exc.status == 0 or exc.status >= 500:
            raise nango.NangoError(0, "no token", sent=False) from exc
        raise
    token = str(data.get("access_token") or "")
    if not token:
        raise nango.NangoError(0, "no token in the answer", sent=False)
    try:
        seconds = float(data.get("expires_in") or 0)
    except (TypeError, ValueError):
        seconds = 0.0
    for old in [k for k, (_, ends) in _tokens.items() if ends <= now]:
        del _tokens[old]
    _tokens[key] = (token, now + seconds - TOKEN_MARGIN_SECONDS)
    return token


async def _send(
    conn: IntegrationConnection,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json: dict | None = None,
) -> dict[str, Any]:
    """One request in the connection's business account."""
    sign_in = await _sign_in(conn)
    if sign_in.location:
        return await _proxy(conn, method, path, params=params, json=json)
    token = await _account_token(conn, sign_in.company)
    try:
        return await _proxy(conn, method, path, params=params, json=json, token=token)
    except nango.NangoError as exc:
        if exc.status != 401 or nango.refused_hail_key(exc):
            raise
    # The token ended early (the app was installed again, say). A refused
    # request did nothing, so a write is safe to send once more.
    _tokens.pop((conn.nango_connection_id, _location(conn)), None)
    token = await _account_token(conn, sign_in.company)
    return await _proxy(conn, method, path, params=params, json=json, token=token)


def _location(conn: IntegrationConnection) -> str:
    if not conn.account_id:
        raise CrmError("no business account is picked")
    return conn.account_id


# Accounts read per page, and the most pages read for one agency.
ACCOUNTS_PAGE: Final = 100
ACCOUNTS_MAX_PAGES: Final = 50


async def accounts(conn: IntegrationConnection) -> list[Account]:
    """The business accounts the sign-in covers, by name: each one the agency
    installed Hail's app on, or the one a sub-account user signed in to."""
    sign_in = await _sign_in(conn)
    if sign_in.location:
        # Only an agency's token can list accounts.
        return [Account(sign_in.location, await account_name(conn), "")]
    params = {
        "companyId": sign_in.company,
        "appId": APP_ID,
        "isInstalled": "true",
        # Only accounts this person can open in the CRM themselves.
        "restrictToUserLocations": "true",
        "pageSize": str(ACCOUNTS_PAGE),
    }
    found: dict[str, Account] = {}
    for _ in range(ACCOUNTS_MAX_PAGES):
        data = await _proxy(conn, "GET", "/oauth/installed-locations", params=params)
        for item in data.get("items") or []:
            item = _dict(item)
            if not item.get("_id") or item.get("isInstalled") is False:
                continue
            key = str(item["_id"])
            name = " ".join(str(item.get("name") or "").split())
            address = " ".join(str(item.get("address") or "").split())
            found[key] = Account(key, name or key, address)
        page = _dict(data.get("pagination"))
        if not page.get("hasNextPage") or not page.get("nextPageToken"):
            break
        params = {**params, "pageToken": str(page["nextPageToken"])}
    return sorted(found.values(), key=lambda a: (a.name.casefold(), a.detail, a.id))


async def uninstall(conn: IntegrationConnection) -> None:
    """Remove Hail's app from the connection's business account. Sent with
    that one account's token, so the agency's other accounts keep it."""
    location = _location(conn)
    await _send(
        conn,
        "DELETE",
        f"/marketplace/app/{APP_ID}/installations",
        json={"locationId": location, "reason": "Disconnected in Hail"},
    )
    _tokens.pop((conn.nango_connection_id, location), None)


# --- The business account ---------------------------------------------------------


async def _account(conn: IntegrationConnection) -> dict[str, Any]:
    data = await _send(conn, "GET", f"/locations/{_location(conn)}")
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


def _details(*values: str | None) -> list[str]:
    """The phone numbers and email addresses given, an address in lower case:
    a sender's mail program may write it with capitals."""
    return [v.strip().lower() if "@" in v else v for v in values if v]


async def find_contact(conn: IntegrationConnection, person: Person) -> Contact | None:
    """The person's contact: by this conversation's phone or email, else by
    the other detail the workspace's own contact list has for them."""
    location = _location(conn)
    for value in _details(person.phone or person.email, person.linked):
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
    for value in _details(person.phone, person.email, person.linked):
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
        conn, "GET", "/calendars/", params={"locationId": _location(conn)}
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
        try:
            at = datetime.fromisoformat(
                str(event.get("startTime") or "").replace("Z", "+00:00")
            )
        except ValueError:
            # One event with no readable time must not hide the others.
            continue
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
            "locationId": _location(conn),
            "contactId": contact.id,
            "startTime": start.isoformat(timespec="seconds"),
            # A title shows as plain text, a description can show as HTML. A
            # space, so the words around a bracket never join into a link.
            "title": " ".join(title.replace("<", " ").replace(">", " ").split()),
            "description": escape(description, quote=False),
        },
    )
