"""The send intent check on texts an agent writes: ``send_sms`` during a
call, ``send_sms`` in an email run, and a text agent's reply. A sales text
is refused with an answer the agent can act on, a failing model lets the
text go, and the check never holds the route's lock."""

from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import AsyncMock

import pytest
from hailhq.api.main import app
from hailhq.api.routes.internal.agent import (
    _SPOKEN_SALES_TEXT,
    _screen_text,
    _screened_result,
)
from hailhq.core import compliance_gate
from hailhq.core.config import settings
from hailhq.core.db import get_session
from hailhq.core.models import AuditLog, Call, Sms
from hailhq.core.text_agent import SALES_MESSAGE_SKIP
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import approve_us_sms
from .test_internal_agent_reply import _payload as _reply_payload
from .test_internal_agent_reply import _seed as _seed_text_thread
from .test_internal_agent_reply_email import _seed as _seed_email_run
from .test_internal_agent_reply_email import _tool_sms
from .test_internal_agent_send import (
    HMAC_SECRET,
    _insert_live_call,
    _signed,
    _sms_payload,
)
from .test_send_intent_api import _answer

PERSON = "+14155550123"


@pytest.fixture(autouse=True)
def _internal_secret(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "hail_internal_secret", HMAC_SECRET)


@pytest.fixture()
def model(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(compliance_gate, "text_reader_configured", lambda: True)
    mock = AsyncMock(return_value=_answer())
    monkeypatch.setattr(compliance_gate, "read_text", mock)
    return mock


@pytest.fixture()
def add_phone_number(add_phone_number):
    """The conftest factory, plus the approved US texting registration a
    US text needs (``register_sms`` as in test_internal_agent_send)."""

    async def _add(session, organization_id, *args, register_sms=True, **kwargs):
        number = await add_phone_number(session, organization_id, *args, **kwargs)
        if register_sms and organization_id is not None:
            await approve_us_sms(session, organization_id, number.provider)
        return number

    return _add


async def _send_on_call(client, call: Call, text: str) -> dict:
    raw = _sms_payload(call.id, body=text)
    resp = await client.post(
        "/internal/agent/send-sms", content=raw, headers=_signed(raw)
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _audits(db: AsyncSession, action: str) -> list[AuditLog]:
    return list(
        (await db.execute(select(AuditLog).where(AuditLog.action == action)))
        .scalars()
        .all()
    )


async def test_a_sales_text_on_a_call_is_refused_and_the_agent_is_told(
    client, async_session, sms_mock, add_phone_number, model: AsyncMock
) -> None:
    call = await _insert_live_call(
        async_session, uuid.uuid4(), add_phone_number, to_e164=PERSON
    )
    model.return_value = _answer(is_sales_or_promotion=True)

    data = await _send_on_call(client, call, "20% off all plans this week only!")

    assert data == {"ok": False, "spoken": _SPOKEN_SALES_TEXT}
    sms_mock.send_sms.assert_not_awaited()
    assert (await async_session.execute(select(Sms))).scalars().all() == []
    kwargs = model.await_args.kwargs
    assert json.loads(kwargs["prompt"]) == {"text": "20% off all plans this week only!"}
    assert "Declared message type: transactional" in kwargs["system"]
    (blocked,) = await _audits(async_session, "agent.sms.blocked")
    assert blocked.payload["call_id"] == str(call.id)
    assert blocked.payload["checks"]["intent"]["refused"] == "mislabeled_sales"


async def test_a_service_text_on_a_call_is_sent_and_logs_the_check(
    client, async_session, sms_mock, add_phone_number, model: AsyncMock
) -> None:
    call = await _insert_live_call(
        async_session, uuid.uuid4(), add_phone_number, to_e164=PERSON
    )

    data = await _send_on_call(client, call, "Your table is booked for 7 pm.")

    assert data["ok"] is True
    sms_mock.send_sms.assert_awaited_once()
    (sent,) = await _audits(async_session, "agent.sms.send")
    intent = sent.payload["compliance"]["intent"]
    assert intent["checked"] is True and intent["refused"] is None
    # The destination checks are still logged beside it.
    assert "velocity" in sent.payload["compliance"]


@pytest.mark.parametrize("failure", [TimeoutError(), RuntimeError("API down")])
async def test_a_failing_model_lets_the_text_go(
    client, async_session, sms_mock, add_phone_number, model: AsyncMock, failure
) -> None:
    call = await _insert_live_call(
        async_session, uuid.uuid4(), add_phone_number, to_e164=PERSON
    )
    model.side_effect = failure

    data = await _send_on_call(client, call, "Your table is booked for 7 pm.")

    assert data["ok"] is True
    sms_mock.send_sms.assert_awaited_once()
    (sent,) = await _audits(async_session, "agent.sms.send")
    intent = sent.payload["compliance"]["intent"]
    assert intent["checked"] is False
    assert intent["error"] in ("timeout", "error")


async def test_an_ended_call_never_reaches_the_model(
    client, async_session, sms_mock, add_phone_number, model: AsyncMock
) -> None:
    call = await _insert_live_call(async_session, uuid.uuid4(), add_phone_number)
    call.status = "completed"
    call.end_reason = "normal_hangup"
    await async_session.commit()

    data = await _send_on_call(client, call, "Hello.")

    assert data["ok"] is False
    model.assert_not_awaited()


async def test_the_check_holds_no_lock_on_the_call(
    client, async_session, session_factory, sms_mock, add_phone_number, model
) -> None:
    """While the model reads, another transaction can lock the call row at
    once: the route has not taken its lock yet."""
    call = await _insert_live_call(async_session, uuid.uuid4(), add_phone_number)
    locked: list[bool] = []

    async def read_text(**_kwargs):
        async with session_factory() as other:
            row = await other.execute(
                select(Call.id).where(Call.id == call.id).with_for_update(nowait=True)
            )
            locked.append(row.scalar_one() == call.id)
            await other.rollback()
        return _answer()

    model.side_effect = read_text
    assert (await _send_on_call(client, call, "See you at 3."))["ok"] is True
    assert locked == [True]


async def test_a_retry_racing_the_check_sends_once(
    client, async_session, session_factory, sms_mock, add_phone_number, model
) -> None:
    """The voicebot retries a slow send with the same tool_invocation_id.
    Both requests run the check before the call lock, and the replay check
    under the lock still lets only one of them send."""
    call = await _insert_live_call(async_session, uuid.uuid4(), add_phone_number)
    raw = _sms_payload(call.id, body="See you at 3.")

    async def slow_read_text(**_kwargs):
        await asyncio.sleep(0.05)
        return _answer()

    model.side_effect = slow_read_text

    async def per_request_session():
        async with session_factory() as s:
            yield s

    saved = app.dependency_overrides[get_session]
    app.dependency_overrides[get_session] = per_request_session
    try:
        r1, r2 = await asyncio.gather(
            client.post("/internal/agent/send-sms", content=raw, headers=_signed(raw)),
            client.post("/internal/agent/send-sms", content=raw, headers=_signed(raw)),
        )
    finally:
        app.dependency_overrides[get_session] = saved

    assert r1.json()["ok"] is True and r2.json()["ok"] is True
    assert len((await async_session.execute(select(Sms))).scalars().all()) == 1
    sms_mock.send_sms.assert_awaited_once()


async def test_an_email_run_sales_text_is_refused(
    client, async_session, sms_mock, add_phone_number, model: AsyncMock
) -> None:
    org, _agent, _domain, inbound = await _seed_email_run(async_session)
    await add_phone_number(async_session, org, "+14155550100")
    model.return_value = _answer(is_sales_or_promotion=True)

    data = await _tool_sms(client, inbound.id, body="Buy two, get one free!")

    assert data == {"ok": False, "spoken": _SPOKEN_SALES_TEXT}
    sms_mock.send_sms.assert_not_awaited()
    assert json.loads(model.await_args.kwargs["prompt"]) == {
        "text": "Buy two, get one free!"
    }
    (blocked,) = await _audits(async_session, "agent.sms.blocked")
    assert blocked.payload["inbound_email_id"] == str(inbound.id)


async def test_an_email_run_text_goes_when_the_model_fails(
    client, async_session, sms_mock, add_phone_number, model: AsyncMock
) -> None:
    org, _agent, _domain, inbound = await _seed_email_run(async_session)
    await add_phone_number(async_session, org, "+14155550100")
    model.side_effect = RuntimeError("API down")

    data = await _tool_sms(client, inbound.id, body="The client called back.")

    assert data == {"ok": True, "spoken": "Text message sent."}
    sms_mock.send_sms.assert_awaited_once()


async def test_a_sales_text_reply_is_skipped_with_its_reason(
    client, async_session, sms_mock, model: AsyncMock
) -> None:
    _org, _agent, _number, sms_id = await _seed_text_thread(async_session)
    model.return_value = _answer(is_sales_or_promotion=True)
    raw = _reply_payload(sms_id, body="Book now and get 30% off your first visit!")

    resp = await client.post(
        "/internal/agent/reply-sms", content=raw, headers=_signed(raw)
    )

    assert resp.json() == {
        "ok": False,
        "state": "skipped",
        "reason": SALES_MESSAGE_SKIP,
        "detail": None,
        "reply_id": None,
    }
    sms_mock.send_sms.assert_not_awaited()
    (blocked,) = await _audits(async_session, "agent.sms.blocked")
    assert blocked.payload["reply_to"] == str(sms_id)
    assert blocked.payload["checks"]["intent"]["refused"] == "mislabeled_sales"


async def test_a_text_reply_goes_when_the_model_times_out(
    client, async_session, sms_mock, model: AsyncMock
) -> None:
    _org, _agent, _number, sms_id = await _seed_text_thread(async_session)
    model.side_effect = TimeoutError()
    raw = _reply_payload(sms_id)

    resp = await client.post(
        "/internal/agent/reply-sms", content=raw, headers=_signed(raw)
    )

    assert resp.json()["state"] == "done"
    sms_mock.send_sms.assert_awaited_once()
    (sent,) = await _audits(async_session, "agent.sms.reply")
    assert sent.payload["compliance"]["intent"]["error"] == "timeout"


async def test_a_recipient_found_only_under_the_lock_is_still_checked(
    async_session, model: AsyncMock
) -> None:
    """The pre-lock read found no recipient (the call was not live yet), the
    locked read found one: the check runs then, so no text skips it."""
    model.return_value = _answer(is_sales_or_promotion=True)
    screened = await _screen_text(async_session, "Half price today!", None)
    model.assert_not_awaited()

    result = await _screened_result(screened, PERSON)

    assert result.allowed is False
    model.assert_awaited_once()
    assert await _screened_result(screened, PERSON) is not screened.result


async def test_the_same_recipient_reuses_the_pre_lock_check(
    async_session, model: AsyncMock
) -> None:
    screened = await _screen_text(async_session, "See you at 3.", PERSON)
    assert await _screened_result(screened, PERSON) is screened.result
    model.assert_awaited_once()


async def test_a_retry_of_a_sent_text_never_reaches_the_model(
    client, async_session, sms_mock, add_phone_number, model: AsyncMock
) -> None:
    call = await _insert_live_call(async_session, uuid.uuid4(), add_phone_number)
    raw = _sms_payload(call.id, body="See you at 3.")
    for _ in range(2):
        resp = await client.post(
            "/internal/agent/send-sms", content=raw, headers=_signed(raw)
        )
        assert resp.json()["ok"] is True
    model.assert_awaited_once()
    sms_mock.send_sms.assert_awaited_once()


async def test_a_call_without_funds_never_reaches_the_model(
    client, async_session, sms_mock, add_phone_number, model: AsyncMock
) -> None:
    call = await _insert_live_call(
        async_session, uuid.uuid4(), add_phone_number, billed=True
    )
    assert (await _send_on_call(client, call, "See you at 3."))["ok"] is False
    model.assert_not_awaited()


async def test_a_reply_at_the_thread_limit_never_reaches_the_model(
    client, async_session, sms_mock, model: AsyncMock, monkeypatch
) -> None:
    from hailhq.api.routes.internal import agent as agent_routes

    _org, _agent, _number, sms_id = await _seed_text_thread(async_session)
    monkeypatch.setattr(agent_routes, "MAX_REPLIES_PER_THREAD", 0)
    raw = _reply_payload(sms_id)
    resp = await client.post(
        "/internal/agent/reply-sms", content=raw, headers=_signed(raw)
    )
    assert resp.json()["state"] == "skipped"
    model.assert_not_awaited()
    sms_mock.send_sms.assert_not_awaited()


async def test_a_reply_retry_never_reaches_the_model(
    client, async_session, sms_mock, model: AsyncMock
) -> None:
    _org, _agent, _number, sms_id = await _seed_text_thread(async_session)
    raw = _reply_payload(sms_id)
    for _ in range(2):
        resp = await client.post(
            "/internal/agent/reply-sms", content=raw, headers=_signed(raw)
        )
        assert resp.json()["state"] == "done"
    model.assert_awaited_once()


async def test_an_agent_paused_while_the_model_reads_sends_no_reply(
    client, async_session, session_factory, sms_mock, model: AsyncMock
) -> None:
    """The route reads the agent after the check, so a pause made while the
    model reads still stops the reply."""
    _org, agent, _number, sms_id = await _seed_text_thread(async_session)

    async def pause_then_answer(**_kwargs):
        async with session_factory() as other:
            row = await other.get(type(agent), agent.id)
            row.status = "paused"
            await other.commit()
        return _answer()

    model.side_effect = pause_then_answer

    async def per_request_session():
        async with session_factory() as s:
            yield s

    saved = app.dependency_overrides[get_session]
    app.dependency_overrides[get_session] = per_request_session
    try:
        raw = _reply_payload(sms_id)
        resp = await client.post(
            "/internal/agent/reply-sms", content=raw, headers=_signed(raw)
        )
    finally:
        app.dependency_overrides[get_session] = saved

    assert resp.json()["state"] == "skipped"
    assert resp.json()["reason"] == "no_agent"
    sms_mock.send_sms.assert_not_awaited()


async def test_an_email_run_without_funds_never_reaches_the_model(
    client, async_session, sms_mock, add_phone_number, model: AsyncMock
) -> None:
    org, _agent, _domain, inbound = await _seed_email_run(async_session, credits=0)
    await add_phone_number(async_session, org, "+14155550100")

    data = await _tool_sms(client, inbound.id, body="The client called back.")

    assert data["ok"] is False
    model.assert_not_awaited()


@pytest.mark.parametrize("route", ["call", "reply", "email_run"])
async def test_a_text_over_the_velocity_cap_never_reaches_the_model(
    client,
    async_session,
    sms_mock,
    add_phone_number,
    model: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    """The velocity cap bounds the model calls too: a text the compliance
    gate refuses is not read, so an agent that keeps writing refused texts
    cannot run up model calls past the cap."""
    monkeypatch.setattr(settings, "hail_velocity_sms_per_hour", 0)
    if route == "call":
        call = await _insert_live_call(async_session, uuid.uuid4(), add_phone_number)
        data = await _send_on_call(client, call, "See you at 3.")
        assert data["ok"] is False
    elif route == "reply":
        _org, _agent, _number, sms_id = await _seed_text_thread(async_session)
        raw = _reply_payload(sms_id)
        resp = await client.post(
            "/internal/agent/reply-sms", content=raw, headers=_signed(raw)
        )
        assert resp.json()["state"] == "skipped"
    else:
        org, _agent, _domain, inbound = await _seed_email_run(async_session)
        await add_phone_number(async_session, org, "+14155550100")
        data = await _tool_sms(client, inbound.id, body="The client called back.")
        assert data["ok"] is False
    model.assert_not_awaited()
    sms_mock.send_sms.assert_not_awaited()
