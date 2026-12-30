"""The email an agent sends its team after each call (``agents.call_summary_to``).

An agent names people (contact wire ids, :mod:`hailhq.core.contact_ids`):
workspace members, by their sign-in address, and saved contacts with an
email address. After a phone call the agent took, the voicebot's call
summary worker writes a short summary (``hailhq.voicebot.callsummary``) and
posts it to ``/internal/agent/call-summary-email``, which emails each of them
once from the workspace's sender, billed like any email.

Recipients are checked when the agent is saved and again for every email: a
member who left the workspace, or a contact that lost its address, gets
nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote
from uuid import UUID

from hailhq.core.config import settings
from hailhq.core.contact_ids import contact_wire_id, parse_contact_id
from hailhq.core.handover import unlink_keep_numbers
from hailhq.core.models import Contact, OrganizationMember, User
from hailhq.core.prompts import local_time
from hailhq.core.urls import join_url
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "CALL_SUMMARY_META",
    "MAX_SUMMARY_RECIPIENTS",
    "SummaryRecipient",
    "SummaryRecipientsInvalid",
    "drop_departed_members",
    "summary_email_body",
    "summary_email_subject",
    "summary_recipients",
    "validate_summary_recipients",
]

logger = logging.getLogger(__name__)

MAX_SUMMARY_RECIPIENTS = 10
# ``emails.metadata`` key of a call summary email: the recipient's wire id.
# With ``call_id`` it makes each person's email unique per call.
CALL_SUMMARY_META = "call_summary_to"
# Postgres "undefined_table": a self-host without the website's member tables.
_UNDEFINED_TABLE = "42P01"
# Turns shown when the model wrote no summary, and their length.
_FALLBACK_TURNS = 8
_FALLBACK_CHARS = 1500
_SUBJECT_NAME_CHARS = 60


@dataclass(frozen=True)
class SummaryRecipient:
    contact_id: str  # wire id
    name: str
    email: str


class SummaryRecipientsInvalid(ValueError):
    def __init__(self, message: str, index: int | None = None) -> None:
        super().__init__(message)
        self.index = index


async def _members(
    db: AsyncSession, org_id: UUID, user_ids: list[UUID]
) -> list[tuple[UUID, str, str | None]]:
    """Members of ``org_id`` among ``user_ids``, with their sign-in address.
    Empty when the member tables are missing (pure self-host); a savepoint
    keeps the caller's transaction usable."""
    if not user_ids:
        return []
    try:
        async with db.begin_nested():
            return [
                (uid, name, email)
                for uid, name, email in (
                    await db.execute(
                        select(User.id, User.name, User.email)
                        .join(
                            OrganizationMember,
                            OrganizationMember.user_id == User.id,
                        )
                        .where(
                            OrganizationMember.organization_id == org_id,
                            User.id.in_(user_ids),
                        )
                    )
                ).all()
            ]
    except ProgrammingError as exc:
        if getattr(exc.orig, "sqlstate", None) != _UNDEFINED_TABLE:
            raise
        logger.debug("call summary: no member tables, members skipped: %s", exc)
        return []


async def summary_recipients(
    db: AsyncSession, org_id: UUID, wire_ids: list[str]
) -> dict[str, SummaryRecipient]:
    """Wire id -> recipient, for ids that are members or contacts of
    ``org_id`` with an email address. Others are left out."""
    contact_ids: list[UUID] = []
    user_ids: list[UUID] = []
    for wire in wire_ids:
        try:
            kind, value = parse_contact_id(wire)
        except ValueError:
            continue
        (user_ids if kind == "member" else contact_ids).append(value)
    out: dict[str, SummaryRecipient] = {}
    if contact_ids:
        for cid, name, email in (
            await db.execute(
                select(Contact.id, Contact.name, Contact.email).where(
                    Contact.organization_id == org_id,
                    Contact.id.in_(contact_ids),
                )
            )
        ).all():
            if email:
                out[str(cid)] = SummaryRecipient(str(cid), name, email)
    for uid, name, email in await _members(db, org_id, user_ids):
        if email:
            wire = contact_wire_id("member", uid)
            out[wire] = SummaryRecipient(wire, name or email, email)
    return out


async def drop_departed_members(
    db: AsyncSession, org_id: UUID, wire_ids: list[str]
) -> list[str]:
    """``wire_ids`` without members who left ``org_id``, so a person who
    rejoins later does not get call summaries again by surprise (the same
    rule as ``handover.prune_departed_members``). Contacts stay."""
    users = {
        w: value
        for w in wire_ids
        for kind, value in [parse_contact_id(w)]
        if kind == "member"
    }
    if not users:
        return wire_ids
    here = {uid for uid, _, _ in await _members(db, org_id, list(users.values()))}
    return [w for w in wire_ids if w not in users or users[w] in here]


async def validate_summary_recipients(
    db: AsyncSession,
    org_id: UUID,
    wire_ids: list[str],
    unchanged: frozenset[str] = frozenset(),
) -> None:
    """Each id is a member or a contact of ``org_id`` with an email address,
    and none is listed twice. Ids in ``unchanged`` (already saved on the
    agent) are not looked up again, so a member who left never blocks an
    unrelated edit: the email skips them."""
    if len(wire_ids) > MAX_SUMMARY_RECIPIENTS:
        raise SummaryRecipientsInvalid(
            f"at most {MAX_SUMMARY_RECIPIENTS} people get call summaries"
        )
    if len(set(wire_ids)) != len(wire_ids):
        raise SummaryRecipientsInvalid("a person is listed twice")
    new = [w for w in wire_ids if w not in unchanged]
    found = await summary_recipients(db, org_id, new)
    for index, wire in enumerate(wire_ids):
        if wire in found or wire in unchanged:
            continue
        kind = parse_contact_id(wire)[0]
        raise SummaryRecipientsInvalid(
            (
                "member not found in this organization"
                if kind == "member"
                else "contact not found, or it has no email address"
            ),
            index,
        )


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _caller_words(text: str) -> str:
    """Text a caller can steer (the summary, their own turns), with nothing
    a mail program makes clickable: the email comes from the workspace's own sender, so a
    link in it would look like the team's. Numbers stay: the call back number
    is the point."""
    return "\n".join(
        _one_line(line) for line in unlink_keep_numbers(text).splitlines()
    ).strip()


def summary_email_subject(
    agent_name: str, other_party: str | None, *, browser: bool = False
) -> str:
    name = _one_line(agent_name)[:_SUBJECT_NAME_CHARS] or "Your agent"
    if browser:
        return f"{name}: conversation from the browser"
    who = other_party or "a hidden number"
    return f"{name}: call with {who}"


def _when(hail_number: str | None, at: datetime) -> str:
    local = local_time(hail_number, at)
    if local is None:
        return f"{at:%A}, {at.day} {at:%B %Y}, {at:%H:%M} UTC"
    zone = local.tzname() or ""
    if not zone[:1].isalpha():  # "-03": say the offset instead
        offset = local.strftime("%z")
        zone = f"UTC{offset[:3]}:{offset[3:]}"
    return f"{local:%A}, {local.day} {local:%B %Y}, {local:%H:%M} {zone}"


def _length(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} min {rest} s" if minutes else f"{rest} s"


def _opening(turns: list[dict[str, Any]], person: str) -> str:
    lines = [
        f"{'Agent' if t['role'] == 'assistant' else person}: "
        + _one_line(_caller_words(t["text"]))
        for t in turns[:_FALLBACK_TURNS]
    ]
    text = "\n".join(lines)
    return text if len(text) <= _FALLBACK_CHARS else text[:_FALLBACK_CHARS] + " [...]"


def summary_email_body(
    *,
    call_id: UUID,
    inbound: bool,
    other_party: str | None,
    other_party_name: str | None,
    hail_number: str | None,
    started_at: datetime,
    duration_seconds: int | None,
    summary: str | None,
    turns: list[dict[str, Any]],
    browser: bool = False,
) -> str:
    """Plain text: who, when, how long, the summary (or how the call
    started, when no summary could be written), and a link to the call. A
    ``browser`` conversation has no phone number to name."""
    who = other_party or "a hidden number"
    if other_party_name:
        who = f"{_one_line(other_party_name)}, {who}"
    if browser:
        lines = ["Someone in your workspace talked to your agent from the browser."]
    else:
        lines = [f"{'Caller' if inbound else 'Your agent called'}: {who}"]
    if hail_number:
        lines.append(f"Your number: {hail_number}")
    lines.append(f"When: {_when(hail_number, started_at)}")
    if (length := _length(duration_seconds)) is not None:
        lines.append(f"Length: {length}")
    if summary and (words := _caller_words(summary)):
        body = f"Summary:\n{words}"
    else:
        body = (
            "No summary could be written for this call. How it started:\n"
            + _opening(turns, "Caller" if inbound else "Person")
        )
    parts = ["\n".join(lines), body]
    if settings.hail_base_url:
        link = join_url(
            settings.hail_base_url,
            f"/console/activity?open={quote(f'call:{call_id}', safe='')}",
        )
        parts.append(f"Open the call: {link}")
    return "\n\n".join(parts) + "\n"
