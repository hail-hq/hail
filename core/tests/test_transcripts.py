"""How long a call's transcript and summary are kept: the snapshot on a
call, and the sweep that clears them when their time is up."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.core import transcripts
from hailhq.core.call_analysis import (
    call_transcript,
    claim_call_to_analyze,
    mark_summary_emailed,
    send_call_summarized,
)
from hailhq.core.call_summary_email import CALL_SUMMARY_META
from hailhq.core.models import (
    Call,
    CallEvent,
    Email,
    EmailDomain,
    OrganizationCallSettings,
    WebhookDelivery,
    WebhookSubscription,
    WelcomeCall,
)
from hailhq.core.transcripts import (
    TRANSCRIPT_ERASED_META,
    TRANSCRIPT_RETENTION_META,
    erase_call_content,
    event_payload_to_store,
    sweep_expired_transcripts,
    transcript_call_metadata,
    transcript_retention_days,
)
from hailhq.core.webhook_worker import WebhookWorker
from hailhq.core.welcome_calls import WELCOME_CALL_META
from sqlalchemy import func, literal, select, text, update
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import ClauseElement, Executable

from .test_call_analysis import (
    _deliveries,
    _email_summaries,
    _seed_call,
    _subscription,
)

SUMMARY = "Moved the appointment."


async def _keep_for(session, call: Call, days: int | None) -> None:
    """Give ``call`` the snapshot a workspace writes: 0 for one that keeps
    no transcripts, else one that keeps them for ``days``."""
    workspace = OrganizationCallSettings(
        organization_id=call.organization_id,
        transcript_enabled=days != 0,
        transcript_retention_days=days or None,
    )
    await session.execute(
        update(Call)
        .where(Call.id == call.id)
        .values(metadata_={"source": "api", **transcript_call_metadata(workspace)})
    )
    await session.commit()


async def _sweep(session) -> list[uuid.UUID]:
    cleared = await sweep_expired_transcripts(session)
    await session.commit()
    session.expire_all()
    return cleared


async def _turn_payloads(session, call_id) -> list[dict]:
    return list(
        await session.scalars(
            select(CallEvent.payload).where(
                CallEvent.call_id == call_id,
                CallEvent.kind.in_(("user_turn", "agent_turn")),
            )
        )
    )


@pytest.mark.parametrize("days", [None, 14, "7", True])
def test_no_choice_or_an_unknown_value_snapshots_nothing(days) -> None:
    workspace = OrganizationCallSettings(
        organization_id=uuid.uuid4(), transcript_retention_days=days
    )
    assert transcript_call_metadata(workspace) == {}
    assert transcript_call_metadata(None) == {}


@pytest.mark.parametrize("days", [0, 7, 30, 365])
def test_a_choice_is_snapshotted(days) -> None:
    workspace = OrganizationCallSettings(
        organization_id=uuid.uuid4(),
        transcript_enabled=days != 0,
        transcript_retention_days=days or None,
    )
    meta = transcript_call_metadata(workspace)
    assert meta == {TRANSCRIPT_RETENTION_META: days}
    assert transcript_retention_days(Call(metadata_=meta)) == days
    assert transcript_retention_days(Call(metadata_={})) is None


async def test_a_call_with_no_choice_keeps_everything(async_session) -> None:
    """A workspace that never set the days: nothing is cleared, at any age."""
    call = await _seed_call(
        async_session, subscribe=False, ended_ago=timedelta(days=900)
    )
    call_id = call.id
    await _keep_for(async_session, call, None)
    assert await _sweep(async_session) == []
    assert len(await call_transcript(async_session, call_id)) == 2
    row = await async_session.get(Call, call_id)
    assert TRANSCRIPT_ERASED_META not in row.metadata_


async def test_zero_days_clears_the_call_once_it_ended(async_session) -> None:
    call = await _seed_call(async_session, subscribe=False)
    call_id = call.id
    await _keep_for(async_session, call, 0)
    assert await _sweep(async_session) == [call_id]
    assert await call_transcript(async_session, call_id) == []
    # The rows stay, so the call keeps its turn count; their words go.
    assert await _turn_payloads(async_session, call_id) == [{}, {}]
    row = await async_session.get(Call, call_id)
    assert row.status == "completed" and row.ended_at is not None
    assert row.answered_at is not None and row.from_e164 and row.to_e164
    assert row.metadata_["source"] == "api"
    assert row.metadata_[TRANSCRIPT_ERASED_META]
    # Cleared once: the next pass has nothing to do.
    assert await _sweep(async_session) == []


async def test_a_call_just_ended_waits_for_its_last_turns(async_session) -> None:
    call = await _seed_call(
        async_session, subscribe=False, ended_ago=timedelta(seconds=2)
    )
    await _keep_for(async_session, call, 0)
    assert await _sweep(async_session) == []


@pytest.mark.parametrize(
    ("days", "ended_ago", "cleared"),
    [
        (7, timedelta(days=6, hours=23), False),
        (7, timedelta(days=7, minutes=1), True),
        (30, timedelta(days=29), False),
        (30, timedelta(days=31), True),
        (365, timedelta(days=364), False),
        (365, timedelta(days=366), True),
    ],
)
async def test_days_count_from_the_end_of_the_call(
    async_session, days, ended_ago, cleared
) -> None:
    call = await _seed_call(async_session, subscribe=False, ended_ago=ended_ago)
    call_id = call.id
    await _keep_for(async_session, call, days)
    assert await _sweep(async_session) == ([call_id] if cleared else [])
    assert len(await call_transcript(async_session, call_id)) == (0 if cleared else 2)


async def test_a_later_workspace_change_does_not_reach_an_older_call(
    async_session,
) -> None:
    call = await _seed_call(async_session, subscribe=False)
    call_id = call.id
    await _keep_for(async_session, call, 30)
    async_session.add(
        OrganizationCallSettings(
            organization_id=call.organization_id, transcript_enabled=False
        )
    )
    await async_session.commit()
    assert await _sweep(async_session) == []
    assert len(await call_transcript(async_session, call_id)) == 2


async def test_the_summary_event_goes_out_before_the_call_is_cleared(
    async_session,
) -> None:
    call = await _seed_call(async_session)
    call_id, org = call.id, call.organization_id
    await _keep_for(async_session, call, 0)
    # A subscriber waits for call.summarized: nothing is cleared yet.
    assert await _sweep(async_session) == []

    turns = await call_transcript(async_session, call_id)
    assert await send_call_summarized(async_session, call_id, turns, SUMMARY)
    # Enqueued and still being tried: the payload must stay whole.
    assert await _sweep(async_session) == []
    [delivery] = await _deliveries(async_session, call_id)
    assert delivery.payload["data"]["summary"] == SUMMARY

    await async_session.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.id == delivery.id)
        .values(
            status="succeeded",
            response_status=200,
            # An endpoint that answers with what it got.
            response_body=f'{{"received": {{"summary": "{SUMMARY}"}}}}',
        )
    )
    await async_session.commit()
    assert await _sweep(async_session) == [call_id]
    [delivery] = await _deliveries(async_session, call_id)
    data = delivery.payload["data"]
    assert data["transcript"] == [] and data["summary"] is None
    assert delivery.response_body is None
    assert delivery.response_status == 200 and delivery.status == "succeeded"
    # The rest of what was sent stays readable in the delivery log.
    assert data["id"] == str(call_id)
    assert delivery.payload["organization_id"] == str(org)
    assert await call_transcript(async_session, call_id) == []


async def test_a_delivery_of_a_subscription_that_is_off_does_not_hold_the_call(
    async_session,
) -> None:
    call = await _seed_call(async_session)
    call_id = call.id
    await _keep_for(async_session, call, 0)
    turns = await call_transcript(async_session, call_id)
    assert await send_call_summarized(async_session, call_id, turns, SUMMARY)
    sub = await _subscription(async_session, call.organization_id)
    sub.status = "disabled"
    await async_session.commit()
    assert await _sweep(async_session) == [call_id]
    [delivery] = await _deliveries(async_session, call_id)
    assert delivery.payload["data"]["transcript"] == []


async def test_a_summary_nobody_wrote_in_a_day_no_longer_holds_the_call(
    async_session,
) -> None:
    """The summary worker drops a call a day after its end; so does this."""
    call = await _seed_call(async_session, ended_ago=timedelta(hours=25))
    call_id = call.id
    await _keep_for(async_session, call, 0)
    assert await _sweep(async_session) == [call_id]


async def test_the_summary_email_goes_out_before_its_text_is_cleared(
    async_session,
) -> None:
    call = await _seed_call(async_session, subscribe=False)
    call_id, org = call.id, call.organization_id
    await _keep_for(async_session, call, 0)
    await _email_summaries(async_session, call, saved_ago=timedelta(minutes=5))
    assert await _sweep(async_session) == []

    domain = EmailDomain(
        organization_id=org,
        kind="hail_mail",
        domain="acme@amber-heron-42.hail-mail.example",
        local_prefix_workspace="amber-heron-42",
        local_prefix_name="acme",
        verification_status="verified",
        provider="ses",
    )
    async_session.add(domain)
    await async_session.flush()
    summary = Email(
        organization_id=org,
        email_domain_id=domain.id,
        from_address="agent@example.com",
        to_addresses=["sam@example.com"],
        subject="Call from +1 415 555 0134",
        body_text=SUMMARY,
        status="sent",
        provider="ses",
        metadata_={"call_id": str(call_id), CALL_SUMMARY_META: "member:1"},
    )
    other = Email(
        organization_id=org,
        email_domain_id=domain.id,
        from_address="agent@example.com",
        to_addresses=["sam@example.com"],
        subject="Your invoice",
        body_text="Attached.",
        status="sent",
        provider="ses",
        metadata_={"call_id": str(call_id)},
    )
    async_session.add_all([summary, other])
    await async_session.commit()
    summary_id, other_id = summary.id, other.id
    await mark_summary_emailed(async_session, call_id)

    assert await _sweep(async_session) == [call_id]
    summary = await async_session.get(Email, summary_id)
    assert summary.subject == "" and summary.body_text == ""
    # An email that is not a call summary is not this setting's to clear.
    other = await async_session.get(Email, other_id)
    assert other.subject == "Your invoice" and other.body_text == "Attached."


async def test_a_signup_run_reads_its_call_before_the_call_is_cleared(
    async_session,
) -> None:
    call = await _seed_call(async_session, subscribe=False)
    call_id = call.id
    run = WelcomeCall(
        user_id=uuid.uuid4(),
        organization_id=call.organization_id,
        phone_e164="+14155550134",
        first_name="Sam",
        workspace_name="Northgate Dental",
        email="sam@example.com",
        due_at=datetime.now(timezone.utc),
        status="answered",
        last_call_id=call_id,
    )
    async_session.add(run)
    await async_session.flush()
    run_id = run.id
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            metadata_={
                WELCOME_CALL_META: str(run_id),
                TRANSCRIPT_RETENTION_META: 0,
            }
        )
    )
    await async_session.commit()
    assert await _sweep(async_session) == []
    assert await call_transcript(async_session, call_id)

    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == run_id)
        .values(summary_sent_at=func.now())
    )
    await async_session.commit()
    assert await _sweep(async_session) == [call_id]


async def test_a_signup_run_without_a_summary_holds_its_call_for_a_day(
    async_session,
) -> None:
    call = await _seed_call(
        async_session, subscribe=False, ended_ago=timedelta(hours=25)
    )
    call_id = call.id
    run = WelcomeCall(
        user_id=uuid.uuid4(),
        organization_id=call.organization_id,
        phone_e164="+14155550134",
        first_name="Sam",
        workspace_name="Northgate Dental",
        email="sam@example.com",
        due_at=datetime.now(timezone.utc),
        last_call_id=call_id,
    )
    async_session.add(run)
    await async_session.flush()
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            metadata_={
                WELCOME_CALL_META: str(run.id),
                TRANSCRIPT_RETENTION_META: 0,
            }
        )
    )
    await async_session.commit()
    assert await _sweep(async_session) == [call_id]


async def test_a_browser_talk_waits_for_the_run_that_goes_on_from_it(
    async_session,
) -> None:
    """The passed call of a signup run reads the conversation from the
    browser before it, again on each ring: the conversation is kept until
    the run's summary is sent. One with no such run is cleared."""
    talk = await _seed_call(async_session, subscribe=False)
    talk_id, org, agent_id = talk.id, talk.organization_id, talk.agent_id
    other = await _seed_call(async_session, subscribe=False)
    other_id = other.id
    for call in (talk, other):
        await _keep_for(async_session, call, 0)
    await async_session.execute(
        update(Call)
        .where(Call.id.in_([talk_id, other_id]))
        .values(
            transport="browser",
            provider="browser",
            to_number_id=None,
            from_e164=None,
            to_e164=None,
        )
    )
    run = WelcomeCall(
        user_id=uuid.uuid4(),
        organization_id=org,
        agent_id=agent_id,
        kind="sample",
        steps=["passed"],
        phone_e164="+14155550134",
        first_name="Sam",
        workspace_name="Northgate Dental",
        email="sam@example.com",
        due_at=datetime.now(timezone.utc),
    )
    async_session.add(run)
    await async_session.flush()
    run_id = run.id
    await async_session.commit()
    assert await _sweep(async_session) == [other_id]
    assert await call_transcript(async_session, talk_id)

    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == run_id)
        .values(summary_sent_at=func.now())
    )
    await async_session.commit()
    assert await _sweep(async_session) == [talk_id]


async def test_the_words_heard_at_pickup_are_cleared_with_the_turns(
    async_session,
) -> None:
    call = await _seed_call(async_session, subscribe=False)
    call_id = call.id
    await _keep_for(async_session, call, 0)
    async_session.add(
        CallEvent(
            call_id=call_id,
            kind="amd_result",
            payload={"category": "human", "transcript": "Hello?", "delay": 1.2},
        )
    )
    await async_session.commit()
    assert await _sweep(async_session) == [call_id]
    checked = await async_session.scalar(
        select(CallEvent.payload).where(
            CallEvent.call_id == call_id, CallEvent.kind == "amd_result"
        )
    )
    assert checked == {"category": "human", "delay": 1.2}


async def test_what_the_agent_passed_to_its_tools_is_cleared(async_session) -> None:
    call = await _seed_call(async_session, subscribe=False)
    call_id = call.id
    await _keep_for(async_session, call, 0)
    async_session.add(
        CallEvent(
            call_id=call_id,
            kind="tool_call",
            payload={
                "tools": ["send_sms"],
                "calls": [
                    {
                        "name": "send_sms",
                        "args": {"body": "Sam Lee, order 4471"},
                        "ok": True,
                        "started_at": 1.0,
                        "ended_at": 2.0,
                        "result": "Sent to Sam Lee",
                    }
                ],
            },
        )
    )
    await async_session.commit()
    assert await _sweep(async_session) == [call_id]
    kept = await async_session.scalar(
        select(CallEvent.payload).where(
            CallEvent.call_id == call_id, CallEvent.kind == "tool_call"
        )
    )
    assert kept == {
        "tools": ["send_sms"],
        "calls": [{"name": "send_sms", "ok": True, "started_at": 1.0, "ended_at": 2.0}],
    }


@pytest.mark.parametrize("stored", ["soon", "7", 14, 7.5, None, [7], {"days": 7}, True])
async def test_a_stored_value_that_is_no_choice_never_stops_the_other_calls(
    async_session, stored
) -> None:
    """One workspace's odd row is left alone; another workspace's call is
    still cleared in the same pass."""
    odd = await _seed_call(async_session, subscribe=False)
    odd_id = odd.id
    await async_session.execute(
        update(Call)
        .where(Call.id == odd_id)
        .values(metadata_={TRANSCRIPT_RETENTION_META: stored})
    )
    await async_session.commit()
    other = await _seed_call(async_session, subscribe=False)
    other_id = other.id
    assert other.organization_id != odd.organization_id
    await _keep_for(async_session, other, 0)

    assert await _sweep(async_session) == [other_id]
    assert await call_transcript(async_session, odd_id)


async def test_a_call_that_cannot_be_cleared_never_holds_back_the_others(
    async_session, monkeypatch
) -> None:
    """What one call's failure changed is undone alone. The other calls of
    the pass are cleared and committed, and the next pass tries that call
    again."""
    stuck = await _seed_call(
        async_session, subscribe=False, ended_ago=timedelta(hours=2)
    )
    stuck_id = stuck.id
    await _keep_for(async_session, stuck, 0)
    other = await _seed_call(async_session, subscribe=False)
    other_id = other.id
    await _keep_for(async_session, other, 0)

    erase = transcripts.erase_call_content

    async def refused(db, call):
        await erase(db, call)
        if call.id == stuck_id:
            # A statement the database refuses, after the call's rows changed.
            await db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(transcripts, "erase_call_content", refused)
    assert await _sweep(async_session) == [other_id]
    assert len(await call_transcript(async_session, stuck_id)) == 2
    assert await call_transcript(async_session, other_id) == []
    row = await async_session.get(Call, stuck_id)
    assert TRANSCRIPT_ERASED_META not in row.metadata_

    monkeypatch.undo()
    assert await _sweep(async_session) == [stuck_id]
    assert await call_transcript(async_session, stuck_id) == []


class _Explain(Executable, ClauseElement):
    """``EXPLAIN`` of a statement, with that statement's own parameters."""

    inherit_cache = False

    def __init__(self, statement) -> None:
        self.statement = statement


@compiles(_Explain)
def _compile_explain(element, compiler, **kw) -> str:
    return "EXPLAIN (COSTS OFF) " + compiler.process(element.statement, **kw)


@pytest.mark.parametrize("days", [0, 7, 30, 365])
async def test_each_choice_is_read_through_the_index_up_to_its_own_days(
    async_session, days
) -> None:
    """The pass reads one choice at a time, by the stored value and then the
    end time, so a call that is still kept is never read. For that the
    query must name the stored value the way the index does."""
    # The table is empty here: without this the planner reads it whole.
    await async_session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = list(await async_session.scalars(_Explain(transcripts._due_calls(days, 10))))
    await async_session.rollback()
    [at] = [i for i, line in enumerate(plan) if "calls_transcript_due_idx" in line]
    index_cond = plan[at + 1]
    assert "Index Cond" in index_cond
    assert f"'{days}'::jsonb" in index_cond and "ended_at <=" in index_cond


@pytest.mark.parametrize(
    ("status", "subscription_off"),
    [(200, False), (500, False), (200, True), (500, True)],
)
async def test_an_answer_that_arrives_after_the_call_was_cleared_is_not_stored(
    async_session, status, subscription_off
) -> None:
    """The send started while the payload was whole; the call is cleared
    before the endpoint's answer is written. The answer repeats the summary
    and must not be stored, whether the subscription is still on or not."""
    call = await _seed_call(async_session)
    call_id, org = call.id, call.organization_id
    await _keep_for(async_session, call, 0)
    turns = await call_transcript(async_session, call_id)
    assert await send_call_summarized(async_session, call_id, turns, SUMMARY)
    await async_session.commit()

    async def post(url, payload, headers, **kwargs):
        sent = payload.decode() if isinstance(payload, bytes) else str(payload)
        assert SUMMARY in sent
        if subscription_off:
            # Turned off mid-send: the pass no longer waits for the delivery.
            await async_session.execute(
                update(WebhookSubscription)
                .where(WebhookSubscription.organization_id == org)
                .values(status="disabled")
            )
            await async_session.commit()
            # Not _sweep: the worker still holds rows of this shared session.
            assert await sweep_expired_transcripts(async_session) == [call_id]
            await async_session.commit()
        else:
            await erase_call_content(
                async_session, await async_session.get(Call, call_id)
            )
            await async_session.commit()
        return status, f'{{"echo": "{SUMMARY}"}}'

    @asynccontextmanager
    async def factory():
        yield async_session

    worker = WebhookWorker(session_factory=factory, http_post=post, decrypt=lambda c: c)
    assert await worker.tick() == 1
    async_session.expire_all()
    [delivery] = await _deliveries(async_session, call_id)
    assert delivery.response_body is None
    assert delivery.response_status == status and delivery.attempt == 1
    # A failed send is not tried again: the next try would post nothing.
    assert delivery.status == ("succeeded" if status == 200 else "dead")
    assert (delivery.succeeded_at is not None) == (status == 200)
    assert delivery.payload["data"]["summary"] is None
    # One failed send of a cleared call does not count against the endpoint.
    subscription = await async_session.scalar(
        select(WebhookSubscription).where(WebhookSubscription.organization_id == org)
    )
    assert subscription.consecutive_failures == 0


async def test_the_answer_of_a_call_that_keeps_its_transcript_is_stored(
    async_session,
) -> None:
    call = await _seed_call(async_session)
    call_id = call.id
    turns = await call_transcript(async_session, call_id)
    assert await send_call_summarized(async_session, call_id, turns, SUMMARY)
    await async_session.commit()

    async def post(url, payload, headers, **kwargs):
        return 200, "ok"

    @asynccontextmanager
    async def factory():
        yield async_session

    worker = WebhookWorker(session_factory=factory, http_post=post, decrypt=lambda c: c)
    assert await worker.tick() == 1
    async_session.expire_all()
    [delivery] = await _deliveries(async_session, call_id)
    assert delivery.response_body == "ok"


async def test_a_cleared_call_is_never_picked_for_a_summary_again(
    async_session,
) -> None:
    """Its turn rows stay, empty: the summary worker must not read them as
    a call that still waits."""
    call = await _seed_call(async_session, subscribe=False)
    call_id = call.id
    await _keep_for(async_session, call, 0)
    assert await _sweep(async_session) == [call_id]
    call = await async_session.get(Call, call_id)
    await _email_summaries(async_session, call, saved_ago=timedelta(minutes=5))
    assert await claim_call_to_analyze(async_session) is None


async def test_a_summary_written_after_the_clear_is_not_stored(
    async_session,
) -> None:
    """A worker can read the transcript, lose its claim and find the call
    cleared when it comes to send: no event is stored for it then."""
    call = await _seed_call(async_session, ended_ago=timedelta(hours=25))
    call_id = call.id
    turns = await call_transcript(async_session, call_id)
    await _keep_for(async_session, call, 0)
    assert await _sweep(async_session) == [call_id]
    assert not await send_call_summarized(async_session, call_id, turns, SUMMARY)
    assert await _deliveries(async_session, call_id) == []


async def _never_post(url, payload, headers, **kwargs):
    raise AssertionError("nothing may be posted for a cleared call")


def _worker(async_session, post) -> WebhookWorker:
    @asynccontextmanager
    async def factory():
        yield async_session

    return WebhookWorker(session_factory=factory, http_post=post, decrypt=lambda c: c)


async def _cleared_with_a_waiting_delivery(
    async_session,
) -> tuple[uuid.UUID, uuid.UUID]:
    """A call with 0 days whose summary delivery still waits when its
    subscription is turned off; the call is then cleared."""
    call = await _seed_call(async_session)
    call_id, org = call.id, call.organization_id
    await _keep_for(async_session, call, 0)
    turns = await call_transcript(async_session, call_id)
    assert await send_call_summarized(async_session, call_id, turns, SUMMARY)
    await async_session.execute(
        update(WebhookSubscription)
        .where(WebhookSubscription.organization_id == org)
        .values(status="disabled")
    )
    await async_session.commit()
    assert await _sweep(async_session) == [call_id]
    return call_id, org


async def test_a_subscription_turned_back_on_posts_nothing_for_a_cleared_call(
    async_session,
) -> None:
    call_id, org = await _cleared_with_a_waiting_delivery(async_session)
    [delivery] = await _deliveries(async_session, call_id)
    # The delivery ended with the clear; its envelope stays in the log.
    assert delivery.status == "dead" and delivery.attempt == 0
    assert delivery.payload["data"]["summary"] is None

    await async_session.execute(
        update(WebhookSubscription)
        .where(WebhookSubscription.organization_id == org)
        .values(status="active")
    )
    await async_session.commit()
    assert await _worker(async_session, _never_post).tick() == 0
    async_session.expire_all()
    [delivery] = await _deliveries(async_session, call_id)
    assert delivery.status == "dead" and delivery.attempt == 0


async def test_a_cleared_delivery_asked_for_again_is_never_posted(
    async_session,
) -> None:
    """Redeliver sets any delivery back to waiting. One of a cleared call is
    not posted with nothing in it: it ends again."""
    call_id, org = await _cleared_with_a_waiting_delivery(async_session)
    await async_session.execute(
        update(WebhookSubscription)
        .where(WebhookSubscription.organization_id == org)
        .values(status="active")
    )
    await async_session.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.event_id == call_id)
        .values(status="pending", attempt=0, next_attempt_at=func.now())
    )
    await async_session.commit()
    await _worker(async_session, _never_post).tick()
    async_session.expire_all()
    [delivery] = await _deliveries(async_session, call_id)
    assert delivery.status == "dead" and delivery.attempt == 0
    assert delivery.response_status is None


@pytest.mark.parametrize(
    ("kind", "payload", "stored"),
    [
        ("user_turn", {"role": "user", "text": "My name is Sam Lee"}, {}),
        ("agent_turn", {"role": "assistant", "text": "Hello Sam"}, {}),
        (
            "tool_call",
            {
                "tools": ["send_sms"],
                "calls": [
                    {"name": "send_sms", "args": {"body": "Sam Lee"}, "ok": True}
                ],
            },
            {"tools": ["send_sms"], "calls": [{"name": "send_sms", "ok": True}]},
        ),
        (
            "amd_result",
            {"category": "human", "transcript": "Hello?"},
            {"category": "human"},
        ),
        ("state_change", {"from": "in_progress", "to": "completed"}, None),
    ],
)
async def test_an_event_written_after_the_clear_is_stored_without_content(
    async_session, kind, payload, stored
) -> None:
    call = await _seed_call(async_session, subscribe=False)
    call_id = call.id
    # Before the clear the payload is stored whole.
    assert (
        await event_payload_to_store(async_session, call_id, kind, payload) == payload
    )
    await async_session.rollback()
    await _keep_for(async_session, await async_session.get(Call, call_id), 0)
    assert await _sweep(async_session) == [call_id]
    got = await event_payload_to_store(async_session, call_id, kind, payload)
    await async_session.rollback()
    assert got == (payload if stored is None else stored)


async def test_a_call_whose_summary_steps_are_done_does_not_wait_for_its_claim(
    async_session,
) -> None:
    """The worker's claim row stays after the summary went out. It holds the
    call only while a step is still to do, never for the rest of its lease."""
    call = await _seed_call(async_session)
    call_id = call.id
    await _keep_for(async_session, call, 0)
    claimed = await claim_call_to_analyze(async_session)
    assert claimed is not None and claimed.id == call_id
    # The worker reads the transcript now: nothing is cleared.
    assert await _sweep(async_session) == []

    turns = await call_transcript(async_session, call_id)
    assert await send_call_summarized(async_session, call_id, turns, SUMMARY)
    await async_session.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.event_id == call_id)
        .values(status="succeeded", response_status=200)
    )
    await async_session.commit()
    assert await _sweep(async_session) == [call_id]


async def test_a_claim_holds_the_call_while_its_email_is_still_to_send(
    async_session,
) -> None:
    call = await _seed_call(async_session, subscribe=False)
    call_id = call.id
    await _keep_for(async_session, call, 0)
    await _email_summaries(async_session, call, saved_ago=timedelta(minutes=5))
    claimed = await claim_call_to_analyze(async_session)
    assert claimed is not None and claimed.id == call_id
    turns = await call_transcript(async_session, call_id)
    await send_call_summarized(async_session, call_id, turns, SUMMARY)
    # Marked summarized, the email not sent yet.
    assert await _sweep(async_session) == []
    await mark_summary_emailed(async_session, call_id)
    assert await _sweep(async_session) == [call_id]


async def test_a_call_held_since_the_pass_read_it_is_not_cleared(
    async_session, monkeypatch
) -> None:
    """The pass reads its calls in one statement and takes each lock after.
    A delivery asked for again in between is committed before the lock: the
    call is checked once more under the lock and left alone."""
    call = await _seed_call(async_session)
    call_id = call.id
    await _keep_for(async_session, call, 0)
    turns = await call_transcript(async_session, call_id)
    assert await send_call_summarized(async_session, call_id, turns, SUMMARY)
    await async_session.commit()

    def read_before_the_hold(choice: int, limit: int):
        # What the pass's statement saw: the call, and no delivery waiting.
        return (
            select(Call)
            .where(Call.id == call_id, literal(choice) == 0)
            .with_for_update(of=Call, skip_locked=True, key_share=True)
        )

    monkeypatch.setattr(transcripts, "_due_calls", read_before_the_hold)
    assert await _sweep(async_session) == []
    [delivery] = await _deliveries(async_session, call_id)
    assert delivery.status == "pending"
    assert delivery.payload["data"]["summary"] == SUMMARY
    assert len(await call_transcript(async_session, call_id)) == 2


@pytest.mark.parametrize(
    ("enabled", "days", "snapshot"),
    [
        # Kept with no period, the default: the call carries nothing.
        (True, None, {}),
        (True, 7, {"transcript_retention_days": 7}),
        (True, 30, {"transcript_retention_days": 30}),
        (True, 365, {"transcript_retention_days": 365}),
        # Off: cleared at the call's end, whatever period is saved.
        (False, None, {"transcript_retention_days": 0}),
        (False, 30, {"transcript_retention_days": 0}),
        # A row not read back from the database yet: on, the default.
        (None, 30, {"transcript_retention_days": 30}),
        (None, None, {}),
        # Never a period the settings do not offer.
        (True, 0, {}),
        (True, 14, {}),
        (True, True, {}),
    ],
)
def test_the_snapshot_follows_the_switch_then_the_days(enabled, days, snapshot) -> None:
    workspace = OrganizationCallSettings(
        organization_id=uuid.uuid4(),
        transcript_enabled=enabled,
        transcript_retention_days=days,
    )
    assert transcript_call_metadata(workspace) == snapshot
    assert transcript_call_metadata(None) == {}


async def test_a_new_workspace_row_keeps_transcripts(async_session) -> None:
    """The column default: a row saved without the two settings keeps
    transcripts while the account is open."""
    org = uuid.uuid4()
    async_session.add(OrganizationCallSettings(organization_id=org))
    await async_session.commit()
    row = await async_session.get(OrganizationCallSettings, org)
    await async_session.refresh(row)
    assert row.transcript_enabled is True
    assert row.transcript_retention_days is None
    assert transcript_call_metadata(row) == {}


async def test_the_saved_period_counts_again_once_turned_back_on(
    async_session,
) -> None:
    org = uuid.uuid4()
    row = OrganizationCallSettings(
        organization_id=org, transcript_enabled=False, transcript_retention_days=30
    )
    async_session.add(row)
    await async_session.commit()
    await async_session.refresh(row)
    assert transcript_call_metadata(row) == {"transcript_retention_days": 0}
    row.transcript_enabled = True
    await async_session.commit()
    await async_session.refresh(row)
    assert transcript_call_metadata(row) == {"transcript_retention_days": 30}


async def test_a_call_cleared_while_it_runs_is_finished_by_the_sweep(
    async_session,
) -> None:
    """A per-person erase can meet a call that has not ended. What it holds
    is cleared and it is not marked, so the turns written after are stored;
    it carries 0 days, so the sweep clears those once the call ended."""
    call = await _seed_call(async_session, subscribe=False)
    call_id = call.id
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(status="in_progress", end_reason=None, ended_at=None)
    )
    await async_session.commit()

    await erase_call_content(async_session, call)
    await async_session.commit()
    assert await _turn_payloads(async_session, call_id) == [{}, {}]
    row = await async_session.get(Call, call_id, populate_existing=True)
    assert TRANSCRIPT_ERASED_META not in row.metadata_
    assert transcript_retention_days(row) == 0
    # Nothing is cleared again while the call runs.
    assert await _sweep(async_session) == []

    said = {"role": "user", "text": "My name is Sam Lee"}
    stored = await event_payload_to_store(async_session, call_id, "user_turn", said)
    assert stored == said
    async_session.add(CallEvent(call_id=call_id, kind="user_turn", payload=stored))
    await async_session.execute(
        update(Call)
        .where(Call.id == call_id)
        .values(
            status="completed",
            end_reason="normal_hangup",
            ended_at=func.now() - timedelta(minutes=2),
        )
    )
    await async_session.commit()
    assert len(await call_transcript(async_session, call_id)) == 1

    assert await _sweep(async_session) == [call_id]
    assert await call_transcript(async_session, call_id) == []
    assert await _turn_payloads(async_session, call_id) == [{}, {}, {}]
    row = await async_session.get(Call, call_id, populate_existing=True)
    assert row.metadata_[TRANSCRIPT_ERASED_META]
    # An event that arrives now is stored without its content.
    late = await event_payload_to_store(async_session, call_id, "user_turn", said)
    await async_session.rollback()
    assert late == {}
