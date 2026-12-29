"""Open a ``Call`` row for a conversation with an agent from a browser.

A person signed in to the workspace talks to one agent from the console. The
voicebot runs it like a phone call in: same agent, tools, greeting, time limit
and close, with a ``transport = 'browser'`` row that has no numbers and no
carrier legs. It is priced like a phone call and paid the same way: plan
minutes first, then credits. The price is held at the start, so two calls
never spend the same minutes.

A workspace that never paid has ``FREE_TALK_SECONDS`` in total, once: they do
not come back each month or with a new agent. ``BROWSER_TRIAL_META`` marks
such a free conversation, and the voicebot writes no usage row for it.

One conversation runs at a time per workspace. It takes no place in the
workspace's limit of phone calls at once, so a test never blocks a caller.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from hailhq.core.billing import (
    CALL_META_BILLED,
    CALL_META_DOCUMENTS,
    CALL_META_PLAN_ONLY,
    get_balance_cents,
)
from hailhq.core.call_allowance import fit_to_funds, hold, plan_minutes_left
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.call_limits import default_call_limit_seconds
from hailhq.core.compliance_gate import check_channel_suspended
from hailhq.core.db import key_lock, org_lock
from hailhq.core.handover import handover_targets
from hailhq.core.inbound_calls import agent_metadata, organization_name
from hailhq.core.internal_webhook import quote_call_price, quotes_enabled
from hailhq.core.knowledge.access import agent_uses_knowledge
from hailhq.core.models import (
    AccountCredit,
    Agent,
    Call,
    CallEvent,
    OrganizationCallSettings,
    OrganizationPlan,
    PhoneNumber,
)
from hailhq.core.recordings import recording_call_metadata
from hailhq.core.schemas import (
    BROWSER,
    BROWSER_CONTACTS_META,
    BROWSER_TRIAL_META,
    TERMINAL_CALL_STATUSES,
)
from hailhq.core.webhook_fanout import call_event_data, fanout_call_event
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

FREE_TALK_SECONDS = 300
# Less than this left of the free minutes is no conversation.
FREE_TALK_MIN_SECONDS = 10
# Free conversations at once over all workspaces: nobody pays for them.
FREE_TALKS_AT_ONCE = 10
# The person joins the room within this; an unanswered row older than it no
# longer blocks a new start, and the sweeper closes it.
SETUP_SECONDS = 45


class Refusal(enum.StrEnum):
    """Why a conversation did not start. hail-website writes the words."""

    AGENT_MISSING = "agent_missing"
    SUSPENDED = "suspended"
    ALREADY_STARTED = "already_started"  # the same start request again
    ALREADY_RUNNING = "already_running"  # another one in this workspace
    NO_CREDITS = "no_credits"
    FREE_USED = "free_used"
    BUSY = "busy"
    PRICE_UNKNOWN = "price_unknown"


@dataclass(frozen=True)
class Opened:
    """The committed row and the voicebot's dispatch metadata."""

    call: Call
    metadata: dict[str, Any]


def browser_identity(call_id: UUID) -> str:
    """The person's identity in the room: the voicebot takes only this
    participant as the caller."""
    return f"browser-{call_id}"


def free_seconds_used(calls, now: datetime) -> int:
    """What the workspace's free conversations used of the free minutes: from
    the moment the agent answered to the end, at most each one's limit. One
    nobody joined used nothing; a live one counts in full."""
    used = 0.0
    for call in calls:
        limit = call.max_duration_seconds or FREE_TALK_SECONDS
        kept = (call.metadata_ or {}).get("browser_used_ms")
        if call.status not in TERMINAL_CALL_STATUSES:
            stale = call.answered_at is None and not _joining(call, now)
            used += 0 if stale else limit
        elif kept is not None:  # rows from before the phone runner ran these
            used += max(0, int(kept)) / 1000
        elif call.answered_at is not None:
            ended = call.ended_at or now
            used += min(limit, max(0.0, (ended - call.answered_at).total_seconds()))
    return int(-(-used // 1))


def _joining(call, now: datetime) -> bool:
    return call.requested_at > now - timedelta(seconds=SETUP_SECONDS)


async def _has_paid(db: AsyncSession, org_id: UUID) -> bool:
    """True when the workspace ever bought credits or had a plan."""
    if await db.scalar(
        select(OrganizationPlan.id)
        .where(OrganizationPlan.organization_id == org_id)
        .limit(1)
    ):
        return True
    return (
        await db.scalar(
            select(AccountCredit.id)
            .where(
                AccountCredit.organization_id == org_id,
                AccountCredit.channel == "credit",
                AccountCredit.kind == "credit",
            )
            .limit(1)
        )
    ) is not None


async def answered_talks(db: AsyncSession, org_id: UUID) -> list[UUID]:
    """The workspace's conversations that were answered and are not closed."""
    rows = await db.scalars(
        select(Call.id).where(
            Call.organization_id == org_id,
            Call.transport == BROWSER,
            Call.answered_at.is_not(None),
            Call.status.not_in(TERMINAL_CALL_STATUSES),
        )
    )
    return list(rows.all())


async def _live_talk(
    db: AsyncSession, org_id: UUID, now: datetime, roomless: Collection[UUID]
) -> bool:
    """True while the workspace has an open conversation. One nobody joined in
    time is closed here, so it cannot be answered beside the next one."""
    rows = await db.scalars(
        select(Call).where(
            Call.organization_id == org_id,
            Call.transport == BROWSER,
            Call.status.not_in(TERMINAL_CALL_STATUSES),
        )
    )
    for call in rows.all():
        if call.id in roomless:
            continue
        if call.answered_at is not None or _joining(call, now):
            return True
        if not await close_unanswered(db, call, failure=None):
            return True  # answered this very moment
    return False


async def _free_limit(
    db: AsyncSession, org_id: UUID, limit: int, now: datetime
) -> int | Refusal:
    """The time limit of a free conversation, at most ``limit``."""
    free = Call.metadata_[BROWSER_TRIAL_META].as_boolean().is_(True)
    earlier = (
        await db.scalars(
            select(Call).where(
                Call.organization_id == org_id, Call.transport == BROWSER, free
            )
        )
    ).all()
    left = FREE_TALK_SECONDS - free_seconds_used(earlier, now)
    if left < FREE_TALK_MIN_SECONDS:
        return Refusal.FREE_USED
    await key_lock(db, "browser-free-talks")
    running = await db.scalar(
        select(func.count())
        .select_from(Call)
        .where(
            Call.transport == BROWSER,
            free,
            Call.status.not_in(TERMINAL_CALL_STATUSES),
            Call.requested_at
            > now - timedelta(seconds=FREE_TALK_SECONDS + SETUP_SECONDS),
        )
    )
    if running >= FREE_TALKS_AT_ONCE:
        return Refusal.BUSY
    return min(limit, left)


async def open_browser_call(
    db: AsyncSession,
    *,
    organization_id: UUID,
    agent_id: UUID,
    request_id: UUID,
    contacts: dict[str, str | None],
    roomless: Collection[UUID] = (),
) -> Opened | Refusal:
    """Check, price and write the ``Call`` row. Commits when it opens.

    ``request_id`` becomes the call id, so a start sent twice opens one call.
    ``contacts`` are the signed-in person's own confirmed ``email`` and
    ``sms``: where the agent's emails and texts to them go. Any agent of the
    workspace can be talked to, also a draft or one whose calls are off.
    ``roomless``: answered conversations whose room is gone. They are over
    and only wait to be closed, so they hold up no new one; their free
    minutes stay counted, and their money stays held until that close."""
    org_id = organization_id
    agent = await db.get(Agent, agent_id)
    if agent is None or agent.organization_id != org_id:
        return Refusal.AGENT_MISSING
    if await check_channel_suspended(db, org_id, "voice"):
        return Refusal.SUSPENDED
    workspace = await db.get(OrganizationCallSettings, org_id)
    limit = (
        agent.max_duration_seconds
        or (workspace.max_duration_seconds if workspace else None)
        or default_call_limit_seconds()
    )
    documents = await agent_uses_knowledge(db, org_id, agent.id)
    quote = None
    funded = quotes_enabled() and (
        await get_balance_cents(db, org_id) > 0
        or await plan_minutes_left(db, org_id) > 0
    )
    if funded:
        # Before the lock: it asks the website.
        quote = await quote_call_price(
            str(org_id),
            [
                {
                    "direction": "inbound",
                    "carrier": BROWSER,
                    "number_e164": "",
                    "caller_e164": "",
                }
            ],
            documents=documents,
        )
        if quote is None:
            logger.warning("browser call price unknown for org %s", org_id)
            return Refusal.PRICE_UNKNOWN

    await org_lock(db, org_id)
    now = datetime.now(timezone.utc)
    if await db.get(Call, request_id) is not None:
        return Refusal.ALREADY_STARTED
    if await _live_talk(db, org_id, now, roomless):
        return Refusal.ALREADY_RUNNING
    money = None
    free = False
    plan_only = False
    if quote is not None:
        fitted = await fit_to_funds(db, org_id, quote, limit)
        if fitted is not None:
            limit, money = fitted
            plan_only = await get_balance_cents(db, org_id) <= 0
    if quotes_enabled() and money is None:
        if await _has_paid(db, org_id):
            # One that is over may still hold the money until it is closed.
            return Refusal.ALREADY_RUNNING if roomless else Refusal.NO_CREDITS
        allowed = await _free_limit(db, org_id, limit, now)
        if isinstance(allowed, Refusal):
            return allowed
        limit, free = allowed, True

    call = Call(
        id=request_id,
        organization_id=org_id,
        agent_id=agent.id,
        transport=BROWSER,
        direction="inbound",
        status="ringing",
        provider=BROWSER,
        voice_config=dict(agent.voice_config),
        initial_prompt=agent.system_prompt,
        max_duration_seconds=limit,
        livekit_room=f"hail-{request_id}",
        requested_at=now,
        started_at=now,
        metadata_={
            CALL_META_BILLED: not free,
            BROWSER_TRIAL_META: free,
            BROWSER_CONTACTS_META: {k: v for k, v in contacts.items() if v},
            **({CALL_META_PLAN_ONLY: True} if plan_only else {}),
            **({CALL_META_DOCUMENTS: True} if documents else {}),
            **recording_call_metadata(workspace, override=agent.recording_enabled),
        },
    )
    db.add(call)
    await db.flush()
    if money is not None:
        cents, until, per_minute, per_call, plan = money
        await hold(
            db,
            call.id,
            cents,
            until,
            cents_per_minute=per_minute,
            cents_per_call=per_call,
            plan_minutes=plan,
        )
    db.add(
        CallEvent(
            call_id=call.id,
            kind="state_change",
            payload={"from": "queued", "to": "ringing"},
        )
    )
    await fanout_call_event(
        db,
        organization_id=org_id,
        event_type="call.received",
        event_id=call.id,
        data=call_event_data(call),
    )
    targets = await handover_targets(db, agent.id)
    business_number = await _business_number(db, org_id, agent.id)
    await db.commit()
    logger.info("browser call_id=%s opened (free=%s)", call.id, free)
    name = await _name(org_id)
    return Opened(
        call,
        {
            "call_id": str(call.id),
            "direction": "inbound",
            "transport": BROWSER,
            "browser_identity": browser_identity(call.id),
            BROWSER_TRIAL_META: free,
            "organization_id": str(org_id),
            "from_e164": None,
            "to_e164": None,
            "business_e164": business_number,
            "pbx": False,
            "max_duration_seconds": limit,
            **agent_metadata(agent, workspace, name, targets),
        },
    )


async def close_unanswered(
    db: AsyncSession, call: Call, *, failure: str | None
) -> bool:
    """Close a conversation nobody joined: ``failed`` with the reason, or
    ``canceled`` without one. True when this wrote it. An answered one is
    the voicebot's to close, since that close bills it. Does not commit."""
    status = "failed" if failure else "canceled"
    reason = failure or CallEndReason.NORMAL_HANGUP.value
    closed = await db.execute(
        update(Call)
        .where(
            Call.id == call.id,
            Call.answered_at.is_(None),
            Call.status.not_in(TERMINAL_CALL_STATUSES),
        )
        .values(status=status, end_reason=reason, ended_at=func.now())
    )
    if not closed.rowcount:
        return False
    db.add(
        CallEvent(
            call_id=call.id,
            kind="state_change",
            payload={"from": "ringing", "to": status, "reason": reason},
        )
    )
    if failure:  # like a phone call, a canceled one sends no event
        await fanout_call_event(
            db,
            organization_id=call.organization_id,
            event_type="call.failed",
            event_id=call.id,
            data=call_event_data(call, status=status, end_reason=reason),
        )
    return True


async def _business_number(db: AsyncSession, org_id: UUID, agent_id: UUID):
    """The number whose place gives the business's local time: the one this
    agent answers, else the workspace's oldest."""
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
                (PhoneNumber.sms_agent_id == agent_id, 1),
                else_=2,
            ),
            PhoneNumber.created_at,
            PhoneNumber.id,
        )
        .limit(1)
    )


async def _name(org_id: UUID) -> str | None:
    """The greeting works without the workspace's name: never wait long."""
    try:
        return await asyncio.wait_for(organization_name(org_id), 3)
    except TimeoutError:
        return None


__all__ = [
    "FREE_TALKS_AT_ONCE",
    "FREE_TALK_SECONDS",
    "SETUP_SECONDS",
    "Opened",
    "Refusal",
    "browser_identity",
    "close_unanswered",
    "free_seconds_used",
    "open_browser_call",
]
