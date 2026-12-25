"""Call transcripts and the ``call.summarized`` webhook (DB side).

A phone call's transcript is its ``user_turn`` and ``agent_turn`` rows in
``call_events``, written by the voicebot while the call runs.
``GET /v1/calls/{id}`` and the webhook both read it with
:func:`call_transcript`.

The voicebot's analysis worker (``hailhq.voicebot.callsummary``) calls
:func:`claim_call_to_analyze`, which writes a ``summarizing`` call event (the
claim, so only one worker runs the model for a call), then asks the LLM for a
summary with no DB session open, then calls :func:`send_call_summarized`. That
last step locks the call row, writes one ``summarized`` call event (the marker,
so a call is sent once) and enqueues the ``call.summarized`` deliveries in the
same transaction. Only calls of an org with an active ``call.summarized``
subscription, and calls of an agent that emails its summaries
(``agents.call_summary_to``), are picked, so no model runs for a call
nobody reads. The email itself is sent by the API
(``/internal/agent/call-summary-email``) after the webhook step, with its own
marker (``summary_emailed``), so a failed email is tried again alone.

A third step needs no reader: an outbound phone call the person spoke on is
checked for a do-not-call request on Hail's own background model
(``hailhq.voicebot.callsummary``). A summarized call is checked before its
webhook, and the ``summarized`` marker keeps the answer; any other such call
gets an ``opt_out_checked`` marker. A call whose number is already on the
workspace's voice suppression list (the agent's tool saved it) is not
checked.
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from hailhq.core.agent_tools.opt_out_of_calls import SOURCE as TOOL_SOURCE
from hailhq.core.models import (
    Agent,
    Call,
    CallEvent,
    PhoneCheck,
    PhoneNumber,
    Suppression,
    WebhookSubscription,
)
from hailhq.core.pool import proved_phone_clause
from hailhq.core.schemas import TERMINAL_CALL_STATUSES, CallTranscriptTurn
from hailhq.core.threads import spoken_text
from hailhq.core.webhook_events import WebhookEventType
from hailhq.core.webhook_fanout import call_event_data, fanout_call_event
from hailhq.core.welcome_calls import WELCOME_CALL_META
from sqlalchemy import and_, any_, exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "ANALYSIS_WINDOW",
    "CLAIM_KIND",
    "CLAIM_LEASE",
    "EMAILED_KIND",
    "JOB_KINDS",
    "OPT_OUT_CHECKED_KIND",
    "SETTLE_DELAY",
    "SUMMARIZED_KIND",
    "call_duration_seconds",
    "call_summarized_data",
    "call_transcript",
    "claim_call_to_analyze",
    "do_not_call_requested",
    "mark_opt_out_checked",
    "mark_summary_emailed",
    "number_saved",
    "opt_out_check_wanted",
    "saved_on_call",
    "send_call_summarized",
    "summary_email_wanted",
    "summary_wanted",
    "transcript_text",
]

# ``call_events.kind`` of the marker row: the call's call.summarized step ran.
SUMMARIZED_KIND = "summarized"
# ``call_events.kind`` of a claim: a worker is summarizing the call. Counts
# only while younger than ``CLAIM_LEASE``.
CLAIM_KIND = "summarizing"
# ``call_events.kind`` of the marker that the summary email step is done: sent,
# or given up. Apart from ``SUMMARIZED_KIND``, so a slow or failing email never
# holds back the webhook, and a sent webhook never drops the email.
EMAILED_KIND = "summary_emailed"
# ``call_events.kind`` of the marker that a call with no summary was checked
# for a do-not-call request. Its payload holds the answer (null: unknown).
OPT_OUT_CHECKED_KIND = "opt_out_checked"
# The worker's own state, not call events: GET /v1/events leaves these out.
JOB_KINDS = (CLAIM_KIND, EMAILED_KIND, OPT_OUT_CHECKED_KIND)
# Longer than the model timeout (30 s) plus the config and transcript reads.
# A worker that dies mid-summary frees the call when this runs out.
CLAIM_LEASE = timedelta(minutes=5)
TURN_KINDS = ("user_turn", "agent_turn")
# A call not sent this long after its end is dropped (a backlog, or the
# voicebot down). The other limits: ``claim_call_to_analyze`` reads only
# calls created in the last ANALYSIS_WINDOW plus a day (an index bound; no
# call runs a day), and its subscription rule keeps out calls that ended
# before a subscription was created or changed.
ANALYSIS_WINDOW = timedelta(hours=24)
# Wait this long after the end, so the last turn rows are written first.
SETTLE_DELAY = timedelta(seconds=10)
# A model reads at most this much of a long call: its start and its end.
MAX_PROMPT_CHARS = 60_000
_ROLE_LABELS = {"assistant": "Agent", "user": "Person"}


def _spoken_at(ev: CallEvent) -> datetime:
    """When the turn started: LiveKit's ``started_speaking_at`` (epoch
    seconds, set by the voicebot in ``agent.attach_event_handlers``), else
    when the row was written.

    Rows are written by async tasks, so on a barge-in the interrupted agent
    turn and the caller's turn can be written in either order; the speech
    start keeps them in the order they were said. Limit: a row without the
    key falls back to its write time, which comes after the turn ended (the
    turn's length plus the speech-to-text delay, often seconds), and is the
    DB clock, not the voicebot host's. Such a turn can sort after a turn
    that started later. LiveKit sets the key on spoken user and agent
    turns, so this is rare."""
    value = (ev.payload or {}).get("started_speaking_at")
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    return ev.occurred_at


async def call_transcript(db: AsyncSession, call_id: uuid.UUID) -> list[dict[str, Any]]:
    """The call's spoken turns, in the order they were said:
    ``{"role", "text", "at"}``, where ``at`` is when the turn started
    (:func:`_spoken_at`).

    ``role`` is ``assistant`` for the agent and ``user`` for the other side.
    Blank turns are left out, and so are texts the caller sent during the
    call (they are SMS rows already, see ``threads.spoken_text``)."""
    rows = (
        await db.execute(
            select(CallEvent)
            .where(CallEvent.call_id == call_id, CallEvent.kind.in_(TURN_KINDS))
            .order_by(CallEvent.occurred_at, CallEvent.id)
        )
    ).scalars()
    turns: list[CallTranscriptTurn] = []
    for ev in rows:
        text = spoken_text(ev)
        if text is None:
            continue
        turns.append(
            CallTranscriptTurn(
                role="user" if ev.kind == "user_turn" else "assistant",
                text=text,
                at=_spoken_at(ev),
            )
        )
    # Stable: equal start times keep the write order from the query.
    turns.sort(key=lambda turn: turn.at)
    # JSON form, so the webhook and GET /v1/calls/{id} print ``at`` alike.
    return [turn.model_dump(mode="json") for turn in turns]


def transcript_text(turns: list[dict[str, Any]]) -> str:
    """:func:`call_transcript` turns as plain lines for a model to read,
    ``Agent:`` / ``Person:``. A long call keeps its start and its end."""
    text = "\n".join(f"{_ROLE_LABELS[t['role']]}: {t['text']}" for t in turns)
    if len(text) <= MAX_PROMPT_CHARS:
        return text
    half = MAX_PROMPT_CHARS // 2
    return f"{text[:half]}\n[...]\n{text[-half:]}"


def call_duration_seconds(call: Call) -> int | None:
    """Seconds from answer to end, the time a call is billed for. None when
    the call was never answered or has not ended."""
    if call.answered_at is None or call.ended_at is None:
        return None
    return max(0, round((call.ended_at - call.answered_at).total_seconds()))


def call_summarized_data(
    call: Call,
    transcript: list[dict[str, Any]],
    summary: str | None,
    do_not_call: bool | None = None,
) -> dict[str, Any]:
    """``data`` of a ``call.summarized`` event: the ``call.*`` fields plus the
    duration, the transcript, the summary (null when it failed) and whether
    the person asked not to be called again (null when unknown)."""
    return call_event_data(
        call,
        duration_seconds=call_duration_seconds(call),
        transcript=transcript,
        summary=summary,
        do_not_call_requested=do_not_call,
    )


# How long after a call ends a save from its own opt_out_of_calls tool can
# still land: the tool's post races the hang-up, and the API client waits
# 10 s and retries once (agent_tools/client.py).
TOOL_SAVE_GRACE = timedelta(minutes=1)


def _saved_on_call(call: Any) -> Any:
    """The call's own opt_out_of_calls tool saved its dialed number: a
    ``voice`` row from the tool (``call_request``; Hail's check after a call
    saves ``call_review``) written while the call ran. A later call to the
    number is refused, so no other call's tool adds one then."""
    return and_(
        call.direction == "outbound",
        exists().where(
            Suppression.organization_id == call.organization_id,
            Suppression.recipient == call.to_e164,
            Suppression.channel == "voice",
            Suppression.source == TOOL_SOURCE,
            Suppression.created_at >= call.requested_at,
            Suppression.created_at
            <= func.coalesce(call.ended_at, func.now()) + TOOL_SAVE_GRACE,
        ),
    )


async def saved_on_call(db: AsyncSession, call_id: uuid.UUID) -> bool:
    """True when the call's own tool saved the do-not-call request."""
    return bool(await db.scalar(select(_saved_on_call(Call)).where(Call.id == call_id)))


async def do_not_call_requested(db: AsyncSession, call_id: uuid.UUID) -> bool | None:
    """What the call's summary or do-not-call check found: True when the
    person asked not to be called again, False when not, None when neither
    answered it. True too when the agent's tool saved it during the call:
    such a call is never checked."""
    payloads = (
        await db.scalars(
            select(CallEvent.payload).where(
                CallEvent.call_id == call_id,
                CallEvent.kind.in_((SUMMARIZED_KIND, OPT_OUT_CHECKED_KIND)),
            )
        )
    ).all()
    for payload in payloads:
        value = (payload or {}).get("do_not_call_requested")
        if isinstance(value, bool):
            return value
    return True if await saved_on_call(db, call_id) else None


def _summarized(call_id_col: Any) -> Any:
    return exists().where(
        CallEvent.call_id == call_id_col, CallEvent.kind == SUMMARIZED_KIND
    )


def _claimed(call_id_col: Any) -> Any:
    return exists().where(
        CallEvent.call_id == call_id_col,
        CallEvent.kind == CLAIM_KIND,
        CallEvent.occurred_at > func.now() - CLAIM_LEASE,
    )


def _emails_summary(call: Any) -> Any:
    """The call's agent emails a summary of its calls
    (``agents.call_summary_to``), and its list was turned on before the call
    ended (``call_summary_since``), so turning the emails on never sends them
    for older calls. Other edits of the agent change nothing here."""
    return exists().where(
        Agent.id == call.agent_id,
        Agent.organization_id == call.organization_id,
        func.cardinality(Agent.call_summary_to) > 0,
        Agent.call_summary_since <= call.ended_at,
    )


def _listening(call: Any) -> Any:
    """The org has an active ``call.summarized`` subscription last created or
    changed before the call ended (set on create and by every PATCH or
    secret rotation, never by the delivery worker: adding the event or
    re-enabling a subscription does not replay past calls)."""
    return exists().where(
        WebhookSubscription.organization_id == call.organization_id,
        WebhookSubscription.status == "active",
        WebhookSubscription.updated_at <= call.ended_at,
        literal(WebhookEventType.CALL_SUMMARIZED.value)
        == any_(WebhookSubscription.event_types),
    )


def _summary_due(call: Any) -> Any:
    """The call's webhook or summary email step is still to do."""
    return or_(and_(_listening(call), ~_summarized(call.id)), _email_due(call))


def _summary_answered(call_id_col: Any) -> Any:
    """Hail's check answered true or false before the call's webhook. A
    summarized call with no answer (the check failed open) is checked again
    on its own."""
    return exists().where(
        CallEvent.call_id == call_id_col,
        CallEvent.kind == SUMMARIZED_KIND,
        func.jsonb_typeof(CallEvent.payload["do_not_call_requested"]) == "boolean",
    )


def _opt_out_check_due(call: Any) -> Any:
    """An outbound phone call that was answered and the person spoke on,
    not checked yet, not Hail's welcome call, and whose number is not on the
    workspace's voice suppression list already, nor a phone the workspace
    confirmed or proved with a code (``pool.own_team_phone``, whose member
    phones the worker checks before any model runs: those tables can be
    missing on a self-host). A summarized call whose check answered before
    its webhook is not checked again; one whose check failed open is.
    A voicemail or unanswered call is never ``completed``."""
    return and_(
        call.direction == "outbound",
        call.status == "completed",
        or_(call.metadata_.is_(None), ~call.metadata_.has_key(WELCOME_CALL_META)),
        exists().where(CallEvent.call_id == call.id, CallEvent.kind == "user_turn"),
        ~exists().where(
            CallEvent.call_id == call.id, CallEvent.kind == OPT_OUT_CHECKED_KIND
        ),
        ~_summary_answered(call.id),
        ~exists().where(
            PhoneCheck.organization_id == call.organization_id,
            PhoneCheck.phone_e164 == call.to_e164,
            PhoneCheck.verified_at.is_not(None),
            PhoneCheck.stopped_at.is_(None),
        ),
        ~proved_phone_clause(call.organization_id, call.to_e164),
        ~exists().where(
            Suppression.organization_id == call.organization_id,
            Suppression.recipient == call.to_e164,
            Suppression.channel == "voice",
        ),
    )


async def number_saved(db: AsyncSession, call_id: uuid.UUID) -> bool:
    """The number the call dialed is on its workspace's do-not-call list
    now, whoever saved it: a save whose reply was lost may still have
    landed."""
    return bool(
        await db.scalar(
            select(
                exists().where(
                    Suppression.organization_id == Call.organization_id,
                    Suppression.recipient == Call.to_e164,
                    Suppression.channel == "voice",
                )
            ).where(Call.id == call_id)
        )
    )


async def opt_out_check_wanted(db: AsyncSession, call_id: uuid.UUID) -> bool:
    """True when the call still needs Hail's do-not-call check
    (:func:`_opt_out_check_due`)."""
    return bool(
        await db.scalar(
            select(_opt_out_check_due(Call)).where(
                Call.id == call_id, Call.ended_at.is_not(None)
            )
        )
    )


async def summary_wanted(db: AsyncSession, call_id: uuid.UUID) -> bool:
    """True when the call's webhook or summary email step is still to do: the
    summary model runs. False for a call picked only for its do-not-call
    check (:func:`opt_out_check_wanted`)."""
    return bool(
        await db.scalar(
            select(_summary_due(Call)).where(
                Call.id == call_id, Call.ended_at.is_not(None)
            )
        )
    )


def _email_due(call: Any) -> Any:
    """The call's agent emails a summary of it, and that step is not done."""
    return and_(
        _emails_summary(call),
        ~exists().where(CallEvent.call_id == call.id, CallEvent.kind == EMAILED_KIND),
    )


async def summary_email_wanted(db: AsyncSession, call_id: uuid.UUID) -> bool:
    """True when the call's agent emails a summary of this call, and the
    email step is not done yet."""
    return bool(
        await db.scalar(
            select(_email_due(Call)).where(
                Call.id == call_id, Call.ended_at.is_not(None)
            )
        )
    )


# Tries per claim call when another worker wins the re-check, so a lost race
# moves on to the next call instead of waiting a poll.
_CLAIM_TRIES = 3


async def claim_call_to_analyze(
    db: AsyncSession,
    *,
    exclude: set[uuid.UUID] | None = None,
    opt_out_check: bool = True,
    skip_check: set[uuid.UUID] | None = None,
) -> Call | None:
    """Claim the oldest ended phone call that still needs its
    ``call.summarized`` event, its summary email or its do-not-call check
    (:func:`_opt_out_check_due`), and commit. None when no call waits.

    The call ended between ``ANALYSIS_WINDOW`` and ``SETTLE_DELAY`` ago, has
    at least one turn row, has no live claim, and one of two steps to do. The
    webhook: no ``summarized`` marker, and its org has an active subscription
    to ``call.summarized`` last created or changed before the call ended (so a
    new, edited or re-enabled subscription never gets events for older calls).
    The email: no ``summary_emailed`` marker, and its agent turned summary
    emails on before the call ended.

    Only one worker gets a call, across threads and voicebot replicas: the
    call row is locked ``FOR NO KEY UPDATE SKIP LOCKED``, checked again, and an
    ``summarizing`` row is written and committed before the slow model call.
    A claim older than ``CLAIM_LEASE`` no longer counts, so a crashed worker
    does not drop the event. :func:`send_call_summarized` still checks the
    marker, so a worker whose lease ran out cannot send a second event.
    "Now" here is the DB clock (``now()``). Claims are written and aged on
    that clock, so host clock skew does not move the lease. A subscription's
    ``updated_at`` is the DB clock too (``statement_timestamp()`` on create,
    PATCH and rotation).
    ``ended_at`` is the voicebot or api host clock (the DB's ``now()`` for a
    sweeper-ended call), so the windows and the ``updated_at <= ended_at``
    check can move by that host's skew: a call that ends within the skew of
    a subscription change can fall on either side.

    ``opt_out_check`` False (Hail's text reader is not set up) leaves out
    calls that only wait for the do-not-call check; ``skip_check`` leaves out
    those calls only for the check (their webhook or email is still picked)."""
    now = func.now()
    # The subscriptions, agents and numbers tables are small: calls is read
    # only for orgs that can have work here. An outbound call goes out from
    # one of the org's numbers; a call from Hail's shared number rings the
    # org's own phone, which the do-not-call check never saves.
    orgs = (
        await db.scalars(
            select(WebhookSubscription.organization_id)
            .where(
                WebhookSubscription.status == "active",
                literal(WebhookEventType.CALL_SUMMARIZED.value)
                == any_(WebhookSubscription.event_types),
            )
            .union(
                select(Agent.organization_id).where(
                    func.cardinality(Agent.call_summary_to) > 0
                ),
                *([select(PhoneNumber.organization_id)] if opt_out_check else []),
            )
        )
    ).all()
    if not orgs:
        return None
    check_due = _opt_out_check_due(Call)
    if skip_check:
        check_due = and_(check_due, Call.id.not_in(skip_check))
    due = or_(_summary_due(Call), check_due) if opt_out_check else _summary_due(Call)
    has_turn = exists().where(
        CallEvent.call_id == Call.id, CallEvent.kind.in_(TURN_KINDS)
    )
    stmt = (
        select(Call)
        .where(
            Call.organization_id.in_(orgs),
            # No call runs a day, so this bound only lets the (org, created)
            # index skip older rows.
            Call.created_at >= now - ANALYSIS_WINDOW - timedelta(days=1),
            Call.transport == "phone",
            Call.status.in_(TERMINAL_CALL_STATUSES),
            Call.ended_at >= now - ANALYSIS_WINDOW,
            Call.ended_at <= now - SETTLE_DELAY,
            due,
            has_turn,
            ~_claimed(Call.id),
        )
        .order_by(Call.ended_at, Call.id)
        .limit(1)
        # FOR NO KEY UPDATE: serializes claimers without blocking inserts of
        # rows that reference the call (turns, usage).
        .with_for_update(of=Call, skip_locked=True, key_share=True)
    )
    skip = set(exclude or ())
    for _ in range(_CLAIM_TRIES):
        picked = stmt.where(Call.id.not_in(skip)) if skip else stmt
        call = (await db.execute(picked)).scalar_one_or_none()
        if call is None:
            await db.rollback()
            return None
        call_id = call.id  # a rollback expires ``call``
        # Check again in a new statement. Under READ COMMITTED the select
        # above read a snapshot taken before it got the lock, so a claim or
        # marker that another worker committed in between is seen only here.
        if await db.scalar(
            select(or_(~due, _claimed(Call.id))).where(Call.id == call_id)
        ):
            await db.rollback()
            skip.add(call_id)
            continue
        # Worker job state: GET /v1/events leaves these rows out. Its
        # occurred_at is the DB's now(), the clock the lease is read on.
        db.add(CallEvent(call_id=call_id, kind=CLAIM_KIND, payload={}))
        await db.commit()
        return call
    return None


async def mark_opt_out_checked(
    db: AsyncSession, call_id: uuid.UUID, do_not_call: bool | None
) -> None:
    """The call's do-not-call check is done: never pick the call for it
    again. Keeps the answer for ``GET /v1/calls/{id}``. Commits.

    One marker per call, written under the call row lock like the
    ``summarized`` marker (:func:`send_call_summarized`): a worker whose
    claim ran out finds the first worker's marker and writes none. (No
    unique index: that needs a migration.)"""
    await db.execute(
        select(Call.id).where(Call.id == call_id).with_for_update(key_share=True)
    )
    if await db.scalar(
        select(
            exists().where(
                CallEvent.call_id == call_id, CallEvent.kind == OPT_OUT_CHECKED_KIND
            )
        )
    ):
        await db.rollback()
        return
    db.add(
        CallEvent(
            call_id=call_id,
            kind=OPT_OUT_CHECKED_KIND,
            payload={"do_not_call_requested": do_not_call},
        )
    )
    await db.commit()


async def mark_summary_emailed(db: AsyncSession, call_id: uuid.UUID) -> None:
    """The call's summary email step is done: never pick the call for it
    again. Commits."""
    db.add(CallEvent(call_id=call_id, kind=EMAILED_KIND, payload={}))
    await db.commit()


async def send_call_summarized(
    db: AsyncSession,
    call_id: uuid.UUID,
    transcript: list[dict[str, Any]],
    summary: str | None,
    do_not_call: bool | None = None,
) -> bool:
    """Write the ``summarized`` marker and enqueue the ``call.summarized``
    deliveries, once per call, then commit. ``transcript`` is the one the
    summary was written from (:func:`call_transcript`). ``do_not_call`` is
    Hail's check's answer to whether the person asked not to be called again
    (null: not checked, or the check failed); the marker keeps it for ``GET /v1/calls/{id}``. Returns True when
    deliveries were enqueued. A call already marked, or one with an empty
    transcript, gets no event (the latter still gets the marker, so it is
    not picked again)."""
    call = (
        await db.execute(
            select(Call).where(Call.id == call_id).with_for_update(key_share=True)
        )
    ).scalar_one_or_none()
    if call is None or await db.scalar(select(_summarized(call_id))):
        await db.rollback()
        return False
    db.add(
        CallEvent(
            call_id=call_id,
            kind=SUMMARIZED_KIND,
            # Counts only: the summary and the text stay out of the event
            # stream (GET /v1/events returns every call_events row).
            payload={
                "turns": len(transcript),
                "summary": summary is not None,
                "do_not_call_requested": do_not_call,
            },
        )
    )
    sent = 0
    if transcript:
        sent = await fanout_call_event(
            db,
            organization_id=call.organization_id,
            event_type=WebhookEventType.CALL_SUMMARIZED.value,
            event_id=call.id,
            data=call_summarized_data(call, transcript, summary, do_not_call),
            # The same rule as the pick (``listening``): a subscription
            # made or changed after the call ended gets no event for it.
            changed_before=call.ended_at,
        )
    await db.commit()
    return sent > 0
