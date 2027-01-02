"""The free sample of a new user's own setup, before they pay: a ``sample``
run of the welcome call job (POST /internal/welcome-calls with ``sample``,
and the worker in hailhq.api.welcome_calls)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from hailhq.api import welcome_calls as worker
from hailhq.api.routes.internal import welcome_calls as welcome_route
from hailhq.core import free_tests, prompts, sms_trial
from hailhq.core import welcome_calls as rules
from hailhq.core.agent_tools import transfer_call
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.compliance_gate import GateResult
from hailhq.core.free_codes import FreeCodesBusy
from hailhq.core.models import (
    AccountCredit,
    Agent,
    AgentHandoverContact,
    Call,
    CallBalanceHold,
    CallEvent,
    Contact,
    Sms,
    UsageEvent,
    WelcomeCall,
)
from hailhq.core.sms_trial import SenderName
from sqlalchemy import select, update

from .test_welcome_calls import (  # noqa: F401
    PHONE,
    SPARE_POOL_E164,
    _body,
    _end_call,
    _make_due,
    _pool,
    _post,
    _prove,
    _reload,
    _settle,
    _signed,
    internal_secret_set,
)


async def _agent(session, org_id: uuid.UUID, **values) -> Agent:
    agent = Agent(
        organization_id=org_id,
        name=values.pop("name", "Northgate front desk"),
        system_prompt=values.pop(
            "system_prompt",
            "You answer calls for Northgate Dental, a family dental clinic. "
            "Book cleanings and check-ups, and answer questions about hours.",
        ),
        first_message=values.pop(
            "first_message", "Thanks for calling Northgate Dental, how can I help?"
        ),
        voice_config=values.pop("voice_config", {"language": "en"}),
        **values,
    )
    session.add(agent)
    await session.commit()
    return agent


def _sample(agent_id=None, **overrides) -> dict:
    return {
        "agent_id": str(agent_id) if agent_id else None,
        "answer": "ai",
        "handover": False,
        "texts": False,
        "email": False,
        **overrides,
    }


async def _read(client, row_id, org_id):
    raw = json.dumps({"id": str(row_id), "organization_id": str(org_id)}).encode()
    return await client.post(
        "/internal/welcome-calls/read", content=raw, headers=_signed(raw)
    )


# --------------------------------------------------------------------------- #
# POST /internal/welcome-calls with ``sample``
# --------------------------------------------------------------------------- #


async def test_sample_request_makes_a_sample_run(client, async_session) -> None:
    body = _body()
    org = uuid.UUID(body["organization_id"])
    agent = await _agent(async_session, org)
    body["sample"] = _sample(
        agent.id,
        handover=True,
        texts=True,
        text_consent=True,
        text_consent_version="trial-2026-12-04",
        email=True,
        email_verified=True,
    )
    resp = await _post(client, body)
    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert out["kind"] == "sample"
    assert out["steps"] == ["agent", "passed"] and out["step"] == 0
    assert out["text_status"] == "scheduled" and out["email_status"] == "scheduled"
    assert out["call_status"] is None and out["restarts"] == 0
    assert out["status"] == "scheduled"
    row = await async_session.get(WelcomeCall, uuid.UUID(out["id"]))
    assert row.agent_id == agent.id and row.kind == "sample"
    # Due within seconds: the person waits on the sample screen.
    delay = (row.due_at - row.created_at).total_seconds()
    assert 0 <= delay <= 10


@pytest.mark.parametrize(
    ("answer", "handover", "steps"),
    [
        ("ai", False, ["agent"]),
        ("ai", True, ["agent", "passed"]),
        ("phone_first", False, ["caller", "agent"]),
        ("phone", False, ["caller"]),
        (None, False, []),
    ],
)
async def test_sample_steps_per_setup(
    client, async_session, answer, handover, steps
) -> None:
    body = _body()
    agent = await _agent(async_session, uuid.UUID(body["organization_id"]))
    body["sample"] = _sample(agent.id, answer=answer, handover=handover, email=True)
    resp = await _post(client, body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["steps"] == steps


@pytest.mark.parametrize(
    ("phone", "consent", "text_status"),
    [
        # The shared code number texts these phones: only with the
        # person's consent to test texts, ticked on the test run page.
        ("+14155550166", False, None),
        ("+14155550166", True, "scheduled"),
        ("+14165550142", False, None),
        ("+17872345678", False, None),
        # Elsewhere the text goes as before.
        ("+447911123456", False, "scheduled"),
    ],
    ids=["us_no_consent", "us_consent", "ca_no_consent", "pr_no_consent", "gb"],
)
async def test_a_test_text_to_the_shared_numbers_phones_needs_consent(
    client, async_session, phone, consent, text_status
) -> None:
    body = _body(phone_e164=phone)
    agent = await _agent(async_session, uuid.UUID(body["organization_id"]))
    body["sample"] = _sample(
        agent.id,
        texts=True,
        text_consent=consent,
        text_consent_version="trial-2026-12-04" if consent else None,
        email=True,
        email_verified=True,
    )
    resp = await _post(client, body)
    assert resp.status_code == 201, resp.text
    out = resp.json()
    # With no consent the calls and the email still go.
    assert out["text_status"] == text_status
    assert out["steps"] == ["agent"] and out["email_status"] == "scheduled"


async def test_a_number_with_no_ai_needs_no_agent(client) -> None:
    body = _body(sample=_sample(None, answer="phone"))
    resp = await _post(client, body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["steps"] == ["caller"]
    assert resp.json()["text_status"] is None and resp.json()["email_status"] is None


@pytest.mark.parametrize(
    "sample",
    [
        # Their agent answers, but no agent is named.
        {"answer": "ai"},
        {"answer": "phone_first"},
        # The agent writes the text and the email.
        {"answer": None, "texts": True},
        {"answer": None, "email": True},
        # Handover only where the AI answers.
        {"answer": "phone", "handover": True},
        # Nothing to send.
        {"answer": None},
    ],
)
async def test_sample_refuses_a_shape_it_cannot_send(client, sample) -> None:
    resp = await _post(client, _body(sample=_sample(None, **sample)))
    assert resp.status_code == 422, resp.text


async def test_sample_needs_an_agent_of_the_workspace(client, async_session) -> None:
    other = await _agent(async_session, uuid.uuid4())
    resp = await _post(client, _body(sample=_sample(other.id)))
    assert resp.status_code == 422, resp.text
    missing = await _post(client, _body(sample=_sample(uuid.uuid4())))
    assert missing.status_code == 422, missing.text


async def test_one_sample_per_user_phone_and_workspace(client, async_session) -> None:
    body = _body()
    org = uuid.UUID(body["organization_id"])
    agent = await _agent(async_session, org)
    body["sample"] = _sample(agent.id)
    first = await _post(client, body)
    assert first.status_code == 201, first.text
    # The same user again, even with another shape: the first run, unchanged.
    again = await _post(client, {**body, "sample": _sample(agent.id, email=True)})
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["email_status"] is None
    # Another user, same phone.
    other = await _post(client, _body(sample=_sample(None, answer="phone")))
    assert other.status_code == 409
    assert other.headers["Hail-Error-Code"] == welcome_route.RUN_USED
    # Another user of the same workspace, another phone.
    teammate = _body(
        organization_id=str(org),
        phone_e164="+14155550177",
        sample=_sample(agent.id),
    )
    resp = await _post(client, teammate)
    assert resp.status_code == 409
    assert resp.headers["Hail-Error-Code"] == welcome_route.RUN_USED
    rows = (await async_session.execute(select(WelcomeCall))).scalars().all()
    assert len(rows) == 1


@pytest.mark.parametrize("kind", ["welcome", "sample"])
async def test_a_run_of_another_workspace_is_never_answered(
    client, async_session, kind
) -> None:
    """The same person asks from another workspace: 409, never the other
    workspace's run."""
    body = _body()
    agent = await _agent(async_session, uuid.UUID(body["organization_id"]))
    if kind == "sample":
        body["sample"] = _sample(agent.id)
    first = await _post(client, body)
    assert first.status_code == 201, first.text
    other_org = uuid.uuid4()
    again = {**body, "organization_id": str(other_org)}
    if kind == "sample":
        other_agent = await _agent(async_session, other_org)
        again["sample"] = _sample(other_agent.id)
    resp = await _post(client, again)
    assert resp.status_code == 409, resp.text
    assert resp.headers["Hail-Error-Code"] == welcome_route.RUN_IN_OTHER_WORKSPACE
    assert first.json()["id"] not in resp.text


@pytest.mark.parametrize(
    ("version", "status"),
    [("trial-2026-12-04", 201), (None, 422), ("", 422), ("   ", 422)],
    ids=["version", "missing", "empty", "blank"],
)
async def test_a_text_consent_keeps_its_version_and_time(
    client, async_session, version, status
) -> None:
    body = _body()
    agent = await _agent(async_session, uuid.UUID(body["organization_id"]))
    body["sample"] = _sample(
        agent.id, texts=True, text_consent=True, text_consent_version=version
    )
    resp = await _post(client, body)
    assert resp.status_code == status, resp.text
    if status != 201:
        return
    row = await async_session.get(WelcomeCall, uuid.UUID(resp.json()["id"]))
    assert row.text_consent_version == version
    assert row.text_consent_at is not None
    assert abs((row.text_consent_at - row.created_at).total_seconds()) < 5


async def test_no_text_consent_records_none(client, async_session) -> None:
    body = _body()
    agent = await _agent(async_session, uuid.UUID(body["organization_id"]))
    body["sample"] = _sample(agent.id, texts=True)
    resp = await _post(client, body)
    assert resp.status_code == 201, resp.text
    row = await async_session.get(WelcomeCall, uuid.UUID(resp.json()["id"]))
    assert row.text_consent_version is None and row.text_consent_at is None


async def test_a_welcome_call_and_a_sample_share_a_phone(client, async_session) -> None:
    """A person who had today's welcome call still gets their sample."""
    body = _body()
    agent = await _agent(async_session, uuid.UUID(body["organization_id"]))
    welcome = await _post(client, body)
    assert welcome.status_code == 201 and welcome.json()["kind"] == "welcome"
    sample = await _post(client, {**body, "sample": _sample(agent.id)})
    assert sample.status_code == 201, sample.text
    assert sample.json()["id"] != welcome.json()["id"]
    # And the old body still returns the welcome call.
    again = await _post(client, body)
    assert again.status_code == 200 and again.json()["id"] == welcome.json()["id"]


async def test_the_hourly_cap_counts_samples_too(client, monkeypatch) -> None:
    monkeypatch.setattr(welcome_route, "HOURLY_CAP", 1)
    assert (await _post(client, _body())).status_code == 201
    resp = await _post(
        client, _body(phone_e164="+14155550178", sample=_sample(None, answer="phone"))
    )
    assert resp.status_code == 429, resp.text


async def test_read_sample_run(client, async_session) -> None:
    body = _body(sample=_sample(None, answer="phone"))
    created = (await _post(client, body)).json()
    resp = await _read(client, created["id"], body["organization_id"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == created["id"] and resp.json()["steps"] == ["caller"]
    assert resp.json()["phone_proved"] is False
    await _prove(async_session, uuid.UUID(body["organization_id"]))
    again = await _read(client, created["id"], body["organization_id"])
    assert again.json()["phone_proved"] is True
    # Another workspace's id reads as missing.
    assert (await _read(client, created["id"], uuid.uuid4())).status_code == 404
    # The row and the workspace are in the signed body: a signature made for
    # one read does not read another row.
    raw = json.dumps(
        {"id": created["id"], "organization_id": body["organization_id"]}
    ).encode()
    other = json.dumps(
        {"id": str(uuid.uuid4()), "organization_id": body["organization_id"]}
    ).encode()
    forged = await client.post(
        "/internal/welcome-calls/read", content=other, headers=_signed(raw)
    )
    assert forged.status_code == 401


async def test_a_phone_or_person_that_opted_out_gets_no_sample(
    client, async_session
) -> None:
    """Someone who asked Hail not to call them again, on a welcome call or a
    sample, gets no sample: not for that phone, not for that person."""
    body = _body()
    welcome = (await _post(client, body)).json()
    row = await async_session.get(WelcomeCall, uuid.UUID(welcome["id"]))
    row.opted_out_at = datetime.now(timezone.utc)
    await async_session.commit()
    same_phone = await _post(client, _body(sample=_sample(None, answer="phone")))
    assert same_phone.status_code == 409
    assert same_phone.headers["Hail-Error-Code"] == welcome_route.RUN_OPTED_OUT
    same_person = {
        **body,
        "phone_e164": "+14155550166",
        "sample": _sample(None, answer="phone"),
    }
    resp = await _post(client, same_person)
    assert resp.status_code == 409
    assert resp.headers["Hail-Error-Code"] == welcome_route.RUN_OPTED_OUT
    # Two codes: the website shows a different line for each.
    assert welcome_route.RUN_OPTED_OUT != welcome_route.RUN_USED


async def test_old_body_answer_has_the_new_fields(client) -> None:
    out = (await _post(client, _body())).json()
    assert out["kind"] == "welcome" and out["steps"] == []
    assert out["text_status"] is None and out["email_status"] is None


def test_sample_body_rejects_unknown_fields() -> None:
    raw = json.dumps(_body(sample={**_sample(None, answer="phone"), "x": 1}))
    with pytest.raises(ValueError):
        welcome_route.WelcomeCallIn.model_validate_json(raw)


# --------------------------------------------------------------------------- #
# The call steps
# --------------------------------------------------------------------------- #


async def _sample_row(
    session,
    *,
    agent: Agent | None,
    steps: list[str],
    org_id: uuid.UUID | None = None,
    phone: str = PHONE,
    proved: bool = True,
    **values,
) -> WelcomeCall:
    org = org_id or (agent.organization_id if agent else uuid.uuid4())
    row = WelcomeCall(
        user_id=uuid.uuid4(),
        organization_id=org,
        phone_e164=phone,
        first_name="Sam",
        workspace_name="Northgate Dental",
        email="sam@example.com",
        due_at=datetime.now(timezone.utc) - timedelta(seconds=5),
        kind="sample",
        agent_id=agent.id if agent else None,
        steps=steps,
        **values,
    )
    session.add(row)
    await session.commit()
    if proved:
        await _prove(
            session,
            org,
            phone,
            verified_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
    return row


def _dispatched(livekit_mock) -> dict:
    return livekit_mock.dispatch_agent.await_args.kwargs["metadata"]


async def _handover_to_own_phone(session, agent: Agent) -> None:
    contact = Contact(
        organization_id=agent.organization_id, name="Sam Lee", phone_e164=PHONE
    )
    session.add(contact)
    await session.flush()
    session.add(
        AgentHandoverContact(
            agent_id=agent.id, contact_id=contact.id, note="Owner", position=0
        )
    )
    await session.commit()


async def test_their_agent_calls_them(async_session, livekit_mock) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(
        async_session,
        uuid.uuid4(),
        voice_config={"language": "de"},
        ai_disclosure_line="Hallo, hier ist der KI-Assistent der Praxis.",
        follow_caller_language=True,
    )
    row = await _sample_row(async_session, agent=agent, steps=["agent"])

    assert await worker.dial_next(livekit_mock)

    row = await _reload(async_session, row)
    assert row.status == "calling" and row.step == 0 and row.attempts == 1
    call = await async_session.get(Call, row.last_call_id)
    assert call.metadata_[rules.WELCOME_CALL_META] == str(row.id)
    assert call.metadata_[rules.SAMPLE_STEP_META] == "agent"
    assert call.metadata_[CALL_META_BILLED] is False
    # No agent on the row: the workspace's billed call summary never runs.
    assert call.agent_id is None and call.initial_prompt is None
    meta = _dispatched(livekit_mock)
    assert meta[rules.SAMPLE_STEP_META] == "agent"
    assert meta["first_message"] == agent.first_message
    assert meta["voice_config"]["language"] == "de"
    assert agent.system_prompt in meta["system_prompt"]
    assert rules.SAMPLE_AGENT_HEADING in meta["system_prompt"]
    # Answered like a call to the business, not like a call it places.
    assert rules.prompt_direction(meta) == "inbound"
    assert meta["direction"] == "outbound"
    assert meta["ai_disclosure"] is True
    assert meta["ai_disclosure_line"] == agent.ai_disclosure_line
    assert meta["org_name"] == "Northgate Dental"
    # The sample follows the caller's language as the agent's real calls do.
    assert meta["follow_caller_language"] is True
    # No workspace tools: they act on real systems or bill the workspace.
    assert meta["agent_id"] is None and meta["tools"] == []
    assert meta["handover_targets"] == []
    usage = (await async_session.execute(select(UsageEvent))).scalars().all()
    holds = (await async_session.execute(select(CallBalanceHold))).scalars().all()
    assert usage == [] and holds == []


async def test_with_handover_their_agent_can_pass_the_call(
    async_session, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    await _handover_to_own_phone(async_session, agent)
    await _sample_row(async_session, agent=agent, steps=["agent", "passed"])

    assert await worker.dial_next(livekit_mock)

    meta = _dispatched(livekit_mock)
    assert meta["tools"] == ["transfer_call"]
    (target,) = meta["handover_targets"]
    assert target["label"] == "Sam Lee" and target["on_call"] is True


async def _answer_and_settle(session, session_factory, row: WelcomeCall) -> None:
    row = await _reload(session, row)
    await _end_call(
        session,
        row.last_call_id,
        "completed",
        "normal_hangup",
        answered=True,
        ended_ago=timedelta(minutes=1),
    )
    await _settle(session_factory)


def _passed_on(session, call_id) -> None:
    """The agent call: the person asked to move a cleaning, and the agent
    passed them on."""
    session.add(
        CallEvent(
            call_id=call_id,
            kind="user_turn",
            payload={"text": "Can I move my cleaning to Friday? I want Dr. Lee."},
        )
    )
    session.add(
        CallEvent(
            call_id=call_id,
            kind="tool_call",
            payload={"tools": ["transfer_call"], "calls": []},
        )
    )


async def test_an_answered_step_rings_the_next_one(
    async_session, session_factory, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4(), voice_config={"language": "es"})
    await _handover_to_own_phone(async_session, agent)
    row = await _sample_row(async_session, agent=agent, steps=["agent", "passed"])
    assert await worker.dial_next(livekit_mock)
    first = (await _reload(async_session, row)).last_call_id
    _passed_on(async_session, first)
    await async_session.commit()

    await _answer_and_settle(async_session, session_factory, row)

    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.step == 1 and row.attempts == 0
    # Right after: the person just hung up.
    wait = (row.due_at - datetime.now(timezone.utc)).total_seconds()
    assert wait <= rules.STEP_GAP.total_seconds()
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)

    meta = _dispatched(livekit_mock)
    assert meta[rules.SAMPLE_STEP_META] == "passed"
    # The same customer, going on from what they told the agent.
    assert "move my cleaning to Friday" in meta["system_prompt"]
    assert agent.system_prompt in meta["system_prompt"]
    assert meta["first_message"] is None
    assert meta["voice_config"]["language"] == "es"
    assert meta["tools"] == [] and meta["handover_targets"] == []
    assert rules.prompt_direction(meta) == "outbound"
    row = await _reload(async_session, row)
    assert row.step == 1 and row.last_call_id != first

    await _answer_and_settle(async_session, session_factory, row)
    row = await _reload(async_session, row)
    assert row.status == "answered" and row.step == 1


async def test_a_passed_call_rung_again_goes_on_from_the_agent_call(
    async_session, session_factory, livekit_mock
) -> None:
    """The passed call rang out and rings again: the customer still goes on
    from the agent call, not from the try nobody answered."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    await _handover_to_own_phone(async_session, agent)
    row = await _sample_row(async_session, agent=agent, steps=["agent", "passed"])
    assert await worker.dial_next(livekit_mock)
    first = (await _reload(async_session, row)).last_call_id
    _passed_on(async_session, first)
    await async_session.commit()
    await _answer_and_settle(async_session, session_factory, row)
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    await _end_call(
        async_session,
        row.last_call_id,
        "no_answer",
        "user_unavailable",
        ended_ago=timedelta(minutes=1),
    )
    await _settle(session_factory)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.step == 1
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)

    meta = _dispatched(livekit_mock)
    assert meta[rules.SAMPLE_STEP_META] == "passed"
    assert "move my cleaning to Friday" in meta["system_prompt"]


async def test_a_step_no_one_answers_ends_the_run(
    async_session, session_factory, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=["agent", "passed"], attempts=1
    )
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    await _end_call(
        async_session,
        row.last_call_id,
        "no_answer",
        "user_unavailable",
        ended_ago=timedelta(minutes=1),
    )
    await _settle(session_factory)
    row = await _reload(async_session, row)
    assert row.status == "unanswered" and row.step == 0


async def test_a_sample_caller_rings_a_number_with_no_ai(
    async_session, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    await _sample_row(async_session, agent=None, steps=["caller"])

    assert await worker.dial_next(livekit_mock)

    meta = _dispatched(livekit_mock)
    assert meta[rules.SAMPLE_STEP_META] == "caller"
    assert "Northgate Dental" in meta["system_prompt"]
    assert meta["first_message"] is None and meta["tools"] == []
    assert meta["org_name"] == rules.CALLER_NAME


async def test_a_step_whose_agent_is_gone_is_refused(
    async_session, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["caller", "agent"])
    await async_session.delete(agent)
    await async_session.commit()
    row = await _reload(async_session, row)
    assert row.agent_id is None
    # The caller step needs no agent: the workspace name stands in.
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling"
    # The agent step does.
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(status="scheduled", step=1, attempts=0)
    )
    await async_session.commit()
    await _make_due(async_session, row)
    livekit_mock.dispatch_agent.reset_mock()
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "refused"
    livekit_mock.dispatch_agent.assert_not_awaited()


async def test_a_run_with_no_call_steps_never_dials(
    async_session, livekit_mock
) -> None:
    await _pool(async_session)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=[], email_status="scheduled"
    )
    assert not await worker.dial_next(livekit_mock)
    async with worker.session_scope() as s:
        await worker.end_unproved(s)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.last_call_id is None


async def test_an_opt_out_on_another_row_stops_the_dial(
    async_session, livekit_mock
) -> None:
    """An opt-out that comes after the sample was asked for (on the welcome
    call of the same phone) stops its next call."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["agent"])
    async_session.add(
        WelcomeCall(
            user_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            phone_e164=PHONE,
            first_name="Sam",
            workspace_name="Northgate Dental",
            email="sam@example.com",
            due_at=datetime.now(timezone.utc),
            status="answered",
            opted_out_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()
    assert not await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.last_call_id is None


async def _two_step_run_on_its_first_call(session, livekit_mock) -> WelcomeCall:
    await _pool(session)
    await _pool(session, SPARE_POOL_E164)
    agent = await _agent(session, uuid.uuid4())
    row = await _sample_row(session, agent=agent, steps=["agent", "passed"])
    assert await worker.dial_next(livekit_mock)
    return await _reload(session, row)


async def test_an_opt_out_on_a_step_ends_the_run(
    async_session, session_factory, livekit_mock
) -> None:
    row = await _two_step_run_on_its_first_call(async_session, livekit_mock)
    row.opted_out_at = datetime.now(timezone.utc)
    await async_session.commit()
    await _answer_and_settle(async_session, session_factory, row)
    row = await _reload(async_session, row)
    assert row.status == "answered" and row.step == 0


async def test_an_opt_out_the_api_may_have_missed_ends_the_run(
    async_session, session_factory, livekit_mock
) -> None:
    """The agent asked to save a do-not-call request (the save may have
    failed): the next step does not ring, and the run counts as opted out."""
    row = await _two_step_run_on_its_first_call(async_session, livekit_mock)
    async_session.add(
        CallEvent(
            call_id=row.last_call_id,
            kind="tool_call",
            payload={"tools": ["opt_out_of_calls"], "calls": []},
        )
    )
    await async_session.commit()
    await _answer_and_settle(async_session, session_factory, row)
    row = await _reload(async_session, row)
    assert row.status == "answered" and row.step == 0
    assert row.opted_out_at is not None


async def test_the_team_summary_reads_every_call_of_a_run(
    async_session, session_factory, livekit_mock, monkeypatch
) -> None:
    row = await _two_step_run_on_its_first_call(async_session, livekit_mock)
    first = row.last_call_id
    async_session.add(
        CallEvent(call_id=first, kind="user_turn", payload={"text": "first call words"})
    )
    await async_session.commit()
    await _answer_and_settle(async_session, session_factory, row)
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    async_session.add(
        CallEvent(
            call_id=row.last_call_id,
            kind="user_turn",
            payload={"text": "second call words"},
        )
    )
    await async_session.commit()
    await _end_call(
        async_session,
        row.last_call_id,
        "completed",
        "normal_hangup",
        answered=True,
        ended_ago=timedelta(minutes=5),
    )
    await _settle(session_factory)
    seen: dict = {}

    async def summarize(turns):
        seen["text"] = " ".join(t["text"] for t in turns)
        return {
            "building": "b",
            "call_feel": "c",
            "help": "h",
            "opted_out": False,
        }

    monkeypatch.setattr(worker, "_summarize", summarize)
    sent: list = []

    async def send(subject, body):
        sent.append(body)

    assert await worker.send_next_summary(send)
    assert "first call words" in seen["text"] and "second call words" in seen["text"]
    assert str(first) in sent[0] and str(row.last_call_id) in sent[0]


async def test_a_step_waits_for_its_last_events_before_the_next_rings(
    async_session, session_factory, livekit_mock
) -> None:
    """The call's last events (a do-not-call request among them) are written
    after it ends: the run moves on only once they are in."""
    row = await _two_step_run_on_its_first_call(async_session, livekit_mock)
    await _end_call(
        async_session, row.last_call_id, "completed", "normal_hangup", answered=True
    )
    await _settle(session_factory)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.step == 0
    async_session.add(
        CallEvent(
            call_id=row.last_call_id,
            kind="tool_call",
            payload={"tools": ["opt_out_of_calls"], "calls": []},
        )
    )
    await async_session.execute(
        update(Call)
        .where(Call.id == row.last_call_id)
        .values(ended_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    )
    await async_session.commit()
    await _settle(session_factory)
    row = await _reload(async_session, row)
    assert row.status == "answered" and row.step == 0
    assert row.opted_out_at is not None
    assert not await worker.dial_next(livekit_mock)


async def test_an_opt_out_on_the_last_step_is_kept(
    async_session, session_factory, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["agent"])
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    async_session.add(
        CallEvent(
            call_id=row.last_call_id,
            kind="tool_call",
            payload={"tools": ["opt_out_of_calls"], "calls": []},
        )
    )
    await async_session.commit()
    await _answer_and_settle(async_session, session_factory, row)
    row = await _reload(async_session, row)
    assert row.status == "answered" and row.opted_out_at is not None


async def test_a_run_that_ends_after_an_answered_step_gets_its_summary(
    async_session, session_factory, livekit_mock, monkeypatch
) -> None:
    """The first step was answered, the next could not ring: the team still
    reads the answered call (and a spoken do-not-call request in it)."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["caller", "agent"])
    assert await worker.dial_next(livekit_mock)
    await _answer_and_settle(async_session, session_factory, row)
    await async_session.delete(await async_session.get(Agent, agent.id))
    await async_session.commit()
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "refused" and row.step == 1

    async def summarize(_turns):
        return {"building": "b", "call_feel": "c", "help": "h", "opted_out": True}

    monkeypatch.setattr(worker, "_summarize", summarize)
    async_session.add(
        CallEvent(call_id=row.last_call_id, kind="user_turn", payload={"text": "hi"})
    )
    await async_session.commit()
    sent: list = []

    async def send(subject, body):
        sent.append(body)

    assert await worker.send_next_summary(send)
    assert len(sent) == 1
    row = await _reload(async_session, row)
    assert row.opted_out_at is not None


# --------------------------------------------------------------------------- #
# The sample text and email
# --------------------------------------------------------------------------- #

WRITTEN = {
    "customer": "Hi, do you have a cleaning slot on Friday?",
    "reply": "Hi! Yes, we have 10am or 2pm on Friday. Which suits you?",
}


@pytest.fixture()
def writer(monkeypatch):
    """The house model that writes the sample: a fixed answer."""
    seen: dict = {}

    async def write(**kwargs):
        seen.update(kwargs)
        return dict(WRITTEN)

    monkeypatch.setattr(worker, "read_text", write)
    return seen


@pytest.fixture()
def name_sender(monkeypatch):
    async def sender(_db, _phone):
        return SenderName(e164="HAIL", provider="twilio")

    monkeypatch.setattr(worker, "code_sender", sender)


class Mailer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    async def __call__(self, to: str, subject: str, body: str) -> None:
        self.sent.append((to, subject, body))


async def test_the_sample_text_comes_from_hails_line(
    async_session, sms_mock, writer, name_sender
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=[], text_status="scheduled"
    )

    assert await worker.send_next_sample_message(None)

    row = await _reload(async_session, row)
    assert row.text_status == "sent" and row.text_sent_at is not None
    sms_mock.send_sms.assert_awaited_once()
    sent = sms_mock.send_sms.await_args.kwargs
    assert sent["to_e164"] == PHONE and sent["from_e164"] == "HAIL"
    assert WRITTEN["customer"] in sent["body"] and WRITTEN["reply"] in sent["body"]
    # The agent's instructions reach the model as data, never as its system.
    assert agent.system_prompt in writer["prompt"]
    assert agent.system_prompt not in writer["system"]
    # Room for the whole answer in any script, more than the team summary's.
    assert writer["max_tokens"] == worker._SAMPLE_MAX_TOKENS
    assert worker._SAMPLE_MAX_TOKENS > worker._SUMMARY_MAX_TOKENS
    # Hail pays: no sms row, no usage, and the trial texts are untouched.
    assert (await async_session.execute(select(Sms))).scalars().all() == []
    assert (await async_session.execute(select(UsageEvent))).scalars().all() == []
    # Once.
    assert not await worker.send_next_sample_message(None)
    assert sms_mock.send_sms.await_count == 1


async def test_a_test_text_from_the_shared_number_has_the_filed_frame(
    async_session, sms_mock, writer, monkeypatch
) -> None:
    """The shared code number's registration names its test texts: each
    starts with [Hail trial] and says replies are not read."""
    agent = await _agent(async_session, uuid.uuid4())
    shared = await _pool(async_session, "+18335550100")

    async def sender(_db, _phone):
        return shared

    monkeypatch.setattr(worker, "code_sender", sender)
    await _sample_row(async_session, agent=agent, steps=[], text_status="scheduled")
    assert await worker.send_next_sample_message(None)
    sent = sms_mock.send_sms.await_args.kwargs
    assert sent["from_e164"] == "+18335550100"
    assert sent["body"].startswith("[Hail trial] Test run of your agent: ")
    assert WRITTEN["reply"] in sent["body"]
    assert sent["body"].endswith("Hail does not read replies. Reply STOP to opt out.")


def test_a_test_text_by_sender_name_keeps_its_frame() -> None:
    body = worker.sample_text_body(WRITTEN, shared_number=False, opt_out=False)
    assert body.startswith("Hail test run: a customer texts")
    assert "[Hail trial]" not in body and "STOP" not in body


async def test_a_sample_text_abroad_counts_toward_the_daily_cost_limit(
    async_session, sms_mock, writer, name_sender
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    abroad = "+447911123456"
    await _sample_row(
        async_session, agent=agent, steps=[], phone=abroad, text_status="scheduled"
    )
    assert await worker.send_next_sample_message(None)
    assert abroad in await sms_trial._code_phones(async_session)


async def test_the_sample_text_waits_for_a_proved_phone(
    async_session, sms_mock, writer, name_sender
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=[], text_status="scheduled", proved=False
    )
    assert not await worker.send_next_sample_message(None)
    row = await _reload(async_session, row)
    assert row.text_status == "scheduled"
    sms_mock.send_sms.assert_not_awaited()


@pytest.mark.parametrize(
    "case", ["landline_abroad", "over_cost", "no_sender", "refused", "day_limit"]
)
async def test_a_sample_text_hail_should_not_send_is_skipped(
    async_session, sms_mock, writer, name_sender, monkeypatch, case
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    phone = {"landline_abroad": "+442071838750", "day_limit": "+447911123456"}.get(
        case, PHONE
    )
    row = await _sample_row(
        async_session, agent=agent, steps=[], phone=phone, text_status="scheduled"
    )
    if case == "over_cost":
        monkeypatch.setattr(worker, "SAMPLE_TEXT_MAX_MICROS", 1)
    if case == "no_sender":

        async def none(_db, _phone):
            return None

        monkeypatch.setattr(worker, "code_sender", none)
    if case == "refused":

        async def refuse(_db, _org, _to):
            return GateResult(allowed=False, reason="suppressed")

        monkeypatch.setattr(worker, "check_sms_allowed", refuse)
    if case == "day_limit":

        async def full(*_args):
            return False

        monkeypatch.setattr(worker, "sample_text_fits", full)

    assert await worker.send_next_sample_message(None)

    row = await _reload(async_session, row)
    assert row.text_status == "skipped"
    sms_mock.send_sms.assert_not_awaited()


async def test_a_sample_text_the_model_could_not_write_failed(
    async_session, sms_mock, name_sender, monkeypatch
) -> None:
    async def nothing(**_kwargs):
        return None

    monkeypatch.setattr(worker, "read_text", nothing)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=[], text_status="scheduled"
    )
    assert await worker.send_next_sample_message(None)
    row = await _reload(async_session, row)
    assert row.text_status == "failed"
    sms_mock.send_sms.assert_not_awaited()


async def test_the_sample_email_goes_to_the_signup_address(
    async_session, writer
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=[], email_status="scheduled"
    )
    mail = Mailer()

    assert await worker.send_next_sample_message(mail)

    row = await _reload(async_session, row)
    assert row.email_status == "sent"
    ((to, subject, body),) = mail.sent
    assert to == "sam@example.com"
    # Hail's own words frame what the person's agent wrote.
    assert agent.name not in subject
    assert WRITTEN["customer"] in body and WRITTEN["reply"] in body
    assert not await worker.send_next_sample_message(mail)
    assert len(mail.sent) == 1


async def test_the_sample_email_waits_for_a_proved_phone(async_session, writer) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=[], email_status="scheduled", proved=False
    )
    mail = Mailer()
    assert not await worker.send_next_sample_message(mail)
    assert (await _reload(async_session, row)).email_status == "scheduled"


async def test_no_mail_set_up_skips_the_sample_email(async_session, writer) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=[], email_status="scheduled"
    )
    assert await worker.send_next_sample_message(None)
    assert (await _reload(async_session, row)).email_status == "skipped"


async def test_no_text_or_email_after_an_opt_out(
    async_session, sms_mock, writer, name_sender
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=[],
        text_status="scheduled",
        email_status="scheduled",
        opted_out_at=datetime.now(timezone.utc),
    )
    # Another row for the same phone that opted out stops this one too.
    other = await _sample_row(
        async_session,
        agent=None,
        steps=[],
        phone="+14155550166",
        text_status="scheduled",
        email_status="scheduled",
    )
    async_session.add(
        WelcomeCall(
            user_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            phone_e164=other.phone_e164,
            first_name="Sam",
            workspace_name="Northgate Dental",
            email="sam@example.com",
            due_at=datetime.now(timezone.utc),
            status="answered",
            opted_out_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()
    mail = Mailer()
    assert not await worker.send_next_sample_message(mail)
    for stopped in (row, other):
        stopped = await _reload(async_session, stopped)
        assert stopped.text_status == "skipped" and stopped.email_status == "skipped"
    assert mail.sent == []
    sms_mock.send_sms.assert_not_awaited()


async def test_no_text_or_email_for_a_phone_never_proved_in_time(
    async_session, sms_mock, writer, name_sender
) -> None:
    """The text and email wait for a proved phone as long as the calls do:
    once the proof wait is over with no proof, they are skipped, never
    sent weeks later."""
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=[],
        proved=False,
        text_status="scheduled",
        email_status="scheduled",
    )
    mail = Mailer()
    assert not await worker.send_next_sample_message(mail)
    assert (await _reload(async_session, row)).text_status == "scheduled"
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(
            created_at=datetime.now(timezone.utc)
            - rules.PROOF_WAIT
            - timedelta(minutes=1)
        )
    )
    await async_session.commit()
    assert not await worker.send_next_sample_message(mail)
    row = await _reload(async_session, row)
    assert row.text_status == "skipped" and row.email_status == "skipped"
    assert mail.sent == []
    sms_mock.send_sms.assert_not_awaited()


async def test_no_text_or_email_for_a_phone_proved_too_late(
    async_session, sms_mock, writer, name_sender
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=[],
        proved=False,
        text_status="scheduled",
        email_status="scheduled",
    )
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(
            created_at=datetime.now(timezone.utc)
            - rules.PROOF_WAIT
            - timedelta(hours=1)
        )
    )
    await async_session.commit()
    await _prove(async_session, row.organization_id, row.phone_e164)
    mail = Mailer()
    while await worker.send_next_sample_message(mail):
        pass
    row = await _reload(async_session, row)
    assert row.text_status == "skipped" and row.email_status == "skipped"
    assert mail.sent == []
    sms_mock.send_sms.assert_not_awaited()


async def test_a_text_and_email_go_out_for_a_phone_proved_within_the_wait(
    async_session, sms_mock, writer, name_sender
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=[],
        proved=False,
        text_status="scheduled",
        email_status="scheduled",
    )
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(
            created_at=datetime.now(timezone.utc)
            - rules.PROOF_WAIT
            - timedelta(hours=1)
        )
    )
    await async_session.commit()
    await _prove(
        async_session,
        row.organization_id,
        row.phone_e164,
        verified_at=datetime.now(timezone.utc) - timedelta(hours=2),
    )
    mail = Mailer()
    while await worker.send_next_sample_message(mail):
        pass
    row = await _reload(async_session, row)
    assert row.text_status == "sent" and row.email_status == "sent"


def _minute_cost(monkeypatch, micros: int | None) -> None:
    """Every pool line's rate for a minute to the phone."""
    monkeypatch.setattr(free_tests, "worst_minute_micros", lambda *_args: micros)


async def test_a_costly_destination_skips_the_calls_but_keeps_text_and_email(
    client, async_session, sms_mock, writer, name_sender, livekit_mock, monkeypatch
) -> None:
    _minute_cost(monkeypatch, rules.SAMPLE_CALL_MAX_MINUTE_MICROS + 1)
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=["agent"],
        text_status="scheduled",
        email_status="scheduled",
    )
    assert await worker.dial_next(livekit_mock)
    livekit_mock.dispatch_agent.assert_not_awaited()
    mail = Mailer()
    while await worker.send_next_sample_message(mail):
        pass
    row = await _reload(async_session, row)
    assert row.status == "refused" and row.last_call_id is None
    assert row.email_status == "sent" and row.text_status == "sent"
    read = await _read(client, row.id, row.organization_id)
    assert read.json()["call_status"] == "skipped"


@pytest.mark.parametrize(
    "micros", [None, rules.SAMPLE_CALL_MAX_MINUTE_MICROS + 1], ids=["no_rate", "over"]
)
async def test_no_known_rate_within_the_cap_skips_the_calls(
    async_session, livekit_mock, monkeypatch, micros
) -> None:
    _minute_cost(monkeypatch, micros)
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["agent"])
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "refused" and row.last_call_id is None


@pytest.mark.parametrize(
    "phone,micros",
    [
        # A country where Hail sells no numbers: a cheap call still rings.
        ("+2348031234567", 100_000),
        # The cap itself is allowed.
        (PHONE, rules.SAMPLE_CALL_MAX_MINUTE_MICROS),
    ],
    ids=["unsold_country", "at_the_cap"],
)
async def test_a_call_within_the_cap_rings_anywhere(
    async_session, livekit_mock, monkeypatch, phone, micros
) -> None:
    _minute_cost(monkeypatch, micros)
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["agent"], phone=phone)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.last_call_id is not None


async def test_only_a_line_within_the_cap_places_the_call(
    async_session, livekit_mock, monkeypatch
) -> None:
    """Lines whose carrier charges more than the cap are left out; a line
    within it places the call."""
    cheap = await _pool(async_session)
    costly = await _pool(async_session, SPARE_POOL_E164)
    rates = {cheap.e164: 100_000, costly.e164: 900_000}
    monkeypatch.setattr(
        free_tests, "worst_minute_micros", lambda _provider, line, _to: rates[line]
    )
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["agent"])
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    call = await async_session.get(Call, row.last_call_id)
    assert call.from_e164 == cheap.e164


async def test_a_welcome_call_keeps_the_sold_country_rule(
    async_session, livekit_mock, monkeypatch
) -> None:
    _minute_cost(monkeypatch, 100_000)
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    row = WelcomeCall(
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        phone_e164="+2348031234567",
        first_name="Sam",
        workspace_name="Northgate Dental",
        email="sam@example.com",
        due_at=datetime.now(timezone.utc) - timedelta(seconds=5),
    )
    async_session.add(row)
    await async_session.commit()
    await _prove(async_session, row.organization_id, row.phone_e164)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "refused" and row.last_call_id is None


async def test_an_unverified_signup_email_gets_no_sample_email(
    client, async_session
) -> None:
    """The sample email goes only to an address its owner proved."""
    agent = await _agent(async_session, uuid.uuid4())
    body = _body(
        organization_id=str(agent.organization_id),
        sample=_sample(agent.id, answer="ai", email=True),
    )
    created = (await _post(client, body)).json()
    assert created["email_status"] == "skipped"
    other = await _agent(async_session, uuid.uuid4())
    verified = _body(
        organization_id=str(other.organization_id),
        phone_e164="+14155550166",
        sample=_sample(other.id, answer="ai", email=True, email_verified=True),
    )
    assert (await _post(client, verified)).json()["email_status"] == "scheduled"


# --------------------------------------------------------------------------- #
# "Call me again"
# --------------------------------------------------------------------------- #


async def _retry(client, row_id, org_id, **fields):
    body = {"id": str(row_id), "organization_id": str(org_id), "action": "retry"}
    raw = json.dumps({**body, **fields}).encode()
    return await client.post(
        "/internal/welcome-calls/retry", content=raw, headers=_signed(raw)
    )


async def test_a_signed_read_body_never_works_as_a_retry(client, async_session) -> None:
    """Read and retry bodies never fit each other: a body signed to read a
    run, sent again to the retry route, rings nothing."""
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=["agent"], attempts=2, status="unanswered"
    )
    raw = json.dumps(
        {"id": str(row.id), "organization_id": str(row.organization_id)}
    ).encode()
    resp = await client.post(
        "/internal/welcome-calls/retry", content=raw, headers=_signed(raw)
    )
    assert resp.status_code == 422, resp.text
    assert (
        await _retry(client, row.id, row.organization_id, extra=1)
    ).status_code == 422
    retry = json.dumps(
        {
            "id": str(row.id),
            "organization_id": str(row.organization_id),
            "action": "retry",
        }
    ).encode()
    resp = await client.post(
        "/internal/welcome-calls/read", content=retry, headers=_signed(retry)
    )
    assert resp.status_code == 422, resp.text
    row = await _reload(async_session, row)
    assert row.status == "unanswered" and row.restarts == 0


async def test_call_me_again_rings_a_waiting_step_now(client, async_session) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["agent"], attempts=1)
    row.due_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    await async_session.commit()
    resp = await _retry(client, row.id, row.organization_id)
    assert resp.status_code == 200, resp.text
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.due_at <= datetime.now(timezone.utc)
    assert row.restarts == 0


async def test_call_me_again_restarts_an_unanswered_run_once(
    client, async_session
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    sent_at = datetime.now(timezone.utc) - timedelta(hours=1)
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=["agent"],
        attempts=2,
        status="unanswered",
        summary_sent_at=sent_at,
        summary_claimed_at=sent_at,
    )
    resp = await _retry(client, row.id, row.organization_id)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "scheduled"
    row = await _reload(async_session, row)
    assert row.attempts == 0 and row.restarts == 1
    # One team summary per run start: the restarted call gets its own, with
    # its own opt-out check, and it lists every call of the run.
    assert row.summary_sent_at is None and row.summary_claimed_at is None
    row.status = "unanswered"
    await async_session.commit()
    again = await _retry(client, row.id, row.organization_id)
    assert again.status_code == 409


@pytest.mark.parametrize("case", ["answered", "opted_out", "welcome", "other_org"])
async def test_call_me_again_is_refused(client, async_session, case) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    values: dict = {"status": "unanswered", "attempts": 2}
    if case == "answered":
        values["status"] = "answered"
    if case == "opted_out":
        values["opted_out_at"] = datetime.now(timezone.utc)
    row = await _sample_row(async_session, agent=agent, steps=["agent"], **values)
    if case == "welcome":
        row.kind, row.steps, row.agent_id = "welcome", [], None
        await async_session.commit()
    org = uuid.uuid4() if case == "other_org" else row.organization_id
    resp = await _retry(client, row.id, org)
    assert resp.status_code == (404 if case == "other_org" else 409)


TWO_SEGMENTS = {
    "customer": "Hi, do you have a cleaning slot on Friday?",
    "reply": "Hi! Yes, we have 10am or 2pm on Friday with Dr. Lee. Bring your "
    "insurance card and arrive ten minutes early, please. Which time suits you?",
}


async def test_a_long_sample_text_counts_every_segment(
    async_session, sms_mock, name_sender, monkeypatch
) -> None:
    async def write(**_kwargs):
        return dict(TWO_SEGMENTS)

    monkeypatch.setattr(worker, "read_text", write)
    agent = await _agent(async_session, uuid.uuid4())
    abroad = "+447911123456"
    row = await _sample_row(
        async_session, agent=agent, steps=[], phone=abroad, text_status="scheduled"
    )
    assert await worker.send_next_sample_message(None)
    row = await _reload(async_session, row)
    body = sms_mock.send_sms.await_args.kwargs["body"]
    assert sms_trial.text_segments(body) == 2 and row.text_segments == 2
    assert (await sms_trial._code_phones(async_session)).count(abroad) == 2


async def test_the_longest_test_run_text_fits_the_trial_texts(monkeypatch) -> None:
    """In a script that takes the most segments, as a workspace's first text."""

    async def write(**_kwargs):
        return {"customer": "\u0e01" * 2000, "reply": "\u0e01" * 2000}

    monkeypatch.setattr(worker, "read_text", write)
    written = await worker._write_sample("Northgate Dental", "text message")
    body = worker.sample_text_body(written, shared_number=True, opt_out=True)
    assert sms_trial.text_segments(body) <= sms_trial.SMS_TRIAL_LIMIT


async def test_a_workspace_that_paid_keeps_the_test_run_text(
    async_session, sms_mock, writer, name_sender
) -> None:
    """The text is a trial text. The email is not: its emails are billed."""
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=[],
        text_status="scheduled",
        email_status="scheduled",
    )
    async_session.add(
        AccountCredit(
            organization_id=row.organization_id,
            kind="credit",
            channel="credit",
            amount_cents=1000,
            source="test",
            ref=f"test-{uuid.uuid4()}",
        )
    )
    await async_session.commit()
    mail = Mailer()
    while await worker.send_next_sample_message(mail):
        pass
    row = await _reload(async_session, row)
    assert (row.text_status, row.email_status) == ("sent", "skipped")
    sms_mock.send_sms.assert_awaited_once()
    assert mail.sent == []


async def test_a_sample_text_waits_for_room_for_all_its_segments(
    async_session, sms_mock, name_sender, monkeypatch
) -> None:
    async def write(**_kwargs):
        return dict(TWO_SEGMENTS)

    monkeypatch.setattr(worker, "read_text", write)
    abroad = "+447911123456"
    one = sms_trial.segment_cost_micros(abroad, "twilio")
    monkeypatch.setattr(sms_trial, "ABROAD_DAY_COST_LIMIT_MICROS", one + one // 2)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=[], phone=abroad, text_status="scheduled"
    )
    assert await worker.send_next_sample_message(None)
    row = await _reload(async_session, row)
    assert row.text_status == "skipped"
    sms_mock.send_sms.assert_not_awaited()
    assert abroad not in await sms_trial._code_phones(async_session)


async def test_a_busy_cost_lock_leaves_the_sample_text_for_later(
    async_session, sms_mock, writer, name_sender, monkeypatch
) -> None:
    async def busy(*_args):
        raise FreeCodesBusy

    monkeypatch.setattr(worker, "sample_text_fits", busy)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=[],
        phone="+447911123456",
        text_status="scheduled",
    )
    assert await worker.send_next_sample_message(None)
    row = await _reload(async_session, row)
    assert row.text_status == "scheduled" and row.text_segments == 0
    sms_mock.send_sms.assert_not_awaited()


# --------------------------------------------------------------------------- #
# Each step has its own start: a later step or a restart never ends at once
# --------------------------------------------------------------------------- #


async def _signed_up_ago(session, row: WelcomeCall, ago: timedelta) -> None:
    """The run was asked for, and its phone proved, ``ago``."""
    when = datetime.now(timezone.utc) - ago
    await session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(created_at=when, step_started_at=when)
    )
    await _prove(session, row.organization_id, row.phone_e164, verified_at=when)
    await session.commit()


async def test_a_restart_an_hour_after_signup_waits_out_a_busy_pool(
    client, async_session, livekit_mock
) -> None:
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=["agent"],
        attempts=2,
        status="unanswered",
        proved=False,
    )
    await _signed_up_ago(async_session, row, timedelta(hours=1))
    resp = await _retry(client, row.id, row.organization_id)
    assert resp.status_code == 200, resp.text
    # No free line on this tick: the restart waits, it does not end.
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.restarts == 1
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling"


async def test_a_restart_a_day_after_signup_is_claimed(
    client, async_session, session_factory, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=["agent"],
        attempts=2,
        status="unanswered",
        proved=False,
    )
    await _signed_up_ago(async_session, row, timedelta(hours=25))
    assert (await _retry(client, row.id, row.organization_id)).status_code == 200
    async with session_factory() as db:
        assert await worker.end_unproved(db) == 0
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling" and row.last_call_id is not None


async def test_a_next_step_a_day_after_signup_still_rings(
    async_session, session_factory, livekit_mock
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=["caller", "agent"], proved=False
    )
    await _signed_up_ago(async_session, row, timedelta(hours=25))
    # The first step rang late in the pool wait (its due time was moved).
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(step_started_at=datetime.now(timezone.utc) - timedelta(minutes=5))
    )
    await async_session.commit()
    assert await worker.dial_next(livekit_mock)
    await _answer_and_settle(async_session, session_factory, row)
    row = await _reload(async_session, row)
    assert row.step == 1 and row.status == "scheduled"
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "calling"


async def test_a_passed_call_with_no_pass_on_the_agent_call_claims_none(
    async_session, session_factory, livekit_mock
) -> None:
    """The person never asked the agent for a person: the passed call still
    rings (a sample of every case), as a customer the agent passed on with
    a request of its own, and never says the person asked for it."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    await _handover_to_own_phone(async_session, agent)
    row = await _sample_row(async_session, agent=agent, steps=["agent", "passed"])
    assert await worker.dial_next(livekit_mock)
    first = (await _reload(async_session, row)).last_call_id
    async_session.add(
        CallEvent(
            call_id=first, kind="user_turn", payload={"text": "What are your hours?"}
        )
    )
    await async_session.commit()
    await _answer_and_settle(async_session, session_factory, row)
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)

    prompt = _dispatched(livekit_mock)["system_prompt"]
    assert "What are your hours?" not in prompt
    assert prompt == prompts.sample_caller_instructions(
        agent.system_prompt, passed=True
    )


def test_no_text_a_person_reads_or_hears_says_sample() -> None:
    """The product name is "test run": every text a new user reads or hears
    in it (the text, the email, the errors, what the voices are told to
    say) and the team's email say "test run", never "sample"."""
    written = {"customer": "Can I come in Friday?", "reply": "Yes, 10am works."}
    row = WelcomeCall(
        kind="sample",
        first_name="Sam",
        workspace_name="Northgate Dental",
        email="sam@example.com",
        phone_e164=PHONE,
    )
    business = "Northgate Dental cleans teeth."
    texts = [
        worker.sample_text_body(written, shared_number=True, opt_out=True),
        worker.sample_text_body(written, shared_number=False, opt_out=False),
        *worker.sample_email(written),
        *worker.summary_email(row, [], None),
        welcome_route._SAMPLE_TAKEN,
        welcome_route._NO_RETRY,
        prompts.sample_agent_instructions(business),
        prompts.sample_caller_instructions(business),
        prompts.sample_caller_instructions(business, passed=True),
        prompts.sample_caller_instructions(business, passed=True, earlier="Person: hi"),
        prompts.sample_message_instructions("email", 900),
        transfer_call._SAMPLE_PASS,
    ]
    for text in texts:
        assert "sample" not in text.lower(), text
    for shared in (True, False):
        body = worker.sample_text_body(written, shared_number=shared, opt_out=shared)
        assert "test run" in body.lower()
    assert "test run" in worker.sample_email(written)[0].lower()
    assert "test run" in worker.summary_email(row, [], None)[0].lower()


@pytest.mark.parametrize("channel", ["text", "email"])
async def test_an_opt_out_while_the_test_message_is_written_stops_it(
    async_session, sms_mock, name_sender, monkeypatch, channel
) -> None:
    """The person opts out (on a call of the run) while the model writes the
    text or email: it is skipped, never sent."""
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session,
        agent=agent,
        steps=[],
        text_status="scheduled" if channel == "text" else None,
        email_status="scheduled" if channel == "email" else None,
    )

    async def write(**_kwargs):
        async with worker.session_scope() as db:
            await db.execute(
                update(WelcomeCall)
                .where(WelcomeCall.id == row.id)
                .values(opted_out_at=datetime.now(timezone.utc))
            )
            await db.commit()
        return dict(WRITTEN)

    monkeypatch.setattr(worker, "read_text", write)
    mail = Mailer()
    assert await worker.send_next_sample_message(mail)
    row = await _reload(async_session, row)
    assert getattr(row, f"{channel}_status") == "skipped"
    assert mail.sent == []
    sms_mock.send_sms.assert_not_awaited()


async def test_a_test_text_stopped_after_its_reservation_frees_its_segments(
    async_session, sms_mock, name_sender, monkeypatch
) -> None:
    """A text abroad reserves its segments against the daily cost limit, then
    the person opts out before it goes: nothing went, so its segments no
    longer count toward that limit."""
    agent = await _agent(async_session, uuid.uuid4())
    abroad = "+447911123456"
    row = await _sample_row(
        async_session, agent=agent, steps=[], phone=abroad, text_status="scheduled"
    )
    real_reserve = worker._reserve_segments

    async def reserve_then_opt_out(db, row_id, *args):
        fits = await real_reserve(db, row_id, *args)
        async with worker.session_scope() as other:
            await other.execute(
                update(WelcomeCall)
                .where(WelcomeCall.id == row_id)
                .values(opted_out_at=datetime.now(timezone.utc))
            )
            await other.commit()
        return fits

    async def write(**_kwargs):
        return dict(WRITTEN)

    monkeypatch.setattr(worker, "read_text", write)
    monkeypatch.setattr(worker, "_reserve_segments", reserve_then_opt_out)
    assert await worker.send_next_sample_message(None)
    row = await _reload(async_session, row)
    assert row.text_status == "skipped" and row.text_segments == 0
    assert abroad not in await sms_trial._code_phones(async_session)
    sms_mock.send_sms.assert_not_awaited()


async def test_a_summary_claimed_before_a_restart_leaves_the_restart_its_own(
    client, async_session, session_factory, livekit_mock, monkeypatch
) -> None:
    """The team summary is claimed, then "Call me again" restarts the run
    while the model reads it. The old summary still keeps a do-not-call
    request it found, but the restarted run gets its own summary."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(async_session, agent=agent, steps=["caller", "agent"])
    assert await worker.dial_next(livekit_mock)
    await _answer_and_settle(async_session, session_factory, row)
    await async_session.delete(await async_session.get(Agent, agent.id))
    await async_session.commit()
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    row = await _reload(async_session, row)
    assert row.status == "refused" and row.step == 1
    row.status, row.attempts = "unanswered", 2
    async_session.add(
        CallEvent(call_id=row.last_call_id, kind="user_turn", payload={"text": "hi"})
    )
    await async_session.commit()

    async def summarize(_turns):
        resp = await _retry(client, row.id, row.organization_id)
        assert resp.status_code == 200, resp.text
        return {"building": "b", "call_feel": "c", "help": "h", "opted_out": True}

    monkeypatch.setattr(worker, "_summarize", summarize)
    sent: list = []

    async def send(subject, body):
        sent.append(body)

    assert await worker.send_next_summary(send)
    row = await _reload(async_session, row)
    assert row.restarts == 1 and row.status == "scheduled"
    assert row.summary_sent_at is None and row.summary_claimed_at is None
    assert row.opted_out_at is not None
    assert sent == []


@pytest.mark.parametrize(
    ("case", "status", "code"),
    [
        ("own", 200, None),
        ("other_workspace", 409, "run_in_other_workspace"),
        ("used", 409, "run_used"),
    ],
)
async def test_a_request_that_loses_the_insert_race(
    client, async_session, monkeypatch, case, status, code
) -> None:
    """Two requests at once: the first lookup finds nothing, the insert
    conflicts, and the lookup after it decides. The person's own run is
    answered; another workspace's run never is; a phone or workspace that
    already had a run is refused."""
    body = _body(sample=_sample(None, answer="phone"))
    first = await _post(client, body)
    assert first.status_code == 201, first.text
    again = {
        "own": body,
        "other_workspace": {**body, "organization_id": str(uuid.uuid4())},
        # Another person, same phone.
        "used": {**body, "user_id": str(uuid.uuid4())},
    }[case]
    real = welcome_route._by_user
    lookups: list[int] = []

    async def first_finds_nothing(db, user_id, kind):
        lookups.append(1)
        return None if len(lookups) == 1 else await real(db, user_id, kind)

    monkeypatch.setattr(welcome_route, "_by_user", first_finds_nothing)
    resp = await _post(client, again)
    assert resp.status_code == status, resp.text
    assert len(lookups) == 2
    assert resp.headers.get("Hail-Error-Code") == code
    if case == "own":
        assert resp.json()["id"] == first.json()["id"]
    else:
        assert first.json()["id"] not in resp.text


async def _browser_talk(session, agent: Agent, said: str | None, ago: int) -> Call:
    """An ended conversation from the browser, ``ago`` minutes back."""
    at = datetime.now(timezone.utc) - timedelta(minutes=ago)
    call = Call(
        organization_id=agent.organization_id,
        agent_id=agent.id,
        transport="browser",
        direction="inbound",
        status="completed",
        end_reason="normal_hangup",
        provider="browser",
        voice_config={},
        max_duration_seconds=240,
        requested_at=at,
        answered_at=at,
        ended_at=at + timedelta(seconds=40),
        created_at=at,
        metadata_={"browser_trial": True},
    )
    session.add(call)
    await session.flush()
    if said is not None:
        session.add(
            CallEvent(call_id=call.id, kind="user_turn", payload={"text": said})
        )
    await session.commit()
    return call


async def test_after_a_browser_talk_only_the_passed_call_rings_at_once(
    client, async_session, monkeypatch
) -> None:
    woken = []
    monkeypatch.setattr(welcome_route, "ring_soon", lambda: woken.append(True))
    org = uuid.uuid4()
    agent = await _agent(async_session, org)
    sample = _sample(agent.id, handover=True, after_talk=True)
    resp = await _post(client, _body(organization_id=str(org), sample=sample))
    assert resp.status_code == 201, resp.text
    assert resp.json()["steps"] == ["passed"]
    due = datetime.fromisoformat(resp.json()["due_at"])
    assert due <= datetime.now(timezone.utc)
    assert woken == [True]


async def test_after_talk_needs_an_agent_that_passes_calls_on(client) -> None:
    sample = _sample(uuid.uuid4(), handover=False, after_talk=True)
    assert (await _post(client, _body(sample=sample))).status_code == 422


@pytest.mark.parametrize("said", ["Can I move my cleaning to Friday?", None])
async def test_the_passed_call_goes_on_from_the_browser_talk(
    async_session, livekit_mock, said
) -> None:
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    await _handover_to_own_phone(async_session, agent)
    await _browser_talk(async_session, agent, "An older question.", ago=9)
    await _browser_talk(async_session, agent, said, ago=3)
    other = await _agent(async_session, agent.organization_id, name="Night desk")
    await _browser_talk(async_session, other, "Asked another agent.", ago=2)
    await _sample_row(async_session, agent=agent, steps=["passed"])

    assert await worker.dial_next(livekit_mock)

    meta = _dispatched(livekit_mock)
    assert meta[rules.SAMPLE_STEP_META] == "passed"
    prompt = meta["system_prompt"]
    assert agent.system_prompt in prompt
    assert "An older question." not in prompt
    assert "Asked another agent." not in prompt
    if said:
        assert said in prompt
    else:
        assert prompt == prompts.sample_caller_instructions(
            agent.system_prompt, passed=True
        )


async def test_the_passed_call_waits_until_the_browser_talk_is_closed(
    async_session, livekit_mock
) -> None:
    """Its last words and the free seconds it did not use come with the
    close."""
    await _pool(async_session)
    await _pool(async_session, SPARE_POOL_E164)
    agent = await _agent(async_session, uuid.uuid4())
    await _handover_to_own_phone(async_session, agent)
    talk = await _browser_talk(async_session, agent, None, ago=1)
    talk.status, talk.end_reason, talk.ended_at = "in_progress", None, None
    await async_session.commit()
    row = await _sample_row(async_session, agent=agent, steps=["passed"])

    assert await worker.dial_next(livekit_mock)
    livekit_mock.dispatch_agent.assert_not_awaited()
    row = await _reload(async_session, row)
    assert row.status == "scheduled" and row.attempts == 0

    async_session.add(
        CallEvent(
            call_id=talk.id, kind="user_turn", payload={"text": "Put me through."}
        )
    )
    talk.status, talk.end_reason = "completed", "normal_hangup"
    talk.ended_at = datetime.now(timezone.utc)
    await async_session.commit()
    await _make_due(async_session, row)
    assert await worker.dial_next(livekit_mock)
    assert "Put me through." in _dispatched(livekit_mock)["system_prompt"]


async def test_the_passed_call_rings_before_the_text_and_email_are_written(
    async_session, monkeypatch
) -> None:
    """Writing them takes the model seconds, and the person waits for the
    ring. With no dial soon, they go anyway."""
    monkeypatch.setattr(worker, "_write_sample", AsyncMock(return_value=None))
    agent = await _agent(async_session, uuid.uuid4())
    row = await _sample_row(
        async_session, agent=agent, steps=["passed"], email_status="scheduled"
    )
    mail = AsyncMock()
    assert not await worker.send_next_sample_message(mail)
    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(created_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    )
    await async_session.commit()
    assert await worker.send_next_sample_message(mail)


async def test_no_model_runs_for_other_rows_while_a_passed_call_waits(
    async_session, livekit_mock, monkeypatch
) -> None:
    """The loop looks for the passed call again only after the texts, emails
    and summaries of this tick."""
    message = AsyncMock(return_value=False)
    summary = AsyncMock(return_value=False)
    monkeypatch.setattr(worker, "send_next_sample_message", message)
    monkeypatch.setattr(worker, "send_next_summary", summary)
    agent = await _agent(async_session, uuid.uuid4())
    talk = await _browser_talk(async_session, agent, None, ago=1)
    talk.status, talk.end_reason, talk.ended_at = "in_progress", None, None
    await async_session.commit()
    row = await _sample_row(async_session, agent=agent, steps=["passed"])

    await worker.run_once(livekit_mock, None)
    message.assert_not_awaited()
    summary.assert_not_awaited()

    await async_session.execute(
        update(WelcomeCall)
        .where(WelcomeCall.id == row.id)
        .values(created_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    )
    await async_session.commit()
    await worker.run_once(livekit_mock, None)
    message.assert_awaited()
    summary.assert_awaited()
