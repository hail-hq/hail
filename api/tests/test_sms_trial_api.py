"""Routes for trial texting: status, phone proof start and confirm."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from hailhq.api import deps
from hailhq.core import free_codes, sms_trial
from hailhq.core.config import settings
from hailhq.core.db import key_lock
from hailhq.core.models import (
    AuditLog,
    FreeCodeSend,
    Sms,
    SmsSenderIdentity,
    SmsTrialPhone,
    UsageEvent,
)
from hailhq.core.providers.sms import ProviderSmsResult
from hailhq.core.sms_ingest import ingest_inbound_sms
from sqlalchemy import func, select, update

from .conftest import (
    insert_org_and_key,
    seed_sms_trial,
    seed_trial_texts,
    set_sms_trial,
    verify_trial_phone,
)

TRIAL_E164 = "+18005550199"
PHONE = "+14155550142"
START = {"phone": PHONE, "recipient_consent": True, "consent_version": "2026-11-15"}


def _principal(org_id, user_id, *, console_session: bool = True) -> deps.Principal:
    return deps.Principal(
        auth_kind="jwt",
        api_key_id=None,
        user_id=user_id,
        organization_id=org_id,
        scopes=["*"],
        console_session=console_session,
    )


@pytest.fixture()
async def jwt_client(client, org_and_key) -> AsyncIterator[httpx.AsyncClient]:
    """``client`` as a signed-in console session of ``org_and_key``'s org."""
    from hailhq.api.main import app

    org_id, api_key, _ = org_and_key
    principal = _principal(org_id, uuid.UUID(api_key.reference_id))
    app.dependency_overrides[deps.get_current_principal] = lambda: principal
    try:
        yield client
    finally:
        app.dependency_overrides.pop(deps.get_current_principal, None)


def _code(sms_mock) -> str:
    return re.search(r"code is (\d{6})", sms_mock.send_sms.call_args.kwargs["body"])[1]


def _msg(resp) -> str:
    return resp.json()["detail"][0]["msg"]


async def _row(session_factory, org_id) -> SmsTrialPhone | None:
    async with session_factory() as s:
        return (
            await s.execute(
                select(SmsTrialPhone).where(SmsTrialPhone.organization_id == org_id)
            )
        ).scalar_one_or_none()


async def _audit(session_factory, org_id, action) -> list[AuditLog]:
    async with session_factory() as s:
        return list(
            (
                await s.execute(
                    select(AuditLog).where(
                        AuditLog.organization_id == org_id, AuditLog.action == action
                    )
                )
            ).scalars()
        )


def _result(error_code=None, status="queued"):
    async def _send(**_kwargs):
        return ProviderSmsResult(
            provider_message_sid=None if error_code else "SM_x",
            status=status,
            segment_count=1,
            error_code=error_code,
        )

    return _send


async def test_get_trial_off(client, org_and_key, async_session):
    # A call pool number is not a trial number.
    await seed_sms_trial(async_session)
    await set_sms_trial(async_session, marked=False)
    _, _, plain = org_and_key
    resp = await client.get(
        "/v1/sms/trial", headers={"Authorization": f"Bearer {plain}"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "configured": False,
        "available": False,
        "status": "none",
        "phone": None,
        "pending_phone": None,
        "code_expires_at": None,
        "texts_used": 0,
        "texts_limit": 10,
        "texts_left": 10,
        "own_sender": None,
    }


async def test_get_trial_counts_sent_trial_texts(
    jwt_client, org_and_key, async_session, monkeypatch
):
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    await seed_trial_texts(async_session, org_id, 3)
    await seed_trial_texts(async_session, org_id, 2, status="failed")

    body = (await jwt_client.get("/v1/sms/trial")).json()
    assert body["texts_used"] == 3 and body["texts_left"] == 7
    assert body["texts_limit"] == 10


async def test_code_needs_no_credits(client, async_session, sms_mock):
    from hailhq.api.main import app

    org_id, api_key, _ = await insert_org_and_key(
        async_session, org_name="New", org_slug="new", initial_credit_cents=0
    )
    await seed_sms_trial(async_session)
    principal = _principal(org_id, uuid.UUID(api_key.reference_id))
    app.dependency_overrides[deps.get_current_principal] = lambda: principal
    try:
        resp = await client.post("/v1/sms/trial/phone", json=START)
    finally:
        app.dependency_overrides.pop(deps.get_current_principal, None)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "pending"
    sms_mock.send_sms.assert_awaited_once()
    assert (await async_session.scalars(select(UsageEvent))).all() == []


async def test_get_trial_configured_not_approved(jwt_client, async_session, sms_mock):
    await seed_sms_trial(async_session, ready=False)

    body = (await jwt_client.get("/v1/sms/trial")).json()
    assert body["configured"] is True and body["available"] is False

    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "Trial texting is not available yet."
    sms_mock.send_sms.assert_not_called()


async def test_get_trial_available_when_any_marked_number_is_ready(
    jwt_client, async_session
):
    await seed_sms_trial(async_session, ready=False)
    await seed_sms_trial(async_session, e164="+18005550198")
    body = (await jwt_client.get("/v1/sms/trial")).json()
    assert body["configured"] is True and body["available"] is True


async def test_get_trial_route_not_captured_by_sms_id(
    jwt_client, async_session, monkeypatch
):
    await seed_sms_trial(async_session)
    for path in ("/v1/sms/trial", "/sms/trial"):
        resp = await jwt_client.get(path)
        assert resp.status_code == 200, (path, resp.text)
        assert resp.json()["available"] is True


async def test_start_needs_console_session(
    client, org_and_key, async_session, monkeypatch, sms_mock
):
    from hailhq.api.main import app

    await seed_sms_trial(async_session)
    org_id, api_key, plain = org_and_key
    user_id = uuid.UUID(api_key.reference_id)
    auth = {"Authorization": f"Bearer {plain}"}

    for path, body in (
        ("/v1/sms/trial/phone", START),
        ("/v1/sms/trial/phone/confirm", {"code": "123456"}),
    ):
        resp = await client.post(path, json=body, headers=auth)
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"] == "Set up trial texting in the console."

    app.dependency_overrides[deps.get_current_principal] = lambda: _principal(
        org_id, user_id, console_session=False
    )
    try:
        for path, body in (
            ("/v1/sms/trial/phone", START),
            ("/v1/sms/trial/phone/confirm", {"code": "123456"}),
        ):
            resp = await client.post(path, json=body)
            assert resp.status_code == 403, resp.text
    finally:
        app.dependency_overrides.pop(deps.get_current_principal, None)
    sms_mock.send_sms.assert_not_called()


async def test_start_texts_a_code_from_the_trial_number(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)

    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 200, resp.text

    call = sms_mock.send_sms.call_args.kwargs
    assert call["from_e164"] == TRIAL_E164 and call["to_e164"] == PHONE
    assert call["status_callback_url"] is None
    assert re.search(
        r"code is \d{6}\. It expires in 10 minutes\. Reply STOP", call["body"]
    )
    body = resp.json()
    assert body["status"] == "pending" and body["phone"] == PHONE
    assert body["code_expires_at"] is not None
    assert body["configured"] is True and body["available"] is True

    row = await _row(session_factory, org_id)
    assert row is not None and row.status == "pending"
    assert row.consent_version == "2026-11-15"
    assert row.consent_user_id == uuid.UUID(org_and_key[1].reference_id)

    audits = await _audit(session_factory, org_id, "sms.trial.code_sent")
    assert len(audits) == 1 and audits[0].payload == {"phone": PHONE}
    assert _code(sms_mock) not in str(audits[0].payload)

    assert (await jwt_client.get("/v1/sms/trial")).json()["status"] == "pending"


async def test_code_text_is_not_an_sms_row_and_not_billed(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    await seed_sms_trial(async_session)
    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 200, resp.text

    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(Sms))).scalar() == 0
        usage = (await s.execute(select(func.count()).select_from(UsageEvent))).scalar()
        assert usage == 0
    assert resp.json()["texts_used"] == 0 and resp.json()["texts_left"] == 10


@pytest.mark.parametrize(
    "case", ["no_sender", "too_short", "hail_number", "taken", "too_many_codes"]
)
async def test_start_maps_errors(
    jwt_client, async_session, monkeypatch, sms_mock, case
):
    await seed_sms_trial(async_session)
    body = dict(START)
    if case == "no_sender":
        body["phone"] = "+66812345678"
    elif case == "too_short":
        body["phone"] = "+12345"
    elif case == "hail_number":
        body["phone"] = TRIAL_E164
    elif case == "taken":
        other_org, _, _ = await insert_org_and_key(
            async_session, org_name="Other", org_slug="other"
        )
        await verify_trial_phone(async_session, other_org, PHONE)
    else:
        for _ in range(3):
            ok = await jwt_client.post("/v1/sms/trial/phone", json=START)
            assert ok.status_code == 200, ok.text
    sends = sms_mock.send_sms.call_count

    resp = await jwt_client.post("/v1/sms/trial/phone", json=body)

    if case in ("no_sender", "too_short"):
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"][0]["loc"] == ["body", "phone"]
        assert _msg(resp).startswith(
            "Test texts cannot reach +66 numbers (Thailand)."
            if case == "no_sender"
            else "Enter a mobile number with its country code"
        )
    elif case == "hail_number":
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"][0]["loc"] == ["body", "phone"]
        assert _msg(resp) == "Use your own mobile phone, not a Hail number."
    elif case == "taken":
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"].startswith("Another workspace uses this phone")
    else:
        assert resp.status_code == 429, resp.text
        assert int(resp.headers["Retry-After"]) > 0
        assert re.fullmatch(
            r"Your workspace asked for many codes in a short time\. "
            r"Try again in \d+ seconds\.",
            resp.json()["detail"],
        )
    assert sms_mock.send_sms.call_count == sends


async def test_start_reports_stop_refusal(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    sms_mock.send_sms.side_effect = _result(error_code="21610")

    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "phone"]
    assert _msg(resp) == "This phone replied STOP to Hail. Reply START, then try again."
    assert await _row(session_factory, org_id) is None
    assert await _audit(session_factory, org_id, "sms.trial.code_sent") == []


@pytest.mark.parametrize(
    "send,detail",
    [
        (
            _result(error_code="21610"),
            "This phone replied STOP to Hail. Reply START, then try again.",
        ),
        (
            _result(error_code="30006"),
            "The text did not reach this phone. Check the number.",
        ),
        (
            _result(status="failed"),
            "The text did not reach this phone. Check the number.",
        ),
    ],
    ids=["stop", "rejected", "failed_status"],
)
async def test_refused_send_uses_no_budget_and_changes_no_row(
    jwt_client,
    org_and_key,
    async_session,
    monkeypatch,
    sms_mock,
    session_factory,
    send,
    detail,
):
    """The carrier said no: the code never reached the phone."""
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    assert (await jwt_client.post("/v1/sms/trial/phone", json=START)).status_code == 200
    before = await _row(session_factory, org_id)

    sms_mock.send_sms.side_effect = send
    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 422, resp.text
    assert _msg(resp) == detail

    after = await _row(session_factory, org_id)
    assert after.code_hash == before.code_hash
    assert after.code_expires_at == before.code_expires_at
    assert len(after.code_send_log) == 1
    assert len(await _audit(session_factory, org_id, "sms.trial.code_sent")) == 1

    # A later good send logs one more entry: the failed one left nothing in
    # the session either.
    sms_mock.send_sms.side_effect = _result()
    assert (await jwt_client.post("/v1/sms/trial/phone", json=START)).status_code == 200
    assert len((await _row(session_factory, org_id)).code_send_log) == 2


async def test_send_error_counts_toward_the_codes_and_keeps_the_code(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    """A raised send (timeout, connection reset) may still have reached the
    phone, so it uses up a code of the limit and that code still works."""
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    sent: list[str] = []

    async def _timeout(**kwargs):
        sent.append(kwargs["body"])
        raise RuntimeError("read timeout")

    sms_mock.send_sms.side_effect = _timeout
    for n in range(1, 4):
        resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
        assert resp.status_code == 502, resp.text
        assert resp.json()["detail"] == "The code was not sent. Try again."
        assert len((await _row(session_factory, org_id)).code_send_log) == n
    audits = await _audit(session_factory, org_id, "sms.trial.code_sent")
    assert len(audits) == 3 and audits[0].payload == {"phone": PHONE}

    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 429, resp.text
    assert len(sent) == 3

    code = re.search(r"code is (\d{6})", sent[-1])[1]
    resp = await jwt_client.post("/v1/sms/trial/phone/confirm", json={"code": code})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "verified"


async def test_start_again_after_verified_sends_nothing(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id, PHONE)

    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "verified" and resp.json()["phone"] == PHONE
    sms_mock.send_sms.assert_not_called()
    assert await _audit(session_factory, org_id, "sms.trial.code_sent") == []


async def test_confirm_flow(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)

    resp = await jwt_client.post("/v1/sms/trial/phone/confirm", json={"code": "123456"})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "code"]
    assert _msg(resp) == "Send a code first."

    assert (await jwt_client.post("/v1/sms/trial/phone", json=START)).status_code == 200
    code = _code(sms_mock)
    wrong = f"{(int(code) + 1) % 10**6:06d}"

    resp = await jwt_client.post("/v1/sms/trial/phone/confirm", json={"code": wrong})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "code"]
    assert _msg(resp) == "The code is not correct. 4 tries left."

    resp = await jwt_client.post("/v1/sms/trial/phone/confirm", json={"code": code})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "verified" and body["phone"] == PHONE
    assert body["code_expires_at"] is None

    row = await _row(session_factory, org_id)
    assert row.status == "verified" and row.code_hash is None
    audits = await _audit(session_factory, org_id, "sms.trial.verified")
    assert len(audits) == 1 and audits[0].payload == {"phone": PHONE}
    assert (await jwt_client.get("/v1/sms/trial")).json()["status"] == "verified"


async def test_confirm_expired_code(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    assert (await jwt_client.post("/v1/sms/trial/phone", json=START)).status_code == 200
    async with session_factory() as s:
        await s.execute(
            update(SmsTrialPhone)
            .where(SmsTrialPhone.organization_id == org_id)
            .values(code_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await s.commit()
    async_session.expire_all()

    resp = await jwt_client.post(
        "/v1/sms/trial/phone/confirm", json={"code": _code(sms_mock)}
    )
    assert resp.status_code == 422, resp.text
    assert _msg(resp) == "The code expired. Send a new code."


async def test_wrong_code_try_is_committed(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    """A wrong try survives the request: a new session reads the count, so
    a rollback cannot hand out extra tries."""
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    assert (await jwt_client.post("/v1/sms/trial/phone", json=START)).status_code == 200
    wrong = f"{(int(_code(sms_mock)) + 1) % 10**6:06d}"

    resp = await jwt_client.post("/v1/sms/trial/phone/confirm", json={"code": wrong})
    assert resp.status_code == 422, resp.text
    await async_session.rollback()
    assert (await _row(session_factory, org_id)).code_attempts == 1

    for _ in range(4):
        resp = await jwt_client.post(
            "/v1/sms/trial/phone/confirm", json={"code": wrong}
        )
        assert resp.status_code == 422, resp.text
    assert _msg(resp) == "The code is not correct. Send a new code."
    await async_session.rollback()
    row = await _row(session_factory, org_id)
    assert row.code_attempts == 5 and row.code_hash is None

    resp = await jwt_client.post(
        "/v1/sms/trial/phone/confirm", json={"code": _code(sms_mock)}
    )
    assert resp.status_code == 422, resp.text
    assert _msg(resp) == "Send a code first."


async def test_confirm_phone_taken_meanwhile(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    assert (await jwt_client.post("/v1/sms/trial/phone", json=START)).status_code == 200
    other_org, _, _ = await insert_org_and_key(
        async_session, org_name="Other", org_slug="other"
    )
    await verify_trial_phone(async_session, other_org, PHONE)

    resp = await jwt_client.post(
        "/v1/sms/trial/phone/confirm", json={"code": _code(sms_mock)}
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"].startswith("Another workspace uses this phone")
    assert (await _row(session_factory, org_id)).status == "pending"
    # The session is still usable after the refused verify.
    resp = await jwt_client.get("/v1/sms/trial")
    assert resp.status_code == 200 and resp.json()["status"] == "pending"


async def test_errors_never_name_a_carrier(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock
):
    texts = []
    await seed_sms_trial(async_session)

    async def post(path, body):
        texts.append((await jwt_client.post(path, json=body)).text)

    await post("/v1/sms/trial/phone/confirm", {"code": "123456"})
    for phone in ("+447700900123", TRIAL_E164):
        await post("/v1/sms/trial/phone", {**START, "phone": phone})
    for send in (_result(error_code="21610"), _result(error_code="30006")):
        sms_mock.send_sms.side_effect = send
        await post("/v1/sms/trial/phone", START)

    async def boom(**_kwargs):
        raise RuntimeError("Twilio connection reset")

    sms_mock.send_sms.side_effect = boom
    await post("/v1/sms/trial/phone", START)
    sms_mock.send_sms.side_effect = _result()
    await post("/v1/sms/trial/phone", START)
    await post("/v1/sms/trial/phone/confirm", {"code": "000000"})

    await set_sms_trial(async_session, ready=False)
    await post("/v1/sms/trial/phone", START)

    assert len(texts) == 9
    for text in texts:
        assert "twilio" not in text.lower() and "telnyx" not in text.lower(), text


async def test_code_goes_to_the_stored_phone(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    """The route texts and audits the phone core stored, not the request's."""
    from hailhq.api.routes import sms_trial as route
    from hailhq.core.sms_trial import start_phone_proof

    org_id = org_and_key[0]
    stored = "+14155550143"
    await seed_sms_trial(async_session)

    async def _stores_other(db, organization_id, **kwargs):
        return await start_phone_proof(
            db, organization_id, **{**kwargs, "phone": stored}
        )

    monkeypatch.setattr(route, "start_phone_proof", _stores_other)
    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 200, resp.text
    assert sms_mock.send_sms.call_args.kwargs["to_e164"] == stored
    audits = await _audit(session_factory, org_id, "sms.trial.code_sent")
    assert audits[0].payload == {"phone": stored}


def test_confirm_409_is_documented_as_phone_taken():
    from hailhq.api.main import app

    spec = app.openapi()
    confirm = spec["paths"]["/v1/sms/trial/phone/confirm"]["post"]["responses"]
    assert confirm["409"]["description"] == (
        "Another workspace uses this phone for trial texts. Use a different phone."
    )


async def test_confirm_refuses_full_width_digits(jwt_client) -> None:
    resp = await jwt_client.post(
        "/v1/sms/trial/phone/confirm",
        json={"code": "\uff11\uff12\uff13\uff14\uff15\uff16"},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "code"]
    # Refused by the schema, not by the route's "Send a code first."
    assert resp.json()["detail"][0]["type"] == "string_pattern_mismatch"


async def test_switching_phone_keeps_trial_texts_until_confirmed(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    """Verified A, code asked for B: B gets the code, A keeps getting trial
    texts. Confirming B moves the trial to B."""
    org_id = org_and_key[0]
    new_phone = "+14155550143"
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id, PHONE)

    resp = await jwt_client.post(
        "/v1/sms/trial/phone", json={**START, "phone": new_phone}
    )
    assert resp.status_code == 200, resp.text
    assert sms_mock.send_sms.call_args.kwargs["to_e164"] == new_phone
    code = _code(sms_mock)
    body = resp.json()
    assert body["status"] == "verified" and body["phone"] == PHONE
    assert body["pending_phone"] == new_phone
    assert body["code_expires_at"] is not None
    audits = await _audit(session_factory, org_id, "sms.trial.code_sent")
    assert [a.payload for a in audits] == [{"phone": new_phone}]

    text = {"to": PHONE, "body": "hi", "recipient_consent": True}
    sent = await jwt_client.post("/v1/sms", json=text)
    assert sent.status_code == 201, sent.text
    assert sent.json()["from_e164"] == TRIAL_E164

    resp = await jwt_client.post("/v1/sms/trial/phone/confirm", json={"code": code})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "verified" and body["phone"] == new_phone
    assert body["pending_phone"] is None and body["code_expires_at"] is None
    audits = await _audit(session_factory, org_id, "sms.trial.verified")
    assert [a.payload for a in audits] == [{"phone": new_phone}]

    refused = await jwt_client.post("/v1/sms", json=text)
    assert refused.status_code == 422, refused.text
    sent = await jwt_client.post("/v1/sms", json={**text, "to": new_phone})
    assert sent.status_code == 201, sent.text
    assert sent.json()["from_e164"] == TRIAL_E164


async def test_asking_again_for_the_verified_phone_clears_the_pending_one(
    jwt_client, org_and_key, async_session, monkeypatch, sms_mock, session_factory
):
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id, PHONE)
    switch = await jwt_client.post(
        "/v1/sms/trial/phone", json={**START, "phone": "+14155550143"}
    )
    assert switch.status_code == 200, switch.text
    sends = sms_mock.send_sms.call_count

    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)

    assert resp.status_code == 200, resp.text
    assert sms_mock.send_sms.call_count == sends
    body = resp.json()
    assert body["status"] == "verified" and body["phone"] == PHONE
    assert body["pending_phone"] is None and body["code_expires_at"] is None
    row = await _row(session_factory, org_id)
    assert row.pending_phone_e164 is None and row.code_hash is None
    assert (await jwt_client.get("/v1/sms/trial")).json()["pending_phone"] is None


async def test_stop_to_the_trial_number_refuses_trial_texts(
    jwt_client, org_and_key, async_session, sms_mock
):
    """After the trial phone replies STOP to a trial number, the consent
    check refuses its trial texts until it replies START."""
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id)
    await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164=PHONE,
        to_e164=TRIAL_E164,
        body="STOP",
        provider_message_sid="SM_stop",
        opt_out_type="STOP",
    )
    await async_session.commit()

    resp = await jwt_client.post(
        "/v1/sms",
        json={"to": PHONE, "body": "hi", "recipient_consent": True},
    )
    assert resp.status_code != 201, resp.text
    sms_mock.send_sms.assert_not_called()


async def test_no_code_goes_to_a_phone_that_replied_stop(
    jwt_client, org_and_key, async_session, sms_mock
):
    """A phone waiting for its code replies STOP to the trial number: the
    next code request is refused with no text sent."""
    await seed_sms_trial(async_session)
    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 200, resp.text
    await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164=PHONE,
        to_e164=TRIAL_E164,
        body="STOP",
        provider_message_sid="SM_stop_pending",
        opt_out_type="STOP",
    )
    await async_session.commit()
    sms_mock.send_sms.reset_mock()

    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["msg"] == (
        "This phone replied STOP to Hail. Reply START first."
    )
    assert resp.json()["detail"][0]["loc"] == ["body", "phone"]
    sms_mock.send_sms.assert_not_called()


# A UK mobile (the numbering plan's example number): Hail's sender name
# reaches it, a US number does not.
UK_PHONE = "+447400123456"
UK_TEXT = {"to": UK_PHONE, "body": "hi", "recipient_consent": True}


@pytest.fixture
def carrier_ready(monkeypatch):
    monkeypatch.setattr("hailhq.core.sms_trial.sms_route_configured", lambda _: True)


async def test_trial_works_abroad_from_code_to_text(
    jwt_client, org_and_key, async_session, sms_mock, session_factory, carrier_ready
):
    """A phone outside the US gets its code and its trial texts from Hail's
    sender name, free, and is never told to reply."""
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)

    resp = await jwt_client.post(
        "/v1/sms/trial/phone", json={**START, "phone": UK_PHONE}
    )
    assert resp.status_code == 200, resp.text
    sent = sms_mock.send_sms.call_args.kwargs
    assert (sent["from_e164"], sent["to_e164"]) == ("HAIL", UK_PHONE)
    assert "STOP" not in sent["body"]
    async with session_factory() as s:
        counted = (await s.execute(select(FreeCodeSend))).scalars().all()
    # No plan and no number of its own: counted with the signups' codes.
    assert [(c.kind, c.organization_id, c.phone_e164) for c in counted] == [
        ("trial", org_id, UK_PHONE)
    ]

    resp = await jwt_client.post(
        "/v1/sms/trial/phone/confirm", json={"code": _code(sms_mock)}
    )
    assert resp.status_code == 200, resp.text
    before = resp.json()["texts_left"]

    text = await jwt_client.post("/v1/sms", json=UK_TEXT)
    assert text.status_code == 201, text.text
    assert text.json()["from_e164"] == "HAIL"
    assert text.json()["body"] == "[Hail trial] hi\nHail does not read replies."
    after = (await jwt_client.get("/v1/sms/trial")).json()
    assert after["texts_used"] == 1 and after["texts_left"] == before - 1
    async with session_factory() as s:
        assert (await s.execute(select(func.count(UsageEvent.id)))).scalar_one() == 0


async def test_sender_name_code_names_the_messaging_service(
    jwt_client, async_session, sms_mock, carrier_ready
):
    """A carrier that sends sender names through a messaging service gets the
    workspace's."""
    sms_mock.sender_id_needs_messaging_service = True
    await seed_sms_trial(async_session)
    resp = await jwt_client.post(
        "/v1/sms/trial/phone", json={**START, "phone": UK_PHONE}
    )
    assert resp.status_code == 200, resp.text
    sent = sms_mock.send_sms.call_args.kwargs
    assert sent["messaging_service_sid"] == "MG_test_service"


async def test_failed_sender_setup_keeps_the_earlier_code(
    jwt_client, org_and_key, async_session, sms_mock, session_factory, carrier_ready
):
    """The carrier refuses to set the sender name up: nothing was sent, so an
    earlier code still works and the try counts toward no limit."""
    await seed_sms_trial(async_session)
    body = {**START, "phone": UK_PHONE}
    assert (await jwt_client.post("/v1/sms/trial/phone", json=body)).status_code == 200
    code = _code(sms_mock)

    sms_mock.sender_id_needs_messaging_service = True
    sms_mock.ensure_messaging_service.side_effect = RuntimeError("carrier down")
    resp = await jwt_client.post("/v1/sms/trial/phone", json=body)
    assert resp.status_code == 502, resp.text
    assert sms_mock.send_sms.call_count == 1
    assert len((await _row(session_factory, org_and_key[0])).code_send_log) == 1
    async with session_factory() as s:
        assert (await s.execute(select(func.count(FreeCodeSend.id)))).scalar_one() == 1

    resp = await jwt_client.post("/v1/sms/trial/phone/confirm", json={"code": code})
    assert resp.status_code == 200, resp.text


async def test_sender_name_code_never_asks_for_a_reply(
    jwt_client, async_session, sms_mock, carrier_ready
):
    """American Samoa can text the US, but its code comes from Hail's sender
    name, which has no number to reply STOP to."""
    await seed_sms_trial(async_session)
    resp = await jwt_client.post(
        "/v1/sms/trial/phone", json={**START, "phone": "+16847331234"}
    )
    assert resp.status_code == 200, resp.text
    sent = sms_mock.send_sms.call_args.kwargs
    assert sent["from_e164"] == "HAIL" and "STOP" not in sent["body"]


async def test_codes_abroad_stop_at_the_code_limits(
    jwt_client, async_session, sms_mock, monkeypatch, carrier_ready
):
    await seed_sms_trial(async_session)
    monkeypatch.setattr(
        free_codes,
        "CODE_LIMITS",
        (free_codes._Limit("all", "trial", timedelta(hours=1), 1),),
    )
    body = {**START, "phone": UK_PHONE}
    assert (await jwt_client.post("/v1/sms/trial/phone", json=body)).status_code == 200
    resp = await jwt_client.post("/v1/sms/trial/phone", json=body)
    assert resp.status_code == 429, resp.text
    assert resp.headers["Hail-Error-Code"] == "code_limit_all"
    assert 3500 < int(resp.headers["Retry-After"]) <= 3600
    # A US phone keeps its own limits.
    assert (await jwt_client.post("/v1/sms/trial/phone", json=START)).status_code == 200
    assert sms_mock.send_sms.call_count == 2

    async def plan(_db, _org):
        return object()

    # A customer's codes never wait for the signups' ones.
    monkeypatch.setattr("hailhq.api.routes.phone_checks.active_plan", plan)
    assert (await jwt_client.post("/v1/sms/trial/phone", json=body)).status_code == 200


async def test_code_is_refused_for_a_blocked_destination(
    jwt_client, async_session, sms_mock, monkeypatch, carrier_ready
):
    await seed_sms_trial(async_session)
    monkeypatch.setattr(
        "hailhq.core.compliance_gate._parse_blocked_prefixes", lambda: ("+4474",)
    )
    resp = await jwt_client.post(
        "/v1/sms/trial/phone", json={**START, "phone": UK_PHONE}
    )
    assert resp.status_code == 422, resp.text
    assert "kind of number cannot get a check code. Use another phone." in _msg(resp)
    sms_mock.send_sms.assert_not_called()


async def test_code_refused_for_the_workspace_never_blames_the_phone(
    jwt_client, org_and_key, async_session, sms_mock, monkeypatch
):
    """The workspace sent its most texts for the hour: another phone does not
    help, so the refusal says to wait."""
    await seed_sms_trial(async_session)
    monkeypatch.setattr(settings, "hail_velocity_sms_per_hour", 1)
    await seed_trial_texts(async_session, org_and_key[0], 1)
    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 422, resp.text
    assert "Try again later." in _msg(resp) and "another phone" not in _msg(resp)
    sms_mock.send_sms.assert_not_called()


async def test_own_sender_id_abroad_comes_before_the_trial(
    jwt_client, org_and_key, async_session, sms_mock, carrier_ready, add_phone_number
):
    """A workspace with its own sender ID can text that country itself: no
    trial text is used."""
    org_id = org_and_key[0]
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id, UK_PHONE)
    async_session.add(
        SmsSenderIdentity(organization_id=org_id, custom_sender_id="Northgate")
    )
    await async_session.commit()
    resp = await jwt_client.post("/v1/sms", json=UK_TEXT)
    if resp.status_code == 201:
        assert resp.json()["from_e164"] == "Northgate"
    else:
        assert resp.status_code == 402, resp.text
    status = (await jwt_client.get("/v1/sms/trial")).json()
    assert status["texts_used"] == 0
    # So the console offers no trial there.
    assert status["own_sender"] == "Northgate"
    # A text with no ``from`` goes under the sender ID also when the workspace
    # has a number that can text there.
    await add_phone_number(async_session, org_id, e164="+14155550123")
    status = (await jwt_client.get("/v1/sms/trial")).json()
    assert status["own_sender"] == "Northgate"


async def test_a_refusal_offers_no_trial_when_the_own_sender_id_sends(
    client, free_org_and_key, async_session, sms_mock, carrier_ready
):
    org_id, _, plain = free_org_and_key
    await seed_sms_trial(async_session)
    await verify_trial_phone(async_session, org_id, UK_PHONE)
    async_session.add(
        SmsSenderIdentity(organization_id=org_id, custom_sender_id="Northgate")
    )
    await async_session.commit()
    resp = await client.post(
        "/v1/sms", json=UK_TEXT, headers={"Authorization": f"Bearer {plain}"}
    )
    assert resp.status_code == 402, resp.text
    assert sms_trial.TRIAL_HINT not in resp.json()["detail"]


async def test_code_abroad_waits_when_the_daily_cost_is_reached(
    jwt_client, async_session, session_factory, sms_mock, monkeypatch, carrier_ready
):
    """Codes abroad spend from the same daily limit as trial texts abroad."""
    await seed_sms_trial(async_session)
    cost = sms_trial.segment_cost_micros(UK_PHONE, "twilio")
    monkeypatch.setattr(sms_trial, "ABROAD_DAY_COST_LIMIT_MICROS", cost)
    body = {**START, "phone": UK_PHONE}
    assert (await jwt_client.post("/v1/sms/trial/phone", json=body)).status_code == 200
    resp = await jwt_client.post("/v1/sms/trial/phone", json=body)
    assert resp.status_code == 429, resp.text
    assert resp.json()["detail"] == sms_trial.TRIAL_PAUSED
    async with session_factory() as s:
        assert len((await s.execute(select(FreeCodeSend))).scalars().all()) == 1
    # The US is not part of that limit.
    assert (await jwt_client.post("/v1/sms/trial/phone", json=START)).status_code == 200
    assert sms_mock.send_sms.call_count == 2


async def test_code_abroad_never_waits_long_for_the_cost_lock(
    jwt_client, async_session, session_factory, sms_mock, monkeypatch, carrier_ready
):
    """A trial claim that holds the cost lock may need the connection this
    request holds, so the wait ends soon with a try again answer."""
    await seed_sms_trial(async_session)
    monkeypatch.setattr(free_codes, "_LOCK_TIMEOUT", "100ms")
    async with session_factory() as claim:
        await key_lock(claim, sms_trial._COST_LOCK_KEY)
        resp = await jwt_client.post(
            "/v1/sms/trial/phone", json={**START, "phone": UK_PHONE}
        )
        await claim.rollback()
    assert resp.status_code == 503, resp.text
    assert resp.headers["Retry-After"] == "60"
    sms_mock.send_sms.assert_not_called()


async def test_a_slow_carrier_never_holds_the_code_request(
    jwt_client, async_session, sms_mock, monkeypatch, carrier_ready
):
    """The code may still arrive, so it is kept and the answer says so."""
    await seed_sms_trial(async_session)

    async def never(**_kw):
        await asyncio.sleep(60)

    sms_mock.send_sms.side_effect = never
    monkeypatch.setattr("hailhq.api.routes.sms_trial.CODE_TEXT_SEND_SECONDS", 0.05)
    resp = await jwt_client.post("/v1/sms/trial/phone", json=START)
    assert resp.status_code == 502, resp.text
    status = (await jwt_client.get("/v1/sms/trial")).json()
    assert status["status"] == "pending" and status["code_expires_at"] is not None
