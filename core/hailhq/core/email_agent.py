"""Email replies by an agent.

``ingest_inbound`` calls :func:`queue_decision` for each new row. A row that
passes every rule becomes ``agent_reply_state = 'pending'``. The voicebot's text
worker (``hailhq.voicebot.emailbot``) claims it, builds the chat from the agent's
instructions and the thread, asks the LLM for one reply, and sends it through
``POST /internal/agent/reply-email``. The route runs the send-time rules again.

Same claim, lease, retry, and thread cap as ``hailhq.core.text_agent``. This
module holds the DB side so the worker stays LLM-only.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Literal

from hailhq.core.billing import has_funds
from hailhq.core.call_summary_email import CALL_SUMMARY_META
from hailhq.core.compliance_gate import normalize_recipient
from hailhq.core.config import settings
from hailhq.core.directory import is_verified_member
from hailhq.core.email_mime import (
    MAX_HEADER_CHARS,
    MAX_SUBJECT_CHARS,
    ParsedMime,
    reference_ids,
    reply_references,
    reply_subject,
)
from hailhq.core.email_sender import from_address_for, inbox_address
from hailhq.core.forward_targets import normalize_address
from hailhq.core.handover import HANDOVER_NOTICE_META
from hailhq.core.jsonb import merge_object
from hailhq.core.models import Agent, Email, EmailDomain, EmailInbox, PhoneNumber, Sms
from hailhq.core.prompts import (
    TEAM_EMAIL_LABEL,
    SenderTrust,
    build_email_instructions,
    number_with_one_zone,
    safe_clock_section,
)
from hailhq.core.provider_config import answers_on_own_model
from hailhq.core.providers.email.ses import SES_NOT_ACCEPTED_FAILURES
from hailhq.core.text_agent import (
    CHAT_LIMIT,
    MAX_ATTEMPTS,
    MAX_REPLIES_PER_THREAD,
    REPLY_CAP_WINDOW,
    RETRY_BACKOFF,
)
from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    any_,
    cast,
    false,
    func,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

logger = logging.getLogger("hailhq.core.email_agent")

__all__ = [
    "FOLLOW_UP_KEY",
    "FOLLOW_UP_ROOT",
    "MAX_HEADER_CHARS",
    "MAX_REPLY_CHARS",
    "MAX_TOOL_SENDS",
    "SPOKEN_ADDRESS_KEY",
    "ClaimedEmailReply",
    "EmailRoute",
    "EmailScope",
    "ReplyDecision",
    "SpokenSends",
    "answers_emails",
    "build_chat_messages",
    "claim_pending_reply",
    "email_history_filter",
    "email_route",
    "email_thread",
    "emails_sent_on_call",
    "finish_reply",
    "follow_up_root",
    "is_authenticated",
    "plain_body",
    "prior_reply",
    "proves_sender",
    "queue_decision",
    "replies_in_thread",
    "reply_address",
    "reply_clock",
    "reply_references",
    "reply_subject",
    "retry_reply",
    "routed_agent",
    "run_refusal",
    "same_thread",
    "sender_refusal",
    "sender_trust",
    "spoken_address_key",
    "spoken_address_sends",
    "stamp_skip",
    "thread_lock_key",
    "tool_sends_for_reply",
    "with_skip_reason",
]

MAX_REPLY_CHARS = 5000  # same cap as the send_email tool
# A worker that has not finished within this long is presumed dead. Longer than
# the text lease: one email run has a three-minute model/tool budget and
# the reply post, so a slow run must not be claimed again and paid twice.
EMAIL_CLAIM_LEASE = timedelta(minutes=5)
# Characters of one email in the chat. Quoted history makes bodies long.
MAX_EMAIL_CHARS = 6000
# HTML read per email, cut before parsing so a huge body costs a bounded time.
MAX_HTML_CHARS = 200_000
# Texts and emails one reply run may send, so one email cannot spend without limit.
MAX_TOOL_SENDS = 3
# Newest ids read from one email's headers when finding its thread. The sender
# writes them, and asyncpg takes at most 32767 query arguments.
MAX_REFERENCED_IDS = 100
# How long a caller may answer an email their call sent them and still reach
# the agent under the "members" scope.
FOLLOW_UP_REPLY_WINDOW = timedelta(days=14)
# Metadata key on an email a phone call sent to the caller's own address
# (on file, in the help desk, or spoken), with the value FOLLOW_UP_ROOT. The
# agent's replies in that thread carry the call email's id under it. Only
# replies to those emails pass the "members" scope.
FOLLOW_UP_KEY = "caller_follow_up"
FOLLOW_UP_ROOT = "true"

ReplyState = Literal["done", "skipped", "failed"]

_NO_REPLY_LOCAL = re.compile(
    r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|postmaster|bounces?)"
    r"([+.\-_].*)?$"
)
# Why a stored row stays out of the chat: nothing proved who wrote it, or it was
# never meant for the agent.
_AGENT_SEND_KEYS = ("reply_to_email_id", "inbound_email_id", "thread_sender")
_NOT_TEAM_SEND_KEYS = ("forwarded_from", "system_kind", "call_id", "tool_invocation_id")
_UNTRUSTED_SKIPS = (
    "auto_generated",
    "sender_blocked",
    "sender_not_member",
    "sender_not_verified",
    "spam",
    "virus",
)


@dataclass(frozen=True)
class ReplyDecision:
    agent: Agent
    state: Literal["pending", "skipped"]
    reason: str | None = None


@dataclass(frozen=True)
class EmailRoute:
    """Who answers mail that came to one address of ``domain``.

    ``inbox`` is the email inbox the mail came to, or None for any other
    address on the domain. ``by_inbox`` is True when that email inbox's own
    agent answers; with no agent there, the domain's agent and scope answer,
    as for any other address on the domain. Replies go out from the address
    the mail came to (``reply_from``).
    """

    domain: EmailDomain
    inbox: EmailInbox | None
    agent_id: uuid.UUID | None
    scope: str
    by_inbox: bool

    @property
    def reply_from(self) -> str:
        if self.inbox is not None:
            return inbox_address(self.domain, self.inbox.local_part)
        return from_address_for(self.domain)


async def email_route(
    db: AsyncSession, domain: EmailDomain, inbox_id: uuid.UUID | None
) -> EmailRoute:
    """The route of mail to ``domain`` that came to email inbox ``inbox_id``
    (an inbound row's ``email_inbox_id``). The one place that reads an
    agent and scope off ``email_domains`` or ``email_inboxes``."""
    inbox = await db.get(EmailInbox, inbox_id) if inbox_id is not None else None
    if inbox is not None and inbox.email_domain_id != domain.id:
        inbox = None
    if inbox is not None and inbox.email_agent_id is not None:
        return EmailRoute(
            domain, inbox, inbox.email_agent_id, inbox.email_agent_scope, True
        )
    return EmailRoute(
        domain, inbox, domain.email_agent_id, domain.email_agent_scope, False
    )


@dataclass(frozen=True)
class ClaimedEmailReply:
    email: Email
    agent: Agent
    route: EmailRoute
    attempt: int  # which claim this is, 1-based

    @property
    def domain(self) -> EmailDomain:
        return self.route.domain


def answers_emails(agent: Agent | None) -> bool:
    """True for a live agent with ``email_enabled``: the one test for queueing,
    claiming, and sending an email reply."""
    return agent is not None and agent.status == "live" and agent.email_enabled


async def routed_agent(
    db: AsyncSession, email: Email
) -> tuple[EmailRoute, Agent] | None:
    """The route of this inbound row and the agent that answers it now, or
    None when either is gone or the agent stopped answering email."""
    if email.email_domain_id is None:
        return None
    domain = await db.get(EmailDomain, email.email_domain_id)
    if domain is None:
        return None
    route = await email_route(db, domain, email.email_inbox_id)
    if route.agent_id is None:
        return None
    # A custom domain with sends off cannot send the reply, so no run starts.
    if domain.kind == "custom" and (
        domain.verification_status != "verified"
        or not domain.inbound_enabled
        or not domain.sends_enabled
    ):
        return None
    agent = await db.get(Agent, route.agent_id)
    if not answers_emails(agent):
        return None
    assert agent is not None
    return route, agent


def proves_sender(parsed: ParsedMime, dmarc_verdict: str | None) -> bool:
    """One well-formed ``From`` address and a DMARC ``PASS``. Ingest stores the
    answer in ``emails.from_verified``."""
    return parsed.from_count == 1 and parsed.from_clean and dmarc_verdict == "PASS"


def is_authenticated(email: Email) -> bool:
    """True when ingest proved the ``From`` address. Tools and thread history
    need it, under every scope."""
    return email.from_verified is True


def with_skip_reason(reason: str) -> ColumnElement[Any]:
    """``metadata`` with this skip reason merged in."""
    return merge_object(Email.metadata_, {"agent_skip_reason": reason})


def _sender_blocked(sender: str, base_domain: str) -> bool:
    """True for an address that must never get a reply: a daemon, a noreply
    box, or Hail itself. A hail-mail reply comes from the base domain and a
    custom-domain reply from ``noreply@`` or an email inbox; every agent reply
    carries ``Auto-Submitted``, which ingest skips, so two agents never answer
    each other. A custom domain's host is not checked: the team's members send
    from it, and a member who Cc's themselves still gets a reply."""
    local, _, host = sender.rpartition("@")
    if not local or not host:
        return True
    if _NO_REPLY_LOCAL.match(local):
        return True
    return bool(base_domain) and host == base_domain.lower()


async def sender_refusal(
    db: AsyncSession,
    route: EmailRoute,
    *,
    sender: str,
    verified: bool,
    message_ids: Collection[str] = (),
) -> str | None:
    """Why this sender may not reach the agent, or None. Fails closed.

    DMARC ``PASS`` is the only proof of a ``From`` address. SES reports ``GRAY``
    when any SPF or DKIM check passed for a domain with no policy or ``p=none``,
    aligned or not, so a forger with a valid signature of their own gets
    ``GRAY``. Unproven mail gets no reply under any scope: a reply to a forged
    ``From`` would reach an innocent third party.

    Under ``members`` a person who is not a member still reaches the agent
    when they answer an email a call sent them from this address
    (``message_ids``: the mail's ``In-Reply-To`` and ``References``). A
    caller who asked for a follow-up by email gets their reply answered.
    Call emails come from the domain's own address, so this holds only for
    the domain's agent, never an email inbox's own agent.
    """
    if not verified:
        return "sender_not_verified"
    if route.scope == "anyone":
        return None
    if await is_verified_member(db, route.domain.organization_id, sender):
        return None
    if (
        message_ids
        and not route.by_inbox
        and await _follow_up_root(db, route.domain, sender, message_ids)
    ):
        return None
    return "sender_not_member"


async def follow_up_root(
    db: AsyncSession, route: EmailRoute, email: Email
) -> uuid.UUID | None:
    """The call email whose thread this inbound ``email`` answers, when its
    sender may answer it (``_follow_up_root``). The agent's reply carries it
    under ``FOLLOW_UP_KEY``, so the caller's next answer to that reply passes
    too, however few references their mail client keeps. None on an email
    inbox's own agent (see ``sender_refusal``)."""
    if route.by_inbox or not is_authenticated(email):
        return None
    sender = normalize_address(email.from_address)
    return await _follow_up_root(db, route.domain, sender, _referenced_ids(email))


async def _follow_up_root(
    db: AsyncSession, domain: EmailDomain, sender: str, message_ids: Collection[str]
) -> uuid.UUID | None:
    """The call email that ``message_ids`` answer, directly or through an
    agent reply in its thread, or None. A call email (``FOLLOW_UP_KEY``
    set to ``FOLLOW_UP_ROOT``) is one a phone call sent from this address
    to ``sender`` alone, at most ``FOLLOW_UP_REPLY_WINDOW`` ago; an agent
    reply names it by id. The window counts from the call email, however
    long the thread. Mail the team sent through the API, a call's email to
    a contact named on the call, and agent threads that did not start from
    a call email do not count: their replies stay with the team."""
    ids = _clean_ids(message_ids)
    if not ids:
        return None
    marker = Email.metadata_[FOLLOW_UP_KEY].astext
    named = select(Email.id, marker).where(
        _sent_to_alone(domain, sender), marker.is_not(None), _named_by(ids)
    )
    roots: set[uuid.UUID] = set()
    newest = named.order_by(Email.requested_at.desc()).limit(10)
    for row_id, value in (await db.execute(newest)).all():
        if value == FOLLOW_UP_ROOT:
            roots.add(row_id)
        else:
            try:
                roots.add(uuid.UUID(value))
            except ValueError:
                continue
    if not roots:
        return None
    since = datetime.now(timezone.utc) - FOLLOW_UP_REPLY_WINDOW
    stmt = select(Email.id).where(
        Email.id.in_(roots),
        _sent_to_alone(domain, sender),
        marker == FOLLOW_UP_ROOT,
        Email.requested_at >= since,
    )
    return (await db.execute(stmt.limit(1))).scalars().first()


def _clean_ids(message_ids: Collection[str]) -> set[str]:
    # Callers pass ``_bounded_references``: never cut here, or the root goes.
    return {i.strip() for i in message_ids if i and i.strip()}


def _recipient(address: ColumnElement[str]) -> ColumnElement[str]:
    """``reply_address`` in SQL: lowercase, no trailing dot. A ``+tag`` is
    kept: a reply passes only from the exact address the call email went
    to."""
    return func.rtrim(func.lower(func.btrim(address)), ".")


def reply_address(address: str) -> str:
    """The address a caller's reply must come from: the one the call email
    went to, lowercase and without a trailing dot, ``+tag`` kept. Only the
    spam caps fold ``+tag`` aliases (``spoken_address_key``)."""
    return address.strip().lower().rstrip(".")


def _to_alone(sender: str, model: Any = Email) -> ColumnElement[bool]:
    """Outbound mail with ``sender`` as its one recipient."""
    return and_(
        model.direction == "outbound",
        func.cardinality(model.to_addresses) == 1,
        _recipient(model.to_addresses[1]) == reply_address(sender),
    )


def _sent_to_alone(
    domain: EmailDomain, sender: str, model: Any = Email
) -> ColumnElement[bool]:
    """Outbound mail from this address with ``sender`` as its one recipient."""
    return and_(
        model.organization_id == domain.organization_id,
        model.email_domain_id == domain.id,
        _to_alone(sender, model),
    )


def _call_email_to(sender: str) -> ColumnElement[bool]:
    """The email a phone call sent ``sender``, which their reply answers:
    the agent wrote it on the call, and only the server sets
    ``FOLLOW_UP_KEY``. The agent's later replies go to the exact address and
    pass the usual rules."""
    return and_(
        _to_alone(sender),
        Email.metadata_[FOLLOW_UP_KEY].astext == FOLLOW_UP_ROOT,
    )


def _named_by(ids: set[str]) -> ColumnElement[bool]:
    return or_(
        Email.message_id.in_(ids),
        Email.provider_message_id.in_(_provider_message_ids(ids)),
    )


def may_have_reached_someone():
    """Any email row but one SES proved it never took."""
    return or_(
        Email.status != "failed",
        Email.end_reason.is_(None),
        Email.end_reason.not_in(SES_NOT_ACCEPTED_FAILURES),
    )


async def replies_in_thread(
    db: AsyncSession,
    organization_id: uuid.UUID,
    sender: str,
    *,
    excluding_run: uuid.UUID | None = None,
) -> int:
    """Agent sends for this sender within ``REPLY_CAP_WINDOW``: replies, and
    tool sends in any channel. A run that only uses tools still counts.
    ``excluding_run`` leaves out the tool sends of that inbound email's run.
    Every reply row counts, because a later attempt can send a throttled one.
    A tool email SES never took stays out: no attempt sends it again."""
    since = datetime.now(timezone.utc) - REPLY_CAP_WINDOW

    def not_this_run(model: type[Email | Sms]):
        if excluding_run is None:
            return true()
        run = model.metadata_["inbound_email_id"].astext
        return run.is_distinct_from(str(excluding_run))

    emails = select(func.count(Email.id)).where(
        Email.organization_id == organization_id,
        Email.direction == "outbound",
        Email.agent_id.is_not(None),
        Email.requested_at >= since,
        or_(
            and_(
                Email.metadata_["reply_to_email_id"].astext.is_not(None),
                sender == any_(Email.to_addresses),
            ),
            and_(
                Email.metadata_["thread_sender"].astext == sender,
                not_this_run(Email),
                may_have_reached_someone(),
            ),
        ),
    )
    texts = select(func.count(Sms.id)).where(
        Sms.organization_id == organization_id,
        Sms.direction == "outbound",
        Sms.agent_id.is_not(None),
        Sms.requested_at >= since,
        Sms.metadata_["thread_sender"].astext == sender,
        not_this_run(Sms),
    )
    total = int((await db.execute(emails)).scalar_one() or 0)
    return total + int((await db.execute(texts)).scalar_one() or 0)


async def prior_reply(db: AsyncSession, email: Email) -> Email | None:
    """The reply the agent already wrote for this inbound row, or None. Its
    existence means a retry: the row was under the cap when the reply was
    written. Only an agent's row to this sender counts."""
    stmt = (
        select(Email)
        .where(
            Email.organization_id == email.organization_id,
            Email.direction == "outbound",
            Email.agent_id.is_not(None),
            Email.metadata_["reply_to_email_id"].astext == str(email.id),
            Email.to_addresses == [normalize_address(email.from_address)],
        )
        .order_by(Email.requested_at)
    )
    return (await db.execute(stmt)).scalars().first()


async def run_refusal(
    db: AsyncSession,
    route: EmailRoute,
    email: Email,
    *,
    check_cap: bool = True,
    count_own_sends: bool = False,
    before_model: bool = False,
) -> str | None:
    """Why this row must not be answered now, or None. Scope, cap, and funds
    can change between ingest and a claim, and the model costs money.

    ``check_cap`` is off when the reply already exists and only needs sending.
    The run's own tool sends do not stop its one reply, so they count only with
    ``count_own_sends``: the tool routes use it, and a tool send cannot take the
    last slot twice.

    ``before_model`` also asks for funds for the model work. Once the model has
    worked, a reply needs only its email's funds: a call that used the last
    plan minute meanwhile must not throw away a written answer.
    """
    sender = normalize_address(email.from_address)
    refusal = await sender_refusal(
        db,
        route,
        sender=sender,
        verified=is_authenticated(email),
        message_ids=_referenced_ids(email),
    )
    if refusal is not None:
        return refusal
    if check_cap:
        count = await replies_in_thread(
            db,
            email.organization_id,
            sender,
            excluding_run=None if count_own_sends else email.id,
        )
        if count >= MAX_REPLIES_PER_THREAD:
            return "thread_cap"
    org = email.organization_id
    if not await has_funds(db, org, "email"):
        return "insufficient_funds"
    if (
        before_model
        and not await answers_on_own_model(db, org)
        and not await has_funds(db, org, "email_reply")
    ):
        return "insufficient_funds"
    return None


async def sender_trust(db: AsyncSession, email: Email) -> SenderTrust:
    """What the prompt may say about a proven sender."""
    sender = normalize_address(email.from_address)
    member = await is_verified_member(db, email.organization_id, sender)
    return "member" if member else "outside"


async def queue_decision(
    db: AsyncSession,
    route: EmailRoute,
    *,
    parsed: ParsedMime,
    envelope_from: str,
    dmarc_verdict: str | None,
    suppress: str | None,
    over_cap: bool,
    funded: bool,
    base_domain: str,
) -> ReplyDecision | None:
    """What to do with a new inbound row. None when no agent answers this
    address. The first failed rule names the skip reason; funds come last, so
    the out-of-credit alert means a reply was really missed."""
    domain = route.domain
    if route.agent_id is None:
        return None
    # Same rule as routed_agent: a custom domain with sends off gets no run,
    # so it must not queue one or stamp a skip reason such as no funds.
    if domain.kind == "custom" and not domain.sends_enabled:
        return None
    agent = await db.get(Agent, route.agent_id)
    if not answers_emails(agent):
        return None
    assert agent is not None

    def skip(reason: str) -> ReplyDecision:
        return ReplyDecision(agent=agent, state="skipped", reason=reason)

    if suppress is not None:
        return skip(suppress)
    if over_cap:
        return skip("inbound_rate_limit")
    if parsed.auto_generated or not envelope_from:
        return skip("auto_generated")
    sender = normalize_address(parsed.from_address or "")
    if _sender_blocked(sender, base_domain):
        return skip("sender_blocked")
    refusal = await sender_refusal(
        db,
        route,
        sender=sender,
        verified=proves_sender(parsed, dmarc_verdict),
        message_ids=_bounded_references(parsed.references_ids, parsed.in_reply_to),
    )
    if refusal is not None:
        return skip(refusal)
    count = await replies_in_thread(db, domain.organization_id, sender)
    if count >= MAX_REPLIES_PER_THREAD:
        return skip("thread_cap")
    if not funded:
        return skip("insufficient_funds")
    return ReplyDecision(agent=agent, state="pending")


async def _expire_unclaimable(db: AsyncSession, now: datetime) -> None:
    """Close rows that must not be answered: too old, or out of attempts."""
    base = (
        Email.direction == "inbound",
        or_(
            Email.agent_reply_state == "pending",
            and_(
                Email.agent_reply_state == "processing",
                Email.agent_reply_available_at <= now,
            ),
        ),
    )
    cutoff = now - timedelta(seconds=settings.hail_text_reply_max_age_seconds)
    await db.execute(
        update(Email)
        .where(*base, Email.requested_at < cutoff)
        .values(
            agent_reply_state="skipped",
            metadata_=with_skip_reason("expired"),
        )
    )
    await db.execute(
        update(Email)
        .where(*base, Email.agent_reply_attempts >= MAX_ATTEMPTS)
        .values(agent_reply_state="failed")
    )
    # Nothing retries a reply this old, so none may stay queued forever.
    await db.execute(
        update(Email)
        .where(
            Email.direction == "outbound",
            Email.status == "queued",
            Email.agent_id.is_not(None),
            or_(
                Email.metadata_["reply_to_email_id"].astext.is_not(None),
                Email.metadata_["inbound_email_id"].astext.is_not(None),
            ),
            Email.requested_at < cutoff,
        )
        .values(status="failed", end_reason="expired", failed_at=now)
    )


async def claim_pending_reply(db: AsyncSession) -> ClaimedEmailReply | None:
    """Claim the oldest answerable inbound email that still has an agent, or
    None. Same locking and lease rules as ``text_agent.claim_pending_reply``."""
    now = datetime.now(timezone.utc)
    await _expire_unclaimable(db, now)
    stmt = (
        select(Email)
        .where(
            Email.direction == "inbound",
            or_(
                and_(
                    Email.agent_reply_state == "pending",
                    or_(
                        Email.agent_reply_available_at.is_(None),
                        Email.agent_reply_available_at <= now,
                    ),
                ),
                and_(
                    Email.agent_reply_state == "processing",
                    Email.agent_reply_available_at <= now,
                ),
            ),
        )
        .order_by(Email.requested_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    while True:
        email = (await db.execute(stmt)).scalar_one_or_none()
        if email is None:
            await db.commit()  # keep the expiry updates
            return None
        routed = await routed_agent(db, email)
        if routed is not None:
            route, agent = routed
            # The route may have moved to another agent since ingest.
            email.agent_id = agent.id
            email.agent_reply_state = "processing"
            email.agent_reply_attempts += 1
            email.agent_reply_available_at = now + EMAIL_CLAIM_LEASE
            attempt = email.agent_reply_attempts
            await db.commit()
            return ClaimedEmailReply(
                email=email, agent=agent, route=route, attempt=attempt
            )
        # Routing changed between ingest and now: drop it and take the next row.
        await finish_reply(db, email, "skipped", reason="no_agent")


async def stamp_skip(db: AsyncSession, email_id: uuid.UUID, reason: str) -> None:
    """Say why a row got no reply. A sender refusal also keeps the row out of
    later chats (``_trusted_inbound``), and no funds raises the console's
    out-of-credit alert. A reply left queued will not be retried now, so it is
    marked failed; a send still running overwrites that with its result."""
    row = await db.get(Email, email_id)
    if row is None or row.direction != "inbound":
        return
    meta = dict(row.metadata_ or {})
    meta["agent_skip_reason"] = reason
    if reason == "insufficient_funds":
        reasons = list(meta.get("suppressed_reasons") or [])
        if reason not in reasons:
            reasons.append(reason)
        meta["suppressed_reasons"] = reasons
    row.metadata_ = meta
    prior = await prior_reply(db, row)
    if prior is not None and prior.status == "queued":
        await db.execute(
            update(Email)
            .where(
                Email.id == prior.id,
                Email.status == "queued",
                Email.requested_at == prior.requested_at,
            )
            .values(
                status="failed",
                end_reason=reason,
                failed_at=datetime.now(timezone.utc),
            )
            .execution_options(synchronize_session=False)
        )
    await db.commit()


async def finish_reply(
    db: AsyncSession,
    email: Email,
    state: ReplyState,
    *,
    attempt: int | None = None,
    reason: str | None = None,
) -> bool:
    """Record the final state, and with ``reason`` why it was skipped. With
    ``attempt`` it applies only while that claim still owns the row. Return
    whether the row was updated, so stale attempts report lost ownership."""
    stmt = update(Email).where(Email.id == email.id)
    if attempt is not None:
        stmt = stmt.where(
            Email.agent_reply_state == "processing",
            Email.agent_reply_attempts == attempt,
        )
    result = await db.execute(stmt.values(agent_reply_state=state))
    await db.commit()
    if reason is not None and result.rowcount:  # type: ignore[attr-defined]
        await stamp_skip(db, email.id, reason)
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def retry_reply(
    db: AsyncSession, claimed: ClaimedEmailReply, *, delay: timedelta | None = None
) -> str | None:
    """Back to ``pending`` after a backoff, or ``failed`` once ``MAX_ATTEMPTS``
    claims are used. None when the claim lost the row.

    ``delay`` means an earlier send may still be running, so nothing failed: the
    row waits that long, and this claim does not count as an attempt.
    """
    waiting = delay is not None
    if not waiting and claimed.attempt >= MAX_ATTEMPTS:
        settled = await finish_reply(
            db, claimed.email, "failed", attempt=claimed.attempt
        )
        return "failed" if settled else None
    wait = delay or RETRY_BACKOFF * 2 ** (claimed.attempt - 1)
    result = await db.execute(
        update(Email)
        .where(
            Email.id == claimed.email.id,
            Email.agent_reply_state == "processing",
            Email.agent_reply_attempts == claimed.attempt,
        )
        .values(
            agent_reply_state="pending",
            agent_reply_available_at=datetime.now(timezone.utc) + wait,
            agent_reply_attempts=claimed.attempt - 1 if waiting else claimed.attempt,
        )
    )
    await db.commit()
    return "pending" if result.rowcount else None  # type: ignore[attr-defined]


def thread_lock_key(email: Email) -> str:
    """Advisory-lock key for this sender's thread."""
    return (
        f"reply-email:{email.organization_id}:{normalize_address(email.from_address)}"
    )


def _referenced_ids(email: Email) -> list[str]:
    return _bounded_references(email.references_ids, email.in_reply_to)


def _bounded_references(
    references: list[str] | None, in_reply_to: str | None
) -> list[str]:
    """At most ``MAX_REFERENCED_IDS`` references, then ``In-Reply-To``. A
    long list keeps its first id, the thread's root (a call follow-up starts
    the thread), and the newest ones."""
    ids = [i.strip() for i in references or [] if i and i.strip()]
    if len(ids) > MAX_REFERENCED_IDS:
        ids = ids[:1] + ids[-(MAX_REFERENCED_IDS - 1) :]
    if in_reply_to and in_reply_to.strip():
        ids.append(in_reply_to.strip())
    return ids


def _provider_message_ids(message_ids: set[str]) -> set[str]:
    """SES overrides ``Message-ID`` on outbound mail with its own id at an SES
    host, so a referenced reply is found through ``provider_message_id``."""
    return {message_id.strip("<> ").partition("@")[0] for message_id in message_ids}


def _virus_safe(model=Email):
    return or_(
        model.virus_verdict.is_(None),
        func.upper(model.virus_verdict).not_in(("FAIL", "FAILED")),
    )


def _trusted_inbound(model=Email):
    """Inbound rows the chat may quote. ``from_verified`` is the allowlist: a
    forged row with the same ``From`` stays out, and so does any row ingest did
    not prove. The other checks only take rows away."""
    return and_(
        model.direction == "inbound",
        model.from_verified.is_(True),
        or_(model.spam_verdict.is_(None), model.spam_verdict != "FAIL"),
        _virus_safe(model),
        or_(
            model.metadata_["agent_skip_reason"].astext.is_(None),
            model.metadata_["agent_skip_reason"].astext.not_in(_UNTRUSTED_SKIPS),
        ),
    )


def _agent_wrote(row: Email) -> bool:
    """An agent's outbound row. Deleting the agent clears ``agent_id``, so the
    metadata counts too. A call email (``FOLLOW_UP_KEY``) is the agent's own
    words on the call."""
    meta = row.metadata_ or {}
    return (
        row.agent_id is not None
        or FOLLOW_UP_KEY in meta
        or any(key in meta for key in _AGENT_SEND_KEYS)
    )


def email_history_filter(sender: str, *, allow_call_mail: bool = False):
    """The same sender-proof and provenance rules as thread history, in SQL.

    Search applies this before LIMIT so excluded mail cannot hide valid matches.
    Caller queries still own organization, inbox and peer boundaries.
    """

    def has_key(key):
        return func.coalesce(Email.metadata_.has_key(key), false())

    agent_wrote = or_(
        Email.agent_id.is_not(None), *(has_key(k) for k in _AGENT_SEND_KEYS)
    )
    parent = aliased(Email)
    parent_id = func.coalesce(
        Email.metadata_["reply_to_email_id"].astext,
        Email.metadata_["inbound_email_id"].astext,
    )
    trusted_parent = (
        select(parent.id)
        .where(
            cast(parent.id, Text) == parent_id,
            parent.organization_id == Email.organization_id,
            parent.email_domain_id == Email.email_domain_id,
            _trusted_inbound(parent),
            func.lower(parent.from_address) == sender,
        )
        .correlate(Email)
        .exists()
    )
    team_send = and_(~agent_wrote, *(~has_key(k) for k in _NOT_TEAM_SEND_KEYS))
    if allow_call_mail:
        # Browser and outbound voice scopes already fix both mailbox and peer.
        # Their own call sends have no inbound email parent to prove.
        team_send = or_(
            team_send,
            and_(
                ~agent_wrote,
                Email.metadata_["call_id"].astext.is_not(None),
                ~has_key("forwarded_from"),
                ~has_key("system_kind"),
                # A call summary quotes the caller; the team did not write it.
                ~has_key(CALL_SUMMARY_META),
            ),
        )
    return and_(
        _virus_safe(),
        or_(
            _trusted_inbound(),
            and_(
                Email.direction == "outbound",
                or_(and_(agent_wrote, trusted_parent), team_send),
            ),
            _call_email_to(sender),
        ),
    )


async def email_thread(
    db: AsyncSession, email: Email, *, scope: EmailScope | None = None
) -> list[Email]:
    """The thread up to and including ``email``, oldest first, at most
    ``CHAT_LIMIT`` rows.

    A claimed inbound message proves its sender. An explicitly selected message
    may be inbound or outbound, but must belong to the server-selected scope.
    References never expand that person's organization or inbox access.
    """
    if scope is not None:
        authorized = (
            await db.execute(scope.query().where(Email.id == email.id))
        ).scalar_one_or_none()
        if authorized is None:
            return []
    elif not is_authenticated(email):
        return [email]
    sender = scope.peer if scope is not None else normalize_address(email.from_address)
    seen: dict[uuid.UUID, Email] = {email.id: email}
    frontier = [email]
    while frontier and len(seen) < CHAT_LIMIT:
        ids = {i for row in frontier for i in _referenced_ids(row)}
        if not ids:
            break
        stmt = (
            scope.query()
            if scope is not None
            else select(Email).where(
                Email.organization_id == email.organization_id,
                Email.email_domain_id == email.email_domain_id,
                email_history_filter(sender),
                or_(
                    and_(
                        Email.direction == "inbound",
                        func.lower(Email.from_address) == sender,
                    ),
                    and_(
                        Email.direction == "outbound",
                        sender == any_(Email.to_addresses),
                    ),
                    _call_email_to(sender),
                ),
            )
        )
        stmt = stmt.where(
            or_(
                Email.message_id.in_(ids),
                Email.provider_message_id.in_(_provider_message_ids(ids)),
            ),
        )
        # Newest first, so a long thread keeps its recent mail.
        newest = stmt.order_by(Email.requested_at.desc()).limit(CHAT_LIMIT)
        rows = (await db.execute(newest)).scalars().all()
        frontier = [r for r in rows if r.id not in seen]
        seen.update({r.id: r for r in frontier})
    earlier = [row for row in seen.values() if row.id != email.id]
    earlier.sort(key=lambda r: r.requested_at)
    return earlier[-(CHAT_LIMIT - 1) :] + [email]


class _TextExtractor(HTMLParser):
    """The visible text of an HTML body."""

    _HIDDEN = frozenset({"script", "style"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._HIDDEN:
            self._hidden += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN and self._hidden:
            self._hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)


def _html_text(body_html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(body_html[:MAX_HTML_CHARS])
        parser.close()
    except (AssertionError, ValueError):
        # Sender-written markup must not fail the reply. Keep what was read.
        logger.warning("email html could not be parsed to the end")
    return " ".join(" ".join(parser.parts).split())


def plain_body(email: Email) -> str:
    body = email.body_text
    if not (body or "").strip() and email.body_html:
        body = _html_text(email.body_html)
    return (body or "").strip()[:MAX_EMAIL_CHARS]


async def reply_clock(
    db: AsyncSession, agent: Agent, received_at: datetime | None = None
) -> str | None:
    """The date and time section for an email reply. An email has no phone
    number, so the business's time zone comes from the active numbers the
    agent answers calls or texts on, oldest first, skipping one with several
    zones; without one the model gets UTC. A failure leaves the section out
    instead of failing the reply, and a failed lookup is rolled back to a
    savepoint so the rest of the caller's session still works."""
    now = datetime.now(timezone.utc)
    try:
        async with db.begin_nested():
            numbers = list(
                (
                    await db.execute(
                        select(PhoneNumber.e164)
                        .where(
                            PhoneNumber.answered_by(agent.id),
                            PhoneNumber.organization_id == agent.organization_id,
                            PhoneNumber.provisioning_state == "active",
                        )
                        .order_by(PhoneNumber.created_at)
                    )
                ).scalars()
            )
    except DBAPIError as exc:
        if exc.connection_invalidated:
            raise  # the session is gone: let the reply fail here, clearly
        logger.exception("could not look up the agent's numbers for the clock")
        numbers = []
    return safe_clock_section(
        started_at=now,
        channel="email",
        business_number=number_with_one_zone(numbers, now),
        received_at=received_at,
    )


def build_chat_messages(
    agent: Agent,
    thread: list[Email],
    *,
    trust: SenderTrust,
    sends_tried: bool = False,
    clock: str | None = None,
    tool_names: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """OpenAI-style messages: the system message, then the thread. Mail from
    people is ``user``, labeled so the model reads it as mail, and only an
    agent's own replies are ``assistant``. ``sends_tried`` means an earlier
    attempt at this reply used the send tools, and the chat does not show them.
    ``tool_names`` are the run's tools, so the prompt names no other."""
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": build_email_instructions(
                agent.system_prompt,
                trust=trust,
                sends_tried=sends_tried,
                clock=clock,
                tool_names=tool_names,
            ),
        }
    ]
    for row in thread:
        if row.direction == "inbound":
            text = (
                f"Email from {row.from_address}\n"
                f"Subject: {(row.subject or '')[:MAX_SUBJECT_CHARS]}\n\n{plain_body(row)}"
            )
            messages.append({"role": "user", "content": text})
        elif _agent_wrote(row):
            messages.append({"role": "assistant", "content": plain_body(row)})
        else:
            text = f"{TEAM_EMAIL_LABEL}\nSubject: {(row.subject or '')[:MAX_SUBJECT_CHARS]}\n\n{plain_body(row)}"
            messages.append({"role": "user", "content": text})
    return messages


async def tool_sends_for_reply(db: AsyncSession, inbound: Email) -> int:
    """Emails and texts this reply run sent with its tools. An email that SES
    proved it never took stays out: it reached nobody."""
    total = 0
    for model in (Email, Sms):
        stmt = select(func.count(model.id)).where(
            model.organization_id == inbound.organization_id,
            model.direction == "outbound",
            model.agent_id.is_not(None),
            model.metadata_["inbound_email_id"].astext == str(inbound.id),
        )
        if model is Email:
            stmt = stmt.where(may_have_reached_someone())
        total += int((await db.execute(stmt)).scalar_one() or 0)
    return total


async def emails_sent_on_call(
    db: AsyncSession, organization_id: uuid.UUID, call_id: uuid.UUID
) -> int:
    """Emails a voice agent sent with ``send_email`` on this call. Handover
    notices carry the call id too, but are not ``send_email`` sends. An email
    that SES proved it never took stays out: it reached nobody."""
    stmt = select(func.count(Email.id)).where(
        Email.organization_id == organization_id,
        Email.direction == "outbound",
        Email.metadata_["call_id"].astext == str(call_id),
        Email.metadata_[HANDOVER_NOTICE_META].astext.is_(None),
        may_have_reached_someone(),
    )
    return int((await db.execute(stmt)).scalar_one() or 0)


# Metadata key on a call email sent to an address the caller said. Its
# value is the address as ``spoken_address_key`` counts it.
SPOKEN_ADDRESS_KEY = "spoken_address"


def spoken_address_key(address: str) -> str:
    """The address as the spoken-address caps count it: lowercase, no
    trailing dot, and no ``+tag`` in the local part, so one mailbox counts
    once however it is written."""
    local, _, host = normalize_recipient(address).rpartition("@")
    return f"{local.partition('+')[0]}@{host.rstrip('.')}"


@dataclass(frozen=True)
class SpokenSends:
    """Emails sent to addresses callers said: on this call, to this address
    in the last day, and by the whole workspace in the last day."""

    on_call: int
    to_address: int
    workspace: int


async def spoken_address_sends(
    db: AsyncSession,
    organization_id: uuid.UUID,
    call_id: uuid.UUID,
    call_start: datetime,
    address: str,
) -> SpokenSends:
    """How many follow-up emails went to spoken addresses: on this call
    (sent since ``call_start``), and in the last day. An email that SES
    proved it never took stays out: it reached nobody."""
    since = datetime.now(timezone.utc) - timedelta(days=1)
    to_address = Email.metadata_[SPOKEN_ADDRESS_KEY].astext == spoken_address_key(
        address
    )
    on_call = and_(
        Email.requested_at >= call_start,
        Email.metadata_["call_id"].astext == str(call_id),
    )
    stmt = select(
        func.count().filter(on_call),
        func.count().filter(Email.requested_at >= since, to_address),
        func.count().filter(Email.requested_at >= since),
    ).where(
        Email.organization_id == organization_id,
        Email.direction == "outbound",
        Email.requested_at >= min(since, call_start),
        Email.metadata_[SPOKEN_ADDRESS_KEY].astext.is_not(None),
        may_have_reached_someone(),
    )
    on_call, same, workspace = (await db.execute(stmt)).one()
    return SpokenSends(int(on_call), int(same), int(workspace))


@dataclass(frozen=True)
class EmailScope:
    """Server-selected peer and mailbox, with shared history trust rules."""

    organization_id: uuid.UUID
    peer: str
    inbox: str
    email_ids: tuple[uuid.UUID, ...] | None = None
    email_domain_id: uuid.UUID | None = None

    def query(self):
        query = select(Email).where(
            Email.organization_id == self.organization_id,
        )
        if self.email_domain_id is not None:
            query = query.where(Email.email_domain_id == self.email_domain_id)
        query = query.where(
            email_history_filter(
                self.peer.lower(), allow_call_mail=self.email_domain_id is None
            )
        )
        if self.email_ids is not None:
            query = query.where(Email.id.in_(self.email_ids))
        incoming = [
            Email.direction == "inbound",
            func.lower(Email.from_address) == self.peer.lower(),
        ]
        outgoing = [
            Email.direction == "outbound",
            or_(Email.to_addresses.any(self.peer), _call_email_to(self.peer)),
        ]
        if self.email_domain_id is None:
            incoming.append(Email.to_addresses.any(self.inbox))
            outgoing.append(func.lower(Email.from_address) == self.inbox.lower())
        return query.where(
            or_(
                and_(*incoming),
                and_(*outgoing),
            )
        )


def same_thread(first: Email, second: Email) -> bool:
    """Compare stored chains after the caller has enforced peer and inbox scope.

    Keep every valid reference for old-file reuse; outgoing header limits do not
    constrain which older message a stored chain may refer to.
    """
    first_ids = set(reference_ids(first, limit=None))
    second_ids = set(reference_ids(second, limit=None))
    return (
        first.id == second.id
        or bool(first_ids & second_ids)
        or any(
            source.direction == "outbound"
            and source.provider_message_id in _provider_message_ids(references)
            for source, references in ((first, second_ids), (second, first_ids))
        )
    )
