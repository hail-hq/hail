"""The send intent check on POST /calls and POST /sms: what the customer
wrote reaches the check, a refusal is a 403 with no row, and every send
logs the check in its audit entry."""

from __future__ import annotations

import ast
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from hailhq.api import deps
from hailhq.core import compliance_gate
from hailhq.core.compliance_gate import add_suppression
from hailhq.core.models import Agent, ApiKey, AuditLog, Call, PhoneCheck, Sms
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import insert_org_and_key
from .test_sms_api import _seed_dedicated_number

TO = "+14155550142"


def _answer(**over) -> dict:
    answer = {
        "is_marketing": False,
        "recipient_requested_contact": "unknown",
        "declared_type_matches": True,
        "reason": "An appointment reminder.",
    }
    answer.update(over)
    return answer


@pytest.fixture()
def model(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(compliance_gate, "text_reader_configured", lambda: True)
    mock = AsyncMock(return_value=_answer())
    monkeypatch.setattr(compliance_gate, "read_text", mock)
    return mock


async def _audit(db: AsyncSession, action: str) -> AuditLog:
    return (
        await db.execute(select(AuditLog).where(AuditLog.action == action))
    ).scalar_one()


async def test_a_sales_call_marked_informational_is_refused(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    add_phone_number,
    model: AsyncMock,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    model.return_value = _answer(is_marketing=True)

    resp = await client.post(
        "/calls",
        json={
            "to": TO,
            "system_prompt": "Offer the spring discount on our software.",
            "first_message": "Hi, do you have a minute?",
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert detail.startswith("This call looks like a marketing message")
    assert "contact support" in detail
    assert (await async_session.execute(select(Call))).scalars().all() == []

    sent = json.loads(model.await_args.kwargs["prompt"])
    assert sent == {
        "instructions": "Offer the spring discount on our software.",
        "opening_line": "Hi, do you have a minute?",
    }
    audit = await _audit(async_session, "call.blocked")
    assert audit.payload["checks"]["intent"]["refused"] == "mislabeled_marketing"


async def test_an_agent_call_is_checked_on_the_agents_instructions(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    model: AsyncMock,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    agent = Agent(
        organization_id=org_id,
        name="Front desk",
        system_prompt="Confirm the patient's cleaning at Northgate Dental.",
        first_message="Hi, this is Northgate Dental.",
        voice_config={},
    )
    async_session.add(agent)
    await async_session.commit()

    resp = await client.post(
        "/calls",
        json={"to": TO, "recipient_consent": True, "agent_id": str(agent.id)},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    assert json.loads(model.await_args.kwargs["prompt"]) == {
        "instructions": "Confirm the patient's cleaning at Northgate Dental.",
        "opening_line": "Hi, this is Northgate Dental.",
    }
    intent = (await _audit(async_session, "call.create")).payload["compliance"][
        "intent"
    ]
    assert intent["checked"] is True
    assert intent["refused"] is None


async def test_a_calls_context_is_checked_with_the_instructions(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    model: AsyncMock,
) -> None:
    """A lead's details sent as ``context`` reach the check as their own
    part, next to the agent's instructions."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    agent = Agent(
        organization_id=org_id,
        name="Lead calls",
        system_prompt="Call new leads for Northgate Dental.",
        voice_config={},
    )
    async_session.add(agent)
    await async_session.commit()

    resp = await client.post(
        "/calls",
        json={
            "to": TO,
            "recipient_consent": True,
            "agent_id": str(agent.id),
            "context": "Sam Lee asked about whitening on the web form.",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    assert json.loads(model.await_args.kwargs["prompt"]) == {
        "instructions": "Call new leads for Northgate Dental.",
        "call_details": "Sam Lee asked about whitening on the web form.",
    }


@pytest.mark.parametrize(
    ("is_marketing", "status", "action"),
    [(False, 201, "call.create"), (True, 403, "call.blocked")],
)
async def test_the_audit_entry_never_holds_a_calls_details(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    model: AsyncMock,
    is_marketing: bool,
    status: int,
    action: str,
) -> None:
    """The audit log outlives the call's content, so it keeps the check's
    facts and never the details of the person called, even when the model
    repeats them."""
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    details = "Sam Lee asked about whitening on the web form."
    model.return_value = _answer(is_marketing=is_marketing, reason=details)

    resp = await client.post(
        "/calls",
        json={
            "to": TO,
            "system_prompt": "Call new leads for Northgate Dental.",
            "context": details,
            "recipient_consent": True,
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == status, resp.text
    payload = (await _audit(async_session, action)).payload
    checks = payload["checks" if is_marketing else "compliance"]
    assert checks["intent"]["is_marketing"] is is_marketing
    stored = json.dumps(payload)
    assert "Sam Lee" not in stored and "whitening" not in stored


async def test_a_marketing_call_with_consent_goes_ahead(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    model: AsyncMock,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    model.return_value = _answer(is_marketing=True)

    resp = await client.post(
        "/calls",
        json={
            "to": TO,
            "system_prompt": "Tell members about this month's offer.",
            "recipient_consent": True,
            "message_type": "marketing",
            "consent_source": "members list sign-up form",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    assert "Declared message type: marketing" in model.await_args.kwargs["system"]


async def test_a_failing_model_lets_the_call_go_and_logs_why(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    model: AsyncMock,
) -> None:
    org_id, _, plain = org_and_key
    await add_phone_number(async_session, org_id)
    model.side_effect = RuntimeError("down")

    resp = await client.post(
        "/calls",
        json={"to": TO, "system_prompt": "Remind them.", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    intent = (await _audit(async_session, "call.create")).payload["compliance"][
        "intent"
    ]
    assert intent["checked"] is False
    assert intent["error"] == "error"


async def test_a_sales_text_marked_informational_is_refused(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    sms_mock,
    model: AsyncMock,
) -> None:
    org_id, _, plain = org_and_key
    await _seed_dedicated_number(async_session, org_id)
    model.return_value = _answer(is_marketing=True)

    resp = await client.post(
        "/sms",
        json={"to": TO, "body": "20% off this weekend!", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"].startswith("This text looks like a marketing message")
    assert json.loads(model.await_args.kwargs["prompt"]) == {
        "text": "20% off this weekend!"
    }
    assert (await async_session.execute(select(Sms))).scalars().all() == []
    sms_mock.send_sms.assert_not_awaited()
    audit = await _audit(async_session, "sms.blocked")
    assert audit.payload["checks"]["intent"]["refused"] == "mislabeled_marketing"


async def test_an_informational_text_is_sent(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    sms_mock,
    model: AsyncMock,
) -> None:
    org_id, _, plain = org_and_key
    await _seed_dedicated_number(async_session, org_id)

    resp = await client.post(
        "/sms",
        json={"to": TO, "body": "Your order shipped.", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    intent = (await _audit(async_session, "sms.create")).payload["compliance"]["intent"]
    assert intent["checked"] is True


@pytest.mark.parametrize(
    "path,body",
    [
        ("/calls", {"system_prompt": "Offer our spring discount."}),
        ("/sms", {"body": "20% off this weekend!"}),
    ],
)
async def test_a_workspace_without_credits_never_reaches_the_model(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    model: AsyncMock,
    path: str,
    body: dict,
    add_phone_number,
) -> None:
    """The model call costs money: the funds check runs first."""
    org_id, _, plain = await insert_org_and_key(
        async_session, org_slug="no-credits", initial_credit_cents=0
    )
    if path == "/calls":
        # A call from its own number (only a free trial call is free).
        await add_phone_number(async_session, org_id, e164="+14155551234")
    resp = await client.post(
        path,
        json={"to": TO, "recipient_consent": True, **body},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 402
    model.assert_not_awaited()


async def test_a_trial_call_never_reaches_the_model(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    model: AsyncMock,
    livekit_mock: AsyncMock,
    add_phone_number,
) -> None:
    """A free trial call reaches only the workspace's own proved phone and
    needs no credits: no send intent check, so a workspace without credits
    never buys model calls with it."""
    org_id, _, plain = await insert_org_and_key(
        async_session, org_slug="trial", initial_credit_cents=0
    )
    await add_phone_number(
        async_session, organization_id=None, e164="+14155550100", is_pool=True
    )
    now = datetime.now(timezone.utc)
    async_session.add(
        PhoneCheck(
            organization_id=org_id,
            phone_e164=TO,
            method="sms",
            verified_at=now,
            created_at=now - timedelta(minutes=2),
        )
    )
    await async_session.commit()
    resp = await client.post(
        "/calls",
        json={
            "to": TO,
            "recipient_consent": True,
            "system_prompt": "Offer our spring discount.",
        },
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 201, resp.text
    model.assert_not_awaited()


def test_only_customer_written_sends_ask_the_model() -> None:
    """The content the customer wrote reaches the send intent check from
    POST /calls and POST /sms, and the texts an agent writes reach it from
    the internal agent routes. Messages Hail writes itself never call it."""
    root = Path(__file__).resolve().parents[1] / "hailhq"
    calling: set[str] = set()
    building: set[str] = set()
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            if node.func.id in ("check_send_intent", "check_send_intent_released"):
                calling.add(str(path.relative_to(root)))
            if node.func.id == "SendContent":
                building.add(str(path.relative_to(root)))
    routes = {
        "api/routes/calls.py",
        "api/routes/sms.py",
        "api/routes/internal/agent.py",
    }
    assert calling == routes
    assert building == routes


@pytest.mark.parametrize(
    "path,body",
    [
        # A ``from`` the workspace does not own.
        (
            "/calls",
            {"from": "+14155550199", "system_prompt": "Offer our spring discount."},
        ),
        ("/sms", {"from": "+14155550199", "body": "20% off this weekend!"}),
        # No ``from``, a US recipient, no number and no trial text to send.
        ("/sms", {"body": "20% off this weekend!"}),
    ],
)
async def test_a_send_that_fails_anyway_never_reaches_the_model(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    model: AsyncMock,
    path: str,
    body: dict,
) -> None:
    """A send the sender checks refuse gets its 422 without paying for
    the model."""
    _, _, plain = org_and_key
    resp = await client.post(
        path,
        json={"to": TO, "recipient_consent": True, **body},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 422, resp.text
    model.assert_not_awaited()


@pytest.mark.parametrize(
    "path,channel,action,body",
    [
        ("/calls", "voice", "call.blocked", {"system_prompt": "Remind them."}),
        ("/sms", "sms", "sms.blocked", {"body": "Your order shipped."}),
    ],
)
async def test_a_blocked_recipient_is_refused_before_funds_are_checked(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    model: AsyncMock,
    path: str,
    channel: str,
    action: str,
    body: dict,
) -> None:
    """A workspace without credits that sends to a suppressed number gets
    the 403 and its audit entry, as before the send intent check."""
    org_id, _, plain = await insert_org_and_key(
        async_session, org_slug="no-credits-blocked", initial_credit_cents=0
    )
    await add_suppression(
        async_session,
        organization_id=org_id,
        recipient=TO,
        channel=channel,
        reason="manual",
        source="test",
    )
    await async_session.commit()
    resp = await client.post(
        path,
        json={"to": TO, "recipient_consent": True, **body},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 403, resp.text
    assert (await _audit(async_session, action)).payload["checks"]["suppression_hit"]
    model.assert_not_awaited()


@pytest.mark.parametrize("console_session", [True, False])
async def test_console_sends_skip_the_check_and_mcp_sends_do_not(
    client: httpx.AsyncClient,
    async_session: AsyncSession,
    org_and_key: tuple[uuid.UUID, ApiKey, str],
    livekit_mock: AsyncMock,
    add_phone_number,
    model: AsyncMock,
    console_session: bool,
) -> None:
    """A person placing a call in the console is not checked. An MCP
    OAuth token is a JWT too, but not a console session: it is checked."""
    # As the other route tests do: the app is imported after conftest set
    # up its settings.
    from hailhq.api.main import app

    org_id, api_key, _ = org_and_key
    await add_phone_number(async_session, org_id)
    model.return_value = _answer(is_marketing=True)
    principal = deps.Principal(
        auth_kind="jwt",
        api_key_id=None,
        user_id=uuid.UUID(api_key.reference_id),
        organization_id=org_id,
        scopes=["*"],
        console_session=console_session,
    )
    app.dependency_overrides[deps.get_current_principal] = lambda: principal
    try:
        resp = await client.post(
            "/calls",
            json={
                "to": TO,
                "system_prompt": "Offer the spring discount on our software.",
                "recipient_consent": True,
            },
        )
    finally:
        app.dependency_overrides.pop(deps.get_current_principal, None)
    if console_session:
        assert resp.status_code == 201, resp.text
        model.assert_not_awaited()
    else:
        assert resp.status_code == 403
        model.assert_awaited_once()
