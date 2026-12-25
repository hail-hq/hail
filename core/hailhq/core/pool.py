"""Shared phone-number pool: claim and release helpers.

Pool numbers (``phone_numbers.is_pool = TRUE``, ``organization_id IS NULL``)
belong to the operator, not to any workspace. A workspace's own calls use
them only as free trial calls (:mod:`hailhq.core.call_trial`) while it has
no number of its own; POST /calls refuses its other calls. They carry the
operator's own calls to a workspace's phones (the welcome call, phone check
code calls, phone system ownership checks), browser session texts, and every
call of a self-hosted operator key (``auth_kind == "shared"``). Outside the
code checks themselves, which prove the phone they reach, a pool number
reaches only a phone the workspace proved with a code
(:func:`phone_proved_by_code`). ``api/tests/test_pool_callers.py`` lists
every caller of :func:`claim_pool_number` and fails on a new one. ``reserved_call_id`` is the single source of truth for "this
number is in use right now" — there is no separate enum or boolean.

The call API, browser session API and voice workers use these helpers:

* :mod:`hailhq.api.routes.calls` calls :func:`claim_pool_number` for a
  free trial call, and for the self-hosted operator key when it names no
  number and owns none, and
  calls :func:`release_pool_reservation` from its dispatch-failure handler
  so a failed call doesn't leak a slot.
* Browser sessions claim an SMS-capable row after creating the Call and
  release it in :func:`hailhq.core.browser_voice.finish_browser_call`.
* :mod:`hailhq.voicebot.agent` calls :func:`release_pool_reservation`
  from its ``finalize_call`` path the moment a call reaches a terminal
  status.

Both can fire safely without coordination: :func:`release_pool_reservation`
is idempotent — the WHERE clause matches at most one row and matches
nothing on a second invocation. A periodic sweeper (separate task) provides
the deterministic backstop using ``Call.max_duration_seconds + grace``.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from hailhq.core.directory import has_member_phone
from hailhq.core.handover import ANSWERED_HANDOVER_SQL, HANDOVER_BACKSTOP_SECONDS
from hailhq.core.models import PhoneCheck, PhoneNumber, SmsTrialPhone
from hailhq.core.phone_checks import verified_phones
from hailhq.core.schemas import TERMINAL_CALL_STATUSES
from sqlalchemy import bindparam, exists, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

# Metadata key stamped on Call.metadata_ when the call drew from the shared
# pool. Read by tests, the voicebot, and any external consumer that needs
# to distinguish pool-backed calls from org-owned ones.
CALL_META_FROM_POOL = "from_pool"

# The shared call pool: pool numbers with no ``pool_purpose``. A marked
# number (trial texts, ``hailhq.core.sms_trial``) is never claimed.
CALL_POOL = (PhoneNumber.is_pool.is_(True), PhoneNumber.pool_purpose.is_(None))

# Phone check methods of a code the workspace typed back. A row with
# ``existing`` was carried over from before checks existed: no code proved
# it, and ``issue_code`` keeps that method until a code is confirmed.
CODE_METHODS = ("sms", "call")


def _code_proof() -> tuple:
    """A phone check row proved by a code typed back: verified, not
    stopped, a code method, and verified after the row was made. A carried-
    over row was verified as it was made (``verified_at = created_at``); one
    that got a code before ``issue_code`` kept ``existing`` reads ``sms`` or
    ``call`` with that same old ``verified_at``, so it still does not count
    until ``confirm_code`` sets a later one."""
    return (
        PhoneCheck.verified_at.is_not(None),
        PhoneCheck.stopped_at.is_(None),
        PhoneCheck.method.in_(CODE_METHODS),
        PhoneCheck.verified_at > PhoneCheck.created_at,
    )


def proved_phone_clause(organization_id, phone):
    """SQL: the workspace proved it answers ``phone`` by typing back a code
    Hail sent there: a verified, not stopped phone check with a code method,
    or its verified trial texting phone. ``organization_id`` and ``phone``
    are values or columns (the welcome call worker correlates its rows).

    The same "verified" the API and the console show, except a row carried
    over from before checks (``existing``), which no code proved. A new code
    to a proved phone keeps the proof: it ends only when the phone is
    stopped, or the trial phone moves to another phone."""
    checked = exists().where(
        PhoneCheck.organization_id == organization_id,
        PhoneCheck.phone_e164 == phone,
        *_code_proof(),
    )
    trial = exists().where(
        SmsTrialPhone.organization_id == organization_id,
        SmsTrialPhone.phone_e164 == phone,
        SmsTrialPhone.status == "verified",
    )
    return or_(checked, trial)


async def phone_proved_by_code(
    session: AsyncSession, organization_id: uuid.UUID, phone: str
) -> bool:
    """Whether the workspace proved ``phone`` with a code
    (:func:`proved_phone_clause`). The only phones a pool number may reach,
    besides the phone a code check is proving."""
    return bool(
        await session.scalar(select(proved_phone_clause(organization_id, phone)))
    )


async def own_team_phone(
    session: AsyncSession, organization_id: uuid.UUID, phone: str
) -> bool:
    """The phone is the workspace's own: a member's profile phone, a phone
    it confirmed (the check call flows and handovers use) or proved with a
    code, its trial phone included. These are the phones the workspace
    rings for handovers, call flows and trial calls."""
    return (
        await has_member_phone(session, organization_id, phone)
        or bool(await verified_phones(session, organization_id, {phone}))
        or await phone_proved_by_code(session, organization_id, phone)
    )


async def proved_phones(session: AsyncSession, organization_id: uuid.UUID) -> list[str]:
    """Every phone the workspace proved with a code
    (:func:`proved_phone_clause`), most recent proof first."""
    checked = select(
        PhoneCheck.phone_e164.label("phone"), PhoneCheck.verified_at.label("at")
    ).where(PhoneCheck.organization_id == organization_id, *_code_proof())
    trial = select(
        SmsTrialPhone.phone_e164.label("phone"), SmsTrialPhone.verified_at.label("at")
    ).where(
        SmsTrialPhone.organization_id == organization_id,
        SmsTrialPhone.status == "verified",
    )
    both = checked.union_all(trial).subquery()
    rows = await session.execute(
        select(both.c.phone).order_by(both.c.at.desc().nulls_last())
    )
    return list(dict.fromkeys(rows.scalars()))


async def phone_proved_at(
    session: AsyncSession, organization_id: uuid.UUID, phone: str
) -> datetime | None:
    """When the proof of :func:`proved_phone_clause` was typed back (the
    later of the two), or None when the phone is not proved."""
    checked = select(PhoneCheck.verified_at).where(
        PhoneCheck.organization_id == organization_id,
        PhoneCheck.phone_e164 == phone,
        *_code_proof(),
    )
    trial = select(SmsTrialPhone.verified_at).where(
        SmsTrialPhone.organization_id == organization_id,
        SmsTrialPhone.phone_e164 == phone,
        SmsTrialPhone.status == "verified",
        SmsTrialPhone.verified_at.is_not(None),
    )
    times = [
        t for t in (await session.execute(checked.union_all(trial))).scalars() if t
    ]
    return max(times) if times else None


async def claim_pool_number(
    session: AsyncSession,
    *,
    capability: str | None = None,
    exclude_ids: tuple[uuid.UUID, ...] = (),
    preserve_voice_capacity: bool = False,
) -> PhoneNumber | None:
    """Lock one available pool number — returns the row without yet
    binding it to a call.

    Uses ``SELECT … FOR UPDATE SKIP LOCKED`` so concurrent claims never
    fight over the same row — losers skip to the next available number.
    Returns the locked :class:`PhoneNumber` row on success (lock held
    until the caller commits or rolls back), or ``None`` when the pool
    is exhausted.

    ``ORDER BY random()`` distributes traffic across the pool instead of
    hammering whichever row the planner happens to return first; this
    spreads carrier wear and caller-ID reputation risk evenly.

    Why the split: the FK ``phone_numbers.reserved_call_id → calls(id)``
    is not deferrable, so the reservation can only be set after the
    Call row exists. Typical caller flow inside one transaction:

        pool = await claim_pool_number(db)
        if pool is None:
            raise HTTPException(503, "pool exhausted")
        call = Call(from_number_id=pool.id, ...)
        db.add(call); await db.flush()        # ← call.id materializes here
        pool.reserved_call_id = call.id       # ← bind reservation
        await db.commit()                     # ← both persisted atomically

    A rollback unwinds both the Call insert and the reservation; the
    row-level lock is released by the rollback, freeing the number for
    the next claimant.
    """
    stmt = (
        select(PhoneNumber)
        .where(
            *CALL_POOL,
            PhoneNumber.provisioning_state == "active",
            PhoneNumber.reserved_call_id.is_(None),
        )
        .order_by(func.random())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if capability is not None:
        stmt = stmt.where(PhoneNumber.capabilities.any(capability))
    if exclude_ids:
        stmt = stmt.where(PhoneNumber.id.not_in(exclude_ids))
    while True:
        number = (await session.execute(stmt)).scalar_one_or_none()
        if number is None:
            return None
        if (
            number is not None
            and preserve_voice_capacity
            and "voice" in number.capabilities
        ):
            # Keep a claimable voice number on this carrier. Locking the spare
            # makes concurrent browser claims conservative instead of oversubscribing it.
            spare = (
                await session.execute(
                    select(PhoneNumber.id)
                    .where(
                        *CALL_POOL,
                        PhoneNumber.provisioning_state == "active",
                        PhoneNumber.reserved_call_id.is_(None),
                        PhoneNumber.provider == number.provider,
                        PhoneNumber.capabilities.any("voice"),
                        PhoneNumber.id != number.id,
                    )
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if spare is None:
                stmt = stmt.where(PhoneNumber.id != number.id)
                continue
        return number


async def release_pool_reservation(
    session: AsyncSession, *, call_id: uuid.UUID
) -> bool:
    """Idempotently release the pool reservation held by ``call_id``.

    Returns ``True`` iff a row was actually released; ``False`` means
    either the call never held a pool reservation, or the reservation
    was already cleared. Both outcomes are safe — callers should invoke
    this unconditionally on terminal status transitions.

    The ``reserved_call_id`` predicate is the entire idempotency story:
    a second call after release matches zero rows. The helper deliberately
    does not look at ``provisioning_state`` or ``is_pool`` — it works on
    whatever row currently points at ``call_id``, which by construction
    must be a pool row (only pool numbers ever receive a reservation).
    """
    stmt = (
        update(PhoneNumber)
        .where(PhoneNumber.reserved_call_id == call_id)
        .values(reserved_call_id=None)
    )
    result = await session.execute(stmt)
    return (result.rowcount or 0) > 0


async def sweep_pool_reservations(
    session: AsyncSession, *, grace_seconds: int
) -> list[uuid.UUID]:
    """Force-release stuck pool reservations. Idempotent backstop.

    Three release conditions fold into one UPDATE:

    1. **Missed release** — the call reached a terminal status but
       :func:`release_pool_reservation` never fired (process crash mid-
       transaction, an exception in ``finalize_call`` before the helper
       was reached, etc.). The Call row already says ``completed`` /
       ``failed`` / ``busy`` / ``no_answer`` / ``canceled``; the sweeper
       just unwinds the dangling reservation.

    2. **Hard backstop** — neither the API nor the voicebot ever wrote a
       terminal status. ``now() > requested_at + max_duration_seconds +
       grace_seconds`` means the call cannot legitimately still be
       running: the voicebot enforces ``max_duration_seconds`` server-
       side, plus a configurable grace window absorbs LiveKit/Twilio
       teardown + clock skew. Exception: a call whose contact answered a
       handover has no time limit, so it is held until the 12 h
       :data:`~hailhq.core.handover.HANDOVER_BACKSTOP_SECONDS` backstop.

    3. **Orphan FK** — ``reserved_call_id`` points at a Call row that no
       longer exists. The FK has ``ON DELETE SET NULL`` so this shouldn't
       normally happen, but a manual cleanup or a future cascade race
       could leave one. Belt-and-suspenders.

    Returns the list of ``phone_numbers.id`` values that were released
    so the caller can log them. Force-releases should be rare; surfacing
    them is the signal for operational investigation.
    """
    stmt = text(f"""
        UPDATE phone_numbers pn
           SET reserved_call_id = NULL
         WHERE pn.is_pool = TRUE
           AND pn.reserved_call_id IS NOT NULL
           AND (
             EXISTS (
               SELECT 1 FROM calls c
                WHERE c.id = pn.reserved_call_id
                  AND c.status IN :terminal_statuses
             )
             OR EXISTS (
               SELECT 1 FROM calls c
                WHERE c.id = pn.reserved_call_id
                  AND c.max_duration_seconds IS NOT NULL
                  AND (
                    (now() > CASE WHEN c.transport = 'browser'
                                  THEN COALESCE(c.answered_at, c.requested_at)
                                  ELSE c.requested_at END
                             + make_interval(secs => (
                                 c.max_duration_seconds + :grace_s
                               )::int)
                     AND NOT {ANSWERED_HANDOVER_SQL})
                    OR now() > COALESCE(c.started_at, c.requested_at)
                               + make_interval(secs => :backstop_s)
                  )
             )
             OR NOT EXISTS (
               SELECT 1 FROM calls c WHERE c.id = pn.reserved_call_id
             )
           )
         RETURNING pn.id
        """).bindparams(bindparam("terminal_statuses", expanding=True))
    result = await session.execute(
        stmt,
        {
            "grace_s": grace_seconds,
            "backstop_s": HANDOVER_BACKSTOP_SECONDS,
            "terminal_statuses": list(TERMINAL_CALL_STATUSES),
        },
    )
    return [row[0] for row in result.fetchall()]


__all__ = [
    "CALL_META_FROM_POOL",
    "CALL_POOL",
    "CODE_METHODS",
    "claim_pool_number",
    "own_team_phone",
    "phone_proved_at",
    "phone_proved_by_code",
    "proved_phone_clause",
    "proved_phones",
    "release_pool_reservation",
    "sweep_pool_reservations",
]
