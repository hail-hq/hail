"""How long a call's transcript and summary are kept.

A workspace has two call settings for it, the same pair recording has:
``transcript_enabled`` (off clears them when each call ends) and
``transcript_retention_days`` (7, 30 or 365 days; none keeps them while the
account is open). The days count only while the switch is on.

A call carries the choice of its start in ``calls.metadata`` as one number
of days, 0 for a workspace that keeps none
(:func:`transcript_call_metadata`), so a later change never reaches an
older call, as for recordings. Recordings expire through object storage;
a transcript is database rows, so :func:`sweep_expired_transcripts` clears
them from the API's backstop sweeper.

Cleared means: what was said (the ``user_turn`` and ``agent_turn`` rows of
``call_events`` keep their row and lose their payload, a ``tool_call`` row
loses what the agent passed to each tool, and the answer check's row loses
the words it heard at pickup), the transcript and summary stored on
``call.summarized`` deliveries, and the text of the call's summary emails.
The call itself stays: times, length, status, numbers and charges. So do
the texts and emails the agent sent during the call (they are messages of
their own, with their own records), the recording (it has its own setting)
and technical error rows.

A call is never cleared before its summary went out: the
``call.summarized`` event and the summary email are sent first
(:func:`hailhq.core.call_analysis.summary_steps_pending`), and a delivery
that is still being tried keeps its payload until it ends. A call of a
signup run waits for the run's own summary in the same way, and so does the
conversation from the browser that a run's passed call goes on from.

Only the workspace's setting writes the two ``calls.metadata`` keys: the
public API refuses them by name (``schemas.TRANSCRIPT_METADATA_KEYS``).

Nothing is stored after a call was cleared either: a pending delivery of its
summary ends (a subscription turned back on later posts nothing for it),
the delivery worker stores no answer for it, and an event that arrives late
is stored without its content (:func:`event_payload_to_store`).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from hailhq.core.call_analysis import (
    ANALYSIS_WINDOW,
    SETTLE_DELAY,
    TURN_KINDS,
    summary_steps_pending,
)
from hailhq.core.call_summary_email import CALL_SUMMARY_META
from hailhq.core.models import (
    Call,
    CallEvent,
    Email,
    OrganizationCallSettings,
    WebhookDelivery,
    WebhookSubscription,
    WelcomeCall,
)
from hailhq.core.schemas import (
    BROWSER,
    TERMINAL_CALL_STATUSES,
    TRANSCRIPT_ERASED_META,
    TRANSCRIPT_RETENTION_META,
)
from hailhq.core.webhook_events import WebhookEventType
from hailhq.core.welcome_calls import WELCOME_CALL_META
from sqlalchemy import (
    Select,
    Text,
    and_,
    cast,
    exists,
    func,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

__all__ = [
    "TRANSCRIPT_ERASED_META",
    "TRANSCRIPT_RETENTION_CHOICES",
    "TRANSCRIPT_RETENTION_META",
    "erase_call_content",
    "event_payload_to_store",
    "sweep_expired_transcripts",
    "transcript_call_metadata",
    "transcript_retention_days",
]

# Days a call can carry. 0: its workspace keeps no transcripts, so it is
# cleared when it ends. The others are the periods a workspace can pick.
TRANSCRIPT_RETENTION_CHOICES = (0, 7, 30, 365)
# ``calls.metadata`` keys: the days picked when the call started, and when
# the sweep cleared the call. Migration 0132's index reads both.
# Both key names come from schemas: the API refuses them on a new call, and
# the delivery worker reads the second.

# Calls cleared per choice of days in one sweep, so one pass never holds the
# sweeper for long and a backlog of one choice never holds back another.
SWEEP_BATCH = 100


def transcript_call_metadata(workspace: OrganizationCallSettings | None) -> dict:
    """Snapshot the workspace's choice onto a new ``Call``: 0 when it keeps
    no transcripts, else its days. Empty when it keeps them with no period:
    the call then keeps its transcript."""
    if workspace is None:
        return {}
    # Only a saved false turns it off: a row not read back from the
    # database yet has no value, and that is the default, on.
    if workspace.transcript_enabled is False:
        return {TRANSCRIPT_RETENTION_META: 0}
    days = workspace.transcript_retention_days
    if type(days) is not int or days not in TRANSCRIPT_RETENTION_CHOICES[1:]:
        return {}
    return {TRANSCRIPT_RETENTION_META: days}


def transcript_retention_days(call: Call) -> int | None:
    """The call's snapshot; None keeps the transcript. Changing the
    workspace setting never changes an older call."""
    days = (call.metadata_ or {}).get(TRANSCRIPT_RETENTION_META)
    if type(days) is int and days in TRANSCRIPT_RETENTION_CHOICES:
        return days
    return None


def _delivery_in_flight(call_id_col) -> object:
    """A ``call.summarized`` delivery of the call that the worker still
    tries. One of a subscription that is off is not tried, so it does not
    hold the call."""
    return exists().where(
        WebhookDelivery.event_id == call_id_col,
        WebhookDelivery.event_type == WebhookEventType.CALL_SUMMARIZED.value,
        WebhookDelivery.status == "pending",
        WebhookSubscription.id == WebhookDelivery.subscription_id,
        WebhookSubscription.status == "active",
    )


def _run_summary_pending(call) -> object:
    """The call belongs to a signup run whose summary is not sent yet. That
    summary reads the transcript, and is given up a day after the call, as
    the call's own summary is."""
    return and_(
        call.metadata_.has_key(WELCOME_CALL_META),
        call.ended_at >= func.now() - ANALYSIS_WINDOW,
        exists().where(
            cast(WelcomeCall.id, Text) == call.metadata_[WELCOME_CALL_META].astext,
            WelcomeCall.summary_sent_at.is_(None),
        ),
    )


def _run_reads_browser_talk(call) -> object:
    """The call is a conversation from the browser with an agent, and a
    signup run that rings only the call that agent passed on was asked for
    after it. That call goes on from what was said here, and reads it again
    on each ring (``_browser_transcript`` in the API's welcome calls). The
    conversation waits for the run's summary, and is given up a day after
    it ended, as a call of the run itself."""
    return and_(
        call.transport == BROWSER,
        call.ended_at >= func.now() - ANALYSIS_WINDOW,
        exists().where(
            WelcomeCall.organization_id == call.organization_id,
            WelcomeCall.agent_id == call.agent_id,
            WelcomeCall.kind == "sample",
            WelcomeCall.steps == ["passed"],
            WelcomeCall.created_at >= call.created_at,
            WelcomeCall.summary_sent_at.is_(None),
        ),
    )


def _held(call) -> object:
    """SQL test: something still reads the call's transcript or summary, so
    the call is not cleared yet."""
    return or_(
        summary_steps_pending(call),
        _delivery_in_flight(call.id),
        _run_summary_pending(call),
        _run_reads_browser_talk(call),
    )


# What stays of one entry of a ``tool_call`` event: which tool ran, whether
# it worked and when. What the agent passed to the tool can repeat what was
# said (a name, a number, an order).
_TOOL_ENTRY_KEPT = ("name", "ok", "started_at", "ended_at")
# Event kinds that hold what was said on the call.
_CONTENT_KINDS = frozenset({*TURN_KINDS, "tool_call", "amd_result"})


def _without_content(kind: str, payload: dict) -> dict:
    """``payload`` as it is stored for a cleared call: the same result as
    the statements of :func:`erase_call_content` leave on an older row."""
    if kind in TURN_KINDS:
        return {}
    if kind == "amd_result":
        return {k: v for k, v in payload.items() if k != "transcript"}
    if kind == "tool_call" and isinstance(payload.get("calls"), list):
        return {
            **payload,
            "calls": [
                {k: c[k] for k in _TOOL_ENTRY_KEPT if c.get(k) is not None}
                for c in payload["calls"]
                if isinstance(c, dict)
            ],
        }
    return payload


async def event_payload_to_store(
    db: AsyncSession, call_id: UUID, kind: str, payload: dict
) -> dict:
    """The payload to store for a new ``call_events`` row of ``call_id``:
    ``payload``, or the same without its content when the call's transcript
    was cleared. Call it in the transaction that inserts the row.

    A turn, a tool call or the answer check can be written after the call
    was cleared: the worker that runs the call writes each event when it
    happens, and a call can be ended for it (the sweeper ends a call that
    stopped reporting, with 0 days the clear follows seconds later) while
    that worker still holds words to write.

    The call row is locked first, as the delivery worker does for an
    answer: the sweep holds a stronger lock while it clears, so this waits
    for it and then reads the mark, and a sweep that comes second clears
    this row on its own pass. Only an event that holds content, of a call
    that already ended, takes the lock; every other event is stored as it
    is."""
    if kind not in _CONTENT_KINDS:
        return payload
    # A call that has not ended cannot carry the mark (the sweep reads only
    # ended calls, SETTLE_DELAY after their end), so its events take no lock
    # and never wait for another writer of the call row.
    status = await db.scalar(select(Call.status).where(Call.id == call_id))
    if status not in TERMINAL_CALL_STATUSES:
        return payload
    erased = await db.scalar(
        select(Call.metadata_.has_key(TRANSCRIPT_ERASED_META))
        .where(Call.id == call_id)
        .with_for_update(read=True)
    )
    return _without_content(kind, payload) if erased else payload


async def erase_call_content(db: AsyncSession, call: Call) -> None:
    """Clear what was said on ``call`` and its summary, and mark the call.
    Safe to run again. Does not commit.

    A call that has not ended (the per-person erase can meet one) is cleared
    of what it holds so far and is not marked: its worker still writes
    events, and the mark says that nothing of the call is stored any more.
    It gets 0 days instead, so the sweep clears the rest and marks it once
    it ended, as for a workspace that keeps no transcripts."""
    # The call first, as the delivery worker does before it writes an
    # answer: the two then wait for each other in one order. Its status is
    # read under that lock, so the call cannot end in between.
    status = await db.scalar(
        select(Call.status).where(Call.id == call.id).with_for_update(key_share=True)
    )
    ended = status in TERMINAL_CALL_STATUSES
    await db.execute(
        update(CallEvent)
        .where(
            CallEvent.call_id == call.id,
            CallEvent.kind.in_(TURN_KINDS),
            CallEvent.payload != {},
        )
        .values(payload={})
        .execution_options(synchronize_session=False)
    )
    # What the agent passed to its tools can repeat what was said (a name,
    # a number, an order). Only which tool ran, whether it worked and when
    # stay: anything else on an entry goes.
    await db.execute(
        text(
            "UPDATE call_events SET payload = jsonb_set(payload, '{calls}', "
            "COALESCE((SELECT jsonb_agg(jsonb_strip_nulls(jsonb_build_object("
            "'name', c -> 'name', 'ok', c -> 'ok', "
            "'started_at', c -> 'started_at', 'ended_at', c -> 'ended_at'))) "
            "FROM jsonb_array_elements(payload -> 'calls') AS c), '[]'::jsonb)) "
            "WHERE call_id = :call_id AND kind = 'tool_call' "
            "AND jsonb_typeof(payload -> 'calls') = 'array'"
        ),
        {"call_id": call.id},
    )
    # The words the answer check heard when the line was picked up.
    await db.execute(
        update(CallEvent)
        .where(
            CallEvent.call_id == call.id,
            CallEvent.kind == "amd_result",
            CallEvent.payload.has_key("transcript"),
        )
        .values(payload=CallEvent.payload.op("-")("transcript"))
        .execution_options(synchronize_session=False)
    )
    # A delivery that still waits belongs to a subscription that is off (one
    # that is on holds the call, see _delivery_in_flight). It ends here, so
    # turning the subscription back on never posts a summary with nothing in
    # it. ``dead`` is the state of a delivery that will not be tried again.
    await db.execute(
        update(WebhookDelivery)
        .where(
            WebhookDelivery.event_id == call.id,
            WebhookDelivery.event_type == WebhookEventType.CALL_SUMMARIZED.value,
            WebhookDelivery.status == "pending",
        )
        .values(status="dead")
        .execution_options(synchronize_session=False)
    )
    # The envelope stays, so the delivery log still shows what was sent when.
    await db.execute(
        update(WebhookDelivery)
        .where(
            WebhookDelivery.event_id == call.id,
            WebhookDelivery.event_type == WebhookEventType.CALL_SUMMARIZED.value,
            WebhookDelivery.payload.has_key("data"),
        )
        .values(
            # The receiving endpoint may have answered with the payload.
            response_body=None,
            payload=WebhookDelivery.payload.op("||")(
                func.jsonb_build_object(
                    "data",
                    WebhookDelivery.payload["data"].op("||")(
                        cast({"transcript": [], "summary": None}, JSONB)
                    ),
                )
            ),
        )
        .execution_options(synchronize_session=False)
    )
    # emails_body_required needs one body that is not NULL: "" clears it.
    await db.execute(
        update(Email)
        .where(
            Email.organization_id == call.organization_id,
            Email.metadata_["call_id"].astext == str(call.id),
            Email.metadata_.has_key(CALL_SUMMARY_META),
        )
        .values(subject="", body_text="", body_html=None, raw_s3_key=None)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(Call)
        .where(Call.id == call.id)
        .values(
            transcript=None,
            metadata_=Call.metadata_.op("||")(
                cast(
                    (
                        {TRANSCRIPT_ERASED_META: datetime.now(timezone.utc).isoformat()}
                        if ended
                        else {TRANSCRIPT_RETENTION_META: 0}
                    ),
                    JSONB,
                )
            ),
        )
        .execution_options(synchronize_session=False)
    )


def _due_calls(choice: int, limit: int) -> Select:
    """The calls that carry ``choice`` days and are due, oldest first, locked
    for the pass. Rows another transaction holds are skipped."""
    # The stored value is matched against the choice and never cast: a row
    # holding anything else is left alone and cannot stop the pass for the
    # other calls. Written as the index writes it (``metadata -> key``, the
    # key as a literal), so the planner matches the two.
    stored = Call.metadata_.op("->", return_type=JSONB)(
        literal_column(f"'{TRANSCRIPT_RETENTION_META}'")
    )
    return (
        select(Call)
        .where(
            # The two tests of the partial index, word for word.
            Call.metadata_.has_key(TRANSCRIPT_RETENTION_META),
            ~Call.metadata_.has_key(TRANSCRIPT_ERASED_META),
            stored == literal_column(f"'{int(choice)}'::jsonb"),
            Call.status.in_(TERMINAL_CALL_STATUSES),
            # The last turn rows are written just after the end.
            Call.ended_at <= func.now() - SETTLE_DELAY,
            Call.ended_at <= func.now() - timedelta(days=choice),
            ~_held(Call),
        )
        .order_by(Call.ended_at, Call.id)
        .limit(limit)
        .with_for_update(of=Call, skip_locked=True, key_share=True)
    )


async def sweep_expired_transcripts(db: AsyncSession) -> list[UUID]:
    """Clear the calls whose time is up. Returns their ids. Does not commit.

    A call is due once it ended, its days have passed, its summary steps
    are done, no delivery of its summary is still being tried and, for a
    call of a signup run or the conversation from the browser it goes on
    from, the run's summary is sent (:func:`_held`). Each call is asked
    that again once its row is locked. Rows another transaction holds are
    skipped and read on the next pass.
    """
    cleared: list[UUID] = []
    # One read per choice: the index holds the stored value, then the end
    # time, so each read stops at the calls of that choice whose days have
    # passed and never walks the calls that are still kept.
    for choice in TRANSCRIPT_RETENTION_CHOICES:
        calls = (await db.execute(_due_calls(choice, SWEEP_BATCH))).scalars().all()
        for call in calls:
            call_id = call.id
            # A savepoint per call: one call that cannot be cleared (a lock
            # wait that ran out, a row no statement here expects) is left
            # for the next pass and never undoes or holds back the others.
            try:
                async with db.begin_nested():
                    # Asked again in a new statement, now that the call is
                    # locked: the read above saw the database as it was
                    # before it took the lock, so a delivery asked for again
                    # (its route commits under a lock on the call) or a
                    # summary step that began in between is seen only here.
                    if await db.scalar(select(_held(Call)).where(Call.id == call_id)):
                        continue
                    await erase_call_content(db, call)
            except Exception:
                logger.warning(
                    "call_id=%s transcript not cleared; the next pass tries again",
                    call_id,
                    exc_info=True,
                )
                continue
            cleared.append(call_id)
    return cleared
