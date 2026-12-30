"""The workspace's connections, and who the agent is talking to.

The agent tools act only for the person in the conversation: Hail reads the
caller's number or the sender's email address from the call, text or email
row, never from the model, so a caller cannot ask for another customer's
tickets.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Final, Literal
from uuid import UUID

import phonenumbers
from hailhq.core.contacts import contacts_union_stmt
from hailhq.core.integrations import catalog, nango
from hailhq.core.integrations.accounts import HOOKS
from hailhq.core.jsonb import merge_object
from hailhq.core.models import (
    Call,
    CallFlow,
    CallFlowNode,
    Email,
    IntegrationConnection,
    PhoneNumber,
    Sms,
)
from hailhq.core.plans import plan_allows
from hailhq.core.pool import CALL_META_FROM_POOL
from hailhq.core.schemas import BROWSER, BROWSER_CONTACTS_META
from sqlalchemy import (
    Integer,
    Text,
    case,
    cast,
    delete,
    func,
    literal_column,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "Person",
    "Where",
    "business_numbers",
    "conversation_person",
    "delete_connection",
    "delete_org_connections",
    "earlier_booked_texts",
    "has_coming_booking",
    "message_bookings",
    "name_misses",
    "needs_account",
    "note_booking",
    "note_name_miss",
    "note_saved",
    "note_was_saved",
    "usable_connection",
    "workspace_connection",
]

logger = logging.getLogger(__name__)


def _valid_e164(value: str | None) -> str | None:
    """``value`` when it is a valid E.164 number; None for a withheld or
    malformed caller ID (``anonymous``), which must never match anyone."""
    if not value or not value.startswith("+"):
        return None
    try:
        parsed = phonenumbers.parse(value, None)
    except phonenumbers.NumberParseException:
        return None
    return value if phonenumbers.is_valid_number(parsed) else None


@dataclass(frozen=True)
class Person:
    """Who the agent is talking to, as Hail knows it."""

    phone: str | None = None
    email: str | None = None
    name: str | None = None
    # An email whose sender could not be confirmed (no DMARC pass).
    unverified_email: bool = False
    # The other detail (phone or email) of the workspace's contact for this
    # person: the same person by another channel, as the workspace says.
    linked: str | None = None

    @property
    def known(self) -> bool:
        return bool(self.phone or self.email)


@dataclass(frozen=True)
class Where:
    """The conversation an integration tool acts in: the call, the text
    being answered, or the email being answered."""

    organization_id: UUID
    channel: Literal["call", "sms", "email"]
    id: UUID
    # The agent answering an email (the email inbox's own agent may answer
    # mail to an address with another default agent). Unused on calls and
    # texts, whose rows say which number the business is on.
    agent_id: UUID | None = None


async def workspace_connection(
    db: AsyncSession, organization_id: UUID, provider: str
) -> IntegrationConnection | None:
    return (
        await db.execute(
            select(IntegrationConnection).where(
                IntegrationConnection.organization_id == organization_id,
                IntegrationConnection.provider == provider,
            )
        )
    ).scalar_one_or_none()


def needs_account(row: IntegrationConnection) -> bool:
    """The sign-in covers several of the tool's accounts and nobody picked
    the one the agents work in."""
    integration = catalog.get_integration(row.provider)
    return (
        integration is not None and integration.many_accounts and row.account_id is None
    )


async def usable_connection(
    db: AsyncSession, organization_id: UUID, provider: str
) -> IntegrationConnection | None:
    """The workspace's connection while its tools may run: Nango is set up,
    the plan includes integrations (always, with billing off), and the
    workspace is connected, to an account the agents work in."""
    if not nango.configured():
        return None
    if not await plan_allows(db, organization_id, "integrations"):
        return None
    row = await workspace_connection(db, organization_id, provider)
    return None if row is None or needs_account(row) else row


async def conversation_person(
    db: AsyncSession,
    organization_id: UUID,
    channel: Literal["call", "sms", "email"],
    conversation_id: UUID,
) -> Person:
    """The other party of a call (the caller, or who Hail called), the
    sender of the text being answered, or the sender of the email being
    answered. Empty when the row is not the workspace's. The workspace's own
    contact for that phone or email adds the other detail as ``linked``."""
    person = await _channel_person(db, organization_id, channel, conversation_id)
    if not person.known:
        return person
    return await _with_contact(db, organization_id, person)


async def _channel_person(
    db: AsyncSession,
    organization_id: UUID,
    channel: Literal["call", "sms", "email"],
    conversation_id: UUID,
) -> Person:
    if channel == "call":
        call = await db.get(Call, conversation_id)
        if call is None or call.organization_id != organization_id:
            return Person()
        if call.transport == BROWSER:
            # The signed-in person, by their own confirmed phone or email.
            own = (call.metadata_ or {}).get(BROWSER_CONTACTS_META) or {}
            if phone := _valid_e164(own.get("sms")):
                return Person(phone=phone)
            return Person(email=own.get("email"))
        phone = call.from_e164 if call.direction == "inbound" else call.to_e164
        return Person(phone=_valid_e164(phone))
    if channel == "sms":
        sms = await db.get(Sms, conversation_id)
        if sms is None or sms.organization_id != organization_id:
            return Person()
        return Person(phone=_valid_e164(sms.from_e164))
    email = await db.get(Email, conversation_id)
    if email is None or email.organization_id != organization_id:
        return Person()
    # A From address proves nothing unless ingest verified it (DMARC pass):
    # a forged From must never read another customer's tickets.
    if not email.from_verified:
        return Person(unverified_email=True)
    return Person(email=email.from_address, name=email.from_name)


async def _with_contact(
    db: AsyncSession, organization_id: UUID, person: Person
) -> Person:
    """``person`` with the other detail of the workspace's contact for their
    phone or email: anyone on the workspace's contact list (a saved contact,
    or a team member of any role), the same list the console shows. Every
    matching entry must hold the same other detail; any disagreement, or
    an entry without one, adds nothing."""
    entries = contacts_union_stmt(organization_id).subquery()
    if person.phone:
        match = entries.c.phone_e164 == person.phone
    else:
        match = func.lower(entries.c.email) == (person.email or "").strip().lower()
    rows = (
        await db.execute(
            select(entries.c.name, entries.c.phone_e164, entries.c.email).where(match)
            # Saved contacts first: their name is the workspace's choice.
            .order_by(entries.c.kind_rank.desc(), entries.c.name)
        )
    ).all()
    if person.phone:
        others = {str(r.email).strip().lower() if r.email else None for r in rows}
    else:
        others = {_valid_e164(r.phone_e164) for r in rows}
    # One entry, or entries that agree: the same person, so their name.
    same_person = len({(r.phone_e164, (r.email or "").lower()) for r in rows}) == 1
    name = person.name or (
        next((r.name for r in rows if r.name), None) if same_person else None
    )
    if len(others) != 1 or None in others:
        # No other detail, or entries that disagree: no link.
        return replace(person, name=name)
    return replace(person, linked=others.pop(), name=name)


async def talk_business_number(
    db: AsyncSession, org_id: UUID, agent_id: UUID | None
) -> str | None:
    """On a conversation from the browser, the number whose place gives the
    business's local time: the one this agent answers, first or later in the
    number's call flow, else the workspace's oldest."""
    # ``voice_agent_id`` names only an agent that answers first.
    in_flow = (
        select(CallFlowNode.id)
        .join(CallFlow, CallFlow.id == CallFlowNode.flow_id)
        .where(
            CallFlow.phone_number_id == PhoneNumber.id,
            CallFlowNode.agent_id == agent_id,
        )
        .exists()
    )
    return await db.scalar(
        select(PhoneNumber.e164)
        .where(
            PhoneNumber.organization_id == org_id,
            PhoneNumber.provisioning_state == "active",
            PhoneNumber.released_at.is_(None),
        )
        .order_by(
            case(
                (PhoneNumber.voice_agent_id == agent_id, 0),
                (in_flow, 1),
                (PhoneNumber.sms_agent_id == agent_id, 2),
                else_=3,
            ),
            PhoneNumber.created_at,
            PhoneNumber.id,
        )
        .limit(1)
    )


async def business_numbers(db: AsyncSession, where: Where) -> list[str]:
    """The business's own phone numbers in the conversation, the numbers the
    agent's clock section reads its time zone from: the number dialed on an
    inbound call, the caller ID on an outbound one (never a shared pool
    number), the number a text came to, and for an email the agent's
    numbers, oldest first."""
    if where.channel == "call":
        call = await db.get(Call, where.id)
        if call is None or call.organization_id != where.organization_id:
            return []
        if call.transport == BROWSER:
            number = await talk_business_number(db, call.organization_id, call.agent_id)
            return [number] if number else []
        if call.direction == "inbound":
            return [call.to_e164] if call.to_e164 else []
        if (call.metadata_ or {}).get(CALL_META_FROM_POOL):
            return []
        return [call.from_e164]
    if where.channel == "sms":
        sms = await db.get(Sms, where.id)
        if sms is None or sms.organization_id != where.organization_id:
            return []
        return [sms.to_e164]
    email = await db.get(Email, where.id)
    if email is None or email.organization_id != where.organization_id:
        return []
    agent_id = where.agent_id or email.agent_id
    if agent_id is None:
        return []
    return list(
        (
            await db.execute(
                select(PhoneNumber.e164)
                .where(
                    PhoneNumber.answered_by(agent_id),
                    PhoneNumber.organization_id == where.organization_id,
                    PhoneNumber.provisioning_state == "active",
                )
                .order_by(PhoneNumber.created_at)
            )
        ).scalars()
    )


# Metadata key on an inbound call or text where the person gave a name that is
# not the one on file: ``name_miss:<provider>``, its value how many times.
_NAME_MISS_KEY = "name_miss"
# How long a wrong name counts against a phone number, over all its calls and
# texts: a caller ID or a text's sender can be faked, and every new call or
# text starts a new run of the tools.
NAME_MISS_WINDOW: Final = timedelta(hours=24)


async def note_name_miss(db: AsyncSession, where: Where, provider: str) -> None:
    """Count one wrong name on the inbound call or text being answered
    (commits). Kept on the row, so a reply that runs again cannot start from
    nothing. An outbound call is not counted: Hail dialled that number."""
    if where.channel == "email":
        return
    model = Call if where.channel == "call" else Sms
    key = f"{_NAME_MISS_KEY}:{provider}"
    current = func.coalesce(
        func.nullif(model.metadata_, literal_column("'null'::jsonb")),
        literal_column("'{}'::jsonb"),
    )
    count = func.coalesce(cast(current.op("->>")(key), Integer), 0) + 1
    await db.execute(
        update(model)
        .where(
            model.id == where.id,
            model.organization_id == where.organization_id,
            model.direction == "inbound",
        )
        .values(metadata_=current.op("||")(func.jsonb_build_object(key, count)))
    )
    await db.commit()


async def name_misses(
    db: AsyncSession, organization_id: UUID, phone: str | None, provider: str
) -> int:
    """The wrong names given from ``phone`` in the workspace's inbound calls
    and texts of the last ``NAME_MISS_WINDOW``."""
    if not phone:
        return 0
    key = f"{_NAME_MISS_KEY}:{provider}"
    since = datetime.now(timezone.utc) - NAME_MISS_WINDOW
    total = 0
    for model in (Call, Sms):
        total += (
            await db.execute(
                select(
                    func.coalesce(
                        func.sum(cast(model.metadata_.op("->>")(key), Integer)), 0
                    )
                ).where(
                    model.organization_id == organization_id,
                    model.direction == "inbound",
                    model.from_e164 == phone,
                    model.requested_at >= since,
                    model.metadata_.has_key(key),
                )
            )
        ).scalar_one()
    return int(total)


# Metadata key on a text or email the agent booked a calendar time for:
# ``calendar_booking:<provider>:<start, ISO 8601>``, its value the minutes.
_BOOKING_KEY = "calendar_booking"


async def note_booking(
    db: AsyncSession, where: Where, provider: str, start: datetime, minutes: int
) -> None:
    """Keep, on the text or email being answered, that a booking is about to
    be made for it (commits). A reply that fails after the booking runs the
    model again from the start, and only this row tells the new run. Calls
    keep nothing: a call's model never starts over."""
    if where.channel == "call":
        return
    model = Sms if where.channel == "sms" else Email
    key = f"{_BOOKING_KEY}:{provider}:{start.isoformat()}"
    await db.execute(
        update(model)
        .where(model.id == where.id, model.organization_id == where.organization_id)
        .values(metadata_=merge_object(model.metadata_, {key: str(minutes)}))
    )
    await db.commit()


# Metadata key on a text or email the agent saved a note for in the tool:
# ``tool_note:<provider>``.
_SAVED_NOTE_KEY = "tool_note"


async def note_saved(db: AsyncSession, where: Where, provider: str) -> None:
    """Keep, on the text or email being answered, that a note was saved for it
    (commits). As ``note_booking``: a reply that runs again saves no second
    one."""
    if where.channel == "call":
        return
    model = Sms if where.channel == "sms" else Email
    await db.execute(
        update(model)
        .where(model.id == where.id, model.organization_id == where.organization_id)
        .values(
            metadata_=merge_object(
                model.metadata_, {f"{_SAVED_NOTE_KEY}:{provider}": "1"}
            )
        )
    )
    await db.commit()


async def note_was_saved(db: AsyncSession, where: Where, provider: str) -> bool:
    """Whether ``note_saved`` kept one for this text or email."""
    if where.channel == "call":
        return False
    model = Sms if where.channel == "sms" else Email
    found = await db.scalar(
        select(model.id).where(
            model.id == where.id,
            model.organization_id == where.organization_id,
            model.metadata_.has_key(f"{_SAVED_NOTE_KEY}:{provider}"),
        )
    )
    return found is not None


async def message_bookings(
    db: AsyncSession, where: Where, provider: str
) -> list[tuple[datetime, int]]:
    """Start and minutes of each booking ``note_booking`` kept for this text
    or email. The calendar says which of them exist: a note is written
    before the request is sent."""
    if where.channel == "call":
        return []
    model = Sms if where.channel == "sms" else Email
    meta = (
        await db.execute(
            select(model.metadata_).where(
                model.id == where.id, model.organization_id == where.organization_id
            )
        )
    ).scalar_one_or_none()
    prefix = f"{_BOOKING_KEY}:{provider}:"
    kept = []
    for key, value in (meta or {}).items():
        if not key.startswith(prefix):
            continue
        try:
            start = datetime.fromisoformat(key.removeprefix(prefix))
            minutes = int(value)
        except (TypeError, ValueError):
            continue  # not a note this module wrote
        if start.tzinfo is not None:
            kept.append((start, minutes))
    return sorted(kept)


# How far back an earlier text of the thread can hold a booking still to come,
# and the most messages read for one.
_EARLIER_WINDOW: Final = timedelta(days=90)
MAX_EARLIER: Final = 5


def has_coming_booking(message: Sms | Email) -> bool:
    """Whether ``note_booking`` kept a time still to come on the message. Only
    a message the agent answers holds one: an outbound row carries the API
    caller's own metadata, whose keys can look the same."""
    if message.direction != "inbound":
        return False
    now = datetime.now(timezone.utc)
    for key in message.metadata_ or {}:
        if not key.startswith(f"{_BOOKING_KEY}:"):
            continue
        try:
            if datetime.fromisoformat(key.split(":", 2)[2]) > now:
                return True
        except (IndexError, TypeError, ValueError):
            continue  # not a note ``note_booking`` wrote
    return False


async def earlier_booked_texts(db: AsyncSession, sms: Sms) -> list[Sms]:
    """The texts before ``sms``, between the same two numbers, that the agent
    booked a coming time for; the newest ``MAX_EARLIER``, oldest first."""
    rows = (
        await db.execute(
            select(Sms)
            .where(
                Sms.organization_id == sms.organization_id,
                Sms.direction == "inbound",
                Sms.from_e164 == sms.from_e164,
                Sms.to_e164 == sms.to_e164,
                Sms.id != sms.id,
                Sms.requested_at <= sms.requested_at,
                Sms.requested_at >= sms.requested_at - _EARLIER_WINDOW,
                cast(Sms.metadata_, Text).contains(f'"{_BOOKING_KEY}:'),
            )
            .order_by(Sms.requested_at.desc())
            .limit(4 * MAX_EARLIER)
        )
    ).scalars()
    return [row for row in rows if has_coming_booking(row)][:MAX_EARLIER][::-1]


# Seconds a disconnect waits for the tool to remove Hail's app.
UNINSTALL_SECONDS: Final = 5.0


async def _uninstall(db: AsyncSession, row: IntegrationConnection) -> None:
    """Remove Hail's app from the tool's account, while the sign-in still
    works. Best effort: a failure is logged and never stops the disconnect.
    Skipped while another workspace is connected to the same account: the
    app's removal would end its sign-in too."""
    hooks = HOOKS.get(row.provider)
    if hooks is None or hooks.uninstall is None or not row.account_id:
        return
    shared = await db.scalar(
        select(IntegrationConnection.id)
        .where(
            IntegrationConnection.provider == row.provider,
            IntegrationConnection.account_id == row.account_id,
            IntegrationConnection.id != row.id,
        )
        .limit(1)
    )
    if shared is not None:
        return
    try:
        async with asyncio.timeout(UNINSTALL_SECONDS):
            await hooks.uninstall(row)
    except Exception as exc:
        logger.warning(
            "integrations: the app stays installed in %s's %s account (%s)",
            row.organization_id,
            row.provider,
            type(exc).__name__,
        )


async def delete_connection(db: AsyncSession, row: IntegrationConnection) -> None:
    """Remove Hail's app from the tool's account where the tool has one,
    delete the sign-in in Nango, then the row (not committed). A Nango
    failure, or Nango not set up, raises with the row kept, so the delete
    can run again: the row is the only pointer to the stored sign-in."""
    if nango.configured():
        await _uninstall(db, row)
    await nango.delete_connection(row.nango_connection_id, row.nango_integration)
    await db.execute(
        delete(IntegrationConnection).where(IntegrationConnection.id == row.id)
    )


async def delete_org_connections(db: AsyncSession, organization_id: UUID) -> int:
    """Every sign-in of a closing workspace, then its rows. Nango first:
    every connection with the workspace's tag (saved or not), then each
    row's own connection; the rows go last, so a failure keeps them and the
    closed-workspace sweep retries. Returns the rows deleted."""
    listed = await nango.list_org_connections(organization_id)
    rows = (
        (
            await db.execute(
                select(IntegrationConnection).where(
                    IntegrationConnection.organization_id == organization_id
                )
            )
        )
        .scalars()
        .all()
    )
    gone = set(listed)
    for row in rows:
        # Before the sign-in it needs is deleted.
        if (row.nango_connection_id, row.nango_integration) in gone:
            await _uninstall(db, row)
    for connection_id, key in listed:
        await nango.delete_connection(connection_id, key)
    for row in rows:
        if (row.nango_connection_id, row.nango_integration) in gone:
            # Deleted in Nango just above: a second delete only logs that
            # Nango has no such connection.
            await db.execute(
                delete(IntegrationConnection).where(IntegrationConnection.id == row.id)
            )
        else:
            await delete_connection(db, row)
        await db.commit()
    return len(rows)
