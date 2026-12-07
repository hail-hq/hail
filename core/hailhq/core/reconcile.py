"""Stale-call reconciler: a backstop that force-closes stuck calls.

A call's terminal status is normally written on the hot path by the voicebot's
``on_call_end`` shutdown callback. When that callback never runs — a worker
crash, a dropped LiveKit room-teardown, an exception before finalization — the
call row pins at a non-terminal status (``queued`` / ``dialing`` / ``ringing``
/ ``in_progress``) indefinitely, which breaks status polling and leaks the
call from completion/duration accounting.

:func:`sweep_stale_calls` is the deterministic backstop. It reuses the same
bound the pool sweeper uses (see :func:`hailhq.core.pool.sweep_pool_reservations`):
a call is "stuck" once ``now() > COALESCE(started_at, requested_at) +
max_duration_seconds + grace``. The voicebot enforces ``max_duration_seconds``
server-side, so anything past that bound plus a teardown/clock-skew grace
cannot legitimately still be running. Such rows are failed with
``end_reason='sweeper_timeout'`` (an existing ``call_end_reason`` ENUM member).

Exception: a call with an ``answered`` ``handover`` call event has no time
limit (the two people talk until someone hangs up), so it is only swept after
:data:`hailhq.core.handover.HANDOVER_BACKSTOP_SECONDS` (12 h).

Run alongside the pool sweeper in the API service's periodic loop. Ordering it
*before* the pool sweep means a call it force-closes here is seen as terminal
by the pool sweep in the same tick, so its reservation is released immediately.
"""

from __future__ import annotations

import uuid

from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.call_failures import call_failure_message
from hailhq.core.handover import ANSWERED_HANDOVER_SQL, HANDOVER_BACKSTOP_SECONDS
from hailhq.core.models import Call, CallEvent
from hailhq.core.phone_checks import CHECK_CALL_KEYS
from hailhq.core.schemas import CALLER_HIDDEN_META, TERMINAL_CALL_STATUSES
from hailhq.core.threads import requeue_skipped_for_call
from hailhq.core.webhook_fanout import caller_hidden_data, fanout_call_event
from sqlalchemy import bindparam, func, text, update
from sqlalchemy.ext.asyncio import AsyncSession


async def sweep_stale_calls(
    session: AsyncSession, *, grace_seconds: int
) -> list[uuid.UUID]:
    """Force-close non-terminal calls past their max-duration bound.

    Returns the list of ``calls.id`` values transitioned to ``failed`` so the
    caller can log them — force-closes should be rare, and surfacing them is
    the signal for operational investigation.

    Two passes in one transaction: a ``SELECT ... FOR UPDATE SKIP LOCKED`` to
    snapshot the stuck rows (and their prior status, for an accurate
    ``state_change`` event), then a single bulk ``UPDATE``. ``SKIP LOCKED``
    keeps the sweep from fighting the voicebot's ``on_call_end`` over the same
    row: whichever grabs the lock first wins and the other side no-ops (the
    sweep skips it; ``on_call_end``'s write would land on an already-terminal
    row). The terminal guard (``status NOT IN terminal``) makes a redundant
    sweep idempotent.
    """
    from datetime import datetime, timedelta, timezone

    from hailhq.core.browser_voice import SETUP_SECONDS, finish_browser_call
    from sqlalchemy import select

    browser_calls = (
        (
            await session.execute(
                select(Call).where(
                    Call.transport == "browser",
                    Call.status.not_in(TERMINAL_CALL_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    for call in browser_calls:
        origin = call.answered_at or call.requested_at
        ceiling = call.max_duration_seconds if call.answered_at else SETUP_SECONDS
        if datetime.now(timezone.utc) > origin + timedelta(
            seconds=ceiling + grace_seconds
        ):
            await finish_browser_call(
                session, call.id, failed=True, waive_paid_charge=True
            )

    # A worker that died after /stop settled the call never writes its marker,
    # so clients would poll forever. Past the call limit plus grace, close it
    # as unconfirmed.
    now = datetime.now(timezone.utc)
    settled = (
        (
            await session.execute(
                select(Call).where(
                    Call.transport == "browser",
                    Call.status.in_(TERMINAL_CALL_STATUSES),
                    Call.ended_at.is_not(None),
                    Call.ended_at > now - timedelta(days=1),
                    Call.metadata_["browser_worker_finished"].as_boolean().is_not(True),
                )
            )
        )
        .scalars()
        .all()
    )
    for call in settled:
        ceiling = call.max_duration_seconds or SETUP_SECONDS
        if now > call.ended_at + timedelta(seconds=ceiling + grace_seconds):
            call.metadata_ = {
                **call.metadata_,
                "browser_worker_finished": True,
                "browser_outcome_unconfirmed": True,
            }

    select_stmt = text(f"""
        SELECT c.id, c.status, c.organization_id,
               c.direction, c.from_e164, c.to_e164, c.agent_id,
               jsonb_exists_any(c.metadata, CAST(:check_keys AS text[])) AS is_check,
               c.metadata ->> :hidden_key AS caller_hidden
          FROM calls c
         WHERE c.transport = 'phone' AND c.status NOT IN :terminal_statuses
           AND c.max_duration_seconds IS NOT NULL
           AND (
             (now() > COALESCE(c.started_at, c.requested_at)
                      + make_interval(secs => (
                          c.max_duration_seconds + :grace_s
                        )::int)
              AND NOT {ANSWERED_HANDOVER_SQL})
             OR now() > COALESCE(c.started_at, c.requested_at)
                        + make_interval(secs => :backstop_s)
           )
         FOR UPDATE SKIP LOCKED
        """).bindparams(bindparam("terminal_statuses", expanding=True))
    rows = (
        await session.execute(
            select_stmt,
            {
                "grace_s": grace_seconds,
                "backstop_s": HANDOVER_BACKSTOP_SECONDS,
                "terminal_statuses": list(TERMINAL_CALL_STATUSES),
                "check_keys": list(CHECK_CALL_KEYS),
                "hidden_key": CALLER_HIDDEN_META,
            },
        )
    ).fetchall()
    if not rows:
        return []

    ids = [row[0] for row in rows]
    await session.execute(
        update(Call)
        .where(Call.id.in_(ids))
        .values(
            status="failed",
            end_reason=CallEndReason.SWEEPER_TIMEOUT.value,
            ended_at=func.now(),
        )
    )
    for (
        call_id,
        prior_status,
        organization_id,
        direction,
        from_e164,
        to_e164,
        agent_id,
        is_check,
        caller_hidden,
    ) in rows:
        session.add(
            CallEvent(
                call_id=call_id,
                kind="state_change",
                payload={
                    "from": prior_status,
                    "to": "failed",
                    "reason": CallEndReason.SWEEPER_TIMEOUT.value,
                },
            )
        )
        # A check call (phone system ownership, phone code) is Hail's own:
        # no customer webhook. Hail sets the keys; POST /calls refuses them.
        if not is_check:
            await fanout_call_event(
                session,
                organization_id=organization_id,
                event_type="call.failed",
                event_id=call_id,
                data={
                    "id": str(call_id),
                    "status": "failed",
                    "direction": direction,
                    "from": from_e164,
                    "to": to_e164,
                    "agent_id": str(agent_id) if agent_id else None,
                    "end_reason": CallEndReason.SWEEPER_TIMEOUT.value,
                    **caller_hidden_data(
                        direction, {CALLER_HIDDEN_META: caller_hidden}
                    ),
                    "failure_message": call_failure_message(
                        "failed", {}, CallEndReason.SWEEPER_TIMEOUT.value
                    ),
                },
            )
        if agent_id is not None:
            # Texts skipped for this call never reached the voice agent.
            call = await session.get(Call, call_id)
            if call is not None:
                await requeue_skipped_for_call(session, call)
    return ids


__all__ = ["sweep_stale_calls"]
