"""Hail's signup welcome call: the rules shared by the API and the voicebot.

A new user who gives a phone number on the signup contact card gets one call
from Hail's AI voice agent, about 45 seconds later, from the shared pool
line. Hail pays for it: the voicebot writes no ``usage_events`` row for it,
so the website's rater never charges the workspace. The API places and
follows the call (``hailhq.api.welcome_calls``); hail-website asks for it
with ``POST /internal/welcome-calls``.

One welcome call per user and one per phone, ever (``welcome_calls`` unique
keys). At most :data:`MAX_ATTEMPTS` dials: a call that reaches no person is
tried once more after :data:`NO_ANSWER_RETRY`.

The pool line rings only a phone the workspace proved with a code. Until
then the row stays ``scheduled``, never used up: the person types back a
code at signup (:func:`awaits_proof` makes that code free), or later.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from hailhq.core.disclosure import LINE_TELLS_RECORDING
from hailhq.core.handover import handover_limit
from hailhq.core.models import PhoneCheck, WelcomeCall
from hailhq.core.pool import CALL_META_FROM_POOL
from hailhq.core.schemas import WELCOME_CALL_METADATA_PREFIX, VoiceConfig
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "CALLER_NAME",
    "CALL_SOURCE",
    "CARRIER_RETRY",
    "DIAL_DELAY",
    "FREE_CODES",
    "FREE_CODE_WINDOW",
    "HOURLY_CAP",
    "MAX_ATTEMPTS",
    "MAX_DURATION_SECONDS",
    "NO_ANSWER_RETRY",
    "POOL_BUSY_RETRY",
    "POOL_WAIT_LIMIT",
    "PROOF_WAIT",
    "STATUSES",
    "WELCOME_CALL_META",
    "awaits_proof",
    "codes_sent",
    "codes_to_phone_today",
    "dispatch_metadata",
    "hail_pays",
    "voice_config",
]

# calls.metadata key holding the welcome_calls row id. Starts with the
# reserved prefix, so POST /calls refuses it and no customer call can be
# made free by setting it.
WELCOME_CALL_META = f"{WELCOME_CALL_METADATA_PREFIX}id"
# calls.metadata ``source``, as on the website's own welcome call, so the
# console's activity views show it the same way.
CALL_SOURCE = "welcome"

# The AI line names Hail: Hail places this call, not the user's workspace.
CALLER_NAME = "Hail"

# From the request to the first dial: the person is still on the signup
# screens when the phone rings.
DIAL_DELAY = timedelta(seconds=45)
# Dials per welcome call, first try included.
MAX_ATTEMPTS = 2
# Most new welcome calls scheduled in one hour, across every account. Each new
# account gets one call, so one person with many free accounts could make Hail
# call many numbers; this caps that. Normal signups run a few a day, far
# below it. Above the cap the call is refused and the card still saves.
HOURLY_CAP = 20
# After a call that rang out or reached voicemail. A declined or busy call
# gets no second dial.
NO_ANSWER_RETRY = timedelta(minutes=10)
# After a dial that failed before or while ringing (carrier, LiveKit).
CARRIER_RETRY = timedelta(minutes=1)
# No free pool line: no dial happened, so no attempt counts. Try again
# after this, until POOL_WAIT_LIMIT after the row could first dial (made,
# or its phone proved, whichever is later).
POOL_BUSY_RETRY = timedelta(minutes=1)
POOL_WAIT_LIMIT = timedelta(minutes=30)
# The summary model failed on an answered call: the email waits and the
# model is tried again each claim lease, until this long after the call
# ended. Then the email goes out without a summary, asking the team to read
# the transcript for an opt-out. Well under call_analysis.ANALYSIS_WINDOW,
# after which the row is no longer picked.
SUMMARY_RETRY_LIMIT = timedelta(hours=1)
# A phone check code to the phone of a waiting welcome call is free (Hail
# pays, as for the call) for this long after the request, and for this many
# sends: the first code and a few new ones. Each is a text or a short call
# Hail pays for. After that, a code needs credits or a plan as usual.
FREE_CODE_WINDOW = timedelta(hours=24)
FREE_CODES = 3
# A welcome call never placed this long after the request ends ``refused``:
# its phone was not proved in time (or the proof came too late to welcome
# anyone). The free codes run out at the same time.
PROOF_WAIT = FREE_CODE_WINDOW
# The prompt asks for under 90 seconds. The rest covers ringing and a
# person who keeps talking; the voicebot ends the call at the limit.
MAX_DURATION_SECONDS = 240

# welcome_calls.status values (the table's CHECK holds the same list):
# scheduled  waits for due_at
# calling    a call is placed (last_call_id) and has not ended
# answered   a person picked up: the summary email follows
# unanswered no person after MAX_ATTEMPTS dials, or no pool line in time
# refused    the phone is not a destination Hail calls
# A row whose phone is not proved with a code stays scheduled, then ends
# refused once PROOF_WAIT (and the pool wait) passes without a dial.
STATUSES = ("scheduled", "calling", "answered", "unanswered", "refused")


async def awaits_proof(
    db: AsyncSession, organization_id: UUID, phone: str, *, sent_now: bool = False
) -> bool:
    """Whether the workspace's welcome call to ``phone`` waits for its code
    and a code to it is still free, with no credits or plan: within
    :data:`FREE_CODE_WINDOW` of the welcome call request, and fewer than
    :data:`FREE_CODES` code sends since then, to any of the workspace's
    phones: a call moved to a corrected phone shares the count. Codes other
    workspaces sent to ``phone`` within the window count too, so a phone a
    corrected call left gets no fresh ones. After that the
    usual funds rule applies; the call itself still waits for a proof.
    ``sent_now``: the send being made is already in the log (the recount
    under the lock ``issue_code`` takes, so parallel sends stay within the
    count).
    Also bounded by the welcome call's guards (one per user and per phone,
    a bot check, the hourly cap)."""
    row = (
        await db.execute(
            select(WelcomeCall.created_at)
            .where(
                WelcomeCall.organization_id == organization_id,
                WelcomeCall.phone_e164 == phone,
                WelcomeCall.status == "scheduled",
                WelcomeCall.opted_out_at.is_(None),
                WelcomeCall.created_at > func.now() - FREE_CODE_WINDOW,
            )
            .limit(1)
        )
    ).first()
    if row is None:
        return False
    logs = (
        await db.scalars(
            select(PhoneCheck.send_log).where(
                PhoneCheck.organization_id == organization_id,
                PhoneCheck.updated_at >= row.created_at,
            )
        )
    ).all()
    since = row.created_at
    sent = _sends(logs, since)
    # The phone too, in every workspace, this one included: many signups
    # naming one phone (a phone a corrected call moved away from, or code
    # pumping) share one total of FREE_CODES a day.
    room = FREE_CODES + (1 if sent_now else 0)
    return sent < room and await codes_to_phone_today(db, phone) < room


def _sends(logs, since: datetime | None) -> int:
    """Code sends in ``send_log`` lists, from ``since`` on (all with None)."""
    return sum(
        1
        for log in logs
        for e in log or []
        if since is None or datetime.fromisoformat(e["at"]) >= since
    )


async def codes_to_phone_today(db: AsyncSession, phone: str) -> int:
    """Code sends to ``phone`` from every workspace in the last
    :data:`FREE_CODE_WINDOW`: the free codes' total per phone."""
    day = datetime.now(UTC) - FREE_CODE_WINDOW
    logs = (
        await db.scalars(
            select(PhoneCheck.send_log).where(
                PhoneCheck.phone_e164 == phone, PhoneCheck.updated_at >= day
            )
        )
    ).all()
    return _sends(logs, day)


async def codes_sent(db: AsyncSession, organization_id: UUID) -> int:
    """Every code send of the workspace, ever, to any phone
    (``sends_total``: ``send_log`` keeps only the last day)."""
    return (
        await db.execute(
            select(func.coalesce(func.sum(PhoneCheck.sends_total), 0)).where(
                PhoneCheck.organization_id == organization_id
            )
        )
    ).scalar_one()


def hail_pays(call_metadata: Mapping[str, Any] | None) -> bool:
    """True for a call Hail pays for: no usage is recorded for it."""
    return bool(call_metadata) and WELCOME_CALL_META in call_metadata


def voice_config() -> dict[str, Any]:
    """The call's voice: Hail's default, as for a call that names none."""
    return VoiceConfig().model_dump()


def dispatch_metadata(
    *,
    call_id: UUID,
    welcome_call_id: UUID,
    organization_id: UUID,
    from_e164: str,
    to_e164: str,
    prompt: str,
) -> dict[str, Any]:
    """The voicebot dispatch of a welcome call: the keys ``POST /v1/calls``
    sends, set for Hail's own call. ``WELCOME_CALL_META`` tells the voicebot
    to run it on Hail's models, never the workspace's own (:func:`hail_pays`)."""
    return {
        "call_id": str(call_id),
        WELCOME_CALL_META: str(welcome_call_id),
        "direction": "outbound",
        "from_e164": from_e164,
        "to_e164": to_e164,
        CALL_META_FROM_POOL: True,
        "await_agent_ready": True,
        "agent_id": None,
        "max_duration_seconds": MAX_DURATION_SECONDS,
        "organization_id": str(organization_id),
        "voice_config": voice_config(),
        "voice_id_explicit": False,
        "system_prompt": prompt,
        "llm": None,
        # No fixed line: the model opens in the call's language, after the
        # built-in AI line.
        "first_message": None,
        "ai_disclosure": True,
        "ai_disclosure_line": None,
        LINE_TELLS_RECORDING: False,
        # Only the tools every call keeps: no texts, emails or transfers from
        # the user's workspace.
        "tools": [],
        "handover_targets": [],
        "handover_max_duration_seconds": handover_limit(None),
        "org_name": CALLER_NAME,
    }
