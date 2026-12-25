"""Call analysis worker: summary, fallback to null, and no model when unneeded."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.core import call_analysis
from hailhq.core.db import session_scope
from hailhq.core.models import (
    Agent,
    Call,
    CallEvent,
    OrganizationMember,
    PhoneCheck,
    PhoneNumber,
    SmsTrialPhone,
    Suppression,
    User,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.core.prompts import (
    CALL_SUMMARY_INSTRUCTIONS,
    DO_NOT_CALL_CHECK_INSTRUCTIONS,
)
from hailhq.core.welcome_calls import WELCOME_CALL_META
from hailhq.voicebot import callsummary
from hailhq.voicebot.pipeline import ProviderKeyError
from sqlalchemy import select, update

from ._fakes import ScriptedLLM

ORG_NUMBER = "+14155550100"
PERSON = "+33612345678"


async def _seed(
    session, *, subscribe=True, turns=None, direction="inbound", status="completed"
) -> uuid.UUID:
    org = uuid.uuid4()
    agent = Agent(organization_id=org, name="Front desk", system_prompt="Help.")
    session.add(agent)
    await session.flush()
    number = PhoneNumber(
        organization_id=org,
        e164=ORG_NUMBER,
        country_code="US",
        number_type="local",
        provisioning_state="active",
        provider_resource_id="PN",
    )
    session.add(number)
    await session.flush()
    ended_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    ends = (
        {"to_number_id": number.id, "from_e164": PERSON, "to_e164": ORG_NUMBER}
        if direction == "inbound"
        else {"from_number_id": number.id, "from_e164": ORG_NUMBER, "to_e164": PERSON}
    )
    call = Call(
        organization_id=org,
        agent_id=agent.id,
        **ends,
        direction=direction,
        status=status,
        end_reason="normal_hangup",
        provider="twilio",
        voice_config={},
        answered_at=ended_at - timedelta(seconds=30),
        ended_at=ended_at,
    )
    session.add(call)
    await session.flush()
    for i, (kind, text) in enumerate(
        turns
        if turns is not None
        else [("agent_turn", "Hi, this is Acme."), ("user_turn", "Move my booking.")]
    ):
        session.add(
            CallEvent(
                call_id=call.id,
                kind=kind,
                payload={"text": text},
                occurred_at=ended_at - timedelta(seconds=20 - i),
            )
        )
    if subscribe:
        session.add(
            WebhookSubscription(
                organization_id=org,
                target_url="https://example.com/hook",
                event_types=["call.summarized"],
                secret_encrypted="x",
                created_at=ended_at - timedelta(hours=1),
                updated_at=ended_at - timedelta(hours=1),
            )
        )
    await session.commit()
    return call.id


async def _delivery(session, call_id) -> WebhookDelivery | None:
    return (
        await session.execute(
            select(WebhookDelivery).where(
                WebhookDelivery.event_type == "call.summarized",
                WebhookDelivery.event_id == call_id,
            )
        )
    ).scalar_one_or_none()


def _SAVE(call_id) -> tuple[str, dict]:
    return (callsummary.OPT_OUT_PATH, {"call_id": str(call_id), "after_call": True})


@pytest.fixture(autouse=True)
def _reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hail's text reader is set up, whatever the test environment says."""
    monkeypatch.setattr(callsummary, "text_reader_configured", lambda: True)


@pytest.fixture(autouse=True)
def _clear_failures():
    callsummary._failures.clear()
    yield
    callsummary._failures.clear()


@pytest.fixture()
def llm(monkeypatch: pytest.MonkeyPatch) -> dict:
    state: dict = {"built": 0, "llm": ScriptedLLM([("text", "  Booking moved.  ")])}

    async def fake_resolve(_org, *, skip_llm=False):
        return {}

    def fake_build(llm_cfg, org=None):
        state["built"] += 1
        if isinstance(state["llm"], Exception):
            raise state["llm"]
        return state["llm"]

    monkeypatch.setattr(callsummary, "resolve_org_configs", fake_resolve)
    monkeypatch.setattr(callsummary, "build_llm", fake_build)
    return state


async def test_sends_summary_and_transcript(async_session, llm) -> None:
    call_id = await _seed(async_session)
    assert await callsummary.analyze_once()
    delivery = await _delivery(async_session, call_id)
    assert delivery is not None
    data = delivery.payload["data"]
    assert data["summary"] == "Booking moved."
    assert [t["role"] for t in data["transcript"]] == ["assistant", "user"]
    assert data["duration_seconds"] == 30
    # The model sees the prompt and the transcript, and gets no tools.
    [seen] = llm["llm"].calls
    texts = [item.text_content for item in seen["items"]]
    assert texts == [
        CALL_SUMMARY_INSTRUCTIONS,
        "Agent: Hi, this is Acme.\nPerson: Move my booking.",
    ]
    assert seen["tools"] == []
    assert llm["llm"].aclosed
    # Nothing left to do.
    assert not await callsummary.analyze_once()


@pytest.mark.parametrize(
    "failure", [RuntimeError("model down"), ProviderKeyError("no key")]
)
async def test_failed_summary_still_sends(async_session, llm, caplog, failure) -> None:
    llm["llm"] = failure
    call_id = await _seed(async_session)
    with caplog.at_level(logging.WARNING, logger="hailhq.voicebot.callsummary"):
        assert await callsummary.analyze_once()
    delivery = await _delivery(async_session, call_id)
    assert delivery is not None
    assert delivery.payload["data"]["summary"] is None
    assert "call summary failed" in caplog.text


async def test_empty_reply_is_null_summary(async_session, llm) -> None:
    llm["llm"] = ScriptedLLM([("text", "   ")])
    call_id = await _seed(async_session)
    assert await callsummary.analyze_once()
    assert (await _delivery(async_session, call_id)).payload["data"]["summary"] is None


async def test_no_subscription_never_calls_the_model(async_session, llm) -> None:
    await _seed(async_session, subscribe=False)
    assert not await callsummary.analyze_once()
    assert llm["built"] == 0


async def test_blank_transcript_is_marked_without_a_model_call(
    async_session, llm
) -> None:
    call_id = await _seed(async_session, turns=[("user_turn", "  ")])
    assert await callsummary.analyze_once()
    assert llm["built"] == 0
    assert await _delivery(async_session, call_id) is None
    assert not await callsummary.analyze_once()


async def test_two_workers_run_the_model_once(async_session, llm, monkeypatch) -> None:
    call_id = await _seed(async_session)
    real = callsummary.summarize

    async def slow_summarize(*args):
        # Both workers poll while the first one waits on the model.
        await asyncio.sleep(0.3)
        return await real(*args)

    monkeypatch.setattr(callsummary, "summarize", slow_summarize)
    results = await asyncio.gather(
        callsummary.analyze_once(), callsummary.analyze_once()
    )
    assert sorted(results) == [False, True]
    assert llm["built"] == 1
    assert (await _delivery(async_session, call_id)) is not None


async def test_a_failed_try_keeps_its_claim(async_session, llm, monkeypatch) -> None:
    await _seed(async_session)
    real_send = callsummary.send_call_summarized

    async def broken_send(db, cid, turns, summary, do_not_call=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(callsummary, "send_call_summarized", broken_send)
    with pytest.raises(RuntimeError):
        await callsummary.analyze_once()
    monkeypatch.setattr(callsummary, "send_call_summarized", real_send)
    # Drop the kept summary, as another replica has none: a re-pick would
    # run the model again. The DB claim keeps the call for the lease.
    callsummary._failures.clear()
    assert not await callsummary.analyze_once()
    assert llm["built"] == 1


async def test_failed_send_is_retried_then_given_up(
    async_session, llm, monkeypatch
) -> None:
    call_id = await _seed(async_session)
    # A failed try keeps its claim until the lease ends; end it at once.
    monkeypatch.setattr(call_analysis, "CLAIM_LEASE", timedelta(0))

    sent_turns: list = []

    async def broken_send(db, cid, turns, summary, do_not_call=None):
        sent_turns.append(turns)
        raise RuntimeError("db down")

    monkeypatch.setattr(callsummary, "send_call_summarized", broken_send)
    for _ in range(callsummary.MAX_SEND_ATTEMPTS):
        with pytest.raises(RuntimeError):
            await callsummary.analyze_once()
        # A turn row written late does not change what a retry sends: the
        # summary was written from the first transcript.
        async_session.add(
            CallEvent(call_id=call_id, kind="user_turn", payload={"text": "Late."})
        )
        await async_session.commit()
    assert all(t == sent_turns[0] for t in sent_turns)
    assert len(sent_turns[0]) == 2
    assert callsummary._failures[call_id].count == callsummary.MAX_SEND_ATTEMPTS
    # The model ran once: retries reuse its summary.
    assert llm["built"] == 1
    # Given up in this process: the call is no longer picked.
    assert not await callsummary.analyze_once()


async def test_failure_before_the_send_counts_too(
    async_session, llm, monkeypatch
) -> None:
    call_id = await _seed(async_session)
    # A failed try keeps its claim until the lease ends; end it at once.
    monkeypatch.setattr(call_analysis, "CLAIM_LEASE", timedelta(0))

    async def broken_transcript(db, cid):
        raise RuntimeError("bad row")

    monkeypatch.setattr(callsummary, "call_transcript", broken_transcript)
    for _ in range(callsummary.MAX_SEND_ATTEMPTS):
        with pytest.raises(RuntimeError):
            await callsummary.analyze_once()
    assert call_id in callsummary._given_up()
    assert not await callsummary.analyze_once()


def test_long_transcript_keeps_start_and_end() -> None:
    turns = [{"role": "user", "text": "x" * 1000} for _ in range(200)]
    turns[0]["text"] = "START"
    turns[-1]["text"] = "END"
    text = call_analysis.transcript_text(turns)
    assert len(text) <= call_analysis.MAX_PROMPT_CHARS + 10
    assert text.startswith("Person: START") and text.endswith("Person: END")


async def test_welcome_call_is_summarized_on_hails_models(
    async_session, llm, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hail's welcome call never reaches the workspace's own model."""
    call_id = await _seed(async_session)
    call = await async_session.get(Call, call_id)
    call.metadata_ = {**(call.metadata_ or {}), WELCOME_CALL_META: str(uuid.uuid4())}
    await async_session.commit()
    seen: list = []

    async def fake_resolve(org, *, skip_llm=False):
        seen.append(org)
        return {}

    monkeypatch.setattr(callsummary, "resolve_org_configs", fake_resolve)
    assert await callsummary.analyze_once()
    assert seen == [None]


class _Api:
    """The API client the poller hands the worker: records posts."""

    def __init__(
        self,
        fail: bool = False,
        results: dict | None = None,
        ok: bool = True,
        fail_saves: bool = False,
    ) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.fail = fail
        self.results = results or {}
        self.ok = ok
        self.fail_saves = fail_saves  # opt-out posts only

    async def post(self, path: str, payload: dict) -> dict:
        self.posts.append((path, payload))
        if self.fail or (self.fail_saves and path == callsummary.OPT_OUT_PATH):
            raise RuntimeError("api down")
        if path == callsummary.OPT_OUT_PATH and not self.ok:
            return {"ok": False, "reason": "own_team"}
        return {"ok": True, "results": self.results}


async def _emails_summaries(session, call_id) -> None:
    call = await session.get(Call, call_id)
    agent = await session.get(Agent, call.agent_id)
    agent.call_summary_to = [f"member:{uuid.uuid4()}"]
    agent.call_summary_since = call.ended_at - timedelta(minutes=5)
    await session.commit()


async def test_agent_summary_is_emailed_through_the_api(async_session, llm) -> None:
    call_id = await _seed(async_session, subscribe=False)
    await _emails_summaries(async_session, call_id)
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert api.posts == [
        (
            callsummary.SUMMARY_EMAIL_PATH,
            {"call_id": str(call_id), "summary": "Booking moved."},
        )
    ]
    # No webhook listens, so no event; the marker stops a second pick.
    assert await _delivery(async_session, call_id) is None
    assert not await callsummary.analyze_once(api)


async def test_no_email_without_recipients(async_session, llm) -> None:
    call_id = await _seed(async_session)
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert api.posts == []
    assert await _delivery(async_session, call_id) is not None


async def test_failed_email_post_is_retried_without_the_model(
    async_session, llm
) -> None:
    call_id = await _seed(async_session, subscribe=False)
    await _emails_summaries(async_session, call_id)
    with pytest.raises(RuntimeError):
        await callsummary.analyze_once(_Api(fail=True))
    # The email step is not done: tried again once its claim runs out.
    await _age_claims(async_session, call_id)
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert [p[1]["summary"] for p in api.posts] == ["Booking moved."]
    assert llm["built"] == 1


@pytest.mark.parametrize("outcome", ["failed", "pending"])
async def test_an_email_not_sent_yet_is_tried_again(
    async_session, llm, outcome
) -> None:
    call_id = await _seed(async_session, subscribe=False)
    await _emails_summaries(async_session, call_id)
    with pytest.raises(RuntimeError):
        await callsummary.analyze_once(_Api(results={"member:x": outcome}))
    await _age_claims(async_session, call_id)
    api = _Api(results={"member:x": "sent"})
    assert await callsummary.analyze_once(api)
    assert len(api.posts) == 1


async def _age_claims(session, call_id) -> None:
    """Make the call's claim older than the lease, as after a dead worker."""
    await session.execute(
        update(CallEvent)
        .where(
            CallEvent.call_id == call_id,
            CallEvent.kind == call_analysis.CLAIM_KIND,
        )
        .values(
            occurred_at=CallEvent.occurred_at
            - call_analysis.CLAIM_LEASE
            - timedelta(seconds=1)
        )
    )
    await session.commit()


async def test_a_failing_email_never_delays_the_webhook_and_is_given_up(
    async_session, llm
) -> None:
    call_id = await _seed(async_session)  # a webhook listens too
    await _emails_summaries(async_session, call_id)
    api = _Api(fail=True)
    for _ in range(callsummary.MAX_SEND_ATTEMPTS - 1):
        with pytest.raises(RuntimeError):
            await callsummary.analyze_once(api)
        assert await _delivery(async_session, call_id) is not None
        await _age_claims(async_session, call_id)
    assert await callsummary.analyze_once(api)
    assert len(api.posts) == callsummary.MAX_SEND_ATTEMPTS
    assert await _delivery(async_session, call_id) is not None  # still one
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)


async def test_webhook_failures_leave_the_email_its_tries(
    async_session, llm, monkeypatch
) -> None:
    call_id = await _seed(async_session)
    await _emails_summaries(async_session, call_id)
    real_send = callsummary.send_call_summarized

    async def broken_send(db, cid, turns, summary, do_not_call=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(callsummary, "send_call_summarized", broken_send)
    for _ in range(callsummary.MAX_SEND_ATTEMPTS - 1):
        with pytest.raises(RuntimeError):
            await callsummary.analyze_once(_Api())
        await _age_claims(async_session, call_id)
    monkeypatch.setattr(callsummary, "send_call_summarized", real_send)
    with pytest.raises(RuntimeError):
        await callsummary.analyze_once(_Api(fail=True))
    await _age_claims(async_session, call_id)
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert len(api.posts) == 1


async def test_a_call_without_words_is_not_picked_again_for_its_email(
    async_session, llm
) -> None:
    call_id = await _seed(async_session, turns=[("user_turn", "  ")])
    await _emails_summaries(async_session, call_id)
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert api.posts == []
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)


async def _marker(session, call_id) -> dict:
    return (
        await session.execute(
            select(CallEvent.payload).where(
                CallEvent.call_id == call_id,
                CallEvent.kind == call_analysis.SUMMARIZED_KIND,
            )
        )
    ).scalar_one()


async def test_a_summarized_outbound_call_carries_hails_answer(
    async_session, llm, check
) -> None:
    """The person said it and hung up before the agent used the tool. Hail's
    own check answers before the webhook; the summary is the workspace
    model's plain text, as before."""
    call_id = await _seed(async_session, direction="outbound")
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert api.posts == [_SAVE(call_id)]
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert data["summary"] == "Booking moved."
    assert data["do_not_call_requested"] is True
    # The workspace's model gets the same prompt and transcript as on any
    # call, never the do-not-call question; its text is the summary as is.
    [seen] = llm["llm"].calls
    assert [item.text_content for item in seen["items"]] == [
        CALL_SUMMARY_INSTRUCTIONS,
        "Agent: Hi, this is Acme.\nPerson: Move my booking.",
    ]
    assert "called again" not in CALL_SUMMARY_INSTRUCTIONS
    [asked] = check["prompts"]
    assert asked["system"] == DO_NOT_CALL_CHECK_INSTRUCTIONS
    assert (await _marker(async_session, call_id))["do_not_call_requested"] is True
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)


async def test_a_failing_check_still_sends_the_webhook_with_null(
    async_session, llm, check
) -> None:
    """The check fails open before the webhook; the call is checked again
    on its own afterwards."""
    check["fail"] = "error"
    call_id = await _seed(async_session, direction="outbound")
    api = _Api()
    assert await callsummary.analyze_once(api)
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert data["summary"] == "Booking moved."
    assert data["do_not_call_requested"] is None
    assert api.posts == []
    # The background check runs once the summary's claim lease ends.
    check["fail"] = None
    await _age_claims(async_session, call_id)
    assert await callsummary.analyze_once(api)
    assert api.posts == [_SAVE(call_id)]
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True
    assert llm["built"] == 1  # the summary is not written again


async def test_an_inbound_call_gets_no_check_and_a_null_field(
    async_session, llm, check
) -> None:
    call_id = await _seed(async_session)
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert check["prompts"] == []
    assert api.posts == []
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert data["do_not_call_requested"] is None


async def test_no_request_saves_nothing(async_session, llm, check) -> None:
    check["answer"] = {"do_not_call_requested": False}
    call_id = await _seed(async_session, direction="outbound")
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert api.posts == []
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert (data["summary"], data["do_not_call_requested"]) == ("Booking moved.", False)
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)
    assert len(check["prompts"]) == 1


async def test_the_welcome_call_is_never_checked(async_session, llm, check) -> None:
    call_id = await _seed(async_session, direction="outbound")
    call = await async_session.get(Call, call_id)
    call.metadata_ = {**(call.metadata_ or {}), WELCOME_CALL_META: str(uuid.uuid4())}
    await async_session.commit()
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert api.posts == []
    assert check["prompts"] == []


@pytest.fixture()
def check(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Hail's background model for the do-not-call check."""
    state: dict = {"answer": {"do_not_call_requested": True}, "prompts": []}

    async def fake_read_text(**kwargs):
        state["prompts"].append(kwargs)
        if state.get("fail"):
            kwargs["failures"].append(state["fail"])
            return None
        return state["answer"]

    monkeypatch.setattr(callsummary, "read_text", fake_read_text)
    return state


async def test_hangup_before_the_tool_with_no_summary_saves_the_opt_out(
    async_session, llm, check
) -> None:
    """No webhook listener, no summary email: the outbound call is still
    checked, on Hail's model, and the row is saved."""
    turns = [("agent_turn", "Hi, this is Acme."), ("user_turn", "Never call me.")]
    call_id = await _seed(
        async_session, subscribe=False, direction="outbound", turns=turns
    )
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert api.posts == [_SAVE(call_id)]
    # The transcript only, with the strict rule and a schema.
    [seen] = check["prompts"]
    assert seen["prompt"] == "Agent: Hi, this is Acme.\nPerson: Never call me."
    assert seen["system"] == DO_NOT_CALL_CHECK_INSTRUCTIONS
    assert "not interested" in seen["system"]
    assert seen["schema"]["required"] == ["do_not_call_requested"]
    # Never the workspace's own model, and no summary or webhook.
    assert llm["built"] == 0
    assert await _delivery(async_session, call_id) is None
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True
    # Checked once.
    assert not await callsummary.analyze_once(api)


async def test_a_voicemail_call_runs_no_check(async_session, llm, check) -> None:
    await _seed(
        async_session,
        subscribe=False,
        direction="outbound",
        status="no_answer",
        turns=[("user_turn", "Leave a message after the tone.")],
    )
    assert not await callsummary.analyze_once(_Api())
    assert check["prompts"] == []


async def test_a_call_the_person_never_spoke_on_runs_no_check(
    async_session, llm, check
) -> None:
    await _seed(
        async_session,
        subscribe=False,
        direction="outbound",
        turns=[("agent_turn", "Hi, this is Acme.")],
    )
    assert not await callsummary.analyze_once(_Api())
    assert check["prompts"] == []


async def test_a_number_the_tool_already_saved_runs_no_check(
    async_session, llm, check
) -> None:
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    call = await async_session.get(Call, call_id)
    async_session.add(
        Suppression(
            organization_id=call.organization_id,
            recipient=PERSON,
            channel="voice",
            reason="test",
            source="call_request",
        )
    )
    await async_session.commit()
    assert not await callsummary.analyze_once(_Api())
    assert check["prompts"] == []


async def test_inbound_calls_with_no_summary_run_no_check(
    async_session, llm, check
) -> None:
    await _seed(async_session, subscribe=False)
    assert not await callsummary.analyze_once(_Api())
    assert check["prompts"] == []


@pytest.mark.parametrize("answer", [None, {"do_not_call_requested": False}])
async def test_a_failed_or_negative_check_saves_nothing_once(
    async_session, llm, check, answer
) -> None:
    check["answer"] = answer
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert api.posts == []
    expected = None if answer is None else False
    assert await call_analysis.do_not_call_requested(async_session, call_id) is expected
    assert not await callsummary.analyze_once(api)


async def test_a_failing_save_from_the_check_is_retried_before_the_marker(
    async_session, llm, check
) -> None:
    """A yes is never lost to one failed save: the marker waits for the save
    or its last try, and the model is not asked again."""
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    api = _Api(fail=True)
    for _ in range(callsummary.MAX_SEND_ATTEMPTS - 1):
        with pytest.raises(RuntimeError):
            await callsummary.analyze_once(api)
        assert await call_analysis.do_not_call_requested(async_session, call_id) is None
        await _age_claims(async_session, call_id)
    api.fail = False
    assert await callsummary.analyze_once(api)
    assert len(api.posts) == callsummary.MAX_SEND_ATTEMPTS
    assert len(check["prompts"]) == 1
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)


async def test_a_failing_model_is_tried_again_then_marked_unknown(
    async_session, llm, check
) -> None:
    check["fail"] = "error"
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    api = _Api()
    for _ in range(callsummary.MAX_SEND_ATTEMPTS - 1):
        with pytest.raises(RuntimeError):
            await callsummary.analyze_once(api)
        await _age_claims(async_session, call_id)
    assert await callsummary.analyze_once(api)
    assert len(check["prompts"]) == callsummary.MAX_SEND_ATTEMPTS
    assert api.posts == []
    assert await call_analysis.do_not_call_requested(async_session, call_id) is None
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)


async def test_a_model_that_recovers_saves_the_opt_out(
    async_session, llm, check
) -> None:
    check["fail"] = "error"
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    api = _Api()
    with pytest.raises(RuntimeError):
        await callsummary.analyze_once(api)
    await _age_claims(async_session, call_id)
    check["fail"] = None
    assert await callsummary.analyze_once(api)
    assert api.posts == [_SAVE(call_id)]


async def test_an_answer_that_is_not_usable_is_not_retried(
    async_session, llm, check
) -> None:
    check["fail"] = "json"
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    assert await callsummary.analyze_once(_Api())
    assert len(check["prompts"]) == 1
    assert await call_analysis.do_not_call_requested(async_session, call_id) is None


async def test_a_member_phone_gets_no_model_call(async_session, llm, check) -> None:
    """The route saves nothing for the workspace's own phones, so Hail runs
    no model for them."""
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    call = await async_session.get(Call, call_id)
    now = datetime.now(timezone.utc)
    user = User(
        id=uuid.uuid4(),
        name="Sam Lee",
        email=f"{uuid.uuid4().hex}@example.com",
        phone_number=PERSON,
        created_at=now,
    )
    async_session.add(user)
    async_session.add(
        OrganizationMember(
            id=uuid.uuid4(),
            user_id=user.id,
            organization_id=call.organization_id,
            role="member",
            created_at=now,
        )
    )
    await async_session.commit()
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert check["prompts"] == []
    assert api.posts == []
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)


@pytest.mark.parametrize("method", ["sms", "existing", "trial"])
async def test_a_confirmed_phone_is_not_picked(
    async_session, llm, check, method
) -> None:
    """A phone the workspace confirmed, proved with a code, or verified as
    its trial texting phone is skipped by the claim itself."""
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    call = await async_session.get(Call, call_id)
    now = datetime.now(timezone.utc)
    if method == "trial":
        row = SmsTrialPhone(
            organization_id=call.organization_id,
            phone_e164=PERSON,
            status="verified",
            verified_at=now,
            consent_version="test",
            consent_at=now,
        )
    else:
        row = PhoneCheck(
            organization_id=call.organization_id,
            phone_e164=PERSON,
            method=method,
            created_at=now - timedelta(minutes=1),
            verified_at=now,
        )
    async_session.add(row)
    await async_session.commit()
    assert not await callsummary.analyze_once(_Api())
    assert check["prompts"] == []


async def test_a_second_check_marker_is_not_written(async_session, llm) -> None:
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    await call_analysis.mark_opt_out_checked(async_session, call_id, True)
    await call_analysis.mark_opt_out_checked(async_session, call_id, False)
    markers = (
        (
            await async_session.execute(
                select(CallEvent.payload).where(
                    CallEvent.call_id == call_id,
                    CallEvent.kind == call_analysis.OPT_OUT_CHECKED_KIND,
                )
            )
        )
        .scalars()
        .all()
    )
    assert markers == [{"do_not_call_requested": True}]


async def test_the_call_row_lock_stops_a_second_marker(async_session, llm) -> None:
    """Two workers race: the second waits on the call row lock, then finds
    the first worker's marker and writes none."""
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    async with session_scope() as first:
        await first.execute(
            select(Call.id).where(Call.id == call_id).with_for_update(key_share=True)
        )
        first.add(
            CallEvent(
                call_id=call_id,
                kind=call_analysis.OPT_OUT_CHECKED_KIND,
                payload={"do_not_call_requested": True},
            )
        )
        await first.flush()

        async def second() -> None:
            async with session_scope() as db:
                await call_analysis.mark_opt_out_checked(db, call_id, False)

        task = asyncio.create_task(second())
        await asyncio.sleep(0.3)
        assert not task.done()  # held by the first worker's lock
        await first.commit()
    await asyncio.wait_for(task, 5)
    markers = (
        (
            await async_session.execute(
                select(CallEvent.payload).where(
                    CallEvent.call_id == call_id,
                    CallEvent.kind == call_analysis.OPT_OUT_CHECKED_KIND,
                )
            )
        )
        .scalars()
        .all()
    )
    assert markers == [{"do_not_call_requested": True}]


async def test_a_db_error_before_the_model_is_not_a_model_try(
    async_session, llm, check, monkeypatch
) -> None:
    call_id = await _seed(async_session, subscribe=False, direction="outbound")

    async def broken(*args):
        raise RuntimeError("db down")

    monkeypatch.setattr(callsummary, "own_team_phone", broken)
    with pytest.raises(RuntimeError):
        await callsummary.analyze_once(_Api())
    failure = callsummary._failures[call_id]
    assert (failure.count, failure.check_tries) == (1, 0)
    assert check["prompts"] == []


async def test_a_left_over_summary_try_still_gets_hails_check(
    async_session, llm, check
) -> None:
    """A summary try failed before Hail's check, and another replica then
    finished the summary steps: the check path still asks Hail's model."""
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    callsummary._failures[call_id] = callsummary._Failure(
        1,
        time.monotonic(),
        summary="Booked.",
        summarized=True,
    )
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert len(check["prompts"]) == 1
    assert api.posts == [_SAVE(call_id)]
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True


async def test_a_failed_open_check_is_asked_again_after_a_later_failure(
    async_session, llm, check, monkeypatch
) -> None:
    """The inline check fails open, then the webhook step fails, and another
    replica sends the webhook: the next pick asks Hail's model again
    instead of marking the call unknown."""
    call_id = await _seed(async_session, direction="outbound")
    check["fail"] = "error"
    real_send = callsummary.send_call_summarized

    async def broken_send(db, cid, turns, summary, do_not_call=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(callsummary, "send_call_summarized", broken_send)
    with pytest.raises(RuntimeError):
        await callsummary.analyze_once(_Api())
    assert callsummary._failures[call_id].checked is False
    # Another replica sends the webhook with a null field.
    async with session_scope() as db:
        await real_send(db, call_id, [], "Booked.", None)
    monkeypatch.setattr(callsummary, "send_call_summarized", real_send)
    check["fail"] = None
    await _age_claims(async_session, call_id)
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert len(check["prompts"]) == 2
    assert api.posts == [_SAVE(call_id)]
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True


async def _saved(session, call_id, *, before_call: bool) -> None:
    """A voice row from call_request: written by this call's tool while it
    ran, or on an earlier day."""
    call = await session.get(Call, call_id)
    call.requested_at = call.ended_at - timedelta(minutes=2)
    created = (
        call.requested_at - timedelta(days=1)
        if before_call
        else call.ended_at - timedelta(seconds=10)
    )
    session.add(
        Suppression(
            organization_id=call.organization_id,
            recipient=PERSON,
            channel="voice",
            reason="test",
            source="call_request",
            created_at=created,
        )
    )
    await session.commit()


async def test_a_number_the_tool_saved_on_the_call_reports_true(
    async_session, llm, check
) -> None:
    call_id = await _seed(async_session, direction="outbound")
    await _saved(async_session, call_id, before_call=False)
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert check["prompts"] == []
    assert api.posts == []
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert (data["summary"], data["do_not_call_requested"]) == ("Booking moved.", True)
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True


async def test_a_tool_save_with_no_summary_reports_true(
    async_session, llm, check
) -> None:
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    await _saved(async_session, call_id, before_call=False)
    assert not await callsummary.analyze_once(_Api())
    assert check["prompts"] == []
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True


async def test_a_number_saved_before_the_call_reports_null(
    async_session, llm, check
) -> None:
    call_id = await _seed(async_session, direction="outbound")
    await _saved(async_session, call_id, before_call=True)
    assert await callsummary.analyze_once(_Api())
    assert check["prompts"] == []
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert data["do_not_call_requested"] is None
    assert await call_analysis.do_not_call_requested(async_session, call_id) is None


async def _checked_marker(session, call_id) -> dict | None:
    return (
        await session.execute(
            select(CallEvent.payload).where(
                CallEvent.call_id == call_id,
                CallEvent.kind == call_analysis.OPT_OUT_CHECKED_KIND,
            )
        )
    ).scalar_one_or_none()


async def test_a_failing_save_never_holds_the_webhook_and_is_retried_alone(
    async_session, llm, check
) -> None:
    """One save try before the webhook; when it fails the webhook goes out
    at once with null, and the save is tried again on its own with the kept
    answer."""
    call_id = await _seed(async_session, direction="outbound")
    api = _Api(fail=True)
    assert await callsummary.analyze_once(api)
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert (data["summary"], data["do_not_call_requested"]) == ("Booking moved.", None)
    assert await call_analysis.opt_out_check_wanted(async_session, call_id)
    api.fail = False
    await _age_claims(async_session, call_id)
    assert await callsummary.analyze_once(api)
    assert api.posts == [_SAVE(call_id)] * 2
    assert len(check["prompts"]) == 1  # the answer was kept
    assert llm["built"] == 1
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)


async def test_a_save_that_keeps_failing_is_given_up_with_no_marker(
    async_session, llm, check
) -> None:
    """The field never says true without a row, and a given-up save is not
    marked done: the call stays due for another worker or a restart."""
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    api = _Api(fail=True)
    for _ in range(callsummary.MAX_SEND_ATTEMPTS - 1):
        with pytest.raises(RuntimeError):
            await callsummary.analyze_once(api)
        await _age_claims(async_session, call_id)
    assert await callsummary.analyze_once(api)
    assert len(api.posts) == callsummary.MAX_SEND_ATTEMPTS
    assert await _checked_marker(async_session, call_id) is None
    assert await call_analysis.do_not_call_requested(async_session, call_id) is None
    assert await call_analysis.opt_out_check_wanted(async_session, call_id)
    # This process gave it up.
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)
    assert len(api.posts) == callsummary.MAX_SEND_ATTEMPTS


async def test_no_api_client_is_not_a_save(async_session, llm, check) -> None:
    call_id = await _seed(async_session, direction="outbound")
    assert await callsummary.analyze_once(None)
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert data["do_not_call_requested"] is None
    assert await call_analysis.opt_out_check_wanted(async_session, call_id)


async def test_a_refused_save_is_never_true(async_session, llm, check) -> None:
    call_id = await _seed(async_session, direction="outbound")
    api = _Api(ok=False)
    assert await callsummary.analyze_once(api)
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert data["do_not_call_requested"] is None
    # Finished: marked, so not checked again.
    assert (await _checked_marker(async_session, call_id)) == {
        "do_not_call_requested": None
    }
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)
    assert len(check["prompts"]) == 1


@pytest.mark.parametrize("why", ["stopped", "json"])
async def test_no_usable_answer_beside_a_summary_is_not_asked_again(
    async_session, llm, check, why
) -> None:
    check["fail"] = why
    call_id = await _seed(async_session, direction="outbound")
    assert await callsummary.analyze_once(_Api())
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert data["do_not_call_requested"] is None
    assert (await _checked_marker(async_session, call_id)) is not None
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(_Api())
    assert len(check["prompts"]) == 1


async def test_without_a_text_reader_a_call_with_no_summary_is_not_claimed(
    async_session, llm, check, monkeypatch
) -> None:
    monkeypatch.setattr(callsummary, "text_reader_configured", lambda: False)
    alone = await _seed(async_session, subscribe=False, direction="outbound")
    assert not await callsummary.analyze_once(_Api())
    assert check["prompts"] == []
    assert await _checked_marker(async_session, alone) is None


async def test_without_a_text_reader_a_summarized_call_is_claimed_once(
    async_session, llm, check, monkeypatch
) -> None:
    monkeypatch.setattr(callsummary, "text_reader_configured", lambda: False)
    summarized = await _seed(async_session, direction="outbound")
    assert await callsummary.analyze_once(_Api())
    data = (await _delivery(async_session, summarized)).payload["data"]
    assert data["do_not_call_requested"] is None
    await _age_claims(async_session, summarized)
    assert not await callsummary.analyze_once(_Api())
    assert check["prompts"] == []
    assert await _checked_marker(async_session, summarized) is None


async def test_the_check_runs_beside_the_summary(
    async_session, llm, check, monkeypatch
) -> None:
    """The summary waits for the check to start: run one after the other,
    this would never finish."""
    started = asyncio.Event()
    real_read = callsummary.read_text

    async def reading(**kwargs):
        started.set()
        return await real_read(**kwargs)

    async def summary_after_check(org, cid, turns):
        await started.wait()
        return "Booked."

    monkeypatch.setattr(callsummary, "read_text", reading)
    monkeypatch.setattr(callsummary, "summarize", summary_after_check)
    call_id = await _seed(async_session, direction="outbound")
    assert await asyncio.wait_for(callsummary.analyze_once(_Api()), 5)
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert (data["summary"], data["do_not_call_requested"]) == ("Booked.", True)


async def test_a_save_after_the_call_never_credits_a_later_call(
    async_session, llm, check
) -> None:
    """Hail's check saved call A's number (call_review): call B to the same
    number, in the same minutes, is not reported true from it."""
    call_id = await _seed(async_session, direction="outbound")
    call = await async_session.get(Call, call_id)
    call.requested_at = call.ended_at - timedelta(minutes=2)
    async_session.add(
        Suppression(
            organization_id=call.organization_id,
            recipient=PERSON,
            channel="voice",
            reason="test",
            source="call_review",
            created_at=call.ended_at - timedelta(seconds=10),
        )
    )
    await async_session.commit()
    assert not await call_analysis.saved_on_call(async_session, call_id)
    assert await callsummary.analyze_once(_Api())
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert data["do_not_call_requested"] is None


class _LostReplyApi(_Api):
    """The API saves the row, then the reply is lost (a timeout)."""

    async def post(self, path: str, payload: dict) -> dict:
        if path != callsummary.OPT_OUT_PATH:
            return await super().post(path, payload)
        self.posts.append((path, payload))
        async with session_scope() as db:
            call = await db.get(Call, uuid.UUID(payload["call_id"]))
            db.add(
                Suppression(
                    organization_id=call.organization_id,
                    recipient=call.to_e164,
                    channel="voice",
                    reason="test",
                    source="call_review",
                )
            )
            await db.commit()
        raise TimeoutError("reply lost")


@pytest.mark.parametrize("subscribe", [True, False])
async def test_a_save_whose_reply_was_lost_counts_once_the_row_exists(
    async_session, llm, check, subscribe
) -> None:
    call_id = await _seed(async_session, subscribe=subscribe, direction="outbound")
    api = _LostReplyApi()
    assert await callsummary.analyze_once(api)
    assert api.posts == [_SAVE(call_id)]
    if subscribe:
        data = (await _delivery(async_session, call_id)).payload["data"]
        assert data["do_not_call_requested"] is True
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)


async def test_a_given_up_save_never_stops_the_summary_email(
    async_session, llm, check
) -> None:
    call_id = await _seed(async_session, subscribe=False, direction="outbound")
    await _emails_summaries(async_session, call_id)
    callsummary._failures[call_id] = callsummary._Failure(
        0,
        time.monotonic(),
        summary="Booked.",
        summarized=True,
        checked=True,
        answer=True,
        opt_out_tries=callsummary.MAX_SEND_ATTEMPTS,
    )
    api = _Api(fail_saves=True)
    assert await callsummary.analyze_once(api)
    assert [path for path, _ in api.posts] == [callsummary.SUMMARY_EMAIL_PATH]
    # The save stays given up here, and the call is not picked for it again.
    await _age_claims(async_session, call_id)
    assert not await callsummary.analyze_once(api)
    assert await call_analysis.opt_out_check_wanted(async_session, call_id)


async def test_a_kept_yes_alone_never_makes_the_field_true(
    async_session, llm, check
) -> None:
    """A retry keeps the earlier answer, but another worker finished the
    check with no row: the field is null, not true."""
    call_id = await _seed(async_session, direction="outbound")
    async with session_scope() as db:
        await call_analysis.mark_opt_out_checked(db, call_id, None)
    callsummary._failures[call_id] = callsummary._Failure(
        1, time.monotonic(), checked=True, answer=True
    )
    api = _Api()
    assert await callsummary.analyze_once(api)
    assert api.posts == []
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert data["do_not_call_requested"] is None


@pytest.mark.parametrize("first", ["check", "summary"])
async def test_a_failing_save_with_an_email_waiting_in_either_order(
    async_session, llm, check, monkeypatch, first
) -> None:
    """The check and the summary finish in either order; the save fails:
    the webhook (null) and the email go out, and the save succeeds later on
    its own."""
    turn = asyncio.Event()
    real_read = callsummary.read_text

    async def reading(**kwargs):
        if first == "summary":
            await turn.wait()
        answer = await real_read(**kwargs)
        turn.set()
        return answer

    async def summarizing(org, cid, turns):
        if first == "check":
            await turn.wait()
        turn.set()
        return "Booked."

    monkeypatch.setattr(callsummary, "read_text", reading)
    monkeypatch.setattr(callsummary, "summarize", summarizing)
    call_id = await _seed(async_session, direction="outbound")
    await _emails_summaries(async_session, call_id)
    api = _Api(fail_saves=True)
    assert await asyncio.wait_for(callsummary.analyze_once(api), 5)
    data = (await _delivery(async_session, call_id)).payload["data"]
    assert (data["summary"], data["do_not_call_requested"]) == ("Booked.", None)
    assert [path for path, _ in api.posts] == [
        callsummary.OPT_OUT_PATH,
        callsummary.SUMMARY_EMAIL_PATH,
    ]
    api.fail_saves = False
    await _age_claims(async_session, call_id)
    assert await callsummary.analyze_once(api)
    assert len(check["prompts"]) == 1
    assert await call_analysis.do_not_call_requested(async_session, call_id) is True
