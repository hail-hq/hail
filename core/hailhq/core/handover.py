"""Human handover: which people (manual contacts or org members) an agent
may hand a live call to.

Spec: docs/superpowers/specs/2026-10-08-human-handover-design.md. Numbers
stay server-side: ``handover_targets`` (what reaches the LLM via dispatch
metadata) carries names and notes only.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from uuid import UUID

import phonenumbers
from hailhq.core.compliance_gate import (
    check_channel_suspended,
    check_handover_allowed,
)
from hailhq.core.contact_ids import contact_wire_id, parse_contact_id
from hailhq.core.models import (
    Agent,
    AgentHandoverContact,
    Call,
    CallEvent,
    Contact,
    OrganizationMember,
    User,
)
from hailhq.core.phone_checks import is_hail_number, verified_phones
from hailhq.core.telephony_catalog import sells_in
from sqlalchemy import Exists, delete, exists, select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

_log = logging.getLogger("hailhq.core.handover")

MAX_HANDOVER_CONTACTS = 10

# A newly added handover contact's phone needs a verified, not stopped
# phone check. Off until the console has a step to send the code (owner
# decision, 2026-12-02).
HANDOVER_PHONE_CHECK_ENABLED = False
# Said when an agent handover contact's phone has no verified, not stopped
# check. A call flow's ring step names the person in its own message.
UNCHECKED_PHONE = "Confirm this phone with a code first."

# Said when the person to hand over to is the other party on the call:
# dialing them would ring the phone already in use.
ON_CALL_LINE = (
    "It seems this call is already on {name}'s number. Handing it over to the "
    "same number is not technically possible."
)


# Cap on the caller-steered reason in the handover text.
HANDOVER_SMS_REASON_CHARS = 120
# What a caller could steer the reason into to phish the contact: links, bare
# or spelled-out domains, emails and phone numbers. File names stay.
_FULLWIDTH_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
# A phone-system extension: 1 to 6 digits, ``*`` or ``#``, the same length
# the inbound side keeps as an extension caller. Longer would let a dial
# prefix plus an outside number skip the checks a phone number gets.
PBX_EXTENSION = re.compile(r"[0-9*#]{1,6}")


def pbx_extension(value: str | None) -> str | None:
    """``value`` when it is a valid extension, else None."""
    return value if value and PBX_EXTENSION.fullmatch(value) else None


# ``sms.metadata`` and ``emails.metadata`` key of the notice a handover contact
# gets: their contact id. ``call_id`` beside it names the call.
HANDOVER_NOTICE_META = "handover_contact_id"

_FILE_EXTENSIONS = frozenset(
    {"pdf", "doc", "docx", "xls", "xlsx", "csv", "txt", "jpg", "jpeg", "png", "heic"}
)
_ADDRESS = r"\S+@\S+|(?:https?://|www\.)\S+"  # email or link
_SPELLED_DOMAIN = (
    r"|\b[\w-]+(?:\s*(?:\[\.\]|\(\.\)|\[dot\]|\(dot\)|\bdot\b)\s*[a-z]{2,})+\b"
)
_DOMAIN_OR_IP = (
    r"|\b[\w-]+(?:\.[\w-]+)*\.([a-z]{2,})\b(?:/\S*)?"  # bare domain
    # An IP address with a port or a path. A bare dotted run of digits stays:
    # some countries write phone numbers that way.
    r"|(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?/\S*"
    r"|(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}:\d+\S*"
)
_LINK = re.compile(
    _ADDRESS + _SPELLED_DOMAIN + _DOMAIN_OR_IP + r"|\+?\d[\d\s().-]{5,}\d",  # + numbers
    re.IGNORECASE,
)
# What a mail program turns into a link: an email address or web link, and a
# bare domain or IP link. A spelled-out domain is not one.
_ADDRESS_ONLY = re.compile(_ADDRESS, re.IGNORECASE)
_BARE_DOMAIN = re.compile(_DOMAIN_OR_IP.removeprefix("|"), re.IGNORECASE)
# A dot beside a non-Latin character: a domain in another script, or a sentence
# end without a space. The first case takes any character before the dot: a
# vowel sign (Hindi and others) is not a word character for ``re``.
_NON_LATIN_DOT = re.compile(r"(?<=[^\s\x00-\x7f])\.(?=\w)|(?<=\S)\.(?=[^\W\d_a-zA-Z])")
_REMOVED = "[link or email address removed]"
_REMOVED_MARK = "\x00"  # one character while the passes below still run


def _is_file_name(match: re.Match[str]) -> bool:
    """Nothing may follow the ending: "a.pdf/https://..." is no file name."""
    ext = match.group(1)
    return bool(ext) and ext.lower() in _FILE_EXTENSIONS and "/" not in match.group(0)


def _drop_link(match: re.Match[str]) -> str:
    return match.group(0) if _is_file_name(match) else ""


def _strip_links(text: str) -> str:
    return _LINK.sub(_drop_link, text.translate(_FULLWIDTH_DOTS))


def _unlink(match: re.Match[str]) -> str:
    """A bare dotted word may be a domain, or two sentences without a space
    ("at 10.30.Please call"): a space after the dot keeps the words and gives
    a mail program nothing to link. Digits before the last dot stay whole: a
    time or a phone number. The dots of a path get a space too: it can hold a
    second domain. A file name stays. An IP link is replaced."""
    if match.group(1) is None:
        return _REMOVED_MARK
    if _is_file_name(match):
        return match.group(0)
    name, slash, path = match.group(0).partition("/")
    head, _, last = name.rpartition(".")
    if not re.fullmatch(r"[\d.-]+", head):
        head = head.replace(".", ". ")
    return f"{head}. {last}{slash}" + re.sub(r"\.(?=\S)", ". ", path)


def unlink_keep_numbers(text: str) -> str:
    """``text`` with nothing a mail program turns into a link, and a visible
    mark where an address was taken out. Phone numbers stay: for a notice to
    the team where a caller's words could carry a link (a call summary), but
    the call back number is the point."""
    text = text.translate(_FULLWIDTH_DOTS).replace(_REMOVED_MARK, "")
    text = _ADDRESS_ONLY.sub(_REMOVED_MARK, text)
    text = _BARE_DOMAIN.sub(_unlink, text)
    text = _NON_LATIN_DOT.sub(". ", text)
    return text.replace(_REMOVED_MARK, _REMOVED)


# A caller on a connected phone system's own extension, as the inbound side
# keeps it: 1 to 6 ASCII digits, no "+".
_CALLER_EXTENSION = re.compile(r"[0-9]{1,6}")


def caller_extension(caller: str | None) -> str | None:
    """``caller`` when it is a phone system extension (a colleague calling
    from inside the phone system), else None."""
    return caller if caller and _CALLER_EXTENSION.fullmatch(caller) else None


def handover_sms_text(
    agent_name: str, caller: str | None, reason: str | None, *, pbx: bool = False
) -> str:
    """The text a handover contact gets while the agent dials them: who is
    calling, the caller's number to call back, and the reason. The reason is
    LLM-written and a caller can steer it, so it is attributed ("Reason
    given: ..."), kept short, and links, emails and phone numbers are
    removed. The email to the contact uses the same words. ``pbx``: a
    connected phone system call, where an extension caller is a colleague
    and is named."""
    shown = caller and (caller.startswith("+") or (pbx and caller_extension(caller)))
    who = f"a caller ({caller})" if shown else "a caller"
    text = f"{agent_name} (AI agent) is calling you now to connect {who}."
    said = " ".join(_strip_links(reason or "").split())[:HANDOVER_SMS_REASON_CHARS]
    if said:
        end = "" if said.endswith((".", "!", "?")) else "."
        text += f" Reason given: {said}{end}"
    return text


def forward_sms_text(hail_number: str, caller: str | None, *, pbx: bool = False) -> str:
    """The text and email a call flow forward ring's target gets while it
    rings: which Hail number was called, and by whom (the number to call
    back, or on a connected phone system call (``pbx``) the extension of a
    colleague), or that the number is hidden."""
    shown = caller and (caller.startswith("+") or (pbx and caller_extension(caller)))
    who = caller if shown else "a hidden number"
    return f"A call to {hail_number} from {who} is ringing you now."


# A caller ID a connected phone system passes on to a second leg: +E.164 or
# an extension of 1 to 6 digits.
PBX_CALLER_ID = re.compile(r"\+[1-9][0-9]{1,14}|[0-9]{1,6}")


# How long a call may run after a handover contact answers, counted from the
# answer, when the agent sets no ``handover_max_duration_seconds``.
HANDOVER_DEFAULT_MAX_SECONDS = 30 * 60


def handover_limit(agent: Agent | None) -> int:
    """How long a call may run after the handover contact answers: the
    agent's own limit, else the default."""
    seconds = agent.handover_max_duration_seconds if agent else None
    return seconds or HANDOVER_DEFAULT_MAX_SECONDS


# Once a handover contact answers, max_duration_seconds no longer applies and
# the call runs until someone hangs up. The sweep then waits this long after
# COALESCE(started_at, requested_at) before closing the row. It only closes
# the DB row of a crashed worker; the voicebot does not enforce it.
HANDOVER_BACKSTOP_SECONDS = 12 * 60 * 60

# The one definition of "a handover contact answered": a call_events row with
# kind HANDOVER_EVENT_KIND and payload outcome HANDOVER_ANSWERED. The SQL and
# ORM forms below and the voicebot's result post all read these two values.
# A call flow forward ring that connected a person (FORWARD_EVENT_KIND)
# counts the same: the call runs until someone hangs up.
HANDOVER_EVENT_KIND = "handover"
FORWARD_EVENT_KIND = "forward"
HANDOVER_ANSWERED = "answered"

# SQL: true when call ``c`` has a handover the contact answered. Shared with
# :func:`hailhq.core.pool.sweep_pool_reservations` and
# :func:`hailhq.core.reconcile.sweep_stale_calls`.
ANSWERED_HANDOVER_SQL = f"""EXISTS (
                SELECT 1 FROM call_events e
                 WHERE e.call_id = c.id
                   AND e.kind IN ('{HANDOVER_EVENT_KIND}', '{FORWARD_EVENT_KIND}')
                   AND e.payload->>'outcome' = '{HANDOVER_ANSWERED}'
              )"""


def answered_handover_exists() -> Exists:
    """ORM form of :data:`ANSWERED_HANDOVER_SQL` for a query over ``Call``."""
    return exists().where(
        CallEvent.call_id == Call.id,
        CallEvent.kind.in_((HANDOVER_EVENT_KIND, FORWARD_EVENT_KIND)),
        CallEvent.payload["outcome"].astext == HANDOVER_ANSWERED,
    )


async def has_answered_handover(db: AsyncSession, call_id: UUID) -> bool:
    return (
        await db.execute(
            select(Call.id).where(Call.id == call_id, answered_handover_exists())
        )
    ).first() is not None


@dataclass(frozen=True)
class HandoverItem:
    # Wire id, normalized: a manual contact's uuid or ``member:<user uuid>``
    # (:mod:`hailhq.core.contact_ids`).
    contact_id: str
    note: str


@dataclass(frozen=True)
class HandoverPerson:
    """A resolved handover target: a manual contact or an org member."""

    contact_id: str  # wire id
    name: str
    phone_e164: str | None
    # Where the handover email goes: a contact's email, a member's login.
    email: str | None = None
    # A phone-system extension, dialed only on a connected (pbx) call.
    extension: str | None = None


class HandoverInvalid(ValueError):
    def __init__(self, message: str, index: int | None = None) -> None:
        super().__init__(message)
        self.index = index


def country_of(e164: str) -> str | None:
    try:
        number = phonenumbers.parse(e164)
    except phonenumbers.NumberParseException:
        return None
    region = phonenumbers.region_code_for_number(number)
    return region if region and region != "001" else None


# Postgres "undefined_table". asyncpg maps every syntax/access error
# (missing column, lost privilege, ...) to ProgrammingError; only this one
# means a self-host without the website-owned users/members tables.
_UNDEFINED_TABLE = "42P01"
_warned_no_member_tables = False


def _reraise_unless_no_member_tables(exc: ProgrammingError) -> None:
    """Re-raise ``exc`` unless a member table is missing. Logs the missing
    table once at warning, then at debug, so self-hosts are not flooded."""
    global _warned_no_member_tables
    if getattr(exc.orig, "sqlstate", None) != _UNDEFINED_TABLE:
        raise exc
    level = logging.DEBUG if _warned_no_member_tables else logging.WARNING
    _warned_no_member_tables = True
    _log.log(level, "handover: no users/members tables, members skipped: %s", exc)


async def _member_people(
    db: AsyncSession, org_id: UUID, user_ids: list[UUID]
) -> dict[UUID, HandoverPerson]:
    """Members of ``org_id`` among ``user_ids``. Empty when the website-owned
    ``users``/``members`` tables are missing (pure self-host); a savepoint
    keeps the caller's transaction usable."""
    if not user_ids:
        return {}
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    select(User.id, User.name, User.phone_number)
                    .join(OrganizationMember, OrganizationMember.user_id == User.id)
                    .where(
                        OrganizationMember.organization_id == org_id,
                        User.id.in_(user_ids),
                    )
                )
            ).all()
    except ProgrammingError as exc:
        _reraise_unless_no_member_tables(exc)
        return {}
    return {
        uid: HandoverPerson(contact_wire_id("member", uid), name, phone)
        for uid, name, phone in rows
    }


async def resolve_people(
    db: AsyncSession, org_id: UUID, wire_ids: list[str]
) -> dict[str, HandoverPerson]:
    """Wire id -> person, for ids that are contacts or members of ``org_id``.
    Unknown, malformed or foreign ids are left out."""
    contact_ids: list[UUID] = []
    user_ids: list[UUID] = []
    for wire in wire_ids:
        try:
            kind, value = parse_contact_id(wire)
        except ValueError:
            continue
        (user_ids if kind == "member" else contact_ids).append(value)
    out: dict[str, HandoverPerson] = {}
    if contact_ids:
        for c in (
            await db.execute(
                select(Contact).where(
                    Contact.organization_id == org_id, Contact.id.in_(contact_ids)
                )
            )
        ).scalars():
            out[str(c.id)] = HandoverPerson(
                str(c.id), c.name, c.phone_e164, c.email, c.extension
            )
    for person in (await _member_people(db, org_id, user_ids)).values():
        out[person.contact_id] = person
    return out


async def validate_handover(
    db: AsyncSession,
    org_id: UUID,
    items: list[HandoverItem],
    unchanged: frozenset[str] = frozenset(),
) -> None:
    """Check the whole list's shape, and each person's number and gate.
    Items are contacts or members (wire ids). Those in ``unchanged`` (already
    linked to the agent) skip the number and gate checks, so editing
    something else never fails on an old link. While
    ``HANDOVER_PHONE_CHECK_ENABLED``, a new person's phone also needs a
    verified, not stopped phone check (an extension needs none). The
    runtime /handover route re-checks before every dial."""
    if len(items) > MAX_HANDOVER_CONTACTS:
        raise HandoverInvalid(f"at most {MAX_HANDOVER_CONTACTS} handover contacts")
    ids = [i.contact_id for i in items]
    if len(set(ids)) != len(ids):
        raise HandoverInvalid("a contact is listed twice")
    people = await resolve_people(db, org_id, ids)
    checked: set[str] = set()
    if HANDOVER_PHONE_CHECK_ENABLED:
        checked = await verified_phones(
            db,
            org_id,
            {
                p.phone_e164
                for wire, p in people.items()
                if p.phone_e164 and wire not in unchanged
            },
        )
    for index, item in enumerate(items):
        person = people.get(item.contact_id)
        if person is None:
            is_member = parse_contact_id(item.contact_id)[0] == "member"
            raise HandoverInvalid(
                (
                    "member not found in this organization"
                    if is_member
                    else "contact not found"
                ),
                index,
            )
        if item.contact_id in unchanged:
            continue
        if not person.phone_e164:
            if pbx_extension(person.extension):
                continue  # dialed inside the customer's phone system
            raise HandoverInvalid(
                f"{person.name} has no phone number or extension", index
            )
        country = country_of(person.phone_e164)
        if country is None or not sells_in(country):
            raise HandoverInvalid(
                f"calls cannot reach the country of {person.name}'s number", index
            )
        gate = await check_handover_allowed(db, org_id, person.phone_e164)
        if not gate.allowed:
            raise HandoverInvalid(f"{person.name}'s number cannot be called", index)
        if HANDOVER_PHONE_CHECK_ENABLED and person.phone_e164 not in checked:
            raise HandoverInvalid(UNCHECKED_PHONE, index)


async def replace_handover(
    db: AsyncSession, agent_id: UUID, items: list[HandoverItem]
) -> None:
    await db.execute(
        delete(AgentHandoverContact).where(AgentHandoverContact.agent_id == agent_id)
    )
    for position, item in enumerate(items):
        kind, value = parse_contact_id(item.contact_id)
        db.add(
            AgentHandoverContact(
                agent_id=agent_id,
                contact_id=value if kind == "contact" else None,
                user_id=value if kind == "member" else None,
                note=item.note,
                position=position,
            )
        )
    await db.flush()


async def prune_departed_members(db: AsyncSession, agent_id: UUID) -> None:
    """Delete the agent's member links whose user is no longer a member of
    its org, so a user who rejoins later is not a handover target again.
    No-op when the member tables are missing (pure self-host)."""
    try:
        async with db.begin_nested():
            await db.execute(
                delete(AgentHandoverContact).where(
                    AgentHandoverContact.agent_id == agent_id,
                    AgentHandoverContact.user_id.is_not(None),
                    ~exists().where(
                        OrganizationMember.user_id == AgentHandoverContact.user_id,
                        OrganizationMember.organization_id
                        == select(Agent.organization_id)
                        .where(Agent.id == agent_id)
                        .scalar_subquery(),
                    ),
                )
            )
    except ProgrammingError as exc:
        _reraise_unless_no_member_tables(exc)


async def _member_links(
    db: AsyncSession, agent_ids: list[UUID]
) -> list[tuple[AgentHandoverContact, str, str | None, str | None]]:
    """Member links whose user is still a member of the agent's org. Empty
    when the member tables are missing (pure self-host)."""
    try:
        async with db.begin_nested():
            return [
                (link, name, phone, email)
                for link, name, phone, email in (
                    await db.execute(
                        select(
                            AgentHandoverContact,
                            User.name,
                            User.phone_number,
                            User.email,
                        )
                        .join(Agent, Agent.id == AgentHandoverContact.agent_id)
                        .join(User, User.id == AgentHandoverContact.user_id)
                        .where(
                            AgentHandoverContact.agent_id.in_(agent_ids),
                            exists().where(
                                OrganizationMember.user_id == User.id,
                                OrganizationMember.organization_id
                                == Agent.organization_id,
                            ),
                        )
                    )
                ).all()
            ]
    except ProgrammingError as exc:
        _reraise_unless_no_member_tables(exc)
        return []


async def load_handover(
    db: AsyncSession, agent_ids: list[UUID]
) -> dict[UUID, list[dict]]:
    """Each agent's handover people in order, contacts and members mixed.
    ``contact_id`` is the wire id. Members no longer in the org are left
    out."""
    if not agent_ids:
        return {}
    rows: list[
        tuple[AgentHandoverContact, str, str, str | None, str | None, str | None]
    ] = [
        (
            link,
            str(contact.id),
            contact.name,
            contact.phone_e164,
            contact.email,
            contact.extension,
        )
        for link, contact in (
            await db.execute(
                select(AgentHandoverContact, Contact)
                .join(Agent, Agent.id == AgentHandoverContact.agent_id)
                .join(Contact, Contact.id == AgentHandoverContact.contact_id)
                .where(
                    AgentHandoverContact.agent_id.in_(agent_ids),
                    Contact.organization_id == Agent.organization_id,
                )
            )
        ).all()
    ]
    has_member_links = (
        await db.execute(
            select(AgentHandoverContact.user_id)
            .where(
                AgentHandoverContact.agent_id.in_(agent_ids),
                AgentHandoverContact.user_id.is_not(None),
            )
            .limit(1)
        )
    ).first() is not None
    if has_member_links:
        rows += [
            (link, contact_wire_id("member", link.user_id), name, phone, email, None)
            for link, name, phone, email in await _member_links(db, agent_ids)
        ]
    rows.sort(key=lambda r: (str(r[0].agent_id), r[0].position))
    out: dict[UUID, list[dict]] = {}
    for link, wire, name, phone, email, extension in rows:
        out.setdefault(link.agent_id, []).append(
            {
                "contact_id": wire,
                "name": name,
                "phone_e164": phone,
                "email": email,
                "extension": extension,
                "note": link.note,
            }
        )
    return out


async def dial_check(
    db: AsyncSession,
    org_id: UUID,
    person: HandoverPerson,
    *,
    via_pbx: bool,
    need_phone_check: bool,
) -> str | None:
    """None when Hail may dial ``person`` now; else the reason code. Run
    before every forward or handover dial, on the person's current phone.

    An extension on a connected (``via_pbx``) call passes at once: the
    customer's phone system dials it. ``need_phone_check`` (call flow
    targets, and agent contacts while ``HANDOVER_PHONE_CHECK_ENABLED``)
    adds the Hail number and phone check rules of the call flow save.

    No leg is dialed while the workspace's calls are suspended: the call it
    joins passed the same check when it started, and this one stops the
    legs of a call that was live when the suspension began."""
    if await check_channel_suspended(db, org_id, "voice"):
        return "voice_suspended"
    if via_pbx and pbx_extension(person.extension):
        return None
    phone = person.phone_e164
    if not phone:
        return "no_phone"
    if need_phone_check:
        if await is_hail_number(db, phone):
            return "hail_number"
        if phone not in await verified_phones(db, org_id, {phone}):
            return "unchecked_phone"
    # Any carrier, as on save: the second leg dials a person, not a number
    # the call's carrier sells.
    country = country_of(phone)
    try:
        sold = country is not None and sells_in(country)
    except Exception:  # e.g. a missing catalog file
        _log.warning("dial check: sells_in failed", exc_info=True)
        sold = False
    if not sold:
        return "country_not_sold"
    gate = await check_handover_allowed(db, org_id, phone)
    if not gate.allowed:
        return gate.reason or "gate"
    return None


async def _flow_people(
    db: AsyncSession, agent_id: UUID, flow_targets: list[str], *, via_pbx: bool
) -> list[dict]:
    """The people of a call flow ring Hail can ring now, in its order, in
    the shape of :func:`load_handover` rows. Resolved in the agent's
    workspace. A phone needs a verified check; an extension on a connected
    (``via_pbx``) call needs none."""
    org_id = await db.scalar(select(Agent.organization_id).where(Agent.id == agent_id))
    if org_id is None:
        return []
    people = await resolve_people(db, org_id, flow_targets)
    checked = await verified_phones(
        db, org_id, {p.phone_e164 for p in people.values() if p.phone_e164}
    )
    rows = []
    for wire in flow_targets:
        person = people.get(wire)
        if person is None or not (
            person.phone_e164 in checked
            or (via_pbx and pbx_extension(person.extension))
        ):
            _log.info(
                "agent_id=%s flow handover target %s skipped: cannot be rung now",
                agent_id,
                wire,
            )
            continue
        rows.append(
            {
                "contact_id": person.contact_id,
                "name": person.name,
                "phone_e164": person.phone_e164,
                "email": person.email,
                "extension": person.extension,
                "note": "",
            }
        )
    return rows


async def handover_targets(
    db: AsyncSession,
    agent_id: UUID | None,
    on_call_e164: str | None = None,
    *,
    via_pbx: bool = False,
    flow_targets: list[str] | None = None,
) -> list[dict]:
    """Dispatch-metadata shape. No numbers. Labels unique per call, across
    contacts and members. A person whose number is ``on_call_e164`` (the
    other party on the call) is flagged ``on_call``. On a connected call
    (``via_pbx``) a contact with only an extension is offered too, and an
    extension on the line is flagged. With ``flow_targets`` (a call flow's
    handover ring) the people are those, in that order, not the agent's
    handover contacts, and have no note. One whose phone is not confirmed is
    left out: ``dial_check`` would refuse the dial."""
    if agent_id is None:
        return []
    if flow_targets is not None:
        rows = await _flow_people(db, agent_id, flow_targets, via_pbx=via_pbx)
    else:
        rows = (await load_handover(db, [agent_id])).get(agent_id, [])
    seen: dict[str, int] = {}
    targets = []
    for row in rows:
        extension = pbx_extension(row["extension"]) if via_pbx else None
        if not row["phone_e164"] and not extension:
            continue
        name = row["name"]
        seen[name] = seen.get(name, 0) + 1
        label = name if seen[name] == 1 else f"{name} ({seen[name]})"
        target = {"contact_id": row["contact_id"], "label": label, "note": row["note"]}
        if on_call_e164 and on_call_e164 in (row["phone_e164"], extension):
            target["on_call"] = True
        targets.append(target)
    return targets
