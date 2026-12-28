"""A person who asks on a call not to be called again: the opt_out_of_calls
tool's route saves a voice suppression, and the next call is refused."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from hailhq.api.routes.internal.call_opt_out import REASON
from hailhq.core import hmac_signing
from hailhq.core.agent_tools.opt_out_of_calls import SOURCE
from hailhq.core.compliance_gate import (
    check_call_allowed,
    check_sms_allowed,
)
from hailhq.core.config import settings
from hailhq.core.models import (
    ApiKey,
    Call,
    OrganizationMember,
    PhoneCheck,
    SmsTrialPhone,
    Suppression,
    User,
)
from hailhq.core.welcome_calls import WELCOME_CALL_META
from sqlalchemy import select

from tests.conftest import insert_org_and_key

SECRET = "test-internal-secret"
PERSON = "+14155550142"


@pytest.fixture(autouse=True)
def internal_secret(monkeypatch):
    monkeypatch.setattr(settings, "hail_internal_secret", SECRET)


async def _call(
    s,
    add_phone_number,
    *,
    org: uuid.UUID | None = None,
    direction: str = "outbound",
    other: str | None = PERSON,
    transport: str = "phone",
    status: str = "in_progress",
    number_e164: str = "+14155551234",
):
    org = org or uuid.uuid4()
    number = await add_phone_number(s, org, e164=number_e164)
    call = Call(
        organization_id=org,
        direction=direction,
        status=status,
        provider="twilio",
        voice_config={},
        metadata_={},
    )
    if status == "completed":
        call.end_reason = "normal_hangup"
        call.ended_at = datetime.now(timezone.utc)
    if transport == "browser":
        call.transport = "browser"
    elif direction == "inbound":
        call.to_number_id = number.id
        call.to_e164 = number.e164
        call.from_e164 = other
    else:
        call.from_number_id = number.id
        call.from_e164 = number.e164
        call.to_e164 = other
    s.add(call)
    await s.commit()
    return call


async def _opt_out(client, call_id, **extra) -> dict:
    body = json.dumps({"call_id": str(call_id), **extra}).encode()
    r = await client.post(
        "/internal/agent/opt-out",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hail-Signature": hmac_signing.sign(body, SECRET),
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _rows(s, org=None) -> list[Suppression]:
    s.expire_all()
    stmt = select(Suppression)
    if org is not None:
        stmt = stmt.where(Suppression.organization_id == org)
    return list((await s.execute(stmt)).scalars())


async def test_saves_a_voice_suppression_for_the_person_called(
    client, async_session, add_phone_number
):
    """Hail dialed the number: the person on the line holds it."""
    call = await _call(async_session, add_phone_number)
    org = call.organization_id
    assert await _opt_out(client, call.id) == {"ok": True, "reason": None}
    [row] = await _rows(async_session, org)
    assert (row.recipient, row.channel, row.source, row.reason) == (
        PERSON,
        "voice",
        SOURCE,
        REASON,
    )


@pytest.mark.parametrize("other", [PERSON, "anonymous"])
async def test_a_call_hail_answers_saves_nothing(
    client, async_session, add_phone_number, other
):
    """A caller ID can be faked: saving it would let a stranger stop the
    workspace from calling the real person."""
    call = await _call(
        async_session, add_phone_number, direction="inbound", other=other
    )
    org = call.organization_id
    assert await _opt_out(client, call.id) == {"ok": False, "reason": "inbound"}
    assert await _rows(async_session) == []
    assert (await check_call_allowed(async_session, org, PERSON)).allowed


async def test_next_call_to_that_phone_is_refused(
    client, async_session, add_phone_number
):
    call = await _call(async_session, add_phone_number)
    org = call.organization_id
    assert (await check_call_allowed(async_session, org, PERSON)).allowed
    await _opt_out(client, call.id)
    gate = await check_call_allowed(async_session, org, PERSON)
    assert gate.allowed is False
    assert gate.checks["suppression_hit"] is True
    assert REASON in (gate.reason or "")


async def test_post_calls_answers_403_after_the_opt_out(
    client, async_session, org_and_key: tuple[uuid.UUID, ApiKey, str], add_phone_number
):
    org_id, _, plain = org_and_key
    call = await _call(async_session, add_phone_number, org=org_id)
    await _opt_out(client, call.id)
    resp = await client.post(
        "/calls",
        json={"to": PERSON, "system_prompt": "hi", "recipient_consent": True},
        headers={"Authorization": f"Bearer {plain}"},
    )
    assert resp.status_code == 403
    assert REASON in resp.json()["detail"]


async def test_resent_request_keeps_one_row(client, async_session, add_phone_number):
    """The voicebot client resends on a timeout; the call may have ended."""
    call = await _call(async_session, add_phone_number, status="completed")
    org = call.organization_id
    assert (await _opt_out(client, call.id))["ok"] is True
    assert (await _opt_out(client, call.id))["ok"] is True
    assert len(await _rows(async_session, org)) == 1


async def test_other_workspaces_still_call_the_phone(
    client, async_session, add_phone_number
):
    call = await _call(async_session, add_phone_number)
    await _opt_out(client, call.id)
    other = uuid.uuid4()
    assert (await check_call_allowed(async_session, other, PERSON)).allowed


async def test_texts_to_the_phone_are_not_blocked(
    client, async_session, add_phone_number
):
    """Only calls: texts and email have their own opt-outs."""
    call = await _call(async_session, add_phone_number)
    org = call.organization_id
    await _opt_out(client, call.id)
    assert (await check_sms_allowed(async_session, org, PERSON)).allowed


async def test_a_browser_call_saves_nothing(client, async_session, add_phone_number):
    call = await _call(async_session, add_phone_number, transport="browser")
    assert await _opt_out(client, call.id) == {"ok": False, "reason": "no_phone"}
    assert await _rows(async_session) == []


async def test_unknown_call_saves_nothing(client, async_session):
    assert await _opt_out(client, uuid.uuid4()) == {"ok": False, "reason": "no_call"}
    assert await _rows(async_session) == []


async def test_a_members_phone_saves_nothing(client, async_session, add_phone_number):
    """A voice row would stop the workspace ringing its own people."""
    call = await _call(async_session, add_phone_number)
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
    assert await _opt_out(client, call.id) == {"ok": False, "reason": "own_team"}
    assert await _rows(async_session) == []


async def test_a_confirmed_phone_saves_nothing(client, async_session, add_phone_number):
    call = await _call(async_session, add_phone_number)
    now = datetime.now(timezone.utc)
    async_session.add(
        PhoneCheck(
            organization_id=call.organization_id,
            phone_e164=PERSON,
            method="sms",
            created_at=now - timedelta(minutes=1),
            verified_at=now,
        )
    )
    await async_session.commit()
    assert await _opt_out(client, call.id) == {"ok": False, "reason": "own_team"}
    assert await _rows(async_session) == []


async def test_needs_the_internal_signature(client, async_session, add_phone_number):
    call = await _call(async_session, add_phone_number)
    r = await client.post("/internal/agent/opt-out", json={"call_id": str(call.id)})
    assert r.status_code in (401, 403)
    assert await _rows(async_session) == []


async def test_the_trial_phone_saves_nothing(client, async_session, add_phone_number):
    """Trial calls ring the workspace's own trial phone."""
    call = await _call(async_session, add_phone_number)
    async_session.add(
        SmsTrialPhone(
            organization_id=call.organization_id,
            phone_e164=PERSON,
            status="verified",
            verified_at=datetime.now(timezone.utc),
            consent_version="test",
            consent_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()
    assert await _opt_out(client, call.id) == {"ok": False, "reason": "own_team"}
    assert await _rows(async_session) == []


async def test_workspace_lists_and_removes_a_wrong_opt_out(
    client, async_session, org_and_key: tuple[uuid.UUID, ApiKey, str], add_phone_number
):
    """A model can mistake "not interested" for an opt-out: the workspace
    sees the row and removes it, and the next call goes through the gate
    again."""
    org_id, _, plain = org_and_key
    auth = {"Authorization": f"Bearer {plain}"}
    call = await _call(async_session, add_phone_number, org=org_id)
    await _opt_out(client, call.id)

    listed = await client.get("/v1/calls/suppressions", headers=auth)
    assert listed.status_code == 200, listed.text
    [item] = listed.json()["items"]
    assert (item["recipient"], item["channel"], item["source"]) == (
        PERSON,
        "voice",
        SOURCE,
    )
    # Texts' list does not show call rows.
    sms = await client.get("/v1/sms/suppressions", headers=auth)
    assert sms.json()["items"] == []

    removed = await client.delete(f"/v1/calls/suppressions/{PERSON}", headers=auth)
    assert removed.status_code == 204, removed.text
    assert await _rows(async_session, org_id) == []
    assert (await check_call_allowed(async_session, org_id, PERSON)).allowed

    again = await client.delete(f"/v1/calls/suppressions/{PERSON}", headers=auth)
    assert again.status_code == 404


async def test_a_workspace_cannot_see_or_remove_another_workspaces_opt_outs(
    client, async_session, org_and_key: tuple[uuid.UUID, ApiKey, str], add_phone_number
):
    org_id, _, _ = org_and_key
    _, _, other_plain = await insert_org_and_key(async_session)
    other = {"Authorization": f"Bearer {other_plain}"}
    call = await _call(async_session, add_phone_number, org=org_id)
    await _opt_out(client, call.id)

    listed = await client.get("/v1/calls/suppressions", headers=other)
    assert listed.status_code == 200
    assert listed.json()["items"] == []
    removed = await client.delete(f"/v1/calls/suppressions/{PERSON}", headers=other)
    assert removed.status_code == 404
    assert [r.channel for r in await _rows(async_session, org_id)] == ["voice"]
    assert not (await check_call_allowed(async_session, org_id, PERSON)).allowed


async def test_hails_welcome_call_saves_nothing(
    client, async_session, add_phone_number
):
    """The welcome call records its own opt-out; the summary step and the
    route never add a row for it."""
    call = await _call(async_session, add_phone_number, status="completed")
    call.metadata_ = {WELCOME_CALL_META: str(uuid.uuid4())}
    await async_session.commit()
    assert await _opt_out(client, call.id) == {"ok": False, "reason": "welcome"}
    assert await _rows(async_session) == []


async def test_a_sample_call_marks_its_run_opted_out(
    client, async_session, add_phone_number
):
    """On a call of a new user's sample, the request stops the rest of the
    sample and every later Hail call to that phone or person: it marks the
    run, and adds no suppression row (the phone is the workspace's own)."""
    from datetime import datetime, timezone

    from hailhq.core.models import WelcomeCall
    from hailhq.core.welcome_calls import SAMPLE_STEP_META

    call = await _call(async_session, add_phone_number, status="in_progress")
    row = WelcomeCall(
        user_id=uuid.uuid4(),
        organization_id=call.organization_id,
        phone_e164=call.to_e164,
        first_name="Sam",
        workspace_name="Northgate Dental",
        email="sam@example.com",
        due_at=datetime.now(timezone.utc),
        status="calling",
        kind="sample",
        steps=["agent", "passed"],
        last_call_id=call.id,
    )
    async_session.add(row)
    await async_session.commit()
    call.metadata_ = {WELCOME_CALL_META: str(row.id), SAMPLE_STEP_META: "agent"}
    await async_session.commit()
    assert await _opt_out(client, call.id) == {"ok": True, "reason": None}
    await async_session.refresh(row)
    assert row.opted_out_at is not None
    assert await _rows(async_session) == []
