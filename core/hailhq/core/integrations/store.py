"""The workspace's connections, and who the agent is talking to.

The agent tools act only for the person in the conversation: Hail reads the
caller's number or the sender's email address from the call, text or email
row, never from the model, so a caller cannot ask for another customer's
tickets.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID

import phonenumbers
from hailhq.core.integrations import nango
from hailhq.core.models import (
    Call,
    Contact,
    Email,
    IntegrationConnection,
    OrganizationMember,
    Sms,
    User,
)
from hailhq.core.plans import plan_allows
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "Person",
    "conversation_person",
    "delete_connection",
    "delete_org_connections",
    "usable_connection",
    "workspace_connection",
]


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


async def usable_connection(
    db: AsyncSession, organization_id: UUID, provider: str
) -> IntegrationConnection | None:
    """The workspace's connection while its tools may run: Nango is set up,
    the plan includes integrations (always, with billing off), and the
    workspace is connected."""
    if not nango.configured():
        return None
    if not await plan_allows(db, organization_id, "integrations"):
        return None
    return await workspace_connection(db, organization_id, provider)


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
    """``person`` with the other detail of the workspace's entry for their
    phone or email: a saved contact, or, for a caller, a team member with
    that phone and a verified login email. A member sets their own phone,
    so a member's phone never links to anyone's tickets: only the member's
    own email, when they call from it. Every matching entry must hold the
    same other detail; any disagreement, or an entry without one, adds
    nothing."""
    email = (person.email or "").strip().lower()
    if person.phone:
        contact_match = Contact.phone_e164 == person.phone
        member_match = User.phone_number == person.phone
    else:
        contact_match = func.lower(Contact.email) == email
        member_match = None
    contacts = (
        await db.execute(
            select(Contact.name, Contact.phone_e164, Contact.email).where(
                Contact.organization_id == organization_id, contact_match
            )
        )
    ).all()
    members = (
        (
            await db.execute(
                select(User.name, User.phone_number, User.email, User.email_verified)
                .join(OrganizationMember, OrganizationMember.user_id == User.id)
                .where(
                    OrganizationMember.organization_id == organization_id,
                    member_match,
                )
            )
        ).all()
        if person.phone
        else []
    )
    others: set[str | None] = set()
    for row in contacts:
        others.add(
            (str(row.email).strip().lower() or None)
            if person.phone and row.email
            else (None if person.phone else _valid_e164(row.phone_e164))
        )
    for row in members:
        if not row.email_verified:
            others.add(None)
            continue
        others.add(str(row.email).strip().lower())
    if len(others) != 1 or None in others:
        return person
    name = next((row.name for row in [*contacts, *members] if row.name), None)
    return replace(person, linked=others.pop(), name=person.name or name)


async def delete_connection(db: AsyncSession, row: IntegrationConnection) -> None:
    """Delete the sign-in in Nango, then the row (not committed). A Nango
    failure, or Nango not set up, raises with the row kept, so the delete
    can run again: the row is the only pointer to the stored sign-in."""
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
    for connection_id, key in listed:
        await nango.delete_connection(connection_id, key)
    gone = set(listed)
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
