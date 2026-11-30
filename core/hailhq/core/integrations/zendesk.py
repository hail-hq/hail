"""The Zendesk requests the agent tools make, through Nango's proxy.

Zendesk API reference: https://developer.zendesk.com/api-reference/ticketing/
Users are found with the search API (``type:user phone:`` / ``email:``),
then matched exactly here: search matches loosely, and a number shared by
several users (``shared_phone_number``) is never treated as one person.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Final

import phonenumbers
from hailhq.core.integrations import nango
from hailhq.core.integrations.store import Person
from hailhq.core.models import IntegrationConnection

__all__ = [
    "Lookup",
    "Ticket",
    "ZendeskUser",
    "add_note",
    "create_ticket",
    "create_user",
    "find_user",
    "get_ticket",
    "lookup_user",
    "recent_tickets",
]

# Tickets the agent reads at once, newest first.
RECENT_TICKETS: Final = 5
# Characters kept from each ticket field the model reads.
SUBJECT_CHARS: Final = 150
DESCRIPTION_CHARS: Final = 300


@dataclass(frozen=True)
class ZendeskUser:
    id: int
    name: str


@dataclass(frozen=True)
class Ticket:
    id: int
    subject: str
    status: str
    updated_at: str
    requester_id: int | None
    description: str


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _e164(value: str | None, region: str | None) -> str | None:
    """``value`` as E.164; a number saved without a country code is read in
    ``region`` (the caller's country). None when it is not a valid number."""
    if not value:
        return None
    try:
        parsed = phonenumbers.parse(value, region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(parsed):
        return None
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def _same_phone(saved: str | None, e164: str) -> bool:
    """Exactly the same number. Never a partial match: two countries can
    share the same national digits."""
    caller = _e164(e164, None)
    if caller is None:
        return False
    region = phonenumbers.region_code_for_number(phonenumbers.parse(caller))
    return _e164(saved, region) == caller


def _clip(text: Any, chars: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= chars else flat[: chars - 1] + "…"


async def _call(
    conn: IntegrationConnection,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json: dict[str, Any] | None = None,
) -> Any:
    return await nango.proxy(
        method,
        path,
        connection_id=conn.nango_connection_id,
        integration_key=conn.nango_integration,
        params=params,
        json=json,
    )


def _near(user: dict[str, Any], person: Person) -> bool:
    """Could be the person, for a hit of the looser national-number search:
    a user with the same number, shared or not. (Every hit of the first,
    exact search counts too: see ``lookup_user``.)"""
    if person.email:
        return True
    return bool(person.phone) and _same_phone(user.get("phone"), person.phone)


def _matches(user: dict[str, Any], person: Person) -> bool:
    if person.email:
        email = str(user.get("email") or "").strip().lower()
        if email and email == person.email.strip().lower():
            return True
    if person.phone and not user.get("shared_phone_number"):
        return _same_phone(user.get("phone"), person.phone)
    return False


@dataclass(frozen=True)
class Lookup:
    """What a user search found: ``user`` when exactly one matches the
    person; ``candidates`` counts the users that could be the person
    (``_near``)."""

    user: ZendeskUser | None
    candidates: int


def _queries(person: Person) -> list[str]:
    """Searches to try, in order. A phone is tried with its country code,
    then as the national number (a user saved as "(415) 555-0100")."""
    if person.email:
        return [f"type:user email:{person.email.strip()}"]
    if not person.phone:
        return []
    queries = [f"type:user phone:{_digits(person.phone)}"]
    try:
        parsed = phonenumbers.parse(person.phone, None)
        national = str(parsed.national_number)
    except phonenumbers.NumberParseException:
        national = ""
    if national and national != _digits(person.phone):
        queries.append(f"type:user phone:{national}")
    return queries


async def lookup_user(conn: IntegrationConnection, person: Person) -> Lookup:
    """The one Zendesk user with the person's email address or phone
    number. ``user`` is None when there is none or more than one;
    ``candidates`` counts the users that could be the person."""
    seen: dict[int, dict[str, Any]] = {}
    # Users the exact search returned: Zendesk matched one of their
    # identities (a second phone or address), so each could be the person.
    exact_hits: set[int] = set()
    for attempt, query in enumerate(_queries(person)):
        body = await _call(conn, "GET", "/api/v2/search.json", params={"query": query})
        for u in (body or {}).get("results", []):
            if isinstance(u, dict) and u.get("id") is not None:
                seen.setdefault(int(u["id"]), u)
                if attempt == 0:
                    exact_hits.add(int(u["id"]))
        if any(_matches(u, person) for u in seen.values()):
            break
    found = [u for u in seen.values() if _matches(u, person)]
    near = sum(1 for uid, u in seen.items() if uid in exact_hits or _near(u, person))
    if len(found) != 1:
        return Lookup(None, near)
    user = ZendeskUser(id=int(found[0]["id"]), name=str(found[0].get("name") or ""))
    return Lookup(user, near)


async def find_user(conn: IntegrationConnection, person: Person) -> ZendeskUser | None:
    return (await lookup_user(conn, person)).user


def _ticket(raw: dict[str, Any]) -> Ticket:
    requester = raw.get("requester_id")
    return Ticket(
        id=int(raw["id"]),
        subject=_clip(raw.get("subject"), SUBJECT_CHARS),
        status=str(raw.get("status") or ""),
        updated_at=str(raw.get("updated_at") or ""),
        requester_id=int(requester) if requester is not None else None,
        description=_clip(raw.get("description"), DESCRIPTION_CHARS),
    )


async def recent_tickets(conn: IntegrationConnection, user_id: int) -> list[Ticket]:
    """The user's newest tickets (as requester), most recently updated
    first."""
    body = await _call(
        conn,
        "GET",
        f"/api/v2/users/{int(user_id)}/tickets/requested.json",
        params={
            "sort_by": "updated_at",
            "sort_order": "desc",
            "per_page": str(RECENT_TICKETS),
        },
    )
    raw = (body or {}).get("tickets", [])
    return [_ticket(t) for t in raw[:RECENT_TICKETS] if isinstance(t, dict)]


async def get_ticket(conn: IntegrationConnection, ticket_id: int) -> Ticket | None:
    try:
        body = await _call(conn, "GET", f"/api/v2/tickets/{int(ticket_id)}.json")
    except nango.NangoError as exc:
        if exc.status == 404:
            return None
        raise
    raw = (body or {}).get("ticket")
    return _ticket(raw) if isinstance(raw, dict) else None


async def create_user(conn: IntegrationConnection, person: Person) -> ZendeskUser:
    """A new end user with the person's email address or phone number."""
    user: dict[str, Any] = {
        "name": person.name or person.email or person.phone or "Customer",
        "role": "end-user",
    }
    if person.email:
        user["email"] = person.email.strip()
    if person.phone:
        user["phone"] = person.phone
    body = await _call(conn, "POST", "/api/v2/users.json", json={"user": user})
    raw = body["user"]
    return ZendeskUser(id=int(raw["id"]), name=str(raw.get("name") or ""))


async def create_ticket(
    conn: IntegrationConnection, requester_id: int, subject: str, description: str
) -> Ticket:
    body = await _call(
        conn,
        "POST",
        "/api/v2/tickets.json",
        json={
            "ticket": {
                "subject": subject,
                "comment": {"body": description},
                "requester_id": int(requester_id),
            }
        },
    )
    return _ticket(body["ticket"])


async def add_note(conn: IntegrationConnection, ticket_id: int, note: str) -> None:
    """An internal note on the ticket (only the customer's team sees it)."""
    await _call(
        conn,
        "PUT",
        f"/api/v2/tickets/{int(ticket_id)}.json",
        json={"ticket": {"comment": {"body": note, "public": False}}},
    )
