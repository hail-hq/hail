"""open_inbound_call: who answers, who is refused, and what gets written."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from hailhq.core import call_flows, inbound_calls
from hailhq.core.billing import CALL_META_DOCUMENTS, CALL_META_PLAN_ONLY
from hailhq.core.call_end_reasons import CallEndReason
from hailhq.core.call_limits import DEFAULT_CALL_LIMIT_SECONDS
from hailhq.core.config import settings
from hailhq.core.disclosure import LINE_TELLS_RECORDING
from hailhq.core.flow_runtime import FlowSnapshot, SnapNode
from hailhq.core.models import (
    AccountCredit,
    Agent,
    AgentHandoverContact,
    Call,
    CallBalanceHold,
    CallEvent,
    Contact,
    OrganizationCallSettings,
    OrganizationKnowledge,
    PhoneCheck,
    PhoneNumber,
    SipConnection,
    WebhookDelivery,
    WebhookSubscription,
)
from hailhq.core.plans import CallLimit
from hailhq.core.schemas import (
    CALLER_HIDDEN_OWN_NUMBER,
    CallResponse,
    FlowEdgeIn,
    FlowIn,
    FlowNodeIn,
)
from hailhq.core.secret_cipher import generate_key
from hailhq.core.sip_connections import (
    CHECK_CALL_META,
    CHECK_CODE_META,
    CHECK_EVENT_KIND,
    CHECK_WINDOW,
    hash_check_code,
)
from hailhq.core.testing.knowledge import add_document_row
from hailhq.core.webhook_fanout import call_event_data
from sqlalchemy import func, select, text

DIALED = "+14155550100"
CALLER = "+33612345678"
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
CheckArrived = inbound_calls.CheckArrived
Rejected = inbound_calls.Rejected
Accepted = inbound_calls.Accepted
finish_check = inbound_calls.finish_check
open_inbound_call = inbound_calls.open_inbound_call


@pytest.fixture(autouse=True)
def trunks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "ST_in_tw")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_inbound_trunk_id", "ST_in_tx")
    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", 300)


@pytest.fixture(autouse=True)
def no_org_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(_org: str) -> str | None:
        return "Acme Dental"

    monkeypatch.setattr(inbound_calls, "fetch_organization_name", fake)


async def _seed(session, *, credits=10_000, agent=True, org=None, **number_kwargs):
    org = org or uuid.uuid4()
    if credits:
        session.add(
            AccountCredit(
                organization_id=org,
                kind="credit",
                channel="credit",
                amount_cents=credits,
                source="test",
                ref="test",
            )
        )
    agent_row = None
    if agent:
        agent_row = Agent(
            organization_id=org,
            name="Front desk",
            system_prompt="Book appointments.",
            first_message="How can I help?",
            voice_config={"voice_id": "v1", "language": "fr"},
            tools=["end_call"],
            max_duration_seconds=600,
        )
        session.add(agent_row)
        await session.flush()
    kwargs = {
        "organization_id": org,
        "e164": DIALED,
        "country_code": "US",
        "number_type": "local",
        "provider": "twilio",
        "provisioning_state": "active",
        "voice_agent_id": agent_row.id if agent_row else None,
    }
    kwargs.update(number_kwargs)
    number = PhoneNumber(**kwargs)
    session.add(number)
    session.add(
        WebhookSubscription(
            organization_id=org,
            target_url="https://example.com/hook",
            secret_encrypted="fake",
            status="active",
            event_types=["call.received", "call.failed"],
        )
    )
    await session.commit()
    return org, agent_row, number


def _attrs(**over) -> inbound_calls.SipAttributes:
    base = {
        "dialed": DIALED,
        "caller": CALLER,
        "trunk_id": "ST_in_tw",
        "room_name": "hail-in-abc",
        "provider_call_sid": "sip-call-1",
    }
    base.update(over)
    return inbound_calls.SipAttributes(**base)


async def _deliveries(session, event_type: str) -> list[WebhookDelivery]:
    rows = (
        (
            await session.execute(
                select(WebhookDelivery).where(WebhookDelivery.event_type == event_type)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def test_unknown_number_is_dropped_without_a_row(async_session) -> None:
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "unknown_number"
    assert (await async_session.execute(select(Call))).first() is None


async def test_pool_number_is_dropped(async_session) -> None:
    async_session.add(
        PhoneNumber(
            organization_id=None,
            is_pool=True,
            e164=DIALED,
            country_code="US",
            number_type="local",
            provisioning_state="active",
        )
    )
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "unknown_number"


async def test_wrong_trunk_for_the_carrier_writes_a_failed_call(
    async_session, caplog
) -> None:
    await _seed(async_session)
    with caplog.at_level("WARNING", logger="hailhq.core.inbound_calls"):
        outcome = await inbound_calls.open_inbound_call(
            async_session, _attrs(trunk_id="ST_in_tx")
        )
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "carrier_route_failed"
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.id == outcome.call_id
    assert call.status == "failed"
    assert call.end_reason == "carrier_route_failed"
    assert call.direction == "inbound"
    event = (await async_session.execute(select(CallEvent))).scalar_one()
    assert event.payload["reason"] == "carrier_route_failed"
    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_number_without_voice_writes_a_failed_call(async_session) -> None:
    _org, _agent, number = await _seed(async_session)
    number.capabilities = ["sms"]
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "carrier_route_failed"
    assert (await async_session.execute(select(Call))).scalar_one().status == "failed"


async def test_shared_trunk_serves_every_carrier(async_session, monkeypatch) -> None:
    """One LiveKit inbound trunk for all carriers (what LiveKit allows for a
    wildcard trunk): a DIDWW number on the shared trunk is answered."""
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "ST_shared")
    monkeypatch.setattr(settings, "livekit_didww_sip_inbound_trunk_id", "ST_shared")
    await _seed(async_session, provider="didww", e164="+351300550184")
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(dialed="+351300550184", trunk_id="ST_shared")
    )
    assert isinstance(outcome, inbound_calls.Accepted)


async def _pbx_seed(
    session, inbound_trunk_id="ST_in_pbx", outbound_trunk_id=None, **number_kwargs
):
    org = uuid.uuid4()
    conn = SipConnection(
        organization_id=org,
        label="Main office",
        inbound_username="hail-aabbccddeeff",
        encrypted_inbound_password="token",
        default_region="US",
        pbx_host="pbx.example.com" if outbound_trunk_id else None,
        livekit_inbound_trunk_id=inbound_trunk_id,
        livekit_outbound_trunk_id=outbound_trunk_id,
    )
    session.add(conn)
    await session.flush()
    return await _seed(
        session,
        provider="pbx",
        sip_connection_id=conn.id,
        org=org,
        capabilities=["voice"],
        **number_kwargs,
    )


async def test_pbx_call_on_its_connection_trunk_is_accepted(async_session) -> None:
    await _pbx_seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_pbx")
    )
    assert isinstance(outcome, inbound_calls.Accepted)


async def test_pbx_call_on_other_trunk_is_refused(async_session) -> None:
    await _pbx_seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_tw")
    )
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "carrier_route_failed"


async def test_missing_trunk_id_is_refused(async_session) -> None:
    await _seed(async_session)
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs(trunk_id=""))
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "carrier_route_failed"


async def test_no_agent_writes_a_failed_call(async_session) -> None:
    _org, _agent, _number = await _seed(async_session, agent=False)
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "no_agent"
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.direction == "inbound"
    assert call.status == "failed"
    assert call.end_reason == "no_agent"
    assert call.to_number_id == _number.id
    assert call.from_number_id is None
    assert call.from_e164 == CALLER and call.to_e164 == DIALED
    assert len(await _deliveries(async_session, "call.failed")) == 1
    assert await _deliveries(async_session, "call.received") == []


async def test_paused_agent_counts_as_no_agent(async_session) -> None:
    _org, agent, _number = await _seed(async_session)
    agent.status = "paused"
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "no_agent"


async def test_no_funds_writes_insufficient_funds(async_session) -> None:
    await _seed(async_session, credits=0)
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "insufficient_funds"
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.status == "failed"
    assert call.end_reason == "insufficient_funds"
    deliveries = await _deliveries(async_session, "call.failed")
    assert deliveries[0].payload["data"]["end_reason"] == "insufficient_funds"
    assert deliveries[0].payload["data"]["direction"] == "inbound"


async def test_accepted_call_rings_and_returns_dispatch_metadata(async_session) -> None:
    org, agent, number = await _seed(async_session)
    async_session.add(
        OrganizationCallSettings(
            organization_id=org,
            max_duration_seconds=120,
            ai_disclosure_line="You reached {org}. I am an AI.",
        )
    )
    await async_session.commit()

    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())

    assert isinstance(outcome, inbound_calls.Accepted)
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.status == "ringing"
    assert call.direction == "inbound"
    assert call.agent_id == agent.id
    assert call.to_number_id == number.id
    assert call.provider == "twilio"
    assert call.provider_call_sid == "sip-call-1"
    assert call.livekit_room == "hail-in-abc"
    assert call.started_at is not None
    assert call.max_duration_seconds == 600  # the agent's cap wins over the workspace
    assert call.metadata_ == {
        "billed": True,
        "recording_enabled": False,
        "recording_status": "disabled",
        "recording_retention_days": 30,
    }
    assert call.voice_config == {"voice_id": "v1", "language": "fr"}

    events = (await async_session.execute(select(CallEvent))).scalars().all()
    assert [e.payload for e in events] == [{"from": "queued", "to": "ringing"}]
    received = await _deliveries(async_session, "call.received")
    assert len(received) == 1
    assert received[0].payload["data"] == {
        "id": str(call.id),
        "status": "ringing",
        "direction": "inbound",
        "from": CALLER,
        "to": DIALED,
        "agent_id": str(agent.id),
    }

    md = outcome.metadata
    assert md["call_id"] == call.id
    assert md["organization_id"] == str(org)
    assert md["direction"] == "inbound"
    assert md["system_prompt"] == "Book appointments."
    assert md["first_message"] == "How can I help?"
    assert md["ai_disclosure"] is True
    assert md["ai_disclosure_line"] == "You reached {org}. I am an AI."
    # The agent's setting, off by default.
    assert md["follow_caller_language"] is False
    assert md["org_name"] == "Acme Dental"
    assert md["tools"] == ["end_call"]
    assert md["handover_targets"] == []
    assert md["max_duration_seconds"] == 600
    assert md["handover_max_duration_seconds"] == 1800  # the default: 30 minutes
    assert md["voice_config"] == {"voice_id": "v1", "language": "fr"}
    assert md["llm"] is None


async def test_agent_line_beats_workspace_line_and_workspace_cap_applies(
    async_session,
) -> None:
    org, agent, _number = await _seed(async_session)
    agent.ai_disclosure_line = "Agent line for {org}."
    agent.ai_disclosure_line_tells_recording = True
    agent.max_duration_seconds = None
    async_session.add(
        OrganizationCallSettings(
            organization_id=org, max_duration_seconds=120, ai_disclosure_line="WS."
        )
    )
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Accepted)
    assert outcome.metadata["ai_disclosure_line"] == "Agent line for {org}."
    # The flag comes from the row whose line is spoken.
    assert outcome.metadata[LINE_TELLS_RECORDING] is True
    assert outcome.metadata["max_duration_seconds"] == 120


@pytest.mark.parametrize("blank", ["", "   ", "\u00a0", "\u0085"])
async def test_blank_agent_line_falls_back_to_workspace_line(
    async_session, blank
) -> None:
    org, agent, _number = await _seed(async_session)
    agent.ai_disclosure_line = blank
    # A stale flag on a blank agent line never reaches the workspace line.
    agent.ai_disclosure_line_tells_recording = True
    async_session.add(
        OrganizationCallSettings(organization_id=org, ai_disclosure_line="WS.")
    )
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Accepted)
    assert outcome.metadata["ai_disclosure_line"] == "WS."
    assert outcome.metadata[LINE_TELLS_RECORDING] is False


@pytest.mark.parametrize("blank", ["", "   ", "\u00a0", "\u0085"])
async def test_blank_workspace_line_counts_as_not_set(async_session, blank) -> None:
    org, agent, _number = await _seed(async_session)
    agent.ai_disclosure_line = "  "
    async_session.add(
        OrganizationCallSettings(organization_id=org, ai_disclosure_line=blank)
    )
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Accepted)
    assert outcome.metadata["ai_disclosure_line"] is None


@pytest.mark.parametrize("blank", ["", "   ", "\u00a0", "\u0085"])
async def test_blank_agent_greeting_reaches_the_call_as_none(
    async_session, blank
) -> None:
    _org, agent, _number = await _seed(async_session)
    agent.first_message = blank
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Accepted)
    assert outcome.metadata["first_message"] is None


async def test_service_default_cap_when_nothing_is_set(async_session) -> None:
    _org, agent, _number = await _seed(async_session)
    agent.max_duration_seconds = None
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Accepted)
    assert outcome.metadata["max_duration_seconds"] == 300
    assert outcome.metadata["ai_disclosure_line"] is None


async def test_agent_that_does_not_answer_calls_counts_as_no_agent(
    async_session,
) -> None:
    _org, agent, _number = await _seed(async_session)
    agent.voice_enabled = False
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "no_agent"


async def test_inbound_call_snapshots_recording_retention(async_session):
    org, _, _ = await _seed(async_session)
    workspace = OrganizationCallSettings(
        organization_id=org,
        recording_enabled=True,
        recording_retention_days=30,
    )
    async_session.add(workspace)
    await async_session.commit()
    result = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(result, inbound_calls.Accepted)
    call = (
        await async_session.execute(select(Call).where(Call.organization_id == org))
    ).scalar_one()
    assert call.metadata_["recording_retention_days"] == 30
    workspace.recording_retention_days = 7
    await async_session.commit()
    await async_session.refresh(call)
    assert call.metadata_["recording_retention_days"] == 30


async def test_org_name_comes_from_the_organizations_table(
    async_session, monkeypatch
) -> None:
    async def fail(_org: str) -> str | None:
        raise AssertionError("hail.so must not be asked when the row has a name")

    org = uuid.uuid4()
    await async_session.execute(
        text("INSERT INTO organizations (id, name) VALUES (:id, :name)"),
        {"id": org, "name": "  Acme Dental  "},
    )
    await async_session.commit()
    monkeypatch.setattr(inbound_calls, "fetch_organization_name", fail)
    assert await inbound_calls.organization_name(org) == "Acme Dental"


async def test_org_name_falls_back_to_hail_so_without_a_row(async_session) -> None:
    assert await inbound_calls.organization_name(uuid.uuid4()) == "Acme Dental"


async def test_org_name_falls_back_to_hail_so_when_the_db_fails(monkeypatch) -> None:
    def broken():
        raise OSError("db down")

    monkeypatch.setattr(inbound_calls, "session_scope", broken)
    assert await inbound_calls.organization_name(uuid.uuid4()) == "Acme Dental"


async def test_pbx_call_answers_with_normalized_caller(async_session) -> None:
    await _pbx_seed(async_session)
    out = await inbound_calls.open_inbound_call(
        async_session, _attrs(caller="4155550199", trunk_id="ST_in_pbx")
    )
    assert isinstance(out, inbound_calls.Accepted)
    assert out.metadata["from_e164"] == "+14155550199"
    call = await async_session.get(Call, out.metadata["call_id"])
    assert call.from_e164 == "+14155550199"


async def test_pbx_call_from_extension_keeps_digits(async_session) -> None:
    await _pbx_seed(async_session)
    out = await inbound_calls.open_inbound_call(
        async_session, _attrs(caller="101", trunk_id="ST_in_pbx")
    )
    assert out.metadata["from_e164"] == "101"
    # The voicebot says an extension caller's digits only on such a call.
    assert out.metadata["pbx"] is True


async def test_logs_name_the_call_never_the_caller(async_session, caplog) -> None:
    """The answered and refused log lines carry the call_id; the caller's
    number stays on the call row, never in a log line."""
    caller = "+14155550198"
    _org, agent, _number = await _seed(async_session)
    with caplog.at_level("INFO", logger="hailhq.core.inbound_calls"):
        answered = await inbound_calls.open_inbound_call(
            async_session, _attrs(caller=caller)
        )
        agent.voice_enabled = False
        await async_session.commit()
        refused = await inbound_calls.open_inbound_call(
            async_session, _attrs(caller=caller, provider_call_sid="sip-2")
        )
    assert isinstance(answered, inbound_calls.Accepted)
    assert isinstance(refused, inbound_calls.Rejected)
    assert refused.reason == "no_agent"
    text = caplog.text
    assert f"call_id={answered.metadata['call_id']}" in text
    assert f"call_id={refused.call_id}" in text
    assert caller[1:] not in text


async def test_refused_pbx_call_row_uses_normalized_caller(async_session) -> None:
    await _pbx_seed(async_session)
    out = await inbound_calls.open_inbound_call(
        async_session, _attrs(caller="4155550199", trunk_id="ST_in_tw")
    )
    assert isinstance(out, inbound_calls.Rejected)
    call = await async_session.get(Call, out.call_id)
    assert call.from_e164 == "+14155550199"


async def test_carrier_call_caller_still_gets_plus(async_session) -> None:
    await _seed(async_session)
    out = await inbound_calls.open_inbound_call(
        async_session, _attrs(caller="14155550199")
    )
    assert out.metadata["from_e164"] == "+14155550199"
    assert out.metadata["pbx"] is False


async def test_refused_call_of_deleted_connection_keeps_extension(
    async_session,
) -> None:
    _org, _agent, number = await _pbx_seed(async_session)
    conn = await async_session.get(SipConnection, number.sip_connection_id)
    conn.deleted_at = datetime.now(timezone.utc)
    await async_session.commit()
    out = await inbound_calls.open_inbound_call(
        async_session, _attrs(caller="101", trunk_id="ST_in_pbx")
    )
    assert isinstance(out, inbound_calls.Rejected)
    call = await async_session.get(Call, out.call_id)
    assert call.from_e164 == "101"


async def _handover_contacts(session, org, agent) -> None:
    """One contact with a phone, one with only an extension."""
    phone = Contact(organization_id=org, name="Sam Lee", phone_e164="+14155550123")
    ext = Contact(organization_id=org, name="Front desk", extension="800")
    session.add_all([phone, ext])
    await session.flush()
    session.add_all(
        [
            AgentHandoverContact(
                agent_id=agent.id, contact_id=phone.id, note="Sales", position=0
            ),
            AgentHandoverContact(
                agent_id=agent.id, contact_id=ext.id, note="Desk", position=1
            ),
        ]
    )
    await session.commit()


async def test_pbx_call_offers_phone_and_extension_targets(async_session) -> None:
    org, agent, _ = await _pbx_seed(async_session, outbound_trunk_id="ST_out_pbx")
    await _handover_contacts(async_session, org, agent)
    out = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_pbx")
    )
    labels = [t["label"] for t in out.metadata["handover_targets"]]
    assert labels == ["Sam Lee", "Front desk"]


async def test_answer_only_pbx_call_offers_no_handover(async_session) -> None:
    """A phone system that only answers has no address for the second leg:
    every handover would fail, so the agent is offered none."""
    org, agent, _ = await _pbx_seed(async_session)
    await _handover_contacts(async_session, org, agent)
    out = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_pbx")
    )
    assert isinstance(out, inbound_calls.Accepted)
    assert out.metadata["handover_targets"] == []


# Ownership check, inbound side.


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def attrs(**over) -> inbound_calls.SipAttributes:
    return _attrs(**over)


@pytest.fixture(autouse=True)
def secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check code hash is keyed from HAIL_PROVIDER_SECRET_KEY."""
    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())


@pytest.fixture()
async def unverified_number(async_session):
    """``+14155550100`` on a connection whose inbound trunk is ``ST_in_pbx``."""
    _org, _agent, number = await _pbx_seed(
        async_session, provisioning_state="unverified"
    )
    return number


@pytest.fixture()
def seed_check_call(async_session):
    async def seed(
        number,
        status,
        requested_at,
        code="482913",
        number_id=None,
        from_pool=True,
        to_e164=None,
    ):
        pool = PhoneNumber(
            organization_id=None if from_pool else number.organization_id,
            is_pool=from_pool,
            e164="+14155550199",
            country_code="US",
            number_type="local",
            provider="twilio",
            provisioning_state="active",
        )
        async_session.add(pool)
        await async_session.flush()
        terminal = status in ("completed", "failed", "busy", "no_answer", "canceled")
        metadata = {CHECK_CALL_META: str(number_id or number.id)}
        if code is not None:
            metadata[CHECK_CODE_META] = hash_check_code(code)
        call = Call(
            organization_id=number.organization_id,
            from_number_id=pool.id,
            from_e164=pool.e164,
            to_e164=to_e164 or number.e164,
            direction="outbound",
            status=status,
            end_reason="user_unavailable" if terminal else None,
            voice_config={},
            requested_at=requested_at,
            metadata_=metadata,
        )
        async_session.add(call)
        await async_session.commit()
        return call

    return seed


@pytest.fixture()
def last_check_event(async_session):
    async def last(check):
        return (
            await async_session.execute(
                select(CallEvent)
                .where(
                    CallEvent.call_id == check.id, CallEvent.kind == CHECK_EVENT_KIND
                )
                .order_by(CallEvent.occurred_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    return last


async def check_events(session, check) -> list[dict]:
    rows = (
        await session.execute(
            select(CallEvent.payload)
            .where(CallEvent.call_id == check.id, CallEvent.kind == CHECK_EVENT_KIND)
            .order_by(CallEvent.occurred_at)
        )
    ).scalars()
    return list(rows)


async def count_rows(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model))


async def test_check_arrival_on_connection_trunk_does_not_activate_yet(
    async_session, unverified_number, seed_check_call, last_check_event
):
    check = await seed_check_call(
        unverified_number, status="ringing", requested_at=utcnow()
    )
    out = await open_inbound_call(
        async_session, attrs(dialed="+14155550100", trunk_id="ST_in_pbx")
    )
    assert out == CheckArrived(unverified_number.id, check.id)
    assert unverified_number.provisioning_state == "unverified"
    assert (await last_check_event(check)).payload == {"outcome": "arrived"}


async def test_right_code_activates(
    async_session, unverified_number, seed_check_call, last_check_event
):
    check = await seed_check_call(
        unverified_number, status="in_progress", requested_at=utcnow()
    )
    assert (
        await finish_check(
            async_session,
            CheckArrived(unverified_number.id, check.id),
            "482913",
            now=NOW,
        )
        is True
    )
    assert unverified_number.provisioning_state == "active"
    assert unverified_number.acquired_at == NOW
    assert (await last_check_event(check)).payload == {"outcome": "passed"}


@pytest.mark.parametrize("digits", ["000000", "", "48291"])
async def test_wrong_or_missing_code_does_not_activate(
    async_session, unverified_number, seed_check_call, last_check_event, digits
):
    check = await seed_check_call(
        unverified_number, status="in_progress", requested_at=utcnow()
    )
    assert (
        await finish_check(
            async_session, CheckArrived(unverified_number.id, check.id), digits, now=NOW
        )
        is False
    )
    assert unverified_number.provisioning_state == "unverified"
    assert (await last_check_event(check)).payload == {"outcome": "code_not_received"}


async def test_check_arrival_on_other_trunk_does_not_activate(
    async_session, unverified_number, seed_check_call, last_check_event
):
    check = await seed_check_call(
        unverified_number, status="ringing", requested_at=utcnow()
    )
    out = await open_inbound_call(
        async_session, attrs(dialed="+14155550100", trunk_id="ST_in_shared")
    )
    assert out == Rejected("pbx_check_wrong_trunk")
    assert unverified_number.provisioning_state == "unverified"
    assert (await last_check_event(check)).payload == {"outcome": "not_authenticated"}


async def test_check_arrival_on_the_right_trunk_after_a_wrong_one(
    async_session, unverified_number, seed_check_call, last_check_event
):
    """A wrong-trunk INVITE does not end the check: the right one still
    arrives and its code still counts."""
    check = await seed_check_call(
        unverified_number, status="ringing", requested_at=utcnow()
    )
    wrong = await open_inbound_call(
        async_session, attrs(dialed="+14155550100", trunk_id="ST_in_shared")
    )
    assert wrong == Rejected("pbx_check_wrong_trunk")
    right = await open_inbound_call(
        async_session, attrs(dialed="+14155550100", trunk_id="ST_in_pbx")
    )
    assert right == CheckArrived(unverified_number.id, check.id)
    assert (await last_check_event(check)).payload == {"outcome": "arrived"}


async def test_check_arrival_without_trunk_id_does_not_activate(
    async_session, unverified_number, seed_check_call, last_check_event
):
    check = await seed_check_call(
        unverified_number, status="ringing", requested_at=utcnow()
    )
    out = await open_inbound_call(async_session, attrs(trunk_id=""))
    assert out == Rejected("pbx_check_wrong_trunk")
    assert (await last_check_event(check)).payload == {"outcome": "not_authenticated"}


async def test_check_arrival_on_deleted_connection_does_not_activate(
    async_session, unverified_number, seed_check_call, last_check_event
):
    check = await seed_check_call(
        unverified_number, status="ringing", requested_at=utcnow()
    )
    conn = await async_session.get(SipConnection, unverified_number.sip_connection_id)
    conn.deleted_at = utcnow()
    await async_session.commit()
    out = await open_inbound_call(async_session, attrs(trunk_id="ST_in_pbx"))
    assert out == Rejected("pbx_check_wrong_trunk")
    assert (await last_check_event(check)).payload == {"outcome": "not_authenticated"}


async def test_arrival_without_check_in_flight_is_dropped(
    async_session, unverified_number
):
    out = await open_inbound_call(
        async_session, attrs(dialed="+14155550100", trunk_id="ST_in_pbx")
    )
    assert out == Rejected("unknown_number")
    assert unverified_number.provisioning_state == "unverified"
    assert await count_rows(async_session, Call) == 0


async def test_arrival_after_window_is_dropped(
    async_session, unverified_number, seed_check_call
):
    check = await seed_check_call(
        unverified_number,
        status="ringing",
        requested_at=utcnow() - CHECK_WINDOW - timedelta(seconds=1),
    )
    out = await open_inbound_call(
        async_session, attrs(dialed="+14155550100", trunk_id="ST_in_pbx")
    )
    assert out == Rejected("unknown_number")
    assert await check_events(async_session, check) == []


async def test_arrival_for_finished_check_is_dropped(
    async_session, unverified_number, seed_check_call
):
    check = await seed_check_call(
        unverified_number, status="no_answer", requested_at=utcnow()
    )
    out = await open_inbound_call(
        async_session, attrs(dialed="+14155550100", trunk_id="ST_in_pbx")
    )
    assert out == Rejected("unknown_number")
    assert await check_events(async_session, check) == []


async def test_check_counts_one_code_per_check_call(
    async_session, unverified_number, seed_check_call
):
    """A second INVITE during the same check is not a second guess."""
    check = await seed_check_call(
        unverified_number, status="in_progress", requested_at=utcnow()
    )
    arrived = CheckArrived(unverified_number.id, check.id)
    assert await finish_check(async_session, arrived, "000000", now=NOW) is False
    assert await finish_check(async_session, arrived, "482913", now=NOW) is False
    assert unverified_number.provisioning_state == "unverified"
    assert await check_events(async_session, check) == [
        {"outcome": "code_not_received"}
    ]


async def test_a_passed_check_is_not_counted_twice(
    async_session, unverified_number, seed_check_call
):
    check = await seed_check_call(
        unverified_number, status="in_progress", requested_at=utcnow()
    )
    arrived = CheckArrived(unverified_number.id, check.id)
    assert await finish_check(async_session, arrived, "482913", now=NOW) is True
    later = NOW + timedelta(seconds=5)
    assert await finish_check(async_session, arrived, "482913", now=later) is False
    assert unverified_number.acquired_at == NOW
    assert await check_events(async_session, check) == [{"outcome": "passed"}]


async def test_right_code_never_activates_a_removed_number(
    async_session, unverified_number, seed_check_call
):
    check = await seed_check_call(
        unverified_number, status="in_progress", requested_at=utcnow()
    )
    unverified_number.provisioning_state = "released"
    unverified_number.released_at = utcnow()
    await async_session.commit()
    arrived = CheckArrived(unverified_number.id, check.id)
    assert await finish_check(async_session, arrived, "482913", now=NOW) is False
    assert unverified_number.provisioning_state == "released"
    assert unverified_number.acquired_at is None


async def test_right_code_of_another_numbers_check_does_not_activate(
    async_session, unverified_number, seed_check_call
):
    check = await seed_check_call(
        unverified_number,
        status="in_progress",
        requested_at=utcnow(),
        number_id=uuid.uuid4(),
    )
    arrived = CheckArrived(unverified_number.id, check.id)
    assert await finish_check(async_session, arrived, "482913", now=NOW) is False
    assert unverified_number.provisioning_state == "unverified"


async def test_check_call_without_code_hash_does_not_activate(
    async_session, unverified_number, seed_check_call, last_check_event
):
    check = await seed_check_call(
        unverified_number, status="in_progress", requested_at=utcnow(), code=None
    )
    arrived = CheckArrived(unverified_number.id, check.id)
    assert await finish_check(async_session, arrived, "482913", now=NOW) is False
    assert unverified_number.provisioning_state == "unverified"
    assert (await last_check_event(check)).payload == {"outcome": "code_not_received"}


async def test_customer_call_with_forged_check_metadata_is_not_a_check(
    async_session, unverified_number, seed_check_call
):
    """A call from the customer's own number carrying check keys (and a hash
    of a code the customer chose) never passes the check."""
    forged = await seed_check_call(
        unverified_number,
        status="in_progress",
        requested_at=utcnow(),
        code="123456",
        from_pool=False,
    )
    out = await open_inbound_call(async_session, attrs(trunk_id="ST_in_pbx"))
    assert out == Rejected("unknown_number")
    arrived = CheckArrived(unverified_number.id, forged.id)
    assert await finish_check(async_session, arrived, "123456", now=NOW) is False
    assert unverified_number.provisioning_state == "unverified"
    assert await check_events(async_session, forged) == []


async def test_call_to_another_number_is_not_a_check(
    async_session, unverified_number, seed_check_call
):
    other = await seed_check_call(
        unverified_number,
        status="in_progress",
        requested_at=utcnow(),
        to_e164="+14155550142",
    )
    out = await open_inbound_call(async_session, attrs(trunk_id="ST_in_pbx"))
    assert out == Rejected("unknown_number")
    arrived = CheckArrived(unverified_number.id, other.id)
    assert await finish_check(async_session, arrived, "482913", now=NOW) is False
    assert unverified_number.provisioning_state == "unverified"


async def test_check_without_secret_key_never_activates(
    async_session, unverified_number, seed_check_call, monkeypatch
):
    check = await seed_check_call(
        unverified_number, status="in_progress", requested_at=utcnow()
    )
    monkeypatch.setattr(settings, "hail_provider_secret_key", "")
    arrived = CheckArrived(unverified_number.id, check.id)
    assert await finish_check(async_session, arrived, "482913", now=NOW) is False
    assert unverified_number.provisioning_state == "unverified"


async def test_shared_trunk_is_accepted_while_numbers_move(
    async_session, monkeypatch
) -> None:
    """A carrier with its own trunk: a number not moved yet still arrives on
    the shared trunk and is answered; another carrier's trunk is refused."""
    monkeypatch.setattr(settings, "livekit_sip_inbound_trunk_id", "ST_shared")
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "ST_in_tw")
    await _seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_shared")
    )
    assert isinstance(outcome, inbound_calls.Accepted)


async def test_another_carriers_trunk_is_refused_while_numbers_move(
    async_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "livekit_sip_inbound_trunk_id", "ST_shared")
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", "ST_in_tw")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_inbound_trunk_id", "ST_in_tx")
    await _seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_tx")
    )
    assert isinstance(outcome, inbound_calls.Rejected)


SECRET = "s3cr3t-value-for-tests_0123456789abcdef"


async def test_twilio_call_with_the_secret_is_answered(
    async_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    await _seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(sip_secret=SECRET)
    )
    assert isinstance(outcome, inbound_calls.Accepted)


@pytest.mark.parametrize("sent", ["", "wrong", SECRET[:-1], "é" * 40])
async def test_twilio_call_without_the_secret_is_refused(
    async_session, monkeypatch, caplog, sent
) -> None:
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    await _seed(async_session)
    with caplog.at_level("INFO", logger="hailhq.core.inbound_calls"):
        outcome = await inbound_calls.open_inbound_call(
            async_session, _attrs(sip_secret=sent)
        )
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "bad_secret"
    assert outcome.call_id is None
    # Maybe forged: nothing in the customer's call log, no webhook.
    assert (await async_session.execute(select(Call))).scalars().all() == []
    assert (await async_session.execute(select(CallEvent))).scalars().all() == []
    assert await _deliveries(async_session, "call.failed") == []
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    why = "wrong" if sent else "missing"
    assert warnings == [
        f"inbound call to {DIALED} refused: X-Hail-Secret header {why} (carrier=twilio)"
    ]
    assert not any(SECRET in r.getMessage() for r in caplog.records)
    assert SECRET not in repr(_attrs(sip_secret=SECRET))


@pytest.mark.parametrize(
    ("trunk_id", "capabilities"),
    [("ST_in_tw", ["sms"]), ("ST_in_tx", ["voice", "sms"])],
    ids=["no_voice", "wrong_trunk"],
)
async def test_secret_is_checked_before_the_trunk_and_voice_refusals(
    async_session, monkeypatch, trunk_id, capabilities
) -> None:
    """A forged call to a Twilio number that would be refused anyway writes
    no failed row either: the secret check runs first."""
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    await _seed(async_session, capabilities=capabilities)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id=trunk_id)
    )
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "bad_secret"
    assert (await async_session.execute(select(Call))).scalars().all() == []


@pytest.fixture(autouse=True)
def fresh_secret_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The once-per-process log state starts empty in every test."""
    monkeypatch.setattr(inbound_calls, "_secret_off_logged", False)
    monkeypatch.setattr(inbound_calls, "_shared_hint_logged", set())


SHARED_HINT = (
    f"inbound call to {DIALED}: Twilio number still on the shared trunk; move "
    "it (scripts/ops/sip_trunks.py move --carrier twilio)"
)


async def test_twilio_number_on_the_shared_trunk_says_move_it(
    async_session, monkeypatch, caplog
) -> None:
    """The shared trunk does not map the header: the call is refused, and
    after the failed compare the log says (once per number, at INFO) that
    the number must move to the Twilio trunk."""
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    monkeypatch.setattr(settings, "livekit_sip_inbound_trunk_id", "ST_shared")
    await _seed(async_session)
    with caplog.at_level("INFO", logger="hailhq.core.inbound_calls"):
        for _ in range(2):
            outcome = await inbound_calls.open_inbound_call(
                async_session, _attrs(trunk_id="ST_shared")
            )
            assert isinstance(outcome, inbound_calls.Rejected)
            assert outcome.reason == "bad_secret"
            # A real call here carries no secret either, so it cannot be told
            # from a forged one: no row, only the ops hint.
            assert outcome.call_id is None
    assert (await async_session.execute(select(Call))).scalars().all() == []
    assert await _deliveries(async_session, "call.failed") == []
    messages = [(r.levelname, r.getMessage()) for r in caplog.records]
    refused = (
        "WARNING",
        (
            f"inbound call to {DIALED} refused: X-Hail-Secret header missing "
            "(carrier=twilio)"
        ),
    )
    assert messages.count(("INFO", SHARED_HINT)) == 1
    assert messages.count(refused) == 2
    # The hint follows the failed compare.
    assert messages.index(refused) < messages.index(("INFO", SHARED_HINT))


async def test_valid_secret_on_the_shared_trunk_gives_no_move_hint(
    async_session, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    monkeypatch.setattr(settings, "livekit_sip_inbound_trunk_id", "ST_shared")
    await _seed(async_session)
    with caplog.at_level("INFO", logger="hailhq.core.inbound_calls"):
        outcome = await inbound_calls.open_inbound_call(
            async_session, _attrs(trunk_id="ST_shared", sip_secret=SECRET)
        )
    assert isinstance(outcome, inbound_calls.Accepted)
    assert SHARED_HINT not in [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize(
    ("shared", "twilio", "secret", "why"),
    [
        ("", "", SECRET, "is set but no Twilio inbound trunk"),
        ("ST_in_tw", "ST_in_tw", SECRET, "is set but no Twilio inbound trunk"),
        ("", "ST_in_tw", "short&bad", "is not 20 or more letters, digits, - or _"),
    ],
    ids=["no_twilio_trunk", "twilio_is_shared", "malformed"],
)
async def test_secret_that_cannot_work_turns_the_check_off(
    async_session, monkeypatch, caplog, shared, twilio, secret, why
) -> None:
    """Never a startup failure: the check is off, with one ERROR per
    process, and calls go on as without the secret."""
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", secret)
    monkeypatch.setattr(settings, "livekit_sip_inbound_trunk_id", shared)
    monkeypatch.setattr(settings, "livekit_twilio_sip_inbound_trunk_id", twilio)
    await _seed(async_session)
    with caplog.at_level("INFO", logger="hailhq.core.inbound_calls"):
        for i in range(2):
            outcome = await inbound_calls.open_inbound_call(
                async_session,
                _attrs(room_name=f"hail-in-{i}", provider_call_sid=f"sip-call-{i}"),
            )
            # The secret refuses nothing (the trunk check may, with no
            # Twilio trunk at all).
            assert getattr(outcome, "reason", None) != "bad_secret"
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == [f"HAIL_SIP_INBOUND_SECRET {why}: secret check off"]
    assert not any(secret in r.getMessage() for r in caplog.records)


async def test_empty_setting_checks_no_secret(
    async_session, monkeypatch, caplog
) -> None:
    """Self-host default: no secret, no check. The header is still logged as
    present or missing, which the rollout's first test call reads."""
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", "")
    await _seed(async_session)
    with caplog.at_level("INFO", logger="hailhq.core.inbound_calls"):
        outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Accepted)
    assert f"inbound twilio call to {DIALED}: X-Hail-Secret header missing" in [
        r.getMessage() for r in caplog.records
    ]


@pytest.mark.parametrize("carrier", ["telnyx", "didww"])
async def test_other_carriers_need_no_secret(
    async_session, monkeypatch, carrier
) -> None:
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    monkeypatch.setattr(settings, "livekit_didww_sip_inbound_trunk_id", "ST_in_dw")
    trunk = {"telnyx": "ST_in_tx", "didww": "ST_in_dw"}[carrier]
    await _seed(async_session, provider=carrier)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id=trunk)
    )
    assert isinstance(outcome, inbound_calls.Accepted)


async def test_wrong_trunk_keeps_its_failed_row_after_a_valid_secret(
    async_session, monkeypatch
) -> None:
    """Real misrouting (valid secret, wrong trunk) stays visible."""
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    await _seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_tx", sip_secret=SECRET)
    )
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "carrier_route_failed"
    calls = (await async_session.execute(select(Call))).scalars().all()
    assert [c.end_reason for c in calls] == ["carrier_route_failed"]


# Connected (pbx) numbers next to the Twilio secret check: a pbx call is
# authenticated by its connection trunk's digest login, never by the header,
# and only its connection trunk is accepted.


@pytest.mark.parametrize("sent", ["", "wrong"])
async def test_pbx_call_needs_no_twilio_secret(
    async_session, monkeypatch, sent
) -> None:
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    monkeypatch.setattr(settings, "livekit_sip_inbound_trunk_id", "ST_shared")
    await _pbx_seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_pbx", sip_secret=sent)
    )
    assert isinstance(outcome, inbound_calls.Accepted)


async def test_check_arrival_needs_no_twilio_secret(
    async_session, monkeypatch, unverified_number, seed_check_call
) -> None:
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    check = await seed_check_call(
        unverified_number, status="ringing", requested_at=utcnow()
    )
    out = await open_inbound_call(async_session, attrs(trunk_id="ST_in_pbx"))
    assert out == CheckArrived(unverified_number.id, check.id)


@pytest.mark.parametrize("trunk_id", ["ST_shared", "ST_in_tw", "ST_in_tx"])
async def test_pbx_call_on_the_shared_or_a_carrier_trunk_is_refused(
    async_session, monkeypatch, trunk_id
) -> None:
    """The shared trunk is accepted while carrier numbers move, never for a
    connected number: it does not check the connection's login."""
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    monkeypatch.setattr(settings, "livekit_sip_inbound_trunk_id", "ST_shared")
    await _pbx_seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id=trunk_id, sip_secret=SECRET)
    )
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "carrier_route_failed"


async def test_twilio_call_on_a_connection_trunk_still_needs_the_secret(
    async_session, monkeypatch
) -> None:
    """A carrier number reached through a connection trunk: no header, no
    row; with the header, the trunk check refuses it."""
    monkeypatch.setattr(settings, "hail_sip_inbound_secret", SECRET)
    await _seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_pbx")
    )
    assert outcome == Rejected("bad_secret")
    assert (await async_session.execute(select(Call))).scalars().all() == []
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_pbx", sip_secret=SECRET)
    )
    assert isinstance(outcome, inbound_calls.Rejected)
    assert outcome.reason == "carrier_route_failed"


@pytest.mark.parametrize(
    "number_country,raw,expected",
    [
        # A local caller in the national form of the number called.
        ("GB", "02079460018", "+442079460018"),
        ("US", "4155550123", "+14155550123"),
        # A caller from abroad keeps its international prefix.
        ("GB", "0014155550123", "+14155550123"),
        ("GB", "+14155550123", "+14155550123"),
    ],
)
async def test_a_pbx_caller_is_read_with_the_called_numbers_country(
    async_session, number_country, raw, expected
):
    """No connection country: each call uses its own number's country, so one
    connection can hold numbers from several countries."""
    _org, _agent, number = await _pbx_seed(async_session, country_code=number_country)
    caller, _hidden = await inbound_calls._caller_of(async_session, number, raw)
    assert caller == expected


async def test_a_caller_the_called_numbers_country_cannot_read_tries_the_others(
    async_session,
):
    """A UK phone system hosting a US number writes a caller from France with
    the UK international prefix: the connection's GB number reads it."""
    org, _agent, us_number = await _pbx_seed(async_session, country_code="US")
    async_session.add(
        PhoneNumber(
            organization_id=org,
            e164="+442079460018",
            country_code="GB",
            number_type="local",
            capabilities=["voice"],
            provider="pbx",
            sip_connection_id=us_number.sip_connection_id,
            provisioning_state="active",
        )
    )
    await async_session.flush()
    out, _hidden = await inbound_calls._caller_of(
        async_session, us_number, "0033123456789"
    )
    assert out == "+33123456789"


@pytest.mark.parametrize(
    "region,expected",
    # "2079460018" is valid in both: a stated phone system country wins.
    [(None, "+12079460018"), ("GB", "+442079460018")],
)
async def test_a_stated_phone_system_country_is_read_first(
    async_session, region, expected
):
    _org, _agent, number = await _pbx_seed(async_session, country_code="US")
    conn = await async_session.get(SipConnection, number.sip_connection_id)
    conn.default_region = region
    await async_session.flush()
    out, _hidden = await inbound_calls._caller_of(async_session, number, "2079460018")
    assert out == expected


@pytest.mark.parametrize(
    "raw",
    # The number called, as the phone system writes it, and in + form.
    ["4155550100", "+14155550100"],
)
async def test_a_pbx_caller_that_is_the_number_called_is_hidden(async_session, raw):
    """3CX sends its trunk number as the caller by default: every caller would
    look like one person and share call history."""
    _org, _agent, number = await _pbx_seed(async_session)
    out = await inbound_calls._caller_of(async_session, number, raw)
    assert out == (inbound_calls.HIDDEN_CALLER, CALLER_HIDDEN_OWN_NUMBER)


async def test_a_pbx_caller_that_is_another_workspace_number_is_hidden(
    async_session,
):
    org, _agent, number = await _pbx_seed(async_session)
    async_session.add(
        PhoneNumber(
            organization_id=org,
            e164="+14155550142",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="twilio",
            provisioning_state="active",
        )
    )
    await async_session.flush()
    out = await inbound_calls._caller_of(async_session, number, "+14155550142")
    assert out == (inbound_calls.HIDDEN_CALLER, CALLER_HIDDEN_OWN_NUMBER)


async def test_a_pbx_caller_from_another_workspace_or_a_carrier_call_is_kept(
    async_session,
):
    _org, _agent, number = await _pbx_seed(async_session)
    async_session.add(
        PhoneNumber(
            organization_id=uuid.uuid4(),
            e164="+14155550143",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="twilio",
            provisioning_state="active",
        )
    )
    await async_session.flush()
    out = await inbound_calls._caller_of(async_session, number, "+14155550143")
    assert out == ("+14155550143", None)
    # The guard is for phone systems only: a carrier caller stays as sent.
    carrier = await _seed(async_session, org=uuid.uuid4(), e164="+14155550144")
    carrier_number = carrier[2]
    out = await inbound_calls._caller_of(async_session, carrier_number, "+14155550144")
    assert out == ("+14155550144", None)


@pytest.mark.parametrize("state", ["failed", "pending", "unverified"])
async def test_a_number_that_is_not_active_is_not_the_workspace_number(
    async_session, state
):
    """A failed order, an order still in progress, and a connected number
    whose ownership check has not passed may belong to someone else: their
    owner is a real caller."""
    org, _agent, number = await _pbx_seed(async_session)
    async_session.add(
        PhoneNumber(
            organization_id=org,
            e164="+14155550145",
            country_code="US",
            number_type="local",
            capabilities=["voice"],
            provider="twilio",
            provisioning_state=state,
        )
    )
    await async_session.flush()
    out = await inbound_calls._caller_of(async_session, number, "+14155550145")
    assert out == ("+14155550145", None)


async def test_a_hidden_caller_says_why_on_the_call_and_its_webhook(async_session):
    """The customer can tell a caller their phone system replaced from a
    caller who withheld their number."""
    await _pbx_seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(caller=DIALED, trunk_id="ST_in_pbx")
    )
    assert isinstance(outcome, inbound_calls.Accepted)
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.from_e164 == inbound_calls.HIDDEN_CALLER
    assert call.caller_hidden_reason == CALLER_HIDDEN_OWN_NUMBER
    assert CallResponse.model_validate(call).caller_hidden_reason == (
        CALLER_HIDDEN_OWN_NUMBER
    )
    (delivery,) = await _deliveries(async_session, "call.received")
    assert delivery.payload["data"]["caller_hidden_reason"] == (
        CALLER_HIDDEN_OWN_NUMBER
    )


async def test_a_refused_call_with_a_hidden_caller_says_why(async_session):
    await _pbx_seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(caller=DIALED, trunk_id="ST_in_tw")
    )
    assert isinstance(outcome, inbound_calls.Rejected)
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.status == "failed"
    assert call.caller_hidden_reason == CALLER_HIDDEN_OWN_NUMBER
    (delivery,) = await _deliveries(async_session, "call.failed")
    assert delivery.payload["data"]["caller_hidden_reason"] == (
        CALLER_HIDDEN_OWN_NUMBER
    )


async def test_a_kept_caller_has_no_hidden_reason(async_session):
    await _pbx_seed(async_session)
    outcome = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_pbx")
    )
    assert isinstance(outcome, inbound_calls.Accepted)
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.from_e164 == CALLER
    assert CallResponse.model_validate(call).caller_hidden_reason is None
    (delivery,) = await _deliveries(async_session, "call.received")
    assert "caller_hidden_reason" not in delivery.payload["data"]


@pytest.mark.parametrize(
    ("direction", "value"),
    [
        # Before the key was reserved, POST /calls stored any value under it.
        ("outbound", CALLER_HIDDEN_OWN_NUMBER),
        ("inbound", "vip"),
        ("inbound", 7),
        ("inbound", ["phone_system_sent_own_number"]),
    ],
)
def test_only_a_reason_hail_writes_reads_back(direction, value):
    call = Call(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        from_e164=CALLER,
        to_e164=DIALED,
        direction=direction,
        status="completed",
        voice_config={},
        requested_at=datetime.now(timezone.utc),
        metadata_={"caller_hidden_reason": value},
    )
    assert call.caller_hidden_reason is None
    assert CallResponse.model_validate(call).caller_hidden_reason is None
    assert "caller_hidden_reason" not in call_event_data(call)


@pytest.mark.parametrize("default", [0, -1])
async def test_an_inbound_call_always_has_a_limit(async_session, monkeypatch, default):
    """Every call has a time limit, even when the agent, the workspace and
    the deployment set none."""

    monkeypatch.setattr(settings, "hail_voice_max_duration_seconds", default)
    _, agent, _ = await _seed(async_session)
    agent.max_duration_seconds = None
    await async_session.commit()
    outcome = await inbound_calls.open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, inbound_calls.Accepted)
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.max_duration_seconds == DEFAULT_CALL_LIMIT_SECONDS
    assert outcome.metadata["max_duration_seconds"] == DEFAULT_CALL_LIMIT_SECONDS


# Call flows -------------------------------------------------------------------

# Today's dispatch metadata keys, kept for an agent-first flow.
TODAY_KEYS = {
    "call_id",
    "direction",
    "organization_id",
    "agent_id",
    "from_e164",
    "to_e164",
    "max_duration_seconds",
    "voice_config",
    "system_prompt",
    "llm",
    "first_message",
    "ai_disclosure",
    "ai_disclosure_line",
    "tools",
    "handover_targets",
    "handover_max_duration_seconds",
    "org_name",
}


async def _person(session, org, phone="+14155550161", name="Kai Park") -> Contact:
    contact = Contact(organization_id=org, name=name, phone_e164=phone)
    session.add(contact)
    await session.commit()
    return contact


def _ring(key: str, targets: list[str]) -> FlowNodeIn:
    return FlowNodeIn(
        key=key, kind="ring", ring_seconds=25, answer_check="press_1", targets=targets
    )


async def _save(session, number, flow: FlowIn) -> None:
    await call_flows.replace_flow(session, number, flow)
    await session.commit()


def _ring_first(target: str, **settings_) -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            _ring("ring", [target]),
            FlowNodeIn(key="end", kind="end"),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="ring", kind="next"),
            FlowEdgeIn(from_key="ring", to_key="end", kind="no_answer"),
        ],
        **settings_,
    )


def _agent_then_ring(agent_id, target: str, **settings_) -> FlowIn:
    return FlowIn(
        nodes=[
            FlowNodeIn(key="start", kind="start"),
            FlowNodeIn(key="desk", kind="agent", agent_id=agent_id),
            _ring("people", [target]),
        ],
        edges=[
            FlowEdgeIn(from_key="start", to_key="desk", kind="next"),
            FlowEdgeIn(from_key="desk", to_key="people", kind="handover"),
        ],
        **settings_,
    )


async def test_agent_first_flow_unchanged_metadata(async_session) -> None:
    # A number an older API routed: voice_agent_id and no flow row.
    _org, agent, _number = await _seed(async_session)
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Accepted)
    md = outcome.metadata
    assert TODAY_KEYS <= md.keys()
    assert md["agent_id"] == str(agent.id)
    assert md["flow_step"] == "agent"
    assert md["skip_forward"] is False
    # The agent block of the step carries the same values as the top level.
    block = md["agents"]["agent"]
    for key in TODAY_KEYS - {"call_id", "direction", "organization_id"}:
        if key in block:
            assert block[key] == md[key], key
    assert "handover_ring" not in block


async def test_ring_first_flow_opens_call_without_agent(async_session) -> None:
    org, _agent, number = await _seed(async_session, agent=False)
    person = await _person(async_session, org)
    await _save(async_session, number, _ring_first(str(person.id), language="de"))
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Accepted)
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.status == "ringing"
    assert call.agent_id is None
    assert call.voice_config == {}
    assert call.initial_prompt is None
    assert call.max_duration_seconds == 300  # the service default
    md = outcome.metadata
    assert md["flow_step"] == "ring"
    assert md["agent_id"] is None
    assert md["agents"] == {}
    # No agent yet: the workspace's switch, off by default.
    assert md["follow_caller_language"] is False
    snap = FlowSnapshot.from_meta(md["flow"])
    assert snap.nodes["ring"].targets == (str(person.id),)
    assert snap.language == "de"
    received = await _deliveries(async_session, "call.received")
    assert received[0].payload["data"]["agent_id"] is None


async def test_ring_first_flow_refused_without_funds(async_session) -> None:
    org, _agent, number = await _seed(async_session, credits=0, agent=False)
    person = await _person(async_session, org)
    await _save(async_session, number, _ring_first(str(person.id)))
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Rejected)
    assert outcome.reason == "insufficient_funds"


async def test_ring_first_flow_counts_toward_call_limit(
    async_session, monkeypatch
) -> None:
    org, _agent, number = await _seed(async_session, agent=False)
    person = await _person(async_session, org)
    await _save(async_session, number, _ring_first(str(person.id)))
    seen = []

    async def full(_db, org_id, *, caller=None, lock=True):
        seen.append(org_id)
        return CallLimit(1, CallEndReason.TOO_MANY_CALLS)

    monkeypatch.setattr(inbound_calls, "call_limit_reached", full)
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Rejected)
    assert outcome.reason == "too_many_calls"
    assert seen == [org]


async def test_end_first_flow_is_refused_no_agent(async_session) -> None:
    _org, _agent, number = await _seed(async_session, agent=False)
    await _save(
        async_session,
        number,
        FlowIn(
            nodes=[
                FlowNodeIn(key="start", kind="start"),
                FlowNodeIn(key="end", kind="end"),
            ],
            edges=[FlowEdgeIn(from_key="start", to_key="end", kind="next")],
        ),
    )
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Rejected)
    assert outcome.reason == "no_agent"


async def test_flow_snapshot_in_metadata_matches_saved_version(async_session) -> None:
    org, agent, number = await _seed(async_session)
    person = await _person(async_session, org)
    await _save(async_session, number, _agent_then_ring(agent.id, str(person.id)))
    await _save(async_session, number, _agent_then_ring(agent.id, str(person.id)))
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Accepted)
    snap = FlowSnapshot.from_meta(outcome.metadata["flow"])
    assert snap.version == 2
    assert outcome.metadata["flow_step"] == "desk"
    assert set(outcome.metadata["agents"]) == {"desk"}


async def test_handover_ring_targets_replace_agent_contacts(async_session) -> None:
    org, agent, number = await _seed(async_session)
    linked = await _person(async_session, org, "+14155550171", "Sam Lee")
    async_session.add(
        AgentHandoverContact(
            agent_id=agent.id, contact_id=linked.id, note="Billing", position=0
        )
    )
    person = await _person(async_session, org)
    async_session.add(
        PhoneCheck(
            organization_id=org,
            phone_e164=person.phone_e164,
            method="sms",
            verified_at=NOW,
        )
    )
    await _save(async_session, number, _agent_then_ring(agent.id, str(person.id)))
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Accepted)
    md = outcome.metadata
    assert [t["contact_id"] for t in md["handover_targets"]] == [str(person.id)]
    assert md["agents"]["desk"]["handover_ring"] == {
        "key": "people",
        "ring_seconds": 25,
        "answer_check": "press_1",
        "targets": [str(person.id)],
    }
    assert md["handover_ring"] == md["agents"]["desk"]["handover_ring"]


async def test_skip_forward_when_caller_is_forwarding_hail_number(
    async_session,
) -> None:
    org, _agent, number = await _seed(async_session, agent=False)
    person = await _person(async_session, org)
    await _save(async_session, number, _ring_first(str(person.id)))
    # The caller is another live Hail number whose own flow forwards.
    other_org, _, other = await _seed(async_session, agent=False, e164=CALLER)
    other_person = await _person(async_session, other_org)
    await _save(async_session, other, _ring_first(str(other_person.id)))
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Accepted)
    assert outcome.metadata["skip_forward"] is True


async def test_recording_on_flow_overrides_agent_off(async_session, monkeypatch):
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    org, agent, number = await _seed(async_session)
    agent.recording_enabled = False
    person = await _person(async_session, org)
    await _save(
        async_session,
        number,
        _agent_then_ring(agent.id, str(person.id), recording_enabled=True),
    )
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Accepted)
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.metadata_["recording_enabled"] is True


async def test_ring_first_without_flow_recording_records_nothing(
    async_session, monkeypatch
):
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    org, _agent, number = await _seed(async_session, agent=False)
    person = await _person(async_session, org)
    await _save(async_session, number, _ring_first(str(person.id)))
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Accepted)
    call = (await async_session.execute(select(Call))).scalar_one()
    assert call.metadata_["recording_enabled"] is False


@pytest.mark.parametrize("workspace", [None, True, False])
async def test_agent_first_recording_none_follows_workspace(
    async_session, monkeypatch, workspace
):
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    org, agent, _number = await _seed(async_session)
    assert agent.recording_enabled is None
    if workspace is not None:
        async_session.add(
            OrganizationCallSettings(organization_id=org, recording_enabled=workspace)
        )
        await async_session.commit()
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Accepted)
    call = (await async_session.execute(select(Call))).scalar_one()
    # No workspace choice means on (recordings.recording_enabled).
    assert call.metadata_["recording_enabled"] is (workspace is not False)


# --- start_agent_step: ring -> agent --------------------------------------


async def _ring_then_agent_call(session, **agent_over):
    org, agent, number = await _seed(session)
    for key, value in agent_over.items():
        setattr(agent, key, value)
    call = Call(
        organization_id=org,
        to_number_id=number.id,
        direction="inbound",
        from_e164=CALLER,
        to_e164=DIALED,
        status="in_progress",
        provider="twilio",
        voice_config={},
        max_duration_seconds=300,
        started_at=datetime.now(timezone.utc) - timedelta(seconds=40),
        answered_at=datetime.now(timezone.utc) - timedelta(seconds=40),
        metadata_={"recording_enabled": False, "recording_status": "disabled"},
    )
    session.add(call)
    await session.commit()
    return call, agent


async def test_start_agent_step_sets_agent_and_limit(async_session) -> None:
    call, agent = await _ring_then_agent_call(async_session)
    block = await inbound_calls.start_agent_step(async_session, call.id, agent.id)
    assert block is not None
    assert block["agent_id"] == str(agent.id)
    assert block["voice_config"] == {"voice_id": "v1", "language": "fr"}
    assert block["system_prompt"] == "Book appointments."
    # The snapshot's keys stay those of the job metadata.
    assert "handover_targets" not in block and "org_name" not in block
    # The agent's 600 s count from the call's start: 40 s already rang.
    assert 555 <= block["max_duration_seconds"] <= 560
    await async_session.refresh(call)
    assert call.agent_id == agent.id
    assert call.initial_prompt == "Book appointments."
    assert call.max_duration_seconds == 600


@pytest.mark.parametrize("dials", [0, 1])
async def test_start_agent_step_keeps_the_plan_hold_limit(async_session, dials) -> None:
    call, agent = await _ring_then_agent_call(async_session)
    # Only the plan pays: the call start held the plan minutes for 300 s.
    call.metadata_ = {**call.metadata_, CALL_META_PLAN_ONLY: True}
    async_session.add(
        CallBalanceHold(
            call_id=call.id,
            cents=0,
            hold_until=datetime.now(timezone.utc) + timedelta(minutes=10),
            # A forward ring that dialed meanwhile grew the same hold.
            dials=dials,
        )
    )
    await async_session.commit()
    block = await inbound_calls.start_agent_step(async_session, call.id, agent.id)
    # The hold paid for 300 s from the start, not the agent's 600.
    assert block is not None and block["max_duration_seconds"] <= 260
    await async_session.refresh(call)
    assert call.max_duration_seconds == 300


async def test_start_agent_step_balance_call_with_dial_hold_keeps_agent_limit(
    async_session,
) -> None:
    """A balance-paid call whose forward ring rang nobody: the dial's hold
    row is no plan-only hold, so the agent keeps its own limit."""
    call, agent = await _ring_then_agent_call(async_session)
    async_session.add(
        CallBalanceHold(
            call_id=call.id,
            cents=120,
            hold_until=datetime.now(timezone.utc) + timedelta(minutes=10),
            cents_per_minute=20,
            cents_per_call=5,
            dials=1,
            # The plan paid part of the dial: plan minutes alone do not
            # make a plan-only call.
            plan_minutes=3,
        )
    )
    await async_session.commit()
    block = await inbound_calls.start_agent_step(async_session, call.id, agent.id)
    assert block is not None
    # The agent's 600 s count from the call's start: 40 s already rang.
    assert 555 <= block["max_duration_seconds"] <= 560
    await async_session.refresh(call)
    assert call.max_duration_seconds == 600


async def test_start_agent_step_agent_deleted_is_none(async_session) -> None:
    call, agent = await _ring_then_agent_call(async_session)
    agent.status = "paused"
    await async_session.commit()
    assert (
        await inbound_calls.start_agent_step(async_session, call.id, agent.id) is None
    )
    other = await inbound_calls.start_agent_step(async_session, call.id, uuid.uuid4())
    assert other is None


async def test_start_agent_step_turns_recording_on(async_session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    call, agent = await _ring_then_agent_call(async_session, recording_enabled=True)
    await inbound_calls.start_agent_step(async_session, call.id, agent.id)
    await async_session.refresh(call)
    assert call.metadata_["recording_enabled"] is True
    assert call.metadata_["recording_status"] == "requested"


async def test_start_agent_step_agent_off_keeps_recording_off(
    async_session, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "hail_recording_enabled", True)
    call, agent = await _ring_then_agent_call(async_session, recording_enabled=False)
    await inbound_calls.start_agent_step(async_session, call.id, agent.id)
    await async_session.refresh(call)
    assert call.metadata_["recording_status"] == "disabled"


# --- calls answered from documents ----------------------------------------


@pytest.mark.parametrize(
    ("knowledge", "workspace_on", "document", "flagged"),
    [
        (True, True, "ready", True),
        (True, False, "ready", False),
        (False, True, "ready", False),
        # No document at all: priced like any call.
        (True, True, None, False),
        # A document still being read gives the do-not-guess rule: priced.
        (True, True, "pending", True),
    ],
)
async def test_inbound_call_says_when_its_agent_answers_from_documents(
    async_session, knowledge, workspace_on, document, flagged
) -> None:
    """The voicebot's own check: the agent's knowledge switch and the
    workspace's knowledge base both on, and a document."""
    org, agent, _ = await _seed(async_session)
    agent.knowledge = knowledge
    if workspace_on:
        async_session.add(OrganizationKnowledge(organization_id=org))
    if document is not None:
        await add_document_row(async_session, org, document)
    await async_session.commit()
    outcome = await open_inbound_call(async_session, _attrs())
    assert isinstance(outcome, Accepted)
    call = await async_session.get(Call, outcome.metadata["call_id"])
    assert call is not None
    assert (CALL_META_DOCUMENTS in call.metadata_) is flagged
    if flagged:
        assert call.metadata_[CALL_META_DOCUMENTS] is True


@pytest.mark.parametrize("knowledge", [True, False])
async def test_start_agent_step_flags_an_agent_that_answers_from_documents(
    async_session, knowledge
) -> None:
    call, agent = await _ring_then_agent_call(async_session, knowledge=knowledge)
    async_session.add(OrganizationKnowledge(organization_id=call.organization_id))
    await add_document_row(async_session, call.organization_id)
    await async_session.commit()
    call_id = call.id
    assert await inbound_calls.start_agent_step(async_session, call_id, agent.id)
    async_session.expire_all()
    call = await async_session.get(Call, call_id)
    assert (CALL_META_DOCUMENTS in call.metadata_) is knowledge


async def test_start_agent_step_never_clears_the_documents_flag(
    async_session,
) -> None:
    call, agent = await _ring_then_agent_call(async_session, knowledge=False)
    call.metadata_ = {**call.metadata_, CALL_META_DOCUMENTS: True}
    await async_session.commit()
    call_id = call.id
    assert await inbound_calls.start_agent_step(async_session, call_id, agent.id)
    async_session.expire_all()
    call = await async_session.get(Call, call_id)
    assert call.metadata_[CALL_META_DOCUMENTS] is True


@pytest.mark.parametrize(
    ("agent_follows", "workspace_follows"),
    [(False, True), (True, False), (True, True), (False, False)],
)
def test_an_inbound_agent_follows_the_language_by_its_own_setting(
    agent_follows: bool, workspace_follows: bool
) -> None:
    """An agent's calls use the agent's switch; the workspace switch is for
    calls without an agent."""
    agent = Agent(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        name="Front desk",
        system_prompt="Book appointments.",
        voice_config={},
        ai_disclosure=True,
        follow_caller_language=agent_follows,
    )
    workspace = OrganizationCallSettings(
        organization_id=agent.organization_id,
        follow_caller_language=workspace_follows,
    )
    md = inbound_calls.agent_metadata(agent, workspace, "Acme Dental", [])
    assert md["follow_caller_language"] is agent_follows


# --------------------------------------------------------------------------- #
# The same room again: the process that ran the call died
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("reached", ["first", "second", "removed", None])
async def test_a_taken_over_call_stays_in_its_flow_step(
    async_session, monkeypatch, reached
) -> None:
    """One agent in two steps: a handover rings the people of the step the
    call had reached."""
    _org, agent, _number = await _seed(async_session)
    leg = _attrs()
    opened = await inbound_calls.open_inbound_call(async_session, leg)
    call_id = opened.metadata["call_id"]
    call = await async_session.get(Call, call_id)
    call.status = "in_progress"
    await async_session.commit()
    if reached is not None:
        assert await inbound_calls.start_agent_step(
            async_session, call.id, agent.id, reached
        )
    nodes = {
        key: SnapNode(key=key, kind="agent", agent_id=agent.id)
        for key in ("first", "second")
    }
    snap = FlowSnapshot(1, "en", False, False, nodes, {})
    monkeypatch.setattr(inbound_calls, "snapshot_flow", AsyncMock(return_value=snap))

    again = await inbound_calls.open_inbound_call(async_session, leg)

    assert again.metadata["resumed"] is True
    expected = "second" if reached == "second" else "first"
    assert again.metadata["flow_step"] == expected


async def test_a_taken_over_call_stays_in_the_step_its_flow_starts_with(
    async_session, monkeypatch
) -> None:
    """The steps are stored by key: the agent's first one listed can be a
    later step, with other people to hand over to."""
    _org, agent, _number = await _seed(async_session)
    leg = _attrs()
    opened = await inbound_calls.open_inbound_call(async_session, leg)
    call = await async_session.get(Call, opened.metadata["call_id"])
    call.status = "in_progress"
    await async_session.commit()
    nodes = {
        "a_later": SnapNode(key="a_later", kind="agent", agent_id=agent.id),
        "b_first": SnapNode(key="b_first", kind="agent", agent_id=agent.id),
        "start": SnapNode(key="start", kind="start"),
    }
    snap = FlowSnapshot(1, "en", False, False, nodes, {("start", "next"): "b_first"})
    monkeypatch.setattr(inbound_calls, "snapshot_flow", AsyncMock(return_value=snap))

    again = await inbound_calls.open_inbound_call(async_session, leg)

    assert again.metadata["flow_step"] == "b_first"


@pytest.mark.parametrize("recorded", [True, False])
async def test_a_taken_over_call_is_called_recorded_only_when_it_is(
    async_session, monkeypatch, recorded
) -> None:
    """The flow's recording switch was turned on after the call started: the
    caller of a call that is not recorded is not told that it is."""
    _org, agent, _number = await _seed(async_session)
    leg = _attrs()
    opened = await inbound_calls.open_inbound_call(async_session, leg)
    call = await async_session.get(Call, opened.metadata["call_id"])
    call.status = "in_progress"
    call.metadata_ = {**call.metadata_, "recording_enabled": recorded}
    await async_session.commit()
    nodes = {"agent": SnapNode(key="agent", kind="agent", agent_id=agent.id)}
    snap = FlowSnapshot(1, "en", False, True, nodes, {})
    monkeypatch.setattr(inbound_calls, "snapshot_flow", AsyncMock(return_value=snap))

    again = await inbound_calls.open_inbound_call(async_session, leg)

    assert again.metadata["flow"]["recording_enabled"] is recorded


@pytest.mark.parametrize("sid", ["sip-call-1", None])
async def test_same_room_again_takes_the_live_call_over(async_session, sid) -> None:
    org, agent, _number = await _seed(async_session)
    leg = _attrs(provider_call_sid=sid)
    first = await inbound_calls.open_inbound_call(async_session, leg)
    assert "resumed" not in first.metadata
    call_id = first.metadata["call_id"]
    call = await async_session.get(Call, call_id)
    call.status = "in_progress"
    # The agent was edited and paused after the call started: this call keeps
    # the voice and prompt it started with.
    agent.status = "paused"
    agent.system_prompt = "Something else."
    agent.voice_config = {"voice_id": "v2"}
    # And the balance ran out.
    async_session.add(
        AccountCredit(
            organization_id=org,
            kind="debit",
            channel="credit",
            amount_cents=-10_000,
            source="test",
            ref="test-2",
        )
    )
    await async_session.commit()

    again = await inbound_calls.open_inbound_call(async_session, leg)

    assert isinstance(again, inbound_calls.Accepted)
    md = again.metadata
    assert md["call_id"] == call_id
    assert md["resumed"] is True
    assert md["agent_id"] == str(agent.id)
    assert md["system_prompt"] == "Book appointments."
    assert md["voice_config"] == {"voice_id": "v1", "language": "fr"}
    assert md["max_duration_seconds"] == 600
    assert md["direction"] == "inbound"
    assert len((await async_session.execute(select(Call))).scalars().all()) == 1
    assert len(await _deliveries(async_session, "call.received")) == 1
    assert len((await async_session.execute(select(CallEvent))).scalars().all()) == 1


@pytest.mark.parametrize("flow", ["agent", "none"])
async def test_same_room_goes_on_when_the_ring_first_flow_changed(
    async_session, flow
) -> None:
    """The caller may be talking to the forwarded person: never refused."""
    org, agent, number = await _seed(async_session)
    first = await inbound_calls.open_inbound_call(async_session, _attrs())
    call = await async_session.get(Call, first.metadata["call_id"])
    # The call rang a phone first, so no agent had it.
    call.status, call.agent_id = "in_progress", None
    if flow == "none":
        number.voice_agent_id = None
    settings_row = await async_session.get(OrganizationCallSettings, org)
    if settings_row is None:
        settings_row = OrganizationCallSettings(organization_id=org)
        async_session.add(settings_row)
    settings_row.follow_caller_language = True
    await async_session.commit()

    again = await inbound_calls.open_inbound_call(async_session, _attrs())

    assert isinstance(again, inbound_calls.Accepted)
    md = again.metadata
    assert md["resumed"] is True and md["agent_id"] is None
    # No agent yet: the workspace's switch, like on a new call.
    assert md["follow_caller_language"] is True
    assert md["flow"] is not None
    if flow == "agent":
        assert md["agents"][md["flow_step"]]["agent_id"] == str(agent.id)
    else:
        assert md["flow_step"] is None and md["agents"] == {}


async def test_same_room_after_the_call_ended_is_refused(async_session) -> None:
    await _seed(async_session)
    first = await inbound_calls.open_inbound_call(async_session, _attrs())
    call = await async_session.get(Call, first.metadata["call_id"])
    call.status, call.end_reason = "completed", "normal_hangup"
    await async_session.commit()

    again = await inbound_calls.open_inbound_call(async_session, _attrs())

    assert again == inbound_calls.Rejected("call_over", call.id)
    assert len((await async_session.execute(select(Call))).scalars().all()) == 1


async def test_same_room_still_needs_the_right_trunk(async_session) -> None:
    """A second INVITE cannot take over a live call by naming its room."""
    await _seed(async_session)
    await inbound_calls.open_inbound_call(async_session, _attrs())

    again = await inbound_calls.open_inbound_call(
        async_session, _attrs(trunk_id="ST_in_tx", provider_call_sid="sip-call-2")
    )

    assert isinstance(again, inbound_calls.Rejected)
