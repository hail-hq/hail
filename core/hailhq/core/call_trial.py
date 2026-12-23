"""Trial calls: a workspace with no number of its own that can place calls
tries Hail with a few free calls from a Hail pool number, the way trial
texts work (``hailhq.core.sms_trial``). A trial call goes only to a phone the
workspace proved it answers by typing back a code
(:func:`hailhq.core.pool.phone_proved_by_code`: a phone check, the welcome
code, or the verified trial texting phone), so the pool number never reaches
anyone else. Each lasts at most ``CALL_TRIAL_SECONDS``. A workspace gets
``CALL_TRIAL_LIMIT`` trial calls, ever, and one phone gets as many across
every workspace, so new workspaces cannot add up free calls to one phone.
After that, calls need a number of the workspace's own.

Trial calls are free and need no credits. The call row carries
``CALL_TRIAL_META`` and ``billed: False``; the in-call routes still ask for
funds before a text or email (each is billed like any other) and never dial
a third party from a trial call. Hail's welcome call is a call Hail places,
not the workspace, and never counts."""

from __future__ import annotations

import enum
from uuid import UUID

from hailhq.core.browser_voice import TRIAL_MS
from hailhq.core.call_end_reasons import PRE_DIAL_FAILURES
from hailhq.core.db import key_lock, org_lock
from hailhq.core.models import Call, OrganizationMember, PhoneCheck
from hailhq.core.pool import phone_proved_by_code, proved_phones
from hailhq.core.schemas import CALL_TRIAL_META, TERMINAL_CALL_STATUSES
from hailhq.core.welcome_calls import FREE_CODES, codes_sent, codes_to_phone_today
from sqlalchemy import and_, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

# Trial calls per workspace, ever, and per phone across every workspace.
CALL_TRIAL_LIMIT = 5
# Free codes a workspace with trial calls left can send to prove a phone
# for them, ever, welcome codes included. A phone gets at most FREE_CODES
# free codes a day from every workspace, as for the welcome call.
CALL_TRIAL_FREE_CODES = 5
# The longest a trial call lasts, the same as the browser trial.
CALL_TRIAL_SECONDS = TRIAL_MS // 1000
# A call that failed in Hail's setup before its dial started, never
# answered, did not use the trial. Every other call did: a failed dial (it
# may have rung), one that rang unanswered, and one answered that then
# failed, so none can go on for free.
_NOT_DIALED = and_(
    Call.status == "failed",
    Call.answered_at.is_(None),
    Call.end_reason.in_(PRE_DIAL_FAILURES),
)


class TrialRefusal(enum.Enum):
    """Why a call with no number of the workspace's own is not a trial call.
    The value is the refusal's ``reason`` code."""

    NOT_PROVED = "trial_phone_not_proved"
    NONE_LEFT = "trial_calls_used"
    PHONE_USED = "trial_phone_calls_used"
    # One trial call at a time per workspace.
    IN_PROGRESS = "trial_call_in_progress"


def _used(*where):
    # The literal key, as in the partial index ``calls_trial_to_idx``: a
    # bound key cannot match its predicate in a generic plan.
    return (
        select(func.count())
        .select_from(Call)
        .where(
            Call.metadata_.op("?")(literal_column(f"'{CALL_TRIAL_META}'")),
            *where,
        )
    )


async def trial_calls_used(db: AsyncSession, organization_id: UUID) -> int:
    """Trial calls this workspace used: queued, live and ended ones, answered
    or not. A call that failed in setup before any dial does not count."""
    return (
        await db.execute(_used(Call.organization_id == organization_id, ~_NOT_DIALED))
    ).scalar_one()


async def _phone_trial_calls(db: AsyncSession, phone: str) -> int:
    """Trial calls to ``phone`` from every workspace."""
    return (await db.execute(_used(Call.to_e164 == phone, ~_NOT_DIALED))).scalar_one()


async def _live_trial_calls(db: AsyncSession, organization_id: UUID) -> int:
    """This workspace's trial calls not ended yet."""
    return (
        await db.execute(
            _used(
                Call.organization_id == organization_id,
                Call.status.not_in(TERMINAL_CALL_STATUSES),
            )
        )
    ).scalar_one()


async def trial_call_refusal(
    db: AsyncSession, organization_id: UUID, to: str, *, lock: bool
) -> TrialRefusal | None:
    """None when a call to ``to`` may be a trial call, else why not.

    With ``lock``, the answer holds until the transaction ends: it takes
    the workspace's ``org_lock``, then a lock on the phone, so two calls at
    the same moment cannot both take the last trial call. Insert the call
    row with ``CALL_TRIAL_META`` and commit in this same transaction. Read
    once without the lock first, so a refused call never waits on it."""
    if not await phone_proved_by_code(db, organization_id, to):
        return TrialRefusal.NOT_PROVED
    if lock:
        await org_lock(db, organization_id)
        await key_lock(db, f"call_trial_phone:{to}")
    if await trial_calls_used(db, organization_id) >= CALL_TRIAL_LIMIT:
        return TrialRefusal.NONE_LEFT
    if await _phone_trial_calls(db, to) >= CALL_TRIAL_LIMIT:
        return TrialRefusal.PHONE_USED
    if await _live_trial_calls(db, organization_id) > 0:
        return TrialRefusal.IN_PROGRESS
    return None


async def trial_code_free(
    db: AsyncSession,
    organization_id: UUID,
    phone: str,
    user_id: UUID | None,
    *,
    sent_now: bool = False,
) -> bool:
    """Whether a code to ``phone`` is free, so the workspace can prove it
    for trial calls with no credits or plan: the workspace and the phone
    have trial calls left, the workspace sent fewer than
    ``CALL_TRIAL_FREE_CODES`` codes ever, so did all the workspaces of the
    user asking (a person making workspace after workspace gets one
    workspace's share), and the phone got fewer than ``FREE_CODES`` today
    from every workspace. The caller checks that the workspace would get a
    trial call at all (no number of its own).
    ``sent_now``: the send being made is already in the log (the recount
    under the lock ``issue_code`` takes)."""
    if await trial_calls_used(db, organization_id) >= CALL_TRIAL_LIMIT:
        return False
    if await _phone_trial_calls(db, phone) >= CALL_TRIAL_LIMIT:
        return False
    room = 1 if sent_now else 0
    if await codes_sent(db, organization_id) >= CALL_TRIAL_FREE_CODES + room:
        return False
    if user_id is None:
        return False
    if await _codes_sent_by_member(db, user_id) >= CALL_TRIAL_FREE_CODES + room:
        return False
    return await codes_to_phone_today(db, phone) < FREE_CODES + room


async def _codes_sent_by_member(db: AsyncSession, user_id: UUID) -> int:
    """Every code send ever of every workspace ``user_id`` belongs to."""
    return (
        await db.execute(
            select(func.coalesce(func.sum(PhoneCheck.sends_total), 0)).where(
                PhoneCheck.organization_id.in_(
                    select(OrganizationMember.organization_id).where(
                        OrganizationMember.user_id == user_id
                    )
                )
            )
        )
    ).scalar_one()


async def trial_status(db: AsyncSession, organization_id: UUID) -> dict:
    """The workspace's trial calls: used, left, one going, and the phones
    they can reach. Read without the lock (``trial_call_refusal`` decides)."""
    used = await trial_calls_used(db, organization_id)
    return {
        "calls_used": used,
        "calls_left": max(CALL_TRIAL_LIMIT - used, 0),
        "in_progress": await _live_trial_calls(db, organization_id) > 0,
        "phones": await proved_phones(db, organization_id),
    }


__all__ = [
    "CALL_TRIAL_FREE_CODES",
    "CALL_TRIAL_LIMIT",
    "CALL_TRIAL_META",
    "CALL_TRIAL_SECONDS",
    "TrialRefusal",
    "trial_call_refusal",
    "trial_calls_used",
    "trial_code_free",
    "trial_status",
]
