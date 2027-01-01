"""Hail's signup welcome call: dial, follow, and email the summary.

hail-website asks for the call with ``POST /internal/welcome-calls``
(``routes/internal/welcome_calls.py``), which writes a ``welcome_calls`` row
due 45 seconds later. :func:`welcome_call_loop` runs in the API's lifespan
and, every :data:`POLL_SECONDS`:

1. settles rows whose call ended: a person picked up (``answered``), or one
   more dial is due, or the row is ``unanswered``: the call was declined or
   busy, or :data:`~hailhq.core.welcome_calls.MAX_ATTEMPTS` dials are used;
2. dials due rows from the shared pool line, only to a phone the workspace
   proved with a code (:func:`hailhq.core.pool.proved_phone_clause`). A row
   whose phone is not proved stays ``scheduled`` and is not picked: the
   30-minute pool wait never ends it, and it dials soon after the code is
   typed back. Never dialed within a day of the request
   (:data:`~hailhq.core.welcome_calls.PROOF_WAIT`), it ends ``refused``
   (:func:`end_unproved`), so a phone proved weeks later is not welcomed;
   a retry that waits as long for a proof ends ``unanswered``.
   Then like ``POST /v1/calls``, but
   as Hail: no funds check, no balance hold, no usage row (the voicebot
   skips it, :func:`hailhq.core.welcome_calls.hail_pays`), only the tools
   every call keeps, and the AI line names Hail. It is recorded like any
   workspace call: on unless the workspace turned recording off, kept for
   the workspace's recording period;
3. emails Hail's team a three-line summary of each answered call.

A ``sample`` row (the free sample of the person's own setup, before they
pay) runs its call steps (``steps``) one after the other through the same
loop: each step is one call like the above, built by
:func:`_sample_call`; an answered step that has a next one moves to it
(``step + 1``) instead of ending the row. A row with no call steps is never
dialed. No call goes to a phone or person that opted out on any row.

Each row is claimed with ``FOR UPDATE SKIP LOCKED``, so API replicas never
dial or email the same row twice. A restart in the middle of a dial leaves
the call open: the stale call sweeper closes it, and step 1 then retries.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from hailhq.api.routes.calls import get_livekit_optional
from hailhq.core.agent_tools import transfer_call
from hailhq.core.agent_tools.opt_out_of_calls import NAME as OPT_OUT_TOOL
from hailhq.core.billing import CALL_META_BILLED, has_paid
from hailhq.core.call_analysis import (
    ANALYSIS_WINDOW,
    CLAIM_LEASE,
    SETTLE_DELAY,
    call_transcript,
    transcript_text,
)
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.call_limits import outbound_call_backstop
from hailhq.core.carrier_routing import sms_route, voice_route
from hailhq.core.compliance_gate import (
    check_call_allowed,
    check_channel_suspended,
    check_email_allowed,
    check_sms_allowed,
    is_shared_sms_stopped,
)
from hailhq.core.config import SELF_HOSTED_ORG_ID, settings
from hailhq.core.db import org_lock, session_scope
from hailhq.core.db_size_alert import Sender, ses_sender
from hailhq.core.disclosure import custom_line_metadata
from hailhq.core.free_codes import FreeCodesBusy
from hailhq.core.free_tests import (
    FREE_EMAIL_LIMIT,
    MIN_PHONE_SECONDS,
    FreeCallsLeft,
    free_calls_left,
    free_emails_lock,
    free_emails_sent,
    lines_over_cost,
    minute_micros,
    phone_call_fits,
)
from hailhq.core.handover import country_of, handover_targets
from hailhq.core.livekit import LiveKitClient, WorkerGaveUp
from hailhq.core.models import (
    Agent,
    Call,
    CallEvent,
    OrganizationCallSettings,
    PhoneNumber,
    WelcomeCall,
)
from hailhq.core.phone_checks import is_hail_number
from hailhq.core.pool import (
    CALL_META_FROM_POOL,
    CALL_POOL,
    claim_pool_number,
    phone_proved_at,
    phone_proved_by_code,
    proved_phone_clause,
    release_pool_reservation,
)
from hailhq.core.prompts import (
    SAMPLE_MESSAGE_SCHEMA,
    WELCOME_SUMMARY_INSTRUCTIONS,
    WELCOME_SUMMARY_SCHEMA,
    sample_agent_instructions,
    sample_caller_instructions,
    sample_message_instructions,
    sample_message_prompt,
    welcome_call_instructions,
)
from hailhq.core.providers.email.ses import SesEmailProvider
from hailhq.core.providers.llm.document_reader import (
    read_text,
    text_reader_configured,
)
from hailhq.core.recordings import recording_call_metadata
from hailhq.core.schemas import BROWSER, TERMINAL_CALL_STATUSES
from hailhq.core.sms_setup import org_messaging_service_sid
from hailhq.core.sms_trial import (
    code_sender,
    free_text_can_reach,
    sample_text_fits,
    segment_cost_micros,
    takes_replies,
    text_segments,
)
from hailhq.core.telephony_catalog import sells_in
from hailhq.core.transcripts import transcript_call_metadata
from hailhq.core.webhook_fanout import call_event_data, fanout_call_event
from hailhq.core.welcome_calls import (
    CALL_SOURCE,
    CARRIER_RETRY,
    HOURLY_CAP,
    MAX_ATTEMPTS,
    MAX_DURATION_SECONDS,
    NO_ANSWER_RETRY,
    POOL_BUSY_RETRY,
    POOL_WAIT_LIMIT,
    PROOF_WAIT,
    SAMPLE_STEP_META,
    STEP_GAP,
    SUMMARY_RETRY_LIMIT,
    WELCOME_CALL_META,
    dispatch_metadata,
    voice_config,
)
from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

logger = logging.getLogger(__name__)

__all__ = [
    "POLL_SECONDS",
    "dial_next",
    "end_unproved",
    "run_once",
    "send_next_sample_message",
    "send_next_summary",
    "settle_finished_calls",
    "welcome_call_loop",
]

# Due rows wait at most this long past due_at.
POLL_SECONDS = 10
# :func:`ring_soon`: the loop runs now, then every ``_EAGER_SECONDS`` for
# ``_EAGER_FOR_SECONDS``, since a passed call waits for the conversation
# before it to close.
_wake = asyncio.Event()
_eager_until = 0.0
_EAGER_SECONDS = 1.0
_EAGER_FOR_SECONDS = 30.0
# Dials and summary emails per tick, each.
_BATCH = 5
# The summary model's whole time limit.
_SUMMARY_TIMEOUT_S = 30.0
_SUMMARY_MAX_TOKENS = 400


def _now() -> datetime:
    return datetime.now(timezone.utc)


def has_call_step():
    """A row with a call to place: every welcome call, and a sample whose
    current step is one of its call steps. A sample that only texts and
    emails is never dialed and never ends for want of a proved phone."""
    return or_(
        WelcomeCall.kind == "welcome",
        WelcomeCall.step < func.cardinality(WelcomeCall.steps),
    )


def not_opted_out():
    """No row, of either kind, for this phone or this person says they asked
    Hail not to call them again."""
    other = aliased(WelcomeCall)
    return ~exists().where(
        other.opted_out_at.is_not(None),
        or_(
            other.phone_e164 == WelcomeCall.phone_e164,
            other.user_id == WelcomeCall.user_id,
        ),
    )


async def _stops_here(db: AsyncSession, row: WelcomeCall, call: Call) -> bool:
    """Whether the person asked, on this step's call, not to be called
    again: the run says so (the opt-out route marked it), or the agent used
    the opt-out tool (its save may have failed). Then the run ends here and
    is marked opted out; a failed lookup raises, so nothing moves on."""
    if row.opted_out_at is not None:
        return True
    asked = await db.scalar(
        select(CallEvent.id)
        .where(
            CallEvent.call_id == call.id,
            CallEvent.kind == "tool_call",
            CallEvent.payload["tools"].contains([OPT_OUT_TOOL]),
        )
        .limit(1)
    )
    if asked is None:
        return False
    row.opted_out_at = func.now()
    return True


async def run_call_ids(db: AsyncSession, row: WelcomeCall) -> list[UUID]:
    """Every call of a run, first one first: a sample rings once per step,
    and the team reads them all."""
    if row.kind != "sample":
        return [row.last_call_id] if row.last_call_id else []
    ids = (
        await db.scalars(
            select(Call.id)
            .where(
                Call.organization_id == row.organization_id,
                Call.metadata_[WELCOME_CALL_META].astext == str(row.id),
            )
            .order_by(Call.created_at)
        )
    ).all()
    return list(ids)


def _reached_person(call: Call) -> bool:
    """A person picked up. ``completed`` counts even without ``answered_at``
    (a missed answer signal, as the voicebot's billing rule allows).
    Voicemail answers the line too, but the voicebot hangs up on it and
    closes the call ``no_answer``."""
    if call.status == "completed":
        return True
    return call.answered_at is not None and call.status != "no_answer"


async def settle_finished_calls(db: AsyncSession) -> int:
    """Move every ``calling`` row whose call ended to its next status, and
    commit. Returns how many rows moved."""
    rows = (
        await db.execute(
            select(WelcomeCall, Call)
            .outerjoin(Call, Call.id == WelcomeCall.last_call_id)
            .where(
                WelcomeCall.status == "calling",
                # No call row: deleted by hand; counts as a failed dial.
                or_(Call.id.is_(None), Call.status.in_(TERMINAL_CALL_STATUSES)),
                # A sample waits for the call's last events (a do-not-call
                # request among them), written after it ends.
                or_(
                    WelcomeCall.kind == "welcome",
                    Call.id.is_(None),
                    Call.ended_at.is_(None),
                    Call.ended_at <= func.now() - SETTLE_DELAY,
                ),
            )
            .limit(50)
            .with_for_update(of=WelcomeCall, skip_locked=True)
        )
    ).all()
    now = _now()
    for row, call in rows:
        if call is not None and _reached_person(call):
            # Checked on every answered sample call, the last one included,
            # so the request is kept for every later Hail call.
            stopped = row.kind == "sample" and await _stops_here(db, row, call)
            if row.kind == "sample" and not stopped and row.step + 1 < len(row.steps):
                # The next step rings right after: the passed call, or their
                # agent after the sample caller.
                row.step += 1
                row.attempts = 0
                row.status = "scheduled"
                row.due_at = now + STEP_GAP
                row.step_started_at = now
            else:
                row.status = "answered"
        elif (
            row.attempts >= MAX_ATTEMPTS
            or row.opted_out_at is not None
            # The person declined, or was on another call: do not ring again.
            or (call is not None and call.status == "busy")
        ):
            row.status = "unanswered"
        else:
            row.status = "scheduled"
            rang = call is not None and call.status == "no_answer"
            row.due_at = now + (NO_ANSWER_RETRY if rang else CARRIER_RETRY)
    await db.commit()
    return len(rows)


# Refusals that can clear by themselves: the row waits like a busy pool
# instead of being refused for good.
_CATALOG_UNREADABLE = "catalog_unreadable"
_VELOCITY = "gate:velocity"
# A pool number reaches only a phone the workspace proved with a code. The
# due query skips such rows; this one lost its proof (a stopped phone) after
# that query. It waits for a new proof until ``end_unproved`` ends it.
_NOT_PROVED = "phone_not_proved"
_TRY_LATER = frozenset({_CATALOG_UNREADABLE, _VELOCITY})
# Another free call of the workspace is going and holds what is left of its
# free seconds. It ends in minutes at most: ask again soon.
_FREE_CALL_GOING = "free_call_going"
FREE_CALL_RETRY = timedelta(seconds=5)
# The conversation from the browser that the passed call goes on from is not
# closed yet: its last words and its unused free seconds are still to come.
_TALK_OPEN = "browser_talk_open"
_TALK_OPEN_RETRY = timedelta(seconds=1)


async def _free_left(db: AsyncSession, row: WelcomeCall) -> FreeCallsLeft:
    return await free_calls_left(db, row.organization_id, _now())


async def _refusal(db: AsyncSession, row: WelcomeCall) -> str | None:
    """Why Hail must not call this phone now, or None. The guards of the
    phone check code call (for a welcome call, a country Hail sells numbers
    in; not a Hail number), a phone the workspace proved with a code (a pool number reaches
    no other), the workspace's calls not suspended, then the compliance gate
    (suppression, national DNC, premium-rate prefixes, velocity). A reason
    in ``_TRY_LATER`` can clear by itself."""
    if row.kind == "welcome":
        # A sample rings in every country, within a cost per minute
        # (``lines_over_cost``).
        country = country_of(row.phone_e164)
        try:
            sold = country is not None and sells_in(country)
        except Exception:  # e.g. a missing catalog file
            logger.warning("catalog unreadable for welcome call %s", row.id)
            return _CATALOG_UNREADABLE
        if not sold:
            return "country_not_served"
    elif await has_paid(db, row.organization_id):
        # Its calls are billed now: no more free ones.
        return "paid"
    elif (left := await _free_left(db, row)).seconds < MIN_PHONE_SECONDS:
        # A free call still going (they just left the browser conversation)
        # may give some back.
        return _FREE_CALL_GOING if left.live else "free_calls_used"
    if await is_hail_number(db, row.phone_e164):
        return "hail_number"
    if not await phone_proved_by_code(db, row.organization_id, row.phone_e164):
        return _NOT_PROVED
    if not row.attempts and _now() - row.step_started_at > PROOF_WAIT:
        # Picked in the pool wait after PROOF_WAIT: only a phone proved
        # within PROOF_WAIT of the step's start still gets its call.
        proved = await phone_proved_at(db, row.organization_id, row.phone_e164)
        if proved is None or proved > row.step_started_at + PROOF_WAIT:
            return "proved_too_late"
    if await check_channel_suspended(db, row.organization_id, "voice"):
        return "voice_suspended"
    gate = await check_call_allowed(db, row.organization_id, row.phone_e164)
    if not gate.allowed:
        hits = ("suppression_hit", "national_dnc_hit", "premium_rate_blocked")
        found = [k for k in hits if gate.checks.get(k)] or ["velocity"]
        return f"gate:{','.join(found)}"
    return None


@dataclass(frozen=True)
class _Dial:
    call_id: UUID
    welcome_call_id: UUID
    organization_id: UUID
    pool_id: UUID
    from_e164: str
    to_e164: str
    prompt: str
    # The call's time limit.
    seconds: int
    # A sample step's dispatch keys (``dispatch_metadata``'s keywords).
    sample: dict[str, Any] | None = None


async def _earlier_transcript(db: AsyncSession, row: WelcomeCall) -> str | None:
    """What was said on the run's ``agent`` call, when the agent passed the
    person on in it (it used transfer_call): the passed call goes on from
    there. None when it did not: the passed call then claims no earlier
    talk. Not the row's last call: a retry of the passed call would read
    that unanswered try. A run with no ``agent`` step comes after a
    conversation from the browser, and goes on from that one."""
    if _after_browser_talk(row):
        return await _browser_transcript(db, row)
    agent_call = await db.scalar(
        select(Call.id)
        .where(
            Call.organization_id == row.organization_id,
            Call.metadata_[WELCOME_CALL_META].astext == str(row.id),
            Call.metadata_[SAMPLE_STEP_META].astext == "agent",
        )
        .order_by(Call.created_at.desc())
        .limit(1)
    )
    if agent_call is None:
        return None
    passed = await db.scalar(
        select(CallEvent.id)
        .where(
            CallEvent.call_id == agent_call,
            CallEvent.kind == "tool_call",
            CallEvent.payload["tools"].contains([transfer_call.SPEC.name]),
        )
        .limit(1)
    )
    if passed is None:
        return None
    turns = await call_transcript(db, agent_call)
    return transcript_text(turns) if turns else None


def _after_browser_talk(row: WelcomeCall) -> bool:
    """The run is only the call the agent passed on in a conversation from
    the browser."""
    return row.kind == "sample" and row.steps == ["passed"]


async def _browser_talk_open(db: AsyncSession, row: WelcomeCall) -> bool:
    return (
        await db.scalar(
            select(Call.id)
            .where(
                Call.organization_id == row.organization_id,
                Call.transport == BROWSER,
                Call.answered_at.is_not(None),
                Call.status.not_in(TERMINAL_CALL_STATUSES),
            )
            .limit(1)
        )
    ) is not None


async def passed_call_would_ring(
    db: AsyncSession, organization_id: UUID, user_id: UUID, phone: str
) -> bool:
    """Whether a test run asked for right after a conversation from the
    browser would ring ``phone``: the agent says it passes the caller on only
    then. The rules of the run itself: one per person, phone and workspace,
    nobody who asked for no more calls, the hourly cap on new runs, then
    :func:`_refusal`, a pool line that may ring it and what is left of the
    free calls, with a minute kept beside the conversation."""
    row = WelcomeCall(
        kind="sample",
        organization_id=organization_id,
        user_id=user_id,
        phone_e164=phone,
        steps=["passed"],
        attempts=1,
    )
    taken = await db.scalar(
        select(WelcomeCall.id)
        .where(
            or_(
                and_(
                    WelcomeCall.kind == "sample",
                    or_(
                        WelcomeCall.organization_id == organization_id,
                        WelcomeCall.user_id == user_id,
                        WelcomeCall.phone_e164 == phone,
                    ),
                ),
                and_(
                    WelcomeCall.opted_out_at.is_not(None),
                    or_(
                        WelcomeCall.user_id == user_id,
                        WelcomeCall.phone_e164 == phone,
                    ),
                ),
            )
        )
        .limit(1)
    )
    if taken is not None or await _refusal(db, row) is not None:
        return False
    recent = await db.scalar(
        select(func.count())
        .select_from(WelcomeCall)
        .where(WelcomeCall.created_at > func.now() - timedelta(hours=1))
    )
    if (recent or 0) >= HOURLY_CAP:
        return False
    left = await _free_left(db, row)
    over = await lines_over_cost(db, phone, left=left)
    if over is None:
        return False
    lines = (
        await db.execute(
            select(PhoneNumber.id, PhoneNumber.provider).where(
                *CALL_POOL,
                PhoneNumber.provisioning_state == "active",
                PhoneNumber.capabilities.any("voice"),
            )
        )
    ).all()
    # The dial keeps a spare line on the same carrier (``claim_pool_number``):
    # a carrier's only line never rings.
    per_carrier = Counter(provider for _, provider in lines)
    if not any(
        line not in over and per_carrier[provider] > 1 for line, provider in lines
    ):
        return False
    return (
        left.seconds >= 2 * MIN_PHONE_SECONDS
        and await phone_call_fits(db, phone, left) is True
    )


async def _browser_transcript(db: AsyncSession, row: WelcomeCall) -> str | None:
    """What was said in the last conversation from the browser with the run's
    agent before the run was asked for. None when the person said nothing."""
    talk = await db.scalar(
        select(Call.id)
        .where(
            Call.organization_id == row.organization_id,
            Call.agent_id == row.agent_id,
            Call.transport == BROWSER,
            Call.answered_at.is_not(None),
            Call.created_at <= row.created_at,
        )
        .order_by(Call.created_at.desc())
        .limit(1)
    )
    turns = await call_transcript(db, talk) if talk else []
    if not any(turn["role"] == "user" for turn in turns):
        return None
    return transcript_text(turns)


async def _sample_call(db: AsyncSession, row: WelcomeCall) -> dict[str, Any] | None:
    """The prompt and dispatch keys of a sample row's current step, or None
    when the step cannot run (its agent is gone).

    ``agent``: their agent, its instructions with Hail's note on the sample,
    its opening line, voice and AI line, the business's name in the AI line;
    with a ``passed`` step after it, its handover people (the person's own
    phone is on the call, so ``transfer_call`` only says it passes them).
    ``caller`` and ``passed``: a Hail voice playing a customer of the
    business, in the agent's language; ``passed`` goes on from the earlier
    call."""
    step = row.steps[row.step]
    agent = await db.get(Agent, row.agent_id) if row.agent_id else None
    if agent is not None and agent.organization_id != row.organization_id:
        agent = None
    language = (agent.voice_config or {}).get("language") if agent else None
    if step == "agent":
        if agent is None:
            return None
        workspace = await db.get(OrganizationCallSettings, row.organization_id)
        targets = (
            await handover_targets(db, agent.id, row.phone_e164)
            if "passed" in row.steps
            else []
        )
        return {
            "prompt": sample_agent_instructions(agent.system_prompt),
            "step": step,
            "first_message": agent.first_message,
            "voice": dict(agent.voice_config or {}),
            "org_name": row.workspace_name,
            "ai_line": custom_line_metadata(agent, workspace),
            "handover_targets": targets,
            "follow_caller_language": agent.follow_caller_language,
        }
    business = agent.system_prompt if agent else row.workspace_name
    passed = step == "passed"
    earlier = await _earlier_transcript(db, row) if passed else None
    return {
        "prompt": sample_caller_instructions(
            business, has_agent=agent is not None, passed=passed, earlier=earlier
        ),
        "step": step,
        "voice": voice_config(language),
    }


async def dial_next(lk: LiveKitClient) -> bool:
    """Dial the oldest due row, if any. Returns False when none was due.

    A row whose checks or claim raise is pushed back by ``CARRIER_RETRY``
    before the error goes up, so it cannot stay first in line and block
    every other due row."""
    claimed: list[UUID] = []
    try:
        dial = await _claim_due(claimed)
    except Exception:
        if claimed:
            await _postpone(claimed[0])
        raise
    if dial is None:
        return False
    if isinstance(dial, _Dial):
        await _place(lk, dial)
    return True


async def _postpone(row_id: UUID) -> None:
    async with session_scope() as db:
        await db.execute(
            update(WelcomeCall)
            .where(WelcomeCall.id == row_id, WelcomeCall.status == "scheduled")
            .values(due_at=_now() + CARRIER_RETRY)
        )
        await db.commit()


async def _wait_or_give_up(
    db: AsyncSession,
    row: WelcomeCall,
    why: str,
    retry: timedelta = POOL_BUSY_RETRY,
) -> None:
    """No dial happened, so no attempt counts: try again after ``retry``,
    until ``POOL_WAIT_LIMIT`` after the step could
    first dial: when it started (the request, a sample's next step, a
    restart), or when its phone was proved, if later. A row proved days
    after signup gets the full wait too."""
    now = _now()
    proved = await phone_proved_at(db, row.organization_id, row.phone_e164)
    start = row.step_started_at
    since = max(start, proved) if proved else start
    if now - since > POOL_WAIT_LIMIT:
        row.status = "unanswered"
        logger.warning("welcome call %s: gave up waiting (%s)", row.id, why)
    else:
        row.due_at = now + retry


def _waited_too_long():
    """A row whose wait for a proved phone is over: :data:`PROOF_WAIT` plus
    the pool wait, from the start of its step (the request, a sample's next
    step, a restart), or from the due time of a retry (an unproved row is
    not picked, so its due time stays)."""
    start = case(
        (WelcomeCall.attempts > 0, WelcomeCall.due_at),
        else_=WelcomeCall.step_started_at,
    )
    return start <= func.now() - PROOF_WAIT - POOL_WAIT_LIMIT


async def _claim_due(claimed: list[UUID]) -> _Dial | bool | None:
    """Claim the oldest due row. None: none was due. True: the row moved
    without a dial (refused, or no free line). A :class:`_Dial`: place it.
    ``claimed`` gets the row id as soon as the row is locked."""
    async with session_scope() as db:
        row = (
            await db.execute(
                select(WelcomeCall)
                .where(
                    WelcomeCall.status == "scheduled",
                    WelcomeCall.due_at <= func.now(),
                    WelcomeCall.opted_out_at.is_(None),
                    not_opted_out(),
                    has_call_step(),
                    # Never dialed: only within the wait for its proof and
                    # the pool wait after it, so a phone proved weeks later
                    # is not welcomed then. A phone proved within PROOF_WAIT
                    # but kept by a busy pool still gets its pool wait;
                    # ``_refusal`` ends one proved after PROOF_WAIT.
                    # Dialed once: the same wait, from when its retry was due.
                    ~_waited_too_long(),
                    # A phone not proved yet waits, unpicked, for its code.
                    proved_phone_clause(
                        WelcomeCall.organization_id, WelcomeCall.phone_e164
                    ),
                )
                .order_by(WelcomeCall.due_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if row is None:
            await db.rollback()
            return None
        claimed.append(row.id)
        if _after_browser_talk(row) and await _browser_talk_open(db, row):
            await _wait_or_give_up(db, row, _TALK_OPEN, _TALK_OPEN_RETRY)
            await db.commit()
            return True
        reason = await _refusal(db, row)
        if reason == _NOT_PROVED:
            row.due_at = _now() + POOL_BUSY_RETRY
            await db.commit()
            return True
        if reason == _FREE_CALL_GOING:
            await _wait_or_give_up(db, row, reason, FREE_CALL_RETRY)
            await db.commit()
            return True
        if reason in _TRY_LATER:
            await _wait_or_give_up(db, row, reason)
            await db.commit()
            return True
        if reason is not None:
            row.status = "refused"
            await db.commit()
            logger.info("welcome call %s refused (%s)", row.id, reason)
            return True
        sample: dict[str, Any] | None = None
        if row.kind == "sample":
            sample = await _sample_call(db, row)
            if sample is None:
                row.status = "refused"
                await db.commit()
                logger.info("welcome call %s refused (agent_gone)", row.id)
                return True
            prompt = sample.pop("prompt")
        else:
            prompt = welcome_call_instructions(
                row.first_name, settings.hail_support_email
            )
        # A sample only rings through a line within its cost per minute.
        costly: tuple[UUID, ...] = ()
        if row.kind == "sample":
            over = await lines_over_cost(
                db, row.phone_e164, left=await _free_left(db, row)
            )
            if over is None:
                row.status = "refused"
                await db.commit()
                logger.info("welcome call %s refused (call_cost)", row.id)
                return True
            costly = over
        # After a failed dial, another line first: the carrier may be at fault.
        exclude: tuple[UUID, ...] = costly
        if row.last_call_id is not None:
            last = await db.get(Call, row.last_call_id)
            if last is not None and last.status == "failed" and last.from_number_id:
                exclude = (*costly, last.from_number_id)
        # Keep a spare line for customers' own calls: a new user's first
        # test call may start while Hail is calling them.
        pool = await claim_pool_number(
            db, capability="voice", exclude_ids=exclude, preserve_voice_capacity=True
        )
        if pool is None and exclude != costly:
            pool = await claim_pool_number(
                db,
                capability="voice",
                exclude_ids=costly,
                preserve_voice_capacity=True,
            )
        if pool is None:
            await _wait_or_give_up(db, row, "no free pool line")
            await db.commit()
            return True
        seconds = MAX_DURATION_SECONDS
        if row.kind == "sample":
            # Under the workspace lock until the call row is committed: two
            # free calls at the same moment never take the same seconds.
            await org_lock(db, row.organization_id)
            left = await _free_left(db, row)
            rate = await minute_micros(pool.provider, pool.e164, row.phone_e164)
            # The step due now goes first. With a step after it, one minute
            # stays for that one when there is more than one.
            seconds = left.phone_seconds(
                rate,
                at_most=MAX_DURATION_SECONDS,
                keep_one=row.step + 1 < len(row.steps),
            )
            if await has_paid(db, row.organization_id):
                seconds, left = 0, replace(left, live=False)
            if seconds <= 0:
                if left.live:
                    await _wait_or_give_up(db, row, _FREE_CALL_GOING, FREE_CALL_RETRY)
                else:
                    row.status = "refused"
                    logger.info("welcome call %s refused (free_calls_used)", row.id)
                await db.commit()
                return True
        # The workspace's recording rule, as for its own calls.
        workspace = await db.get(OrganizationCallSettings, row.organization_id)
        call = Call(
            organization_id=row.organization_id,
            from_number_id=pool.id,
            from_e164=pool.e164,
            provider=pool.provider,
            to_e164=row.phone_e164,
            direction="outbound",
            status="queued",
            voice_config=(sample or {}).get("voice") or voice_config(),
            # No initial_prompt: GET /v1/calls and the console return it, and
            # Hail's welcome instructions stay out of customer views. The
            # voicebot gets them in the dispatch metadata.
            max_duration_seconds=seconds,
            metadata_={
                "source": CALL_SOURCE,
                "user_id": str(row.user_id),
                CALL_META_FROM_POOL: True,
                # Hail pays: no mid-call funds checks, no usage row.
                CALL_META_BILLED: False,
                WELCOME_CALL_META: str(row.id),
                **({SAMPLE_STEP_META: sample["step"]} if sample else {}),
                **recording_call_metadata(workspace, override=None),
                **transcript_call_metadata(workspace),
            },
        )
        db.add(call)
        await db.flush()
        pool.reserved_call_id = call.id
        row.status = "calling"
        row.attempts += 1
        row.last_call_id = call.id
        await db.commit()
        dial = _Dial(
            call_id=call.id,
            welcome_call_id=row.id,
            organization_id=row.organization_id,
            pool_id=pool.id,
            from_e164=pool.e164,
            to_e164=row.phone_e164,
            prompt=prompt,
            seconds=seconds,
            sample=sample,
        )
    return dial


async def _place(lk: LiveKitClient, dial: _Dial) -> None:
    """Room, voicebot, then the phone leg, as ``POST /v1/calls`` does. The
    voicebot answers, talks, and closes the call; a failure before the phone
    leg closes it here as ``failed``."""
    call_id = dial.call_id
    room_name: str | None = None
    stage = "carrier_route"
    try:
        async with session_scope() as db:
            pool = await db.get(PhoneNumber, dial.pool_id)
            trunk_id, sip_headers = await voice_route(db, pool)
            await db.commit()
        stage = "room_create"
        room_name = await lk.create_room(call_id)
        stage = "agent_dispatch"
        await lk.dispatch_agent(
            room_name=room_name,
            agent_name="hail-voicebot",
            metadata=dispatch_metadata(
                call_id=call_id,
                welcome_call_id=dial.welcome_call_id,
                organization_id=dial.organization_id,
                from_e164=dial.from_e164,
                to_e164=dial.to_e164,
                prompt=dial.prompt,
                max_duration_seconds=dial.seconds,
                **(dial.sample or {}),
            ),
        )
        stage = "agent_ready"

        async def worker_gave_up() -> bool:
            async with session_scope() as db:
                status = await db.scalar(select(Call.status).where(Call.id == call_id))
            return status in TERMINAL_CALL_STATUSES

        await lk.wait_for_agent_ready(room_name, gave_up=worker_gave_up)
        stage = "sip_participant"
        participant = await lk.create_sip_participant(
            room_name=room_name,
            to_e164=dial.to_e164,
            from_e164=dial.from_e164,
            sip_trunk_id=trunk_id,
            participant_identity=f"caller-{call_id}",
            max_call_duration_seconds=outbound_call_backstop(dial.seconds),
            **({"headers": sip_headers} if sip_headers else {}),
        )
    except WorkerGaveUp:
        # The worker closed the call and freed the line itself.
        logger.info("worker finalized welcome call_id=%s before the dial", call_id)
        await _delete_room(lk, room_name)
        return
    except Exception as exc:
        logger.warning(
            "welcome call setup failed for call_id=%s stage=%s (%s)",
            call_id,
            stage,
            type(exc).__name__,
        )
        await _delete_room(lk, room_name)
        failure = (
            CallEndReason.AGENT_DISPATCH_FAILED.value
            if stage == "agent_ready"
            else CallEndReason(f"{stage}_failed").value
        )
        await _close_failed(call_id, dial.organization_id, failure)
        return
    async with session_scope() as db:
        result = await db.execute(
            update(Call)
            .where(Call.id == call_id, Call.status == "queued")
            .values(
                livekit_room=room_name,
                provider_call_sid=getattr(participant, "sip_call_id", None),
                status="dialing",
                started_at=_now(),
            )
        )
        if (result.rowcount or 0) > 0:
            db.add(
                CallEvent(
                    call_id=call_id,
                    kind="state_change",
                    payload={"from": "queued", "to": "dialing"},
                )
            )
        await db.commit()


async def _delete_room(lk: LiveKitClient, room_name: str | None) -> None:
    if room_name is None:
        return
    try:
        await lk.delete_room(room_name)
    except Exception as exc:
        logger.warning(
            "could not delete welcome call room %s (%s)", room_name, type(exc).__name__
        )


async def _close_failed(call_id: UUID, organization_id: UUID, failure: str) -> None:
    """Close a call that never reached the phone, once, and free its line.
    A row another writer closed stays as it is."""
    async with session_scope() as db:
        result = await db.execute(
            update(Call)
            .where(Call.id == call_id, Call.status.not_in(TERMINAL_CALL_STATUSES))
            .values(status="failed", end_reason=failure, ended_at=_now())
        )
        if (result.rowcount or 0) > 0:
            db.add(
                CallEvent(
                    call_id=call_id,
                    kind="state_change",
                    payload={"from": "queued", "to": "failed", "reason": failure},
                )
            )
            call = await db.get(Call, call_id)
            if call is not None:
                await fanout_call_event(
                    db,
                    organization_id=organization_id,
                    event_type="call.failed",
                    event_id=call_id,
                    data=call_event_data(call, status="failed", end_reason=failure),
                )
        await release_pool_reservation(db, call_id=call_id)
        await db.commit()


def _valid_summary(answer: Any) -> bool:
    return (
        isinstance(answer, dict)
        and all(
            isinstance(answer.get(k), str) for k in ("building", "call_feel", "help")
        )
        and isinstance(answer.get("opted_out"), bool)
    )


async def _summarize(turns: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The model's three lines and opt-out flag, or None when it failed or
    is not configured."""
    failures: list[str] = []
    try:
        answer = await asyncio.wait_for(
            read_text(
                prompt=transcript_text(turns),
                system=WELCOME_SUMMARY_INSTRUCTIONS,
                schema=WELCOME_SUMMARY_SCHEMA,
                timeout_s=_SUMMARY_TIMEOUT_S,
                max_tokens=_SUMMARY_MAX_TOKENS,
                failures=failures,
            ),
            _SUMMARY_TIMEOUT_S + 1.0,
        )
    except Exception as exc:
        logger.warning("welcome call summary failed (%s)", type(exc).__name__)
        return None
    if not _valid_summary(answer):
        logger.warning(
            "welcome call summary not usable (%s)",
            failures[0] if failures else "bad_answer",
        )
        return None
    return answer


def summary_email(
    row: WelcomeCall, call_ids: list[UUID], summary: dict[str, Any] | None
) -> tuple[str, str]:
    """(subject, body) of the email to Hail's team. Plain text, no links."""
    sample = row.kind == "sample"
    label = "Test run" if sample else "Welcome call"
    subject = f"{label}: {row.first_name} ({row.workspace_name})"
    lines = [
        (
            "Hail gave a new signup a test run of their own setup."
            if sample
            else "Hail's AI voice agent called a new signup."
        ),
        "",
        f"Name: {row.first_name}",
        f"Email: {row.email}",
        f"Workspace: {row.workspace_name}",
        f"Phone: {row.phone_e164}",
        f"Call id: {', '.join(str(c) for c in call_ids)}",
        "",
    ]
    if summary is None:
        lines.append(
            "No summary: the summary model did not answer. Read the call's "
            "transcript by its call id, and check whether they asked Hail "
            "not to call them again."
        )
    else:
        lines += [
            f"Building: {summary['building'].strip()}",
            f"How the call felt: {summary['call_feel'].strip()}",
            f"What would help: {summary['help'].strip()}",
        ]
        if summary["opted_out"]:
            lines += ["", "They asked Hail not to call them again."]
    return subject, "\n".join(lines) + "\n"


async def send_next_summary(send: Sender | None) -> bool:
    """Email the summary of one answered call, once. Returns False when none
    waited (or no email sender is configured).

    The row is claimed for ``CLAIM_LEASE`` and committed before the model
    runs, with no session open while it runs. The send happens under the
    row lock and the stamp commits after it: a failed send rolls back and a
    later tick tries again once the claim runs out, until the call is older
    than ``ANALYSIS_WINDOW``. A crash between the send and the commit can
    send it twice; nothing else can.

    When the summary model is set up but fails, the email waits and the
    model runs again once the claim runs out, until ``SUMMARY_RETRY_LIMIT``
    after the call ended: a lost answer would also lose a spoken opt-out.
    Then the email goes out without a summary and asks the team to read the
    transcript for one."""
    if send is None:
        return False
    async with session_scope() as db:
        picked = (
            await db.execute(
                select(WelcomeCall, Call.id, Call.ended_at)
                .join(Call, Call.id == WelcomeCall.last_call_id)
                .where(
                    or_(
                        WelcomeCall.status == "answered",
                        # A sample moves past a step only once it was
                        # answered: a later step that ended without one
                        # still leaves calls for the team to read.
                        and_(
                            WelcomeCall.kind == "sample",
                            WelcomeCall.step > 0,
                            WelcomeCall.status.in_(("unanswered", "refused")),
                        ),
                    ),
                    WelcomeCall.summary_sent_at.is_(None),
                    or_(
                        WelcomeCall.summary_claimed_at.is_(None),
                        WelcomeCall.summary_claimed_at < func.now() - CLAIM_LEASE,
                    ),
                    # The last turn rows are written after the call ends.
                    Call.ended_at <= func.now() - SETTLE_DELAY,
                    Call.ended_at >= func.now() - ANALYSIS_WINDOW,
                )
                .order_by(Call.ended_at)
                .limit(1)
                .with_for_update(of=WelcomeCall, skip_locked=True)
            )
        ).first()
        if picked is None:
            await db.rollback()
            return False
        row, _last, ended_at = picked
        row_id, restarts = row.id, row.restarts
        row.summary_claimed_at = func.now()
        await db.commit()
        call_ids = await run_call_ids(db, row)
        turns = [t for c in call_ids for t in await call_transcript(db, c)]
        await db.rollback()
    summary = await _summarize(turns) if turns else None
    if (
        summary is None
        and turns
        and text_reader_configured()
        and _now() - ended_at < SUMMARY_RETRY_LIMIT
    ):
        # The claim stays: the next try comes once CLAIM_LEASE runs out.
        logger.info("welcome call %s summary waits for a model retry", row_id)
        return True
    async with session_scope() as db:
        row = (
            await db.execute(
                select(WelcomeCall).where(WelcomeCall.id == row_id).with_for_update()
            )
        ).scalar_one()
        if row.summary_sent_at is not None:
            await db.rollback()
            return True
        opted_out = summary is not None and summary["opted_out"]
        if row.restarts != restarts:
            # "Call me again" restarted the run while the model read it: the
            # restarted run gets its own summary, listing every call. A
            # do-not-call request found here still counts.
            if opted_out:
                row.opted_out_at = func.now()
            await db.commit()
            logger.info("welcome call %s summary left to its restart", row_id)
            return True
        await send(*summary_email(row, call_ids, summary))
        row.summary_sent_at = func.now()
        if opted_out:
            row.opted_out_at = func.now()
        await db.commit()
    logger.info("welcome call %s summary sent", row_id)
    return True


# The sample text and email (``text_status``, ``email_status``)
# ---------------------------------------------------------------------------

# The most one sample text may cost Hail at the carrier.
SAMPLE_TEXT_MAX_MICROS = 500_000
# The longest reply the model writes: a text and an email alike.
_REPLY_CHARS = {"text message": 300, "email": 900}
# The longest customer message in it. With these two, the longest test run
# text fits a workspace's trial texts in any alphabet (``SMS_TRIAL_LIMIT``). One
# made mostly of emoji can need more: it is skipped.
_CUSTOMER_CHARS = {"text message": 160, "email": 300}
# A send claimed this long ago with no outcome failed (never sent again).
_SENDING_LEASE = timedelta(minutes=10)
# Room for the longest reply plus the customer's message, in any script: a
# character of Japanese, Thai or Hindi can take a token or more, and an
# answer cut at the limit is no answer.
_SAMPLE_MAX_TOKENS = 2000
_SEND_SECONDS = 20.0

# Sends Hail's sample email: (to, subject, body).
Mailer = Callable[[str, str, str], Awaitable[None]]


def ses_mailer() -> Mailer | None:
    """The sample email's sender through SES, from Hail's own mail domain,
    or None when none is configured."""
    if not settings.hail_mail_base_domain:
        return None

    async def send(to: str, subject: str, body: str) -> None:
        await SesEmailProvider().send_email(
            from_address=f"noreply@{settings.hail_mail_base_domain}",
            from_name="Hail",
            to_addresses=[to],
            subject=subject,
            body_text=body,
            body_html=None,
            headers={"Auto-Submitted": "auto-generated"},
            organization_id=SELF_HOSTED_ORG_ID,
        )

    return send


def sample_text_body(
    written: dict[str, str], *, shared_number: bool, opt_out: bool
) -> str:
    """The test text. From Hail's shared code number it has the frame that
    number's registration names for test texts: it starts with [Hail trial]
    and says replies are not read. ``opt_out``: the phone can answer that
    number (STOP, HELP); a sender name cannot take replies."""
    exchange = (
        f"a customer texts \"{written['customer']}\" and your agent replies:"
        f"\n{written['reply']}"
    )
    if not shared_number:
        return f"Hail test run: {exchange}"
    text = (
        f"[Hail trial] Test run of your agent: {exchange}\nHail does not read replies."
    )
    return f"{text} Reply STOP to opt out." if opt_out else text


def sample_email(written: dict[str, str]) -> tuple[str, str]:
    """(subject, body) of the sample email: Hail's words around what the
    person's agent wrote."""
    body = (
        "Here is how your agent answers email.\n\n"
        f"A customer writes:\n{written['customer']}\n\n"
        f"Your agent replies:\n{written['reply']}\n\n"
        "Hail\n"
    )
    return "Test run: how your agent answers email", body


async def _business(db: AsyncSession, row: WelcomeCall) -> str | None:
    """What the row's agent does, for the model: its instructions, else the
    workspace name. None when the agent is gone."""
    agent = await db.get(Agent, row.agent_id) if row.agent_id else None
    if agent is None or agent.organization_id != row.organization_id:
        return None
    return agent.system_prompt or row.workspace_name


async def _write_sample(business: str | None, channel: str) -> dict[str, str] | None:
    """The model's sample exchange, or None. No session is open while the
    model runs."""
    if business is None:
        return None
    try:
        answer = await asyncio.wait_for(
            read_text(
                prompt=sample_message_prompt(business),
                system=sample_message_instructions(channel, _REPLY_CHARS[channel]),
                schema=SAMPLE_MESSAGE_SCHEMA,
                timeout_s=_SUMMARY_TIMEOUT_S,
                max_tokens=_SAMPLE_MAX_TOKENS,
            ),
            _SUMMARY_TIMEOUT_S + 1.0,
        )
    except Exception as exc:
        logger.warning("sample %s not written (%s)", channel, type(exc).__name__)
        return None
    if not (
        isinstance(answer, dict)
        and all(
            isinstance(answer.get(k), str) and answer[k].strip()
            for k in ("customer", "reply")
        )
    ):
        return None
    return {
        "customer": _one_line(answer["customer"], _CUSTOMER_CHARS[channel]),
        "reply": answer["reply"].strip()[: _REPLY_CHARS[channel]],
    }


def _one_line(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def _passed_call_waits():
    """A call passed on from the browser that has not rung yet, for at most
    ``_EAGER_FOR_SECONDS`` after its request."""
    return and_(
        WelcomeCall.kind == "sample",
        WelcomeCall.steps == ["passed"],
        WelcomeCall.status == "scheduled",
        WelcomeCall.attempts == 0,
        WelcomeCall.created_at > func.now() - timedelta(seconds=_EAGER_FOR_SECONDS),
    )


async def _someone_waits_for_the_ring(db: AsyncSession) -> bool:
    return bool(await db.scalar(select(exists().where(_passed_call_waits()))))


def _messages_due():
    """A sample row with a text or email waiting, nobody opted out, and the
    phone proved by a code (the email too: only a person who proved their
    phone gets anything sent). A call passed on from the browser rings first:
    the model that writes these takes seconds, and the loop would dial only
    after it. They wait for that dial, at most ``_EAGER_FOR_SECONDS``."""
    return (
        WelcomeCall.kind == "sample",
        or_(
            WelcomeCall.text_status == "scheduled",
            WelcomeCall.email_status == "scheduled",
        ),
        WelcomeCall.opted_out_at.is_(None),
        not_opted_out(),
        proved_phone_clause(WelcomeCall.organization_id, WelcomeCall.phone_e164),
        ~_passed_call_waits(),
    )


def _messages_stopped():
    """A sample whose waiting text and email must never go: its person or
    phone asked Hail not to call again, or its phone was not proved within
    :data:`PROOF_WAIT` of the request (the wait the calls get), so nothing
    goes out weeks later."""
    return or_(
        WelcomeCall.opted_out_at.is_not(None),
        ~not_opted_out(),
        and_(
            WelcomeCall.created_at <= func.now() - PROOF_WAIT,
            ~proved_phone_clause(WelcomeCall.organization_id, WelcomeCall.phone_e164),
        ),
    )


async def _stopped_since_claim(db: AsyncSession, row_id: UUID) -> bool:
    """Whether the person or phone opted out after the text or email was
    claimed (on a call of the run, while the model wrote it): checked just
    before the carrier or mail send."""
    return bool(
        await db.scalar(
            select(
                exists().where(
                    WelcomeCall.id == row_id,
                    or_(WelcomeCall.opted_out_at.is_not(None), ~not_opted_out()),
                )
            )
        )
    )


async def _end_stale_sends(db: AsyncSession) -> None:
    """A send claimed ``_SENDING_LEASE`` ago with no outcome failed. A
    waiting text or email that must never go (:func:`_messages_stopped`) is
    skipped."""
    for status in (WelcomeCall.text_status, WelcomeCall.email_status):
        await db.execute(
            update(WelcomeCall)
            .where(
                WelcomeCall.kind == "sample",
                status == "scheduled",
                _messages_stopped(),
            )
            .values({status.key: "skipped"})
            .execution_options(synchronize_session=False)
        )
    old = func.now() - _SENDING_LEASE
    await db.execute(
        update(WelcomeCall)
        .where(WelcomeCall.text_status == "sending", WelcomeCall.text_sent_at < old)
        .values(text_status="failed")
    )
    await db.execute(
        update(WelcomeCall)
        .where(WelcomeCall.email_status == "sending", WelcomeCall.email_sent_at < old)
        .values(email_status="failed")
    )
    await db.commit()


async def send_next_sample_message(mail: Mailer | None) -> bool:
    """Send one waiting sample text or email, once. Returns False when none
    waited.

    The text goes from the sender of Hail's code texts (Hail's sender name,
    or its shared number), with the same checks: a phone that takes texts,
    not stopped, allowed by the compliance gate, and abroad within the daily
    cost limit of texts Hail pays for: every segment of the written text is
    reserved against it (``sample_text_fits``, under its lock) before the
    send. Hail pays: no ``sms`` row, no usage.
    The email goes to the signup address from Hail's mail domain. Neither
    goes after an opt-out, nor to a phone proved later than the calls may
    ring it (:data:`PROOF_WAIT` from the request): both are skipped. Each is
    claimed (``sending``) and committed before the model and the carrier
    run, so two workers never send it twice; a send whose outcome is not
    known is never sent again."""
    async with session_scope() as db:
        await _end_stale_sends(db)
        row = (
            await db.execute(
                select(WelcomeCall)
                .where(*_messages_due())
                .order_by(WelcomeCall.due_at)
                .limit(1)
                .with_for_update(of=WelcomeCall, skip_locked=True)
            )
        ).scalar_one_or_none()
        if row is None:
            await db.rollback()
            return False
        if row.email_status == "scheduled" and await has_paid(db, row.organization_id):
            # Its emails are billed now: no more free ones. The text is a
            # trial text, which a workspace that paid keeps.
            row.email_status = "skipped"
            logger.info("sample %s email skipped (paid)", row.id)
            if row.text_status != "scheduled":
                await db.commit()
                return True
        if await _proved_too_late(db, row):
            # Proved after the wait the calls get: nothing goes out now.
            for field in ("text_status", "email_status"):
                if getattr(row, field) == "scheduled":
                    setattr(row, field, "skipped")
            await db.commit()
            logger.info("sample %s text and email skipped (proved_too_late)", row.id)
            return True
        if row.text_status == "scheduled":
            return await _send_text(db, row)
        return await _send_email(db, row, mail)


async def _proved_too_late(db: AsyncSession, row: WelcomeCall) -> bool:
    """Whether the row's phone was proved only after :data:`PROOF_WAIT` from
    the request, the wait its calls get (``_refusal``)."""
    if _now() - row.created_at <= PROOF_WAIT:
        return False
    proved = await phone_proved_at(db, row.organization_id, row.phone_e164)
    return proved is None or proved > row.created_at + PROOF_WAIT


async def _text_refusal(
    db: AsyncSession, org_id: UUID, phone: str, sender: Any
) -> str | None:
    """Why the sample text must not go, or None: the checks of a code text."""
    if sender is None:
        return "no_sender"
    if sender.id is not None and await is_shared_sms_stopped(db, phone):
        return "stopped"
    gate = await check_sms_allowed(db, org_id, phone)
    return None if gate.allowed else f"gate:{gate.reason}"


async def _send_text(db: AsyncSession, row: WelcomeCall) -> bool:
    phone, org_id, row_id = row.phone_e164, row.organization_id, row.id
    user_id = row.user_id
    sender = await code_sender(db, phone) if free_text_can_reach(phone) else None
    reason = await _text_refusal(db, org_id, phone, sender)
    if reason is not None:
        row.text_status = "skipped"
        await db.commit()
        logger.info("sample %s text skipped (%s)", row_id, reason)
        return True
    assert sender is not None
    from_e164, provider_name = sender.e164, sender.provider
    by_name = sender.id is None
    business = await _business(db, row)
    # Claimed: no other worker sends it. It counts toward the daily cost
    # limit only once its segments are reserved below.
    row.text_status = "sending"
    row.text_sent_at = func.now()
    await db.commit()

    written = await _write_sample(business, "text message")
    status = "failed"
    if written is not None:
        body = sample_text_body(
            written,
            shared_number=not by_name,
            opt_out=not by_name and takes_replies(phone),
        )
        segments = text_segments(body)
        if (
            segments * segment_cost_micros(phone, provider_name)
            > SAMPLE_TEXT_MAX_MICROS
        ):
            status = "skipped"
        else:
            try:
                fits = await _reserve_segments(
                    db, row_id, org_id, user_id, phone, sender, segments
                )
            except FreeCodesBusy:
                # The lock did not come in time: the text waits for a later
                # tick, claimed again from the start.
                await db.rollback()
                fits = None
            if fits is None:
                status = "scheduled"
            elif not fits or await _stopped_since_claim(db, row_id):
                status = "skipped"
            else:
                status = await _carry_text(
                    db, org_id, phone, from_e164, provider_name, by_name, body
                )
    # A skipped text never went: its reserved segments no longer count
    # toward the daily cost limit. A failed send may have gone: they stay.
    released = {"text_segments": 0} if status == "skipped" else {}
    await db.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row_id)
        .values(text_status=status, **released)
    )
    await db.commit()
    logger.info("sample %s text %s", row_id, status)
    return True


async def _reserve_segments(
    db: AsyncSession,
    row_id: UUID,
    org_id: UUID,
    user_id: UUID,
    phone: str,
    sender: Any,
    segments: int,
) -> bool:
    """Count the text's segments toward the workspace's free texts and the
    daily limit on free texts abroad, when they fit both. Locks the row, then
    the workspace, as ``_claim_due`` does (the other order could deadlock with
    it), then the cost lock. The commit that saves the count releases them."""
    await db.execute(
        select(WelcomeCall.id).where(WelcomeCall.id == row_id).with_for_update()
    )
    await org_lock(db, org_id)
    if not await sample_text_fits(db, org_id, user_id, phone, sender, segments):
        await db.rollback()
        return False
    await db.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row_id)
        .values(text_segments=segments)
    )
    await db.commit()
    return True


async def _carry_text(
    db: AsyncSession,
    org_id: UUID,
    phone: str,
    from_e164: str,
    provider_name: str,
    by_name: bool,
    body: str,
) -> str:
    """Send the text as a code text goes (``routes.phone_checks``): a
    sender-name send names the workspace's messaging service."""
    try:
        provider = sms_route(provider_name)
        service: dict[str, str] = {}
        if by_name and provider.sender_id_needs_messaging_service:
            await org_lock(db, org_id)
            existing = await org_messaging_service_sid(db, org_id, provider_name)
            sid = await asyncio.wait_for(
                provider.ensure_messaging_service(org_id, existing),
                timeout=_SEND_SECONDS,
            )
            await db.commit()
            service = {"messaging_service_sid": sid}
        await asyncio.wait_for(
            provider.send_sms(
                from_e164=from_e164,
                to_e164=phone,
                body=body,
                status_callback_url=None,
                **service,
            ),
            timeout=_SEND_SECONDS,
        )
    except Exception as exc:
        # The type only: an error text may hold the message body.
        await db.rollback()
        logger.warning("sample text send failed (%s)", type(exc).__name__)
        return "failed"
    return "sent"


async def _send_email(db: AsyncSession, row: WelcomeCall, mail: Mailer | None) -> bool:
    row_id, to, org_id = row.id, row.email, row.organization_id
    if mail is None or not (await check_email_allowed(db, org_id, [to])).allowed:
        row.email_status = "skipped"
        await db.commit()
        return True
    await free_emails_lock(db, org_id)
    if await free_emails_sent(db, org_id) >= FREE_EMAIL_LIMIT:
        row.email_status = "skipped"
        await db.commit()
        logger.info("sample %s email skipped (free_emails_used)", row_id)
        return True
    business = await _business(db, row)
    row.email_status = "sending"
    row.email_sent_at = func.now()
    await db.commit()
    written = await _write_sample(business, "email")
    status = "failed"
    if written is not None and await _stopped_since_claim(db, row_id):
        status = "skipped"
    elif written is not None:
        try:
            await asyncio.wait_for(mail(to, *sample_email(written)), _SEND_SECONDS)
            status = "sent"
        except Exception as exc:
            logger.warning("sample email send failed (%s)", type(exc).__name__)
    await db.execute(
        update(WelcomeCall).where(WelcomeCall.id == row_id).values(email_status=status)
    )
    await db.commit()
    logger.info("sample %s email %s", row_id, status)
    return True


async def end_unproved(db: AsyncSession) -> int:
    """End every scheduled welcome call whose wait for a proved phone is over
    (:func:`_waited_too_long`): ``refused`` when never dialed, ``unanswered``
    when only its retry was left. Returns how many ended."""
    ended = await db.execute(
        update(WelcomeCall)
        .where(
            WelcomeCall.status == "scheduled",
            has_call_step(),
            _waited_too_long(),
        )
        .values(status=case((WelcomeCall.attempts > 0, "unanswered"), else_="refused"))
    )
    await db.commit()
    if ended.rowcount:
        logger.info("%d welcome calls ended: no proved phone in time", ended.rowcount)
    return ended.rowcount or 0


async def run_once(
    lk: LiveKitClient | None, send: Sender | None, mail: Mailer | None = None
) -> None:
    """One tick: settle, end the calls whose phone was never proved, dial,
    send the samples' texts and emails, email the team. A failing step does
    not stop the others. While a call passed on from the browser waits to
    ring, the texts and emails of every row wait too: a model writes them,
    and the next look for that call comes only after it."""
    try:
        async with session_scope() as db:
            await settle_finished_calls(db)
    except Exception:
        logger.exception("welcome call settle failed; will retry")
    try:
        async with session_scope() as db:
            await end_unproved(db)
    except Exception:
        logger.exception("welcome call end of wait failed; will retry")
    if lk is not None:
        try:
            for _ in range(_BATCH):
                if not await dial_next(lk):
                    break
        except Exception:
            logger.exception("welcome call dial failed; will retry")
        try:
            async with session_scope() as db:
                if await _someone_waits_for_the_ring(db):
                    return
        except Exception:
            logger.exception("welcome call wait check failed")
    try:
        for _ in range(_BATCH):
            if not await send_next_sample_message(mail):
                break
    except Exception:
        logger.exception("sample text or email failed; will retry")
    try:
        for _ in range(_BATCH):
            if not await send_next_summary(send):
                break
    except Exception:
        logger.exception("welcome call summary email failed; will retry")


def ring_soon() -> None:
    """A row is due now and the person waits for the ring: look for it at
    once, and often for a while."""
    global _eager_until
    _eager_until = time.monotonic() + _EAGER_FOR_SECONDS
    _wake.set()


async def welcome_call_loop() -> None:
    """Forever-loop for :func:`run_once`. Survives DB blips by logging and
    retrying next tick; CancelledError propagates so the lifespan can stop
    it. Without LiveKit (a self-host without calls) rows are never dialed;
    without a mail domain no summary is sent."""
    send, mail = ses_sender(), ses_mailer()
    while True:
        try:
            await run_once(await get_livekit_optional(), send, mail)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive; logged + retried
            logger.exception("welcome call iteration failed; will retry")
        try:
            eager = time.monotonic() < _eager_until
            await asyncio.wait_for(
                _wake.wait(), _EAGER_SECONDS if eager else POLL_SECONDS
            )
        except TimeoutError:
            pass
        _wake.clear()
