"""POST /internal/agent/reply-sms: the text agent's reply goes out from the
number the person wrote to, gated like every other send."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from hailhq.core import hmac_signing
from hailhq.core.config import settings
from hailhq.core.models import AccountCredit, Agent, PhoneNumber, Sms
from hailhq.core.providers.sms.base import ProviderSmsResult
from hailhq.core.sms_ingest import ingest_inbound_sms
from hailhq.core.text_agent import thread_lock_key
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

HMAC_SECRET = "test-internal-secret"
ORG_NUMBER = "+14155550100"
PERSON = "+33612345678"


def _signed(body: bytes) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "X-Hail-Signature": hmac_signing.sign(body, HMAC_SECRET),
    }


@pytest.fixture(autouse=True)
def _internal_secret(monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", HMAC_SECRET)


async def _seed(session: AsyncSession, *, credits=10_000, person=PERSON):
    org = uuid.uuid4()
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
        sms_agent_id=agent.id,
    )
    session.add(number)
    await session.commit()
    result = await ingest_inbound_sms(
        session,
        from_e164=person,
        to_e164=ORG_NUMBER,
        body="Can I book?",
        provider_message_sid="SM-in-1",
        opt_out_type=None,
        carrier="twilio",
    )
    await session.commit()
    return org, agent, number, result.sms_id


def _payload(sms_id, body="Yes, Tuesday at 10 works.") -> bytes:
    return json.dumps({"sms_id": str(sms_id), "body": body}).encode()


async def test_reply_goes_out_from_the_dialed_number(
    client, async_session, sms_mock
) -> None:
    _org, agent, _number, sms_id = await _seed(async_session)
    body = _payload(sms_id)
    resp = await client.post(
        "/internal/agent/reply-sms", content=body, headers=_signed(body)
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data == {
        "ok": True,
        "state": "done",
        "reason": None,
        "detail": None,
        "reply_id": data["reply_id"],
    }

    sms_mock.send_sms.assert_awaited_once()
    kwargs = sms_mock.send_sms.await_args.kwargs
    assert kwargs["from_e164"] == ORG_NUMBER and kwargs["to_e164"] == PERSON

    reply = await async_session.get(Sms, uuid.UUID(data["reply_id"]))
    assert reply.agent_id == agent.id
    assert reply.direction == "outbound"
    assert reply.metadata_["reply_to_sms_id"] == str(sms_id)

    # Same inbound id again: no second send.
    resp = await client.post(
        "/internal/agent/reply-sms", content=body, headers=_signed(body)
    )
    assert resp.json()["reply_id"] == data["reply_id"]
    assert sms_mock.send_sms.await_count == 1


@pytest.mark.parametrize(
    ("send", "reason"),
    [
        (RuntimeError("carrier down"), "provider_error"),
        (
            ProviderSmsResult(
                provider_message_sid="SM_x",
                status="failed",
                segment_count=1,
                error_code="30007",
            ),
            "carrier_rejected",
        ),
    ],
)
async def test_failed_send_returns_a_code_not_the_carriers(
    client, async_session, sms_mock, send, reason
) -> None:
    _org, _agent, _number, sms_id = await _seed(async_session)
    if isinstance(send, Exception):
        sms_mock.send_sms.side_effect = send
    else:
        sms_mock.send_sms.side_effect = None
        sms_mock.send_sms.return_value = send
    body = _payload(sms_id)
    resp = await client.post(
        "/internal/agent/reply-sms", content=body, headers=_signed(body)
    )
    data = resp.json()
    assert data["state"] == "failed"
    assert data["reason"] == reason
    if reason == "carrier_rejected":
        # The carrier's own code stays on the reply row.
        reply = await async_session.get(Sms, uuid.UUID(data["reply_id"]))
        assert reply.error_code == "30007"


async def test_reply_skipped_without_funds(client, async_session, sms_mock) -> None:
    _org, _agent, _number, sms_id = await _seed(async_session, credits=0)
    body = _payload(sms_id)
    resp = await client.post(
        "/internal/agent/reply-sms", content=body, headers=_signed(body)
    )
    assert resp.json()["state"] == "skipped"
    assert resp.json()["reason"] == "insufficient_funds"
    sms_mock.send_sms.assert_not_awaited()


async def test_reply_skipped_when_the_number_cannot_text_the_sender(
    client, async_session, sms_mock
) -> None:
    """A reply leaves from the number that got the text. When that number
    cannot text the sender's country, the reply is skipped before the
    carrier, with its own reason."""
    _org, _agent, _number, sms_id = await _seed(
        async_session, person="+43664123456"  # foreign numbers cannot text it
    )
    body = _payload(sms_id)
    resp = await client.post(
        "/internal/agent/reply-sms", content=body, headers=_signed(body)
    )
    assert resp.json()["state"] == "skipped"
    assert resp.json()["reason"] == "number_cannot_reach"
    sms_mock.send_sms.assert_not_awaited()


async def test_reply_skipped_after_thread_cap(
    client, async_session, sms_mock, monkeypatch
) -> None:
    from hailhq.api.routes.internal import agent as route_mod

    monkeypatch.setattr(route_mod, "MAX_REPLIES_PER_THREAD", 1)
    org, agent, number, sms_id = await _seed(async_session)
    async_session.add(
        Sms(
            organization_id=org,
            from_number_id=number.id,
            agent_id=agent.id,
            from_e164=ORG_NUMBER,
            to_e164=PERSON,
            direction="outbound",
            status="sent",
            body="earlier reply",
            metadata_={"reply_to_sms_id": str(uuid.uuid4())},
        )
    )
    await async_session.commit()
    body = _payload(sms_id)
    resp = await client.post(
        "/internal/agent/reply-sms", content=body, headers=_signed(body)
    )
    assert resp.json() == {
        "ok": False,
        "state": "skipped",
        "reason": "thread_cap",
        "detail": None,
        "reply_id": None,
    }
    sms_mock.send_sms.assert_not_awaited()


async def test_voice_send_sms_row_does_not_count_toward_the_cap(
    client, async_session, sms_mock, monkeypatch
) -> None:
    from hailhq.api.routes.internal import agent as route_mod

    monkeypatch.setattr(route_mod, "MAX_REPLIES_PER_THREAD", 1)
    org, agent, number, sms_id = await _seed(async_session)
    async_session.add(
        Sms(
            organization_id=org,
            from_number_id=number.id,
            agent_id=agent.id,
            from_e164=ORG_NUMBER,
            to_e164=PERSON,
            direction="outbound",
            status="sent",
            body="sent during a call",
            metadata_={"call_id": str(uuid.uuid4())},
        )
    )
    await async_session.commit()
    body = _payload(sms_id)
    resp = await client.post(
        "/internal/agent/reply-sms", content=body, headers=_signed(body)
    )
    assert resp.json()["ok"] is True
    sms_mock.send_sms.assert_awaited_once()


async def test_reply_unknown_sms_fails(client, async_session) -> None:
    body = _payload(uuid.uuid4())
    resp = await client.post(
        "/internal/agent/reply-sms", content=body, headers=_signed(body)
    )
    assert resp.json()["state"] == "failed"
    assert (await async_session.execute(select(Sms))).first() is None


async def test_reply_waits_for_a_concurrent_request_in_the_same_thread(
    client, async_session, session_factory, sms_mock
) -> None:
    """The per-thread lock makes a racing retry wait, then see the first reply
    and answer ``done`` without a second send."""
    _org, _agent, _number, sms_id = await _seed(async_session)
    body = _payload(sms_id)
    inbound = await async_session.get(Sms, sms_id)
    async with session_factory() as other:
        await other.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": thread_lock_key(inbound)},
        )
        task = asyncio.create_task(
            client.post(
                "/internal/agent/reply-sms", content=body, headers=_signed(body)
            )
        )
        await asyncio.sleep(0.5)
        assert not task.done()  # blocked behind the "first" request
        await other.rollback()
    resp = await asyncio.wait_for(task, 10)
    assert resp.json()["state"] == "done"
    assert sms_mock.send_sms.await_count == 1


async def test_reply_needs_us_sms_registration(
    client, async_session, sms_mock, monkeypatch
) -> None:
    from hailhq.core.sms_registration_gate import BLOCK_MESSAGE

    _org, _agent, _number, sms_id = await _seed(async_session)
    inbound = await async_session.get(Sms, sms_id)
    inbound.from_e164 = "+14155550199"  # a US person texting a US long code
    await async_session.commit()
    body = _payload(sms_id)
    resp = await client.post(
        "/internal/agent/reply-sms", content=body, headers=_signed(body)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "skipped"
    assert resp.json()["reason"] == "sms_registration"
    assert resp.json()["detail"] == BLOCK_MESSAGE
    sms_mock.send_sms.assert_not_awaited()
