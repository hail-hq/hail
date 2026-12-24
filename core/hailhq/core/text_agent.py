"""Text replies by an agent.

``ingest_inbound_sms`` marks an inbound row ``agent_reply_state = 'pending'``
when the number routes texts to a live agent with ``sms_enabled``. The
voicebot's text worker (``hailhq.voicebot.textbot``) claims pending rows,
builds the chat from the agent's instructions plus the recent texts, asks
the LLM for one reply (it may read older texts and calls with the
``thread_history`` tool), and sends it through ``POST /internal/agent/reply-sms``.
This module holds the DB side so the worker stays LLM-only. The claim skips
texts of an org with no funds, so no model call runs for a reply the API
would refuse.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from hailhq.core.billing import has_funds
from hailhq.core.compliance_gate import check_channel_suspended
from hailhq.core.config import settings
from hailhq.core.handover import country_of
from hailhq.core.jsonb import merge_object
from hailhq.core.models import Agent, PhoneNumber, Sms
from hailhq.core.prompts import (
    TEXT_PREAMBLE,
    build_text_instructions,
    safe_clock_section,
)
from hailhq.core.sms_reach import number_can_text
from hailhq.core.sms_registration_gate import us_registration_block
from hailhq.core.sms_trial import (
    SMS_TRIAL_LIMIT,
    SMS_TRIAL_META_KEY,
    is_verified_trial_phone,
    trial_sender_for,
    trial_texts_sendable,
    trial_texts_used,
)
from hailhq.core.threads import ThreadItem, thread_items
from sqlalchemy import (
    ColumnElement,
    DateTime,
    Text,
    and_,
    cast,
    exists,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

__all__ = [
    "AGENT_CAPS_SKIP",
    "CARRIER_REJECTED_SKIP",
    "CHAT_LIMIT",
    "CHAT_WINDOW",
    "CLAIM_LEASE",
    "EMPTY_REPLY_SKIP",
    "EXPIRED_SKIP",
    "INSUFFICIENT_FUNDS_SKIP",
    "MARKETING_MESSAGE_SKIP",
    "MAX_ATTEMPTS",
    "MAX_REPLIES_PER_THREAD",
    "MAX_REPLY_CHARS",
    "NO_AGENT_SKIP",
    "NUMBER_CANNOT_REACH_SKIP",
    "PROVIDER_ERROR_SKIP",
    "REPLY_FAILED_SKIP",
    "RETRY_BACKOFF",
    "SEND_BLOCKED_SKIP",
    "SKIP_REASONS",
    "SMS_REGISTRATION_SKIP",
    "TEXT_PREAMBLE",
    "THREAD_CAP_SKIP",
    "ClaimedReply",
    "ReplyState",
    "answers_texts",
    "build_chat_messages",
    "claim_pending_reply",
    "finish_reply",
    "prior_reply",
    "replies_in_thread",
    "reply_clock",
    "retry_reply",
    "should_queue_reply",
    "thread_history_for_reply",
    "with_skip_reason",
]

logger = logging.getLogger(__name__)

MAX_REPLY_CHARS = 480  # same cap as the voice send_sms tool (about 3 segments)
# The chat holds at most this many texts (the new one included) from this
# long ago. Calls are not in it: the model reads them with thread_history.
CHAT_LIMIT = 20
CHAT_WINDOW = timedelta(hours=24)
# At most this many agent replies in one thread per REPLY_CAP_WINDOW (a rolling
# 24 hours, no reset when a person writes): past it the agent stays quiet until
# older replies leave the window. A loop breaker.
MAX_REPLIES_PER_THREAD = 20
REPLY_CAP_WINDOW = timedelta(hours=24)

# A worker that has not finished within this long is presumed dead.
CLAIM_LEASE = timedelta(minutes=2)
# Claims per text (the first try included) before it is marked failed.
MAX_ATTEMPTS = 3
RETRY_BACKOFF = timedelta(seconds=30)  # doubled after each failed attempt
# ``sms.metadata_`` key on an inbound text claimed only because a free trial
# text may answer it (the workspace had no funds). Bounds those claims.
TRIAL_CLAIM_META_KEY = "trial_claim"
# ``sms.metadata_["skipped_reason"]`` for a text skipped at claim because the
# org has no funds. Never requeued (only ``threads.ACTIVE_CALL_SKIP`` is).
INSUFFICIENT_FUNDS_SKIP = "insufficient_funds"
# Other codes saved as ``sms.metadata_["skipped_reason"]`` (and on a failed
# reply) so the console can say why a text got no answer. The website names
# each one; keep these values stable.
NO_AGENT_SKIP = "no_agent"
EXPIRED_SKIP = "expired"
EMPTY_REPLY_SKIP = "empty_reply"
THREAD_CAP_SKIP = "thread_cap"
SEND_BLOCKED_SKIP = "send_blocked"
SMS_REGISTRATION_SKIP = "sms_registration"
# The number that got the text cannot text the sender's country
# (``hailhq.core.sms_reach``), so a reply would fail at the carrier.
NUMBER_CANNOT_REACH_SKIP = "number_cannot_reach"
AGENT_CAPS_SKIP = "agent_caps"
# The send intent check (``compliance_gate.check_send_intent``) found a
# sales or promotional reply. Agent texts are not marked marketing.
MARKETING_MESSAGE_SKIP = "marketing_message"
# A failed send: the carrier could not be reached, or it refused the reply
# (its own error code stays in ``sms.error_code`` of the reply row).
PROVIDER_ERROR_SKIP = "provider_error"
CARRIER_REJECTED_SKIP = "carrier_rejected"
# Any other failed reply: model errors past ``MAX_ATTEMPTS``, a missing model
# key, or an older API that sent no code.
REPLY_FAILED_SKIP = "reply_failed"
# Every code above: the worker stores only these from reply-sms.
SKIP_REASONS = frozenset(
    {
        INSUFFICIENT_FUNDS_SKIP,
        NO_AGENT_SKIP,
        EXPIRED_SKIP,
        EMPTY_REPLY_SKIP,
        THREAD_CAP_SKIP,
        SEND_BLOCKED_SKIP,
        SMS_REGISTRATION_SKIP,
        NUMBER_CANNOT_REACH_SKIP,
        AGENT_CAPS_SKIP,
        MARKETING_MESSAGE_SKIP,
        PROVIDER_ERROR_SKIP,
        CARRIER_REJECTED_SKIP,
        REPLY_FAILED_SKIP,
    }
)

ReplyState = Literal["done", "skipped", "failed"]


@dataclass(frozen=True)
class ClaimedReply:
    sms: Sms
    agent: Agent
    number: PhoneNumber
    attempt: int  # which claim this is, 1-based


def answers_texts(agent: Agent | None) -> bool:
    """True for a live agent with ``sms_enabled``: the one test for queueing,
    claiming and sending a text reply."""
    return agent is not None and agent.status == "live" and agent.sms_enabled


async def should_queue_reply(db: AsyncSession, number: PhoneNumber) -> bool:
    """True when this number's text agent exists, is live and answers texts."""
    if number.sms_agent_id is None:
        return False
    return answers_texts(await db.get(Agent, number.sms_agent_id))


def _claimable(now: datetime):
    """Rows no worker is handling: pending, or processing with a dead lease."""
    return or_(
        Sms.agent_reply_state == "pending",
        and_(
            Sms.agent_reply_state == "processing",
            Sms.agent_reply_available_at <= now,
        ),
    )


async def _expire_unclaimable(db: AsyncSession, now: datetime) -> None:
    """Close rows that must not be answered: too old, or out of attempts."""
    base = (Sms.direction == "inbound", _claimable(now))
    cutoff = now - timedelta(seconds=settings.hail_text_reply_max_age_seconds)
    # A text revived after a call counts its age from the requeue.
    age_from = func.coalesce(
        Sms.metadata_["requeued_at"].astext.cast(DateTime(timezone=True)),
        Sms.requested_at,
    )
    await db.execute(
        update(Sms)
        .where(*base, age_from < cutoff)
        .values(agent_reply_state="skipped", metadata_=with_skip_reason(EXPIRED_SKIP))
    )
    await db.execute(
        update(Sms)
        .where(*base, Sms.agent_reply_attempts >= MAX_ATTEMPTS)
        .values(
            agent_reply_state="failed", metadata_=with_skip_reason(REPLY_FAILED_SKIP)
        )
    )


async def prior_reply(db: AsyncSession, inbound: Sms) -> Sms | None:
    """The first agent reply row to ``inbound``, or None. The one lookup for
    "this text was already answered": reply-sms idempotency and the claim."""
    stmt = (
        select(Sms)
        .where(
            Sms.organization_id == inbound.organization_id,
            Sms.direction == "outbound",
            Sms.agent_id.is_not(None),
            Sms.to_e164 == inbound.from_e164,
            Sms.metadata_["reply_to_sms_id"].astext == str(inbound.id),
        )
        .order_by(Sms.requested_at)
        .limit(1)
    )
    return (await db.execute(stmt)).scalars().first()


async def claim_pending_reply(db: AsyncSession) -> ClaimedReply | None:
    """Claim the oldest answerable inbound text that still has an agent, or None.

    ``FOR UPDATE SKIP LOCKED`` lets several workers (and replicas) poll the
    same table. The claim sets ``processing`` with a lease and commits, so the
    row lock and the connection are free before the slow LLM and API calls. A
    crashed worker's lease runs out and the row is claimed again, up to
    ``MAX_ATTEMPTS`` claims. Texts older than
    ``HAIL_TEXT_REPLY_MAX_AGE_SECONDS`` are skipped, not answered late.
    A retried text whose reply was already sent is marked done. A text whose
    org has no funds (``has_funds``, the same rule as
    ``POST /internal/agent/reply-sms``) is skipped before any model call.
    """
    now = datetime.now(timezone.utc)
    await _expire_unclaimable(db, now)
    stmt = (
        select(Sms)
        .where(
            Sms.direction == "inbound",
            or_(
                and_(
                    Sms.agent_reply_state == "pending",
                    or_(
                        Sms.agent_reply_available_at.is_(None),
                        Sms.agent_reply_available_at <= now,
                    ),
                ),
                and_(
                    Sms.agent_reply_state == "processing",
                    Sms.agent_reply_available_at <= now,
                ),
            ),
        )
        .order_by(Sms.requested_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    # (org, destination country) pairs already read as unfunded in this call:
    # a backlog of one org's texts costs one ledger read, not one per text.
    unfunded: set[tuple[uuid.UUID, str | None]] = set()
    while True:
        sms = (await db.execute(stmt)).scalar_one_or_none()
        if sms is None:
            await db.commit()  # keep the expiry updates
            return None
        number = (
            await db.get(PhoneNumber, sms.to_number_id) if sms.to_number_id else None
        )
        agent = (
            await db.get(Agent, number.sms_agent_id)
            if number is not None and number.sms_agent_id
            else None
        )
        if number is None or agent is None or not answers_texts(agent):
            # Routing changed between ingest and now: drop it quietly and take
            # the next row, so a backlog of dropped texts does not cost a poll
            # each.
            await finish_reply(db, sms, "skipped", reason=NO_AGENT_SKIP)
            continue
        org = sms.organization_id
        # Also for an expired lease: a worker still running cannot overwrite
        # the row (finish_reply checks the attempt), and reply-sms checks
        # funds again before it sends.
        if sms.agent_reply_attempts and await prior_reply(db, sms) is not None:
            # An earlier attempt sent the reply but its POST timed out.
            await finish_reply(db, sms, "done")
            continue
        if await check_channel_suspended(db, org, "sms"):
            # check_sms_allowed would refuse the reply, a free trial reply
            # too: skip before the model runs.
            logger.info("sms_id=%s reply skipped: %s", sms.id, SEND_BLOCKED_SKIP)
            await finish_reply(db, sms, "skipped", reason=SEND_BLOCKED_SKIP)
            continue
        if not number_can_text(number.provider, number.country_code, sms.from_e164):
            # Only a free trial text can answer (the workspace's own verified
            # trial phone). Else reply-sms would refuse the send: skip before
            # the model runs.
            if not await _trial_reply_may_go(db, org, number, sms):
                logger.info(
                    "sms_id=%s reply skipped: %s", sms.id, NUMBER_CANNOT_REACH_SKIP
                )
                await finish_reply(db, sms, "skipped", reason=NUMBER_CANNOT_REACH_SKIP)
                continue
            sms.metadata_ = {**(sms.metadata_ or {}), TRIAL_CLAIM_META_KEY: True}
            return await _claimed(db, sms, agent, number, now)
        # The reply goes to the sender; a plan includes texts to some
        # countries only, so the check is per destination country.
        funds_key = (org, country_of(sms.from_e164))
        if funds_key in unfunded or not await has_funds(
            db, org, "text", country=funds_key[1]
        ):
            unfunded.add(funds_key)
            if not await _trial_reply_may_go(db, org, number, sms):
                # reply-sms would refuse the send: skip before the model runs.
                logger.info(
                    "sms_id=%s reply skipped: %s", sms.id, INSUFFICIENT_FUNDS_SKIP
                )
                await finish_reply(db, sms, "skipped", reason=INSUFFICIENT_FUNDS_SKIP)
                continue
            # Claimed only because a free trial text may answer it: counted
            # by ``_trial_reply_may_go`` for the next claims.
            sms.metadata_ = {**(sms.metadata_ or {}), TRIAL_CLAIM_META_KEY: True}
        return await _claimed(db, sms, agent, number, now)


async def _claimed(
    db: AsyncSession, sms: Sms, agent: Agent, number: PhoneNumber, now: datetime
) -> ClaimedReply:
    sms.agent_reply_state = "processing"
    sms.agent_reply_attempts += 1
    sms.agent_reply_available_at = now + CLAIM_LEASE
    attempt = sms.agent_reply_attempts
    await db.commit()
    return ClaimedReply(sms=sms, agent=agent, number=number, attempt=attempt)


async def _trial_reply_may_go(
    db: AsyncSession, organization_id: uuid.UUID, number: PhoneNumber, sms: Sms
) -> bool:
    """The sender of ``sms`` is the workspace's verified trial phone, trial
    texts are left, and ``number`` cannot text the sender: not to that country,
    or not until its US texting registration is approved. reply-sms may answer with a free trial text,
    which needs no funds (the same rule as ``POST /internal/agent/reply-sms``).
    A number that can text the sender sends a paid text, so an unfunded
    workspace is skipped here, before the model runs.

    A reply that reply-sms refuses uses no trial text, so the trial count
    alone would let an unfunded workspace run the model without end. Earlier
    claims made only for a trial text (``TRIAL_CLAIM_META_KEY``) count too:
    each one that got no reply adds to the trial texts used, and all of them
    together stay under the same limit, so a reply the carrier fails later
    (no trial text used) still counts. Claims made while the workspace had
    funds never count. ``sms`` itself is left out, so a retry of the same
    text does not count against itself."""
    sender = sms.from_e164
    if not await is_verified_trial_phone(db, organization_id, sender):
        return False
    trial_from = await trial_sender_for(db, sender)
    if trial_from is None:
        return False
    claims, unanswered = (
        await db.execute(
            select(
                func.count(),
                func.count().filter(Sms.agent_reply_state != "done"),
            )
            .select_from(Sms)
            .where(
                Sms.organization_id == organization_id,
                Sms.direction == "inbound",
                # Every phone: the trial texts are per workspace, so a new
                # trial phone does not start a fresh count.
                Sms.id != sms.id,
                Sms.agent_reply_attempts > 0,
                Sms.metadata_.has_key(TRIAL_CLAIM_META_KEY),
            )
        )
    ).one()
    if await trial_texts_sendable(db, organization_id, sender, trial_from) <= 0:
        return False
    # Against the full limit, never what the cost limit leaves for a dear
    # country: there one or two failed replies would end the trial for good.
    used = await trial_texts_used(db, organization_id)
    if claims >= SMS_TRIAL_LIMIT or used + unanswered >= SMS_TRIAL_LIMIT:
        return False
    if not number_can_text(number.provider, number.country_code, sender):
        return True
    return await us_registration_block(db, organization_id, number, sender) is not None


def _thread_filter(a: str, b: str):
    return or_(
        and_(Sms.from_e164 == a, Sms.to_e164 == b),
        and_(Sms.from_e164 == b, Sms.to_e164 == a),
    )


def thread_lock_key(sms: Sms) -> str:
    """Advisory-lock key for one thread: same for both directions."""
    a, b = sorted((sms.from_e164, sms.to_e164))
    return f"reply-sms:{sms.organization_id}:{a}:{b}"


async def thread_history_for_reply(
    db: AsyncSession, sms: Sms, agent: Agent
) -> list[ThreadItem]:
    """The last ``CHAT_LIMIT`` texts of the thread within ``CHAT_WINDOW`` up to
    and including ``sms``, oldest first. Texts only: no call turns."""
    # Texts sent through POST /sms (no agent) between this number pair belong
    # to the conversation the text agent is having, so it sees them too.
    items = await thread_items(
        db,
        sms.organization_id,
        agent.id,
        sms.from_e164,
        limit=CHAT_LIMIT,
        until=sms.requested_at,
        unassigned_pair=(sms.to_e164, sms.from_e164),
        source="sms",
        window=CHAT_WINDOW,
    )
    # The reply answers ``sms``: keep it last even when another item shares its
    # timestamp.
    key = f"sms:{sms.id}"
    current = next((i for i in items if i.id == key), None)
    if current is None:
        current = ThreadItem(id=key, at=sms.requested_at, kind="text_in", text=sms.body)
    earlier = [i for i in items if i.id != key]
    return earlier[-(CHAT_LIMIT - 1) :] + [current]


async def replies_in_thread(db: AsyncSession, sms: Sms) -> int:
    """Agent text replies (not voice send_sms rows) in this thread within ``REPLY_CAP_WINDOW``.
    A reply sent as a trial text leaves from Hail's trial number, so it is
    found by the inbound text it answers."""
    since = datetime.now(timezone.utc) - REPLY_CAP_WINDOW
    answered = aliased(Sms)
    trial_reply = and_(
        Sms.to_e164 == sms.from_e164,
        Sms.metadata_.has_key(SMS_TRIAL_META_KEY),
        exists().where(
            answered.organization_id == sms.organization_id,
            answered.direction == "inbound",
            answered.from_e164 == sms.from_e164,
            answered.to_e164 == sms.to_e164,
            cast(answered.id, Text) == Sms.metadata_["reply_to_sms_id"].astext,
        ),
    )
    stmt = select(func.count(Sms.id)).where(
        Sms.organization_id == sms.organization_id,
        Sms.direction == "outbound",
        Sms.agent_id.is_not(None),
        Sms.metadata_["reply_to_sms_id"].astext.is_not(None),
        or_(_thread_filter(sms.from_e164, sms.to_e164), trial_reply),
        Sms.requested_at >= since,
    )
    return int((await db.execute(stmt)).scalar_one() or 0)


def reply_clock(sms: Sms) -> str | None:
    """The date and time section for a reply to ``sms``: the business's number
    is the one texted, the other party's is the sender's. A failure leaves the
    section out instead of failing the reply."""
    return safe_clock_section(
        started_at=datetime.now(timezone.utc),
        channel="text",
        business_number=sms.to_e164,
        other_number=sms.from_e164,
        received_at=sms.requested_at,
    )


def build_chat_messages(
    agent: Agent,
    history: list[ThreadItem],
    *,
    clock: str | None = None,
    tool_names: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """OpenAI-style messages: system (preamble, the thread_history hint, the
    instructions and the ``clock``) then the texts, inbound as ``user`` and
    outbound as ``assistant``. Call items are left out. ``tool_names`` are
    the reply's tools, for the default steps of its connected tools."""
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": build_text_instructions(
                agent.system_prompt,
                thread_tool=True,
                clock=clock,
                tool_names=tool_names,
            ),
        }
    ]
    for item in history:
        if item.kind not in ("text_in", "text_out"):
            continue
        role = "user" if item.kind == "text_in" else "assistant"
        messages.append({"role": role, "content": item.text})
    return messages


def with_skip_reason(reason: str, detail: str | None = None) -> ColumnElement[Any]:
    """``metadata`` with ``skipped_reason`` (and ``skipped_detail``) merged in,
    so the console can say why the agent did not reply. An older detail is
    dropped first, so it never sits under a new reason."""
    fields: dict[str, str] = {"skipped_reason": reason}
    if detail:
        fields["skipped_detail"] = detail
    return merge_object(Sms.metadata_, fields, drop="skipped_detail")


async def finish_reply(
    db: AsyncSession,
    sms: Sms,
    state: ReplyState,
    *,
    attempt: int | None = None,
    reason: str | None = None,
    detail: str | None = None,
) -> None:
    """Record the final state. With ``attempt`` it only applies while that
    claim still owns the row (a reclaimed row is not overwritten by a worker
    that was presumed dead). A skipped or failed row records ``reason`` (a
    short code) and ``detail`` in its metadata. A failed row with no reason
    records ``REPLY_FAILED_SKIP``."""
    stmt = update(Sms).where(Sms.id == sms.id)
    if attempt is not None:
        stmt = stmt.where(
            Sms.agent_reply_state == "processing",
            Sms.agent_reply_attempts == attempt,
        )
    values: dict[str, Any] = {"agent_reply_state": state}
    if state == "failed" and not reason:
        reason, detail = REPLY_FAILED_SKIP, None
    if state in ("skipped", "failed") and reason:
        values["metadata_"] = with_skip_reason(reason, detail)
    await db.execute(stmt.values(**values))
    await db.commit()


async def retry_reply(db: AsyncSession, claimed: ClaimedReply) -> str | None:
    """A transient error: put the text back to ``pending`` after a backoff, or
    mark it ``failed`` once ``MAX_ATTEMPTS`` claims are used. Returns the state
    written, or None when the claim no longer owns the row."""
    if claimed.attempt >= MAX_ATTEMPTS:
        await finish_reply(db, claimed.sms, "failed", attempt=claimed.attempt)
        return "failed"
    retry_at = datetime.now(timezone.utc) + RETRY_BACKOFF * 2 ** (claimed.attempt - 1)
    result = await db.execute(
        update(Sms)
        .where(
            Sms.id == claimed.sms.id,
            Sms.agent_reply_state == "processing",
            Sms.agent_reply_attempts == claimed.attempt,
        )
        .values(agent_reply_state="pending", agent_reply_available_at=retry_at)
    )
    await db.commit()
    return "pending" if result.rowcount else None  # type: ignore[attr-defined]
