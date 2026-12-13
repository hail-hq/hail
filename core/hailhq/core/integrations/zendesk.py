"""The Zendesk requests the agent tools make, through Nango's proxy.

Zendesk API reference: https://developer.zendesk.com/api-reference/ticketing/
Users are found with the search API (``type:user phone:`` / ``email:``),
then matched exactly here: search matches loosely. A hit whose main phone
or email differs is checked against its identities (a second phone or
address). A number shared by several users (``shared_phone_number``) is
never treated as one person. Users Hail creates carry an ``external_id``
(``hail:<phone or email>``), so a retry finds the same user even before
search has indexed it.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any, Final, Literal

import phonenumbers
from hailhq.core.integrations import nango
from hailhq.core.integrations.store import Person
from hailhq.core.models import IntegrationConnection

__all__ = [
    "Lookup",
    "Ticket",
    "UserExists",
    "ZendeskUser",
    "add_note",
    "create_ticket",
    "create_user",
    "external_id",
    "find_user",
    "get_ticket",
    "linked_user",
    "lookup_user",
    "recent_tickets",
]

# Tickets the agent reads at once, newest first.
RECENT_TICKETS: Final = 5
# Characters kept from each ticket field the model reads.
SUBJECT_CHARS: Final = 150
DESCRIPTION_CHARS: Final = 300
# Search hits whose identities are checked, at most, per search. More
# unconfirmed hits than this: the person cannot be told apart.
MAX_IDENTITY_CHECKS: Final = 5


@dataclass(frozen=True)
class ZendeskUser:
    id: int
    name: str
    # The user's main email address, if Zendesk has one.
    email: str | None = None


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
    """Could be the same number: written with its country ("+", "00",
    "011"), the way the caller's country writes it nationally, or as the
    country code and number without "+". Never a partial match. Only the
    forms with the country (``_international``) prove it is the caller's:
    the others may be another country's number with the same digits."""
    caller = _e164(e164, None)
    if caller is None or not saved:
        return False
    if saved.strip().startswith("+"):
        return _e164(saved, None) == caller
    parsed = phonenumbers.parse(caller)
    nsn = phonenumbers.national_significant_number(parsed)
    cc = str(parsed.country_code)
    national = _digits(
        phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.NATIONAL)
    )
    return _digits(saved) in {national, cc + nsn, "00" + cc + nsn, "011" + cc + nsn}


def _international(saved: Any, e164: str) -> bool:
    """``saved`` is the caller's number written with its country: "+", or
    an international prefix ("00", "011") then the country code. Never the
    national form, even when its digits start with 00."""
    text = str(saved or "").strip()
    if text.startswith("+"):
        return _e164(text, None) == _e164(e164, None)
    caller = _e164(e164, None)
    if caller is None:
        return False
    parsed = phonenumbers.parse(caller)
    full = str(parsed.country_code) + phonenumbers.national_significant_number(parsed)
    return _digits(text) in {"00" + full, "011" + full}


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


def _could_be(user: dict[str, Any], person: Person) -> bool:
    """The person's number as the user's main phone, but not proof: shared
    by several users, or saved without its country. Blocks a new account,
    never makes the user the person."""
    return bool(person.phone) and _same_phone(user.get("phone"), person.phone)


def _same_email(value: Any, person: Person) -> bool:
    email = str(value or "").strip().lower()
    return bool(email) and bool(person.email) and email == person.email.strip().lower()


def _matches(user: dict[str, Any], person: Person) -> bool:
    if person.email and _same_email(user.get("email"), person):
        return True
    if person.phone and not user.get("shared_phone_number"):
        return _international(user.get("phone"), person.phone)
    return False


@dataclass(frozen=True)
class Lookup:
    """What a user search found: ``user`` when exactly one matches the
    person; ``candidates`` counts the users that could be the person
    (``_near``)."""

    user: ZendeskUser | None
    candidates: int


def _queries(person: Person) -> list[tuple[str, str]]:
    """Searches to try, in order, each with what it searches ("email" or
    "phone"). A phone is tried with its country code, then as the national
    number (a user saved as "(415) 555-0100")."""
    if person.email:
        return [("email", f"type:user email:{person.email.strip()}")]
    if not person.phone:
        return []
    queries = [("phone", f"type:user phone:{_digits(person.phone)}")]
    try:
        parsed = phonenumbers.parse(person.phone, None)
        national = str(parsed.national_number)
    except phonenumbers.NumberParseException:
        national = ""
    if national and national != _digits(person.phone):
        queries.append(("national", f"type:user phone:{national}"))
    return queries


async def _identity_match(
    conn: IntegrationConnection, user_id: int, person: Person
) -> Literal["yes", "maybe", "no"]:
    """Whether one of the user's identities is the person's phone or email.
    "maybe" for an identity nobody verified: anyone could have added it, so
    it never makes the user the person, but it does block a new account."""
    try:
        body = await _call(conn, "GET", f"/api/v2/users/{int(user_id)}/identities.json")
    except nango.NangoError as exc:
        if exc.status == 404:
            # Deleted or merged since search indexed it: not the person.
            return "no"
        # Anything else (a rate limit, an outage, a refused sign-in) fails
        # the lookup: "try again later", never a guess.
        raise
    answer: Literal["yes", "maybe", "no"] = "no"
    for ident in (body or {}).get("identities", []) or []:
        if not isinstance(ident, dict):
            continue
        kind, value = ident.get("type"), ident.get("value")
        same = (kind == "email" and _same_email(value, person)) or (
            kind == "phone_number"
            and bool(person.phone)
            and _same_phone(value, person.phone)
        )
        if not same:
            continue
        # A second phone saved without its country could be the same
        # digits in another country: it blocks a new account, never more.
        exact = kind == "email" or (
            bool(person.phone) and _international(value, person.phone or "")
        )
        if exact and (ident.get("verified") is True or ident.get("primary") is True):
            return "yes"
        answer = "maybe"
    return answer


def _external_id_of(detail: str) -> str:
    return f"hail:{detail.strip().lower()}" if "@" in detail else f"hail:{detail}"


def external_id(person: Person) -> str | None:
    """The ``external_id`` Hail gives a user it creates for the person: from
    the conversation's own email or phone."""
    own = person.email or person.phone
    return _external_id_of(own) if own else None


async def _by_external_id(
    conn: IntegrationConnection, ext: str | None
) -> dict[str, Any] | None:
    """The one user with that external id. Read directly, without waiting
    for the search index."""
    if not ext:
        return None
    body = await _call(
        conn, "GET", "/api/v2/users/search.json", params={"external_id": ext}
    )
    users = [u for u in (body or {}).get("users", []) or [] if isinstance(u, dict)]
    return users[0] if len(users) == 1 and users[0].get("id") is not None else None


async def _created_by_hail(
    conn: IntegrationConnection, person: Person
) -> dict[str, Any] | None:
    """The user Hail made earlier from this conversation's own phone or
    email."""
    return await _by_external_id(conn, external_id(person))


async def linked_user(
    conn: IntegrationConnection, person: Person
) -> ZendeskUser | None:
    """The one Zendesk user with the other detail (email or phone) of the
    workspace's contact for the person: the same person by another channel.
    Matched as exactly as the conversation's own detail. The workspace
    vouches for the link: a shared line saved on one person's contact makes
    every caller from it that person."""
    if not person.linked:
        return None
    if "@" in person.linked:
        # An email is unique in Zendesk: its one user is the person.
        return (await lookup_user(conn, Person(email=person.linked))).user
    # A phone may be someone else's main line in Zendesk (an office
    # switchboard): only the user Hail made for that phone counts.
    other = Person(phone=person.linked)
    made = await _created_by_hail(conn, other)
    return _user(made) if made is not None and _still_theirs(made, other) else None


async def lookup_user(conn: IntegrationConnection, person: Person) -> Lookup:
    """The one Zendesk user with the person's email address or phone
    number. ``user`` is None when there is none or more than one;
    ``candidates`` counts the users that could be the person."""
    seen: dict[int, dict[str, Any]] = {}
    confirmed: set[int] = set()
    # Could be the person, never treated as them: a shared number, or an
    # identity nobody verified.
    possible: set[int] = set()
    # Too many hits to check: any of them could be the person, so no user
    # is picked at all.
    unknown: set[int] = set()
    queries = _queries(person)
    # The searches do not depend on each other: run together, read in order
    # (a phone and its national form took two round trips, 2 s each, while
    # a caller waited for their email).
    bodies = await asyncio.gather(
        *(
            _call(conn, "GET", "/api/v2/search.json", params={"query": query})
            for _, query in queries
        )
    )
    for (kind, _query), body in zip(queries, bodies):
        unchecked: list[int] = []
        for u in (body or {}).get("results", []) or []:
            if not isinstance(u, dict) or u.get("id") is None:
                continue
            uid = int(u["id"])
            if uid in seen:
                continue
            seen[uid] = u
            if _matches(u, person):
                confirmed.add(uid)
            elif _could_be(u, person):
                possible.add(uid)
            else:
                unchecked.append(uid)
        if kind == "email" and confirmed:
            # A main email matched: Zendesk keeps emails unique across users.
            break
        if len(unchecked) > MAX_IDENTITY_CHECKS:
            if kind == "national":
                # The looser national search: hits with the same digits in
                # other countries. Too many to check never blocks a match.
                continue
            # Too many to check: each could be the person. Never guess.
            unknown.update(unchecked)
            continue
        checks = await asyncio.gather(
            *(_identity_match(conn, uid, person) for uid in unchecked),
            return_exceptions=True,
        )
        for check in checks:
            if isinstance(check, BaseException):
                raise check
        for uid, check in zip(unchecked, checks, strict=True):
            if check == "yes":
                confirmed.add(uid)
            elif check == "maybe":
                possible.add(uid)
        if kind == "email" and confirmed:
            break
        # A phone runs every search (with and without the country code)
        # before deciding: another user may have the number saved the
        # other way, and then no account is guessed.
    candidates = len(confirmed) + len(possible) + len(unknown)
    if confirmed and not unknown:
        return Lookup(
            _user(seen[min(confirmed)]) if len(confirmed) == 1 else None, candidates
        )
    # Nothing confirmed, or hits left unchecked: only the user Hail made for
    # exactly this person counts, whatever else search returned.
    made = await _created_by_hail(conn, person)
    if made is not None and not _still_theirs(made, person):
        # Hail made it for this person, but its email or phone has changed
        # since: it may be someone else's now.
        made = None
    if made is not None and (not confirmed or confirmed == {int(made["id"])}):
        return Lookup(_user(made), max(candidates, 1))
    return Lookup(None, candidates)


def _still_theirs(made: dict[str, Any], person: Person) -> bool:
    """A user Hail made for the person still has their email or phone (an
    agent may have changed it since). A phone Zendesk now marks shared no
    longer proves who is calling, so it does not count. The phone may be
    rewritten in national form: Hail's external id already names the
    caller's country, so those digits cannot be another country's number."""
    if person.email:
        return _same_email(made.get("email"), person)
    return (
        bool(person.phone)
        and not made.get("shared_phone_number")
        and _same_phone(made.get("phone"), person.phone)
    )


def _user(raw: dict[str, Any]) -> ZendeskUser:
    email = str(raw.get("email") or "").strip()
    return ZendeskUser(
        id=int(raw["id"]), name=str(raw.get("name") or ""), email=email or None
    )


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


# Fields whose "already taken" error means the person's user exists.
IDENTITY_FIELDS: Final = frozenset({"email", "phone", "external_id"})


def _only_taken(body: Any) -> bool:
    """Zendesk's 422 lists only "already taken" errors (DuplicateValue) on
    the person's email, phone or external id: the user exists. Any other
    error is bad input."""
    details = body.get("details") if isinstance(body, dict) else None
    if not isinstance(details, dict) or not details:
        return False
    for field, errors in details.items():
        if field not in IDENTITY_FIELDS or not isinstance(errors, list) or not errors:
            return False
        if any(
            not isinstance(e, dict) or e.get("error") != "DuplicateValue"
            for e in errors
        ):
            return False
    return True


class UserExists(Exception):
    """Zendesk already has a user with the person's email address or Hail's
    external id, and it could not be read back."""


async def create_user(conn: IntegrationConnection, person: Person) -> ZendeskUser:
    """A new end user with the person's email address or phone number, and
    Hail's external id. Never changes an existing user: when Zendesk says
    one exists (422), the one Hail made earlier is read back by external id
    (a retry after a lost answer); any other raises ``UserExists``."""
    user: dict[str, Any] = {
        "name": person.name or person.email or person.phone or "Customer",
        "external_id": external_id(person),
    }
    if person.email:
        user["email"] = person.email.strip()
    if person.phone:
        user["phone"] = person.phone
    try:
        body = await _call(conn, "POST", "/api/v2/users.json", json={"user": user})
    except nango.NangoError as exc:
        # 422 is also a plain validation error: only "already taken" means
        # the user exists.
        if exc.status != 422 or not _only_taken(exc.body):
            raise
        made = await _created_by_hail(conn, person)
        # The user Hail made, unless its email or phone has changed since.
        if made is None or not _still_theirs(made, person):
            raise UserExists from exc
        body = {"user": made}
    return _user(body["user"])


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
