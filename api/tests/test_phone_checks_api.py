"""Routes for phone checks: send a code by text or call, confirm, list, stop."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import phonenumbers
import pytest
from hailhq.api import check_calls
from hailhq.api.routes import phone_checks as phone_check_routes
from hailhq.core import code_methods, free_codes, sms_trial
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.compliance_gate import GateResult, add_suppression, check_sms_allowed
from hailhq.core.config import settings
from hailhq.core.models import (
    AccountCredit,
    AuditLog,
    Call,
    CallEvent,
    ChannelSuspension,
    FreeCodeSend,
    PhoneCheck,
    PhoneNumber,
    Sms,
    UsageEvent,
    WebhookDelivery,
    WebhookSubscription,
    WelcomeCall,
)
from hailhq.core.phone_checks import (
    PHONE_CHECK_CALL_META,
    PHONE_CHECK_MAX_DURATION_SECONDS,
    open_code_calls,
)
from hailhq.core.pool import CALL_META_FROM_POOL, sweep_pool_reservations
from hailhq.core.providers.sms import ProviderSmsResult
from hailhq.core.reconcile import sweep_stale_calls
from hailhq.core.schemas import CallCreate
from hailhq.core.secret_cipher import generate_key
from hailhq.core.sender_id import resolve_sender
from hailhq.core.sms_ingest import ingest_inbound_sms
from hailhq.core.sms_reach import number_can_text
from hailhq.core.telephony_catalog import sells_in
from livekit.api import ServerError, SipCallError
from pydantic import ValidationError
from sqlalchemy import select, text, update

from .conftest import insert_org_and_key, seed_sms_trial

# French example mobiles: texts there carry HAIL.
FR_PHONE = "+33612345678"
OTHER_FR_PHONE = "+33612345679"
US_PHONE = "+12025550123"
POOL_E164 = "+12025550188"
TRIAL_E164 = "+18005550199"


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())


@pytest.fixture(autouse=True)
def sender_carrier_set_up(monkeypatch):
    """The sender-name carrier has credentials, as in production."""
    monkeypatch.setattr(settings, "sender_id_sms_carrier", "twilio")
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test_token")


@pytest.fixture(autouse=True)
def call_countries(monkeypatch) -> set[str]:
    """The countries the carrier does not let Hail call: none, until a test
    adds one. Never asks the carrier."""
    blocked: set[str] = set()

    async def _allowed(_provider, country):
        return country not in blocked

    monkeypatch.setattr(code_methods, "calls_allowed", _allowed)
    return blocked


@pytest.fixture(autouse=True)
def no_line_wait(monkeypatch):
    """The code call waits for the line after the answer; tests do not."""
    monkeypatch.setattr(check_calls, "PHONE_CHECK_LINE_SECONDS", 0)


def _auth(plain: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain}"}


def _code(sms_mock) -> str:
    return re.search(r"code is (\d{6})", sms_mock.send_sms.call_args.kwargs["body"])[1]


def _msg(resp) -> str:
    detail = resp.json()["detail"]
    return detail if isinstance(detail, str) else detail[0]["msg"]


async def _pool(session) -> PhoneNumber:
    number = PhoneNumber(
        organization_id=None,
        e164=POOL_E164,
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="twilio",
        provider_resource_id="PN_pool",
        provisioning_state="active",
        is_pool=True,
    )
    session.add(number)
    await session.commit()
    return number


async def _rows(session_factory, model, *where):
    async with session_factory() as s:
        return list((await s.execute(select(model).where(*where))).scalars())


async def _start(client, plain, phone, method="sms", **extra):
    return await client.post(
        "/v1/phone-checks",
        json={"phone_e164": phone, "method": method, **extra},
        headers=_auth(plain),
    )


def _no_name_phone(*, blocked: bool = False) -> str:
    """A mobile in a country Hail sells in that shows no sender name, and
    that a US number can text (or cannot, with ``blocked``)."""
    for region in sorted(phonenumbers.SUPPORTED_REGIONS):
        example = phonenumbers.example_number_for_type(
            region, phonenumbers.PhoneNumberType.MOBILE
        )
        if example is None or example.country_code == 1:
            continue
        phone = phonenumbers.format_number(example, phonenumbers.PhoneNumberFormat.E164)
        if (
            sells_in(region)
            and resolve_sender(phone, None, carrier="twilio").sender_id is None
            and number_can_text("twilio", "US", phone) is not blocked
        ):
            return phone
    pytest.skip("the sender tables hold no such country")


# --- Code by text -------------------------------------------------------


async def test_text_to_sender_name_country_uses_hail(
    client, org_and_key, sms_mock, session_factory
):
    org_id, _, plain = org_and_key
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["phone_e164"], body["method"], body["status"]) == (
        FR_PHONE,
        "sms",
        "pending",
    )
    assert body["verified_at"] is None
    assert body["last_send"] == "sent"
    sent = sms_mock.send_sms.call_args.kwargs
    assert (sent["from_e164"], sent["to_e164"]) == ("HAIL", FR_PHONE)
    assert re.search(r"code is \d{6}", sent["body"])
    assert "STOP" not in sent["body"]
    # No Sms row: the code never reaches anything the workspace reads.
    assert await _rows(session_factory, Sms, Sms.organization_id == org_id) == []
    # Phone check codes are free.
    assert (
        await _rows(session_factory, UsageEvent, UsageEvent.organization_id == org_id)
        == []
    )


async def test_text_normalizes_the_phone(client, org_and_key, sms_mock):
    _, _, plain = org_and_key
    resp = await _start(client, plain, "+33 6 12 34 56 78")
    assert resp.status_code == 201, resp.text
    assert resp.json()["phone_e164"] == FR_PHONE
    assert sms_mock.send_sms.call_args.kwargs["to_e164"] == FR_PHONE


async def test_bad_phone_is_422(client, org_and_key, sms_mock):
    _, _, plain = org_and_key
    resp = await _start(client, plain, "not a phone")
    assert resp.status_code == 422
    sms_mock.send_sms.assert_not_called()


async def test_text_to_us_uses_the_shared_number(
    client, org_and_key, sms_mock, async_session, session_factory
):
    org_id, _, plain = org_and_key
    await seed_sms_trial(async_session, e164=TRIAL_E164)
    resp = await _start(client, plain, US_PHONE)
    assert resp.status_code == 201, resp.text
    sent = sms_mock.send_sms.call_args.kwargs
    assert (sent["from_e164"], sent["to_e164"]) == (TRIAL_E164, US_PHONE)
    assert "Reply STOP" in sent["body"]
    assert (
        await _rows(session_factory, UsageEvent, UsageEvent.organization_id == org_id)
        == []
    )


async def test_stop_to_a_code_text_refuses_the_next_code_text(
    client, org_and_key, sms_mock, async_session, call_countries
):
    """A code text from the shared number says "Reply STOP to opt out".
    STOP stops code texts from that number to the phone, in every
    workspace. The workspace's own numbers may still text it. START undoes
    it."""
    org_id, _, plain = org_and_key
    await seed_sms_trial(async_session, e164=TRIAL_E164)
    assert (await _start(client, plain, US_PHONE)).status_code == 201
    assert "Reply STOP" in sms_mock.send_sms.call_args.kwargs["body"]

    result = await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164=US_PHONE,
        to_e164=TRIAL_E164,
        body="STOP",
        provider_message_sid=f"SM{uuid.uuid4().hex}",
        opt_out_type=None,
    )
    await async_session.commit()
    assert result.dropped_reason == "trial_number_keyword"

    resp = await _start(client, plain, US_PHONE)
    assert resp.status_code == 403
    assert _msg(resp) == phone_check_routes._CODE_TEXTS_STOPPED
    assert sms_mock.send_sms.call_count == 1
    # With no call either, the answer never says to use one.
    await _pool(async_session)
    call_countries.add("US")
    no_way = await _start(client, plain, US_PHONE)
    assert no_way.status_code == 422
    assert no_way.json()["detail"][0]["loc"] == ["body", "phone_e164"]
    # The phone opted out, not its country: START still brings code texts back.
    assert _msg(no_way) == phone_check_routes._CODE_TEXTS_STOPPED_NO_CALL
    call_countries.clear()
    # Not a workspace opt-out: its own numbers may still text the phone.
    assert (await check_sms_allowed(async_session, org_id, US_PHONE)).allowed
    # Another workspace gets no code text from the shared number either.
    _, _, other = await insert_org_and_key(async_session, org_slug="other-co")
    assert (await _start(client, other, US_PHONE)).status_code == 403

    await ingest_inbound_sms(
        async_session,
        carrier="twilio",
        from_e164=US_PHONE,
        to_e164=TRIAL_E164,
        body="START",
        provider_message_sid=f"SM{uuid.uuid4().hex}",
        opt_out_type=None,
    )
    await async_session.commit()
    assert (await _start(client, plain, US_PHONE)).status_code == 201


@pytest.mark.parametrize("abroad", [True, False])
async def test_text_with_no_sender_is_422(
    client, org_and_key, sms_mock, async_session, session_factory, abroad
):
    # A country neither sender reaches, or the US with no shared number set up.
    phone = _no_name_phone(blocked=True) if abroad else US_PHONE
    if abroad:
        await seed_sms_trial(async_session, e164=TRIAL_E164)
    org_id, _, plain = org_and_key
    resp = await _start(client, plain, phone)
    assert resp.status_code == 422
    assert (
        _msg(resp) == "Texts to this country cannot carry a code. Use a call instead."
    )
    assert resp.json()["detail"][0]["loc"] == ["body", "method"]
    sms_mock.send_sms.assert_not_called()
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org_id)
        == []
    )


async def test_text_refused_by_carrier_is_422_and_keeps_no_send(
    client, org_and_key, sms_mock, session_factory
):
    org_id, _, plain = org_and_key

    async def _refused(**_kwargs):
        return ProviderSmsResult(
            provider_message_sid=None,
            status="failed",
            segment_count=1,
            error_code="30006",
        )

    sms_mock.send_sms.side_effect = _refused
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 422
    # On the method, as every refusal a call gets past: clients call instead.
    assert resp.json()["detail"][0]["loc"] == ["body", "method"]
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org_id)
        == []
    )
    assert (
        await _rows(session_factory, UsageEvent, UsageEvent.organization_id == org_id)
        == []
    )


async def test_text_abroad_uses_the_shared_number_where_no_name_shows(
    client, org_and_key, sms_mock, async_session
):
    _, _, plain = org_and_key
    await seed_sms_trial(async_session, e164=TRIAL_E164)
    phone = _no_name_phone()
    resp = await _start(client, plain, phone)
    assert resp.status_code == 201, resp.text
    sent = sms_mock.send_sms.call_args.kwargs
    assert (sent["from_e164"], sent["to_e164"]) == (TRIAL_E164, phone)
    # A reply from abroad never reaches a US number: no STOP line.
    assert "STOP" not in sent["body"]


@pytest.mark.parametrize("by_name", [True, False])
async def test_code_texts_abroad_stop_at_the_daily_cost_limit(
    client,
    org_and_key,
    sms_mock,
    async_session,
    session_factory,
    monkeypatch,
    call_countries,
    by_name,
):
    """The codes and trial texts abroad of every workspace share one cost
    limit. Past it a code goes by call; US codes still go by text."""
    org_id, _, plain = org_and_key
    await seed_sms_trial(async_session, e164=TRIAL_E164)
    phone = FR_PHONE if by_name else _no_name_phone()
    cost = sms_trial.segment_cost_micros(phone, "twilio")
    monkeypatch.setattr(sms_trial, "ABROAD_DAY_COST_LIMIT_MICROS", cost * 2)
    assert (await _start(client, plain, phone)).status_code == 201
    # The last one that fits, and counted once each, also just after the send.
    assert (await _start(client, plain, phone)).status_code == 201
    resp = await _start(client, plain, phone)
    assert resp.status_code == 422
    assert _msg(resp) == phone_check_routes._TEXTS_PAUSED
    assert resp.json()["detail"][0]["loc"] == ["body", "method"]
    assert sms_mock.send_sms.call_count == 2
    rows = await _rows(
        session_factory, PhoneCheck, PhoneCheck.organization_id == org_id
    )
    # The refused code left the last sent one in place.
    assert len(rows) == 1 and len(rows[0].send_log) == 2
    assert (await _start(client, plain, US_PHONE)).status_code == 201
    # With no call either, the pause is still named, never as the country.
    await _pool(async_session)
    call_countries.add(phonenumbers.region_code_for_number(phonenumbers.parse(phone)))
    resp = await _start(client, plain, phone)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "phone_e164"]
    assert _msg(resp) == phone_check_routes._TEXTS_PAUSED_NO_CALL


async def test_a_refused_text_leaves_the_daily_cost_limit_alone(
    client, org_and_key, sms_mock, async_session, monkeypatch
):
    _, _, plain = org_and_key
    cost = sms_trial.segment_cost_micros(FR_PHONE, "twilio")
    monkeypatch.setattr(sms_trial, "ABROAD_DAY_COST_LIMIT_MICROS", cost)
    works = sms_mock.send_sms.side_effect
    sms_mock.send_sms.side_effect = _failed_result
    assert (await _start(client, plain, FR_PHONE)).status_code == 422
    sms_mock.send_sms.side_effect = works
    assert (await _start(client, plain, FR_PHONE)).status_code == 201


async def _failed_result(**_kwargs) -> ProviderSmsResult:
    return ProviderSmsResult(
        provider_message_sid=None, status="failed", segment_count=0, error_code="21408"
    )


async def test_a_landline_abroad_gets_no_text(
    client, org_and_key, sms_mock, async_session, call_countries
):
    """Free texts abroad go to mobiles only, as for trial texts. The answer is
    on the method, so clients call instead."""
    _, _, plain = org_and_key
    landline = phonenumbers.format_number(
        phonenumbers.example_number_for_type(
            "FR", phonenumbers.PhoneNumberType.FIXED_LINE
        ),
        phonenumbers.PhoneNumberFormat.E164,
    )
    resp = await _start(client, plain, landline)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "method"]
    sms_mock.send_sms.assert_not_called()
    # With no call either, the phone is named, never its country.
    await _pool(async_session)
    call_countries.add("FR")
    resp = await _start(client, plain, landline)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "phone_e164"]
    assert _msg(resp) == phone_check_routes._NOT_MOBILE_NO_CALL
    sms_mock.send_sms.assert_not_called()


async def test_text_send_error_is_201_unconfirmed_and_keeps_the_code(
    client, org_and_key, sms_mock, session_factory
):
    """A timeout may come after the carrier sent the code: the check comes
    back so the person can type the code, marked unconfirmed. The send
    counts toward the limits. Nothing is billed."""
    org_id, _, plain = org_and_key
    sms_mock.send_sms.side_effect = TimeoutError("slow")
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["status"], body["last_send"]) == ("pending", "unconfirmed")
    rows = await _rows(
        session_factory, PhoneCheck, PhoneCheck.organization_id == org_id
    )
    assert len(rows) == 1 and len(rows[0].send_log) == 1
    assert str(rows[0].id) == body["id"]
    assert (
        await _rows(session_factory, UsageEvent, UsageEvent.organization_id == org_id)
        == []
    )
    # The code that may have arrived still confirms.
    confirm = await client.post(
        f"/v1/phone-checks/{body['id']}/confirm",
        json={"code": _code(sms_mock)},
        headers=_auth(plain),
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["last_send"] == "unconfirmed"


async def test_sender_carrier_not_set_up_is_422_and_bills_nothing(
    client, org_and_key, sms_mock, session_factory, monkeypatch
):
    """A server whose sender-name carrier has no credentials cannot text a
    code: it says so, sends nothing, and counts nothing."""
    org_id, _, plain = org_and_key
    monkeypatch.setattr(settings, "twilio_account_sid", "")
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 422
    assert _msg(resp) == phone_check_routes._NO_TEXT_SENDER
    sms_mock.send_sms.assert_not_awaited()
    assert (
        await _rows(session_factory, UsageEvent, UsageEvent.organization_id == org_id)
        == []
    )


async def test_shared_number_carrier_not_set_up_is_422(
    client, org_and_key, sms_mock, async_session, monkeypatch
):
    """The shared US number's carrier needs credentials too: without them
    the code never leaves, so say so instead of 'may still arrive'."""
    _, _, plain = org_and_key
    await seed_sms_trial(async_session, e164=TRIAL_E164)
    monkeypatch.setattr(settings, "twilio_account_sid", "")
    resp = await _start(client, plain, US_PHONE)
    assert resp.status_code == 422
    assert _msg(resp) == phone_check_routes._NO_TEXT_SENDER
    sms_mock.send_sms.assert_not_awaited()


# --- Codes are free; rate limits ------------------------------------------


async def _no_number_org(session, slug=None, user=None):
    org, _, plain = await insert_org_and_key(
        session,
        org_slug=slug or f"trial-{uuid.uuid4().hex[:8]}",
        initial_credit_cents=0,
        **({"auth_user_id": user} if user else {}),
    )
    return org, plain


async def _codes_sent(
    session,
    n,
    *,
    kind="trial",
    org=None,
    user=None,
    phone="+33612345671",
    ago=timedelta(seconds=5),
):
    """``n`` codes already sent (by default by someone else, from another
    workspace, to another phone)."""
    at = datetime.now(timezone.utc) - ago
    session.add_all(
        FreeCodeSend(
            kind=kind,
            organization_id=org or uuid.uuid4(),
            user_id=uuid.UUID(user) if user else uuid.uuid4(),
            phone_e164=phone,
            sent_at=at,
        )
        for _ in range(n)
    )
    await session.commit()


async def _add_credit(session, org):
    session.add(
        AccountCredit(
            organization_id=org,
            kind="credit",
            channel="credit",
            amount_cents=500,
            source="test",
            ref="test",
        )
    )
    await session.commit()


async def _code_rows(session_factory, org):
    return await _rows(
        session_factory, FreeCodeSend, FreeCodeSend.organization_id == org
    )


def _size(scope, kind, window):
    """The size of one limit in CODE_LIMITS."""
    return next(
        lim.size
        for lim in free_codes.CODE_LIMITS
        if (lim.scope, lim.kind, lim.window) == (scope, kind, window)
    )


_WAIT, _DAY = free_codes.CODE_WAIT, timedelta(days=1)
_PHONE_WAIT = _size("phone", None, _WAIT)
_PERSON_WAIT = _size("person", "trial", _WAIT)


def _no_cost_words(text_: str) -> None:
    """A code refusal never asks for money or a number."""
    for word in ("credit", "plan", "pay", "number of your own", "get a number"):
        assert word not in text_.lower()


@pytest.mark.parametrize("own_number", [False, True])
@pytest.mark.parametrize("method", ["sms", "call"])
async def test_codes_need_no_credits_or_plan(
    client,
    async_session,
    session_factory,
    sms_mock,
    livekit_mock,
    add_phone_number,
    method,
    own_number,
):
    """A code is free for every workspace, with or without a number of its
    own, with no credits and no plan. Its row names the person who asked
    and the kind of workspace, for the rate limits."""
    user = str(uuid.uuid4())
    org, plain = await _no_number_org(async_session, user=user)
    if own_number:
        await add_phone_number(async_session, org, e164="+14155551234")
    await _pool(async_session)
    resp = await _start(client, plain, FR_PHONE, method=method)
    assert resp.status_code == 201, resp.text
    [row] = await _code_rows(session_factory, org)
    assert (row.kind, str(row.user_id), row.phone_e164) == (
        "number" if own_number else "trial",
        user,
        FR_PHONE,
    )


async def test_a_welcome_call_phone_code_is_free(client, async_session, sms_mock):
    """A new user with no credits gets a code to the phone of their waiting
    welcome call, and to any other phone."""
    org, _, plain = await insert_org_and_key(
        async_session, org_slug="new-signup", initial_credit_cents=0
    )
    async_session.add(
        WelcomeCall(
            user_id=uuid.uuid4(),
            organization_id=org,
            phone_e164=FR_PHONE,
            first_name="Sam",
            workspace_name="Northgate Dental",
            email="sam@example.com",
            due_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()
    assert (await _start(client, plain, FR_PHONE)).status_code == 201
    assert (await _start(client, plain, OTHER_FR_PHONE)).status_code == 201


def test_a_few_codes_in_a_row_wait_half_a_minute_at_most():
    """Every scope a person fills by asking again has a short window that
    fills well before its limit per day."""
    assert free_codes.CODE_WAIT == timedelta(seconds=30)
    for limit in free_codes.CODE_LIMITS:
        if limit.scope == "all":
            continue
        assert limit.window in (_WAIT, _DAY)
        assert (
            _size(limit.scope, limit.kind, _DAY)
            >= _size(limit.scope, limit.kind, _WAIT) * 2
        )


def _limit_cases():
    """One case per entry of CODE_LIMITS: who sent the codes that fill it."""
    for limit in free_codes.CODE_LIMITS:
        yield pytest.param(limit, id=f"{limit.scope}-{limit.kind}-{limit.window}")


@pytest.mark.parametrize("limit", _limit_cases())
async def test_every_code_limit_is_a_429_with_when_to_try_again(
    client, async_session, sms_mock, add_phone_number, limit
):
    """Each limit in the table refuses one more code with 429: Retry-After
    says when the oldest code it counts leaves its window, the text says
    when in words and what to do, the Hail-Error-Code header names it, and
    nothing asks for credits, a plan or a number. Once those codes leave
    the window, a code goes out."""
    user = str(uuid.uuid4())
    org, plain = await _no_number_org(async_session, user=user)
    if limit.kind == "number":
        await add_phone_number(async_session, org, e164="+14155551234")
    kind = limit.kind or "trial"
    # Fill the limit just inside its window, from the scope it counts.
    ago = limit.window - timedelta(seconds=20)
    fill = {
        "phone": {"phone": FR_PHONE},
        "sender_phone": {"phone": FR_PHONE, "org": org},
        "workspace": {"org": org},
        "person": {"user": user},
        "all": {},
    }[limit.scope]
    await _codes_sent(async_session, limit.size, kind=kind, ago=ago, **fill)

    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 429, resp.text
    scope = "phone" if limit.scope == "sender_phone" else limit.scope
    assert resp.headers["Hail-Error-Code"] == f"code_limit_{scope}"
    wait = int(resp.headers["Retry-After"])
    assert 5 <= wait <= 21
    assert f"Try again in {wait} seconds" in _msg(resp)
    _no_cost_words(_msg(resp))
    sms_mock.send_sms.assert_not_called()

    await async_session.execute(
        update(FreeCodeSend).values(
            sent_at=FreeCodeSend.sent_at - timedelta(seconds=30)
        )
    )
    await async_session.commit()
    assert (await _start(client, plain, FR_PHONE)).status_code == 201


async def test_one_person_cannot_stop_a_phones_codes_elsewhere(
    client, async_session, sms_mock
):
    """A person at their limit for a phone, over two workspaces, is refused
    in both; the phone still gets a code from someone else."""
    for window in (_WAIT, _DAY):
        assert _size("sender_phone", None, window) < _size("phone", None, window)
    user = str(uuid.uuid4())
    size = _size("sender_phone", None, _DAY)
    plains = []
    for n in (size // 2, size - size // 2):
        org, plain = await _no_number_org(async_session, user=user)
        plains.append(plain)
        await _codes_sent(
            async_session,
            n,
            org=org,
            user=user,
            phone=FR_PHONE,
            ago=timedelta(hours=2),
        )
    for plain in plains:
        refused = await _start(client, plain, FR_PHONE)
        assert refused.status_code == 429
        assert refused.headers["Hail-Error-Code"] == "code_limit_phone"
    _, other = await _no_number_org(async_session)
    assert (await _start(client, other, FR_PHONE)).status_code == 201


@pytest.mark.parametrize("kind", ["trial", "number"])
@pytest.mark.parametrize("scope", ["workspace", "person"])
def test_the_hour_for_all_holds_many_senders_days(kind, scope):
    """A sender can use a whole day's codes within the hour, so the hour for
    every workspace is many times that."""
    everyone = _size("all", kind, timedelta(hours=1))
    assert everyone >= 20 * _size(scope, kind, _DAY)


async def test_a_workspace_on_a_plan_is_not_limited_as_a_signup(
    client, async_session, session_factory, sms_mock, monkeypatch
):
    """On a plan, with no number yet: its codes count with the customers'
    codes. Credits alone (they can be free) leave it with the signups."""
    org, plain = await _no_number_org(async_session)
    await _add_credit(async_session, org)
    assert (await _start(client, plain, FR_PHONE)).status_code == 201

    async def plan(_db, _org):
        return object()

    monkeypatch.setattr(phone_check_routes, "active_plan", plan)
    assert (await _start(client, plain, OTHER_FR_PHONE)).status_code == 201
    rows = await _code_rows(session_factory, org)
    assert {r.phone_e164: r.kind for r in rows} == {
        FR_PHONE: "trial",
        OTHER_FR_PHONE: "number",
    }


async def test_the_limit_with_the_longest_wait_answers(client, async_session, sms_mock):
    """Two limits full at once: the 429 names the one that ends last."""
    org, plain = await _no_number_org(async_session)
    await _codes_sent(
        async_session,
        _size("phone", None, _DAY),
        phone=FR_PHONE,
        ago=timedelta(hours=2),
    )
    await _codes_sent(
        async_session,
        _size("workspace", "trial", _WAIT),
        org=org,
        ago=timedelta(seconds=10),
    )
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 429
    assert resp.headers["Hail-Error-Code"] == "code_limit_phone"
    assert "Try again in 22 hours, or use another phone." in _msg(resp)


async def test_codes_from_workspaces_with_a_number_stay_out_of_the_limit_for_all(
    client, async_session, sms_mock, add_phone_number, monkeypatch, caplog
):
    """The limit across every workspace counts only workspaces trying Hail:
    reaching it is logged, refuses their codes, and never a code of a
    workspace with a number of its own."""
    monkeypatch.setattr(
        free_codes,
        "CODE_LIMITS",
        (free_codes._Limit("all", "trial", timedelta(hours=1), 1),),
    )
    await _codes_sent(async_session, 1)
    _, trial_plain = await _no_number_org(async_session)
    with caplog.at_level("ERROR"):
        refused = await _start(client, trial_plain, FR_PHONE)
    assert refused.status_code == 429
    assert refused.headers["Hail-Error-Code"] == "code_limit_all"
    assert "code limit across every trial workspace reached" in caplog.text
    org, plain = await _no_number_org(async_session)
    await add_phone_number(async_session, org, e164="+14155551234")
    assert (await _start(client, plain, FR_PHONE)).status_code == 201


async def test_a_person_keeps_their_count_after_leaving_a_workspace(
    client, async_session, sms_mock
):
    """A person's codes count wherever they sent them: a workspace they
    left or deleted still counts."""
    user = str(uuid.uuid4())
    # Sent from a workspace that is gone: no member row, no phone check.
    await _codes_sent(async_session, _PERSON_WAIT, user=user)
    _, plain = await _no_number_org(async_session, user=user)
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 429
    assert resp.headers["Hail-Error-Code"] == "code_limit_person"
    sms_mock.send_sms.assert_not_called()


async def test_rows_past_every_window_are_dropped(
    client, async_session, session_factory, sms_mock
):
    org, plain = await _no_number_org(async_session)
    await _codes_sent(async_session, 3, org=org, ago=timedelta(days=2))
    assert (await _start(client, plain, FR_PHONE)).status_code == 201
    assert len(await _code_rows(session_factory, org)) == 1


async def test_a_limit_found_under_the_lock_refuses_the_code(
    client, async_session, session_factory, livekit_mock, monkeypatch
):
    """The read before the lock saw room, the recount under it did not (a
    parallel request took the last place): the same 429, no code kept, here
    for a code call."""
    org, plain = await _no_number_org(async_session)
    await _pool(async_session)
    await _codes_sent(async_session, _PHONE_WAIT, phone=FR_PHONE)

    async def room(*_args, **_kwargs):
        return None

    monkeypatch.setattr(phone_check_routes, "code_limit", room)
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 429
    assert resp.headers["Hail-Error-Code"] == "code_limit_phone"
    livekit_mock.create_sip_participant.assert_not_called()
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org)
        == []
    )


async def test_concurrent_codes_of_one_person_share_one_count(
    async_session, session_factory
):
    """Two workspaces of one person ask at once for the last place: the
    second waits for the first to commit, then counts it."""
    user = uuid.uuid4()
    await _codes_sent(async_session, _PERSON_WAIT - 1, user=str(user))
    now = datetime.now(timezone.utc)

    def reserve(db, phone):
        return free_codes.reserve_code(
            db,
            "trial",
            organization_id=uuid.uuid4(),
            user_id=user,
            phone=phone,
            sent_at=now,
        )

    async with session_factory() as first, session_factory() as second:
        assert await reserve(first, FR_PHONE) is None
        waiting = asyncio.create_task(reserve(second, OTHER_FR_PHONE))
        await asyncio.sleep(0.3)
        assert not waiting.done()
        await first.commit()
        refused = await asyncio.wait_for(waiting, 5)
        assert refused is not None and refused.scope == "person"
        await second.rollback()


async def test_concurrent_requests_of_one_person_get_one_last_code(
    async_session, session_factory, sms_mock, served_app
):
    user = str(uuid.uuid4())
    await _codes_sent(async_session, _PERSON_WAIT - 1, user=user)
    _, one = await _no_number_org(async_session, user=user)
    _, two = await _no_number_org(async_session, user=user)
    replies = await asyncio.gather(
        _start(served_app, one, FR_PHONE), _start(served_app, two, OTHER_FR_PHONE)
    )
    assert sorted(r.status_code for r in replies) == [201, 429]
    assert sms_mock.send_sms.call_count == 1


@pytest.fixture
async def served_app(session_factory, livekit_mock):
    """The app with a session per request, as in production, so requests
    can run at once."""
    # Imported here: only these tests serve the app with their own sessions.
    from hailhq.api.main import app
    from hailhq.api.routes.calls import get_livekit_optional
    from hailhq.core.db import get_session

    async def own_session():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_session] = own_session
    app.dependency_overrides[get_livekit_optional] = lambda: livekit_mock
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_livekit_optional, None)


def _stall_sends_to(sms_mock, phone):
    """Sends to ``phone`` hang until ``release`` is set."""
    stalled, release = asyncio.Event(), asyncio.Event()

    async def send(**kwargs):
        if kwargs["to_e164"] == phone:
            stalled.set()
            await release.wait()
        return ProviderSmsResult(
            provider_message_sid="SM_x",
            status="queued",
            segment_count=1,
            error_code=None,
        )

    sms_mock.send_sms.side_effect = send
    return stalled, release


async def test_a_stalled_code_text_holds_no_lock(
    async_session, session_factory, sms_mock, served_app
):
    """A code commits before the carrier call: while one workspace's send
    hangs, the lock on codes is free and another workspace's code goes
    out."""
    _, slow = await _no_number_org(async_session)
    _, fast = await _no_number_org(async_session)
    stalled, release = _stall_sends_to(sms_mock, FR_PHONE)
    first = asyncio.create_task(_start(served_app, slow, FR_PHONE))
    await asyncio.wait_for(stalled.wait(), 5)
    async with session_factory() as other:
        got = (
            await other.execute(
                text(
                    "SELECT pg_try_advisory_xact_lock("
                    "hashtextextended('phone_check_free_codes', 0))"
                )
            )
        ).scalar_one()
        await other.rollback()
    assert got is True
    second = await asyncio.wait_for(_start(served_app, fast, OTHER_FR_PHONE), 5)
    assert second.status_code == 201, second.text
    release.set()
    assert (await first).status_code == 201


async def test_a_busy_lock_on_codes_is_503(
    client, async_session, session_factory, sms_mock, monkeypatch
):
    """The lock on codes does not come in time: try again, nothing sent."""
    monkeypatch.setattr(free_codes, "_LOCK_TIMEOUT", "100ms")
    _, plain = await _no_number_org(async_session)
    async with session_factory() as holder:
        await holder.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('phone_check_free_codes', 0))"
            )
        )
        resp = await _start(client, plain, FR_PHONE)
        await holder.rollback()
    assert resp.status_code == 503, resp.text
    assert resp.headers["Retry-After"] == "60"
    sms_mock.send_sms.assert_not_called()


async def test_a_refused_code_never_waits_on_the_lock(
    client, async_session, session_factory, sms_mock, monkeypatch
):
    """A code a rate limit refuses gets 429 at once: it issues no code and
    never waits on the lock on codes, so retries cannot hold that lock up
    for everyone."""
    monkeypatch.setattr(free_codes, "_LOCK_TIMEOUT", "100ms")
    org, plain = await _no_number_org(async_session)
    await _codes_sent(async_session, _PHONE_WAIT, phone=FR_PHONE)
    async with session_factory() as holder:
        await holder.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('phone_check_free_codes', 0))"
            )
        )
        resp = await _start(client, plain, FR_PHONE)
        await holder.rollback()
    assert resp.status_code == 429, resp.text
    sms_mock.send_sms.assert_not_called()
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org)
        == []
    )


async def test_a_code_that_never_left_does_not_count(
    client, async_session, session_factory, sms_mock
):
    org, plain = await _no_number_org(async_session)

    async def _refused(**_kwargs):
        return ProviderSmsResult(
            provider_message_sid=None,
            status="failed",
            segment_count=1,
            error_code="30006",
        )

    sms_mock.send_sms.side_effect = _refused
    assert (await _start(client, plain, FR_PHONE)).status_code == 422
    assert await _code_rows(session_factory, org) == []
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org)
        == []
    )


@pytest.mark.parametrize(
    "seconds,words",
    [
        (1, "a second"),
        (29.2, "30 seconds"),
        (59, "59 seconds"),
        (60, "a minute"),
        (61, "2 minutes"),
        (3599, "60 minutes"),
        (3600, "an hour"),
        (3601, "2 hours"),
        (86400, "24 hours"),
    ],
)
def test_wait_words(seconds, words):
    assert free_codes.wait_words(seconds) == words


async def test_slow_sender_setup_is_cut_off_and_keeps_nothing(
    client, org_and_key, sms_mock, session_factory, monkeypatch
):
    """The sender set-up runs under the workspace lock too: a slow carrier
    is cut off before anything is sent or counted."""
    org_id, _, plain = org_and_key
    monkeypatch.setattr(phone_check_routes, "CODE_TEXT_SEND_SECONDS", 0.05)
    sms_mock.sender_id_needs_messaging_service = True

    async def _slow(*_args, **_kwargs):
        await asyncio.sleep(5)

    sms_mock.ensure_messaging_service.side_effect = _slow
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 502
    assert _msg(resp) == phone_check_routes._SEND_FAILED
    sms_mock.send_sms.assert_not_awaited()
    assert (
        await _rows(session_factory, UsageEvent, UsageEvent.organization_id == org_id)
        == []
    )


async def test_slow_text_send_is_cut_off_and_keeps_the_code(
    client, org_and_key, sms_mock, session_factory, monkeypatch
):
    """The workspace lock is held during the send: a carrier slower than the
    bound is cut off, and the send counts as an unknown outcome."""
    org_id, _, plain = org_and_key
    monkeypatch.setattr(phone_check_routes, "CODE_TEXT_SEND_SECONDS", 0.05)

    async def _slow(*_args, **_kwargs):
        await asyncio.sleep(5)

    sms_mock.send_sms.side_effect = _slow
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 201, resp.text
    assert resp.json()["last_send"] == "unconfirmed"
    rows = await _rows(
        session_factory, PhoneCheck, PhoneCheck.organization_id == org_id
    )
    assert len(rows) == 1 and len(rows[0].send_log) == 1


async def test_text_that_never_left_is_502_and_keeps_the_previous_code(
    client, org_and_key, sms_mock, session_factory
):
    """A send error that proves the text never left (the connection was
    never made) counts nothing: the earlier code still works."""
    _, _, plain = org_and_key
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    first_code = _code(sms_mock)

    sms_mock.send_sms.side_effect = httpx.ConnectError("connection refused")
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 502
    assert _msg(resp) == (
        "The code was not sent. Any earlier code still works. Try again."
    )
    (row,) = await _rows(session_factory, PhoneCheck, PhoneCheck.id == check_id)
    assert len(row.send_log) == 1
    confirm = await client.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": first_code},
        headers=_auth(plain),
    )
    assert confirm.status_code == 200, confirm.text


# --- Gates ----------------------------------------------------------------


async def test_text_gate_denial_is_403(client, org_and_key, sms_mock, async_session):
    org_id, _, plain = org_and_key
    await add_suppression(
        async_session,
        organization_id=org_id,
        recipient=FR_PHONE,
        channel="sms",
        reason="opt_out",
        source="api",
    )
    await async_session.commit()
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 403
    assert _msg(resp) == "This phone asked not to be contacted. Use another phone."
    sms_mock.send_sms.assert_not_called()


async def test_call_gate_suspended_voice_is_403(
    client, org_and_key, livekit_mock, async_session
):
    org_id, _, plain = org_and_key
    await _pool(async_session)
    async_session.add(
        ChannelSuspension(organization_id=org_id, channel="voice", reason="test")
    )
    await async_session.commit()
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 403
    assert _msg(resp) == "Calls are suspended for this workspace. Contact support."
    livekit_mock.create_sip_participant.assert_not_called()


async def test_call_gate_denial_is_403(
    client, org_and_key, livekit_mock, async_session
):
    org_id, _, plain = org_and_key
    await _pool(async_session)
    await add_suppression(
        async_session,
        organization_id=org_id,
        recipient=FR_PHONE,
        channel="voice",
        reason="opt_out",
        source="api",
    )
    await async_session.commit()
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 403
    assert _msg(resp) == "This phone asked not to be contacted. Use another phone."
    livekit_mock.create_sip_participant.assert_not_called()


@pytest.mark.parametrize("gate", ["suspended", "opted_out"])
@pytest.mark.parametrize("channel, left", [("sms", ["call"]), ("voice", ["sms"])])
async def test_methods_leave_out_what_the_gate_refuses(
    client, org_and_key, sms_mock, async_session, gate, channel, left
):
    org_id, _, plain = org_and_key
    await _pool(async_session)
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    if gate == "suspended":
        async_session.add(
            ChannelSuspension(organization_id=org_id, channel=channel, reason="test")
        )
    else:
        await add_suppression(
            async_session,
            organization_id=org_id,
            recipient=FR_PHONE,
            channel=channel,
            reason="opt_out",
            source="api",
        )
    await async_session.commit()
    read = await client.get(f"/v1/phone-checks/{check_id}", headers=_auth(plain))
    assert read.json()["methods"] == left


@pytest.mark.parametrize("why", ["not_sold", "hail_number"])
async def test_methods_are_empty_for_a_phone_the_start_refuses(
    client, org_and_key, sms_mock, async_session, monkeypatch, why
):
    _, _, plain = org_and_key
    await _pool(async_session)
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    if why == "not_sold":
        monkeypatch.setattr(phone_check_routes, "sells_in", lambda country: False)
    else:

        async def _is_hail(_db, _phone):
            return True

        monkeypatch.setattr(phone_check_routes, "is_hail_number", _is_hail)
    read = await client.get(f"/v1/phone-checks/{check_id}", headers=_auth(plain))
    assert read.status_code == 200
    assert read.json()["methods"] == []


async def test_country_not_sold_is_422(client, org_and_key, sms_mock, monkeypatch):
    _, _, plain = org_and_key
    monkeypatch.setattr(phone_check_routes, "sells_in", lambda country: False)
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 422
    sms_mock.send_sms.assert_not_called()


async def test_hail_number_is_422(
    client, org_and_key, sms_mock, async_session, add_phone_number
):
    _, _, plain = org_and_key
    other_org, _, _ = await insert_org_and_key(async_session, org_slug="other")
    await add_phone_number(async_session, other_org, e164=FR_PHONE)
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 422
    assert _msg(resp) == "Use a phone that is not a Hail number."
    sms_mock.send_sms.assert_not_called()


async def test_too_many_codes_to_one_phone_is_429_with_retry_after(
    client, org_and_key, sms_mock
):
    """Codes sent through the route count: past the workspace's limit for the
    phone, the next one waits 30 seconds at most."""
    _, _, plain = org_and_key
    size = _size("sender_phone", None, _WAIT)
    for _ in range(size):
        assert (await _start(client, plain, FR_PHONE)).status_code == 201
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 429
    assert resp.headers["Hail-Error-Code"] == "code_limit_phone"
    assert 0 < int(resp.headers["Retry-After"]) <= 30
    assert "Try again in" in _msg(resp) and "second" in _msg(resp)
    assert sms_mock.send_sms.call_count == size


async def test_missing_secret_is_503(client, org_and_key, sms_mock, monkeypatch):
    _, _, plain = org_and_key
    monkeypatch.setattr(settings, "hail_provider_secret_key", None)
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 503
    sms_mock.send_sms.assert_not_called()


# --- Code by call -----------------------------------------------------------


async def test_call_places_one_code_call(
    client, org_and_key, livekit_mock, async_session, session_factory
):
    org_id, _, plain = org_and_key
    pool = await _pool(async_session)
    resp = await _start(client, plain, FR_PHONE, method="call", language="fr")
    assert resp.status_code == 201, resp.text
    check_id = resp.json()["id"]
    assert resp.json()["method"] == "call"

    livekit_mock.create_sip_participant.assert_called_once()
    dial = livekit_mock.create_sip_participant.call_args.kwargs
    assert (dial["to_e164"], dial["from_e164"]) == (FR_PHONE, POOL_E164)
    assert dial["wait_until_answered"] is True
    meta = livekit_mock.dispatch_agent.call_args.kwargs["metadata"]
    assert re.fullmatch(r"\d{6}", meta["phone_check_code"])
    assert meta["phone_check_language"] == "fr"

    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    assert meta["call_id"] == str(call.id)
    assert call.metadata_ == {
        CALL_META_BILLED: False,
        CALL_META_FROM_POOL: True,
        PHONE_CHECK_CALL_META: check_id,
    }
    assert call.voice_config == {}
    assert call.max_duration_seconds is not None
    # Answered, then closed by the API. Free: no usage.
    assert call.status == "completed"
    assert (
        await _rows(session_factory, UsageEvent, UsageEvent.organization_id == org_id)
        == []
    )
    (line,) = await _rows(session_factory, PhoneNumber, PhoneNumber.id == pool.id)
    assert line.reserved_call_id is None
    livekit_mock.delete_room.assert_called()


async def test_call_not_answered_is_closed_as_no_answer(
    client, org_and_key, livekit_mock, async_session, session_factory
):
    org_id, _, plain = org_and_key
    await _pool(async_session)

    livekit_mock.create_sip_participant.side_effect = SipCallError(
        "twirp error", "no answer", status=480
    )
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 201
    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    assert call.status == "no_answer"
    assert (
        await _rows(
            session_factory,
            UsageEvent,
            UsageEvent.organization_id == org_id,
            UsageEvent.channel == "voice",
        )
        == []
    )


async def test_code_call_failing_before_it_rings_keeps_the_previous_code(
    client, org_and_key, sms_mock, livekit_mock, async_session, session_factory
):
    """The route answers before the dial. A dial that fails before the
    phone can ring puts the earlier code back and drops the send."""
    org_id, _, plain = org_and_key
    await _pool(async_session)
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    text_code = _code(sms_mock)

    livekit_mock.create_room.side_effect = RuntimeError("room service down")
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 201
    livekit_mock.create_sip_participant.assert_not_called()
    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    assert call.status == "failed"
    (row,) = await _rows(session_factory, PhoneCheck, PhoneCheck.id == check_id)
    assert len(row.send_log) == 1
    assert row.method == "sms"

    confirm = await client.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": text_code},
        headers=_auth(plain),
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["status"] == "verified"


@pytest.mark.parametrize(
    "code, undone",
    [
        ("not_found", True),
        ("invalid_argument", True),
        ("permission_denied", True),
        ("unauthenticated", True),
        ("failed_precondition", True),
        ("unavailable", False),
        ("deadline_exceeded", False),
    ],
)
async def test_code_call_refused_by_livekit_keeps_the_previous_code(
    client,
    org_and_key,
    sms_mock,
    livekit_mock,
    async_session,
    session_factory,
    code,
    undone,
):
    """LiveKit refusing the dial request itself means no call went out:
    the earlier code comes back. An error with an unknown outcome keeps
    the new code and its send."""
    _, _, plain = org_and_key
    await _pool(async_session)
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    livekit_mock.create_sip_participant.side_effect = ServerError(
        code, "refused", status=400
    )
    assert (await _start(client, plain, FR_PHONE, method="call")).status_code == 201
    (row,) = await _rows(session_factory, PhoneCheck, PhoneCheck.id == check_id)
    assert (len(row.send_log), row.method) == ((1, "sms") if undone else (2, "call"))


async def test_failed_first_code_call_keeps_the_row_with_no_code(
    client, org_and_key, livekit_mock, async_session, session_factory
):
    """A first code call to a new phone that fails before it rings keeps
    the row the 201 handed out, with no code and no send."""
    org_id, _, plain = org_and_key
    await _pool(async_session)
    livekit_mock.create_room.side_effect = RuntimeError("room service down")
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 201
    (row,) = await _rows(
        session_factory, PhoneCheck, PhoneCheck.organization_id == org_id
    )
    assert str(row.id) == resp.json()["id"]
    assert (row.code_hash, row.code_expires_at, row.send_log) == (None, None, [])
    listed = await client.get("/v1/phone-checks", headers=_auth(plain))
    assert [c["status"] for c in listed.json()["items"]] == ["pending"]
    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    assert call.status == "failed"


async def test_cancel_during_the_undo_sql_still_closes_the_call(
    client, org_and_key, livekit_mock, async_session, session_factory, monkeypatch
):
    """A cancel that lands while the undo waits on the database: the
    session is rolled back, then the call is closed and its line freed."""
    org_id, _, plain = org_and_key
    pool = await _pool(async_session)
    dial = []

    async def _later(*args):
        dial.append(args)

    monkeypatch.setattr(phone_check_routes, "place_code_call", _later)
    assert (await _start(client, plain, FR_PHONE, method="call")).status_code == 201

    async def _cancelled_mid_sql(db, *_args, **_kwargs):
        task = asyncio.current_task()
        asyncio.get_running_loop().call_later(0.05, task.cancel)
        await db.execute(text("SELECT pg_sleep(5)"))

    monkeypatch.setattr(check_calls, "undo_code", _cancelled_mid_sql)
    livekit_mock.create_room.side_effect = RuntimeError("room service down")
    with pytest.raises(asyncio.CancelledError):
        await check_calls.place_code_call(*dial[0])
    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    assert call.status == "failed"
    (line,) = await _rows(session_factory, PhoneNumber, PhoneNumber.id == pool.id)
    assert line.reserved_call_id is None


async def test_cancelled_undo_still_closes_the_call(
    client, org_and_key, livekit_mock, async_session, session_factory, monkeypatch
):
    """The undo runs before the call is closed. If it is cancelled, the
    call is still closed and its line freed."""
    org_id, _, plain = org_and_key
    pool = await _pool(async_session)
    dial = []

    async def _later(*args):
        dial.append(args)

    monkeypatch.setattr(phone_check_routes, "place_code_call", _later)
    assert (await _start(client, plain, FR_PHONE, method="call")).status_code == 201

    async def _cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(check_calls, "undo_code", _cancelled)
    livekit_mock.create_room.side_effect = RuntimeError("room service down")
    with pytest.raises(asyncio.CancelledError):
        await check_calls.place_code_call(*dial[0])
    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    assert call.status == "failed"
    (line,) = await _rows(session_factory, PhoneNumber, PhoneNumber.id == pool.id)
    assert line.reserved_call_id is None


async def test_code_call_not_answered_keeps_the_new_code(
    client, org_and_key, sms_mock, livekit_mock, async_session, session_factory
):
    """A call that reached the carrier may have rung: its code and its
    send stay."""
    _, _, plain = org_and_key
    await _pool(async_session)
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    text_code = _code(sms_mock)

    livekit_mock.create_sip_participant.side_effect = SipCallError(
        "twirp error", "no answer", status=480
    )
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 201
    call_code = livekit_mock.dispatch_agent.call_args.kwargs["metadata"][
        "phone_check_code"
    ]
    (row,) = await _rows(session_factory, PhoneCheck, PhoneCheck.id == check_id)
    assert len(row.send_log) == 2
    assert row.method == "call"
    if text_code != call_code:
        old = await client.post(
            f"/v1/phone-checks/{check_id}/confirm",
            json={"code": text_code},
            headers=_auth(plain),
        )
        assert old.status_code == 422
    confirm = await client.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": call_code},
        headers=_auth(plain),
    )
    assert confirm.status_code == 200, confirm.text


@pytest.mark.parametrize("status", [403, 404, 503])
async def test_a_call_the_carrier_refuses_puts_the_earlier_code_back(
    client, org_and_key, sms_mock, livekit_mock, async_session, session_factory, status
):
    """The new code never reached the phone: the text's code works again and
    the check says the call failed. The send still counts toward the limits."""
    org_id, _, plain = org_and_key
    await _pool(async_session)
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    text_code = _code(sms_mock)
    livekit_mock.create_sip_participant.side_effect = SipCallError(
        "unavailable", "refused", metadata={"sip_status_code": str(status)}, status=200
    )
    assert (await _start(client, plain, FR_PHONE, method="call")).status_code == 201

    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    assert (call.status, call.end_reason) == ("failed", "sip_trunk_failure")
    sends = await _rows(
        session_factory, FreeCodeSend, FreeCodeSend.organization_id == org_id
    )
    assert len(sends) == 2
    # Only the text counts toward the daily cost limit on code texts.
    async with session_factory() as db:
        assert await sms_trial._code_phones(db) == [FR_PHONE]
    read = await client.get(f"/v1/phone-checks/{check_id}", headers=_auth(plain))
    assert read.json()["last_call"] == "failed"
    assert read.json()["method"] == "sms"
    confirm = await client.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": text_code},
        headers=_auth(plain),
    )
    assert confirm.status_code == 200, confirm.text


@pytest.mark.parametrize(
    "sip_status, last_call",
    [(None, "answered"), (480, "not_answered"), (486, "not_answered")],
)
async def test_the_check_says_how_the_last_code_call_ended(
    client, org_and_key, livekit_mock, async_session, sip_status, last_call
):
    _, _, plain = org_and_key
    await _pool(async_session)
    if sip_status is not None:
        livekit_mock.create_sip_participant.side_effect = SipCallError(
            "unavailable",
            "ended",
            status=200,
            metadata={"sip_status_code": str(sip_status)},
        )
    start = await _start(client, plain, FR_PHONE, method="call")
    # The answer comes before the dial.
    assert start.json()["last_call"] == "ringing"
    url = f"/v1/phone-checks/{start.json()['id']}"
    read = await client.get(url, headers=_auth(plain))
    assert read.status_code == 200
    assert read.json()["last_call"] == last_call


async def test_a_call_to_a_blocked_country_is_refused_before_a_code(
    client, org_and_key, sms_mock, livekit_mock, async_session, call_countries
):
    """The text's code keeps working, and only a text is offered."""
    _, _, plain = org_and_key
    await _pool(async_session)
    call_countries.add("FR")
    start = await _start(client, plain, FR_PHONE)
    assert start.json()["methods"] == ["sms"]
    text_code = _code(sms_mock)

    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "method"]
    assert _msg(resp) == phone_check_routes._CALL_BLOCKED
    livekit_mock.create_sip_participant.assert_not_called()
    confirm = await client.post(
        f"/v1/phone-checks/{start.json()['id']}/confirm",
        json={"code": text_code},
        headers=_auth(plain),
    )
    assert confirm.status_code == 200, confirm.text


async def test_a_blocked_call_never_says_to_text_a_phone_the_gate_refuses(
    client, org_and_key, sms_mock, async_session, call_countries
):
    org_id, _, plain = org_and_key
    await _pool(async_session)
    call_countries.add("FR")
    async_session.add(
        ChannelSuspension(organization_id=org_id, channel="sms", reason="test")
    )
    await async_session.commit()
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "phone_e164"]
    assert _msg(resp) == phone_check_routes._NO_COUNTRY


@pytest.mark.parametrize("method", ["sms", "call"])
async def test_a_phone_no_code_can_reach_is_refused_on_the_phone(
    client, org_and_key, sms_mock, async_session, call_countries, method
):
    _, _, plain = org_and_key
    await _pool(async_session)
    phone = _no_name_phone(blocked=True)
    await seed_sms_trial(async_session, e164=TRIAL_E164)
    call_countries.add(phonenumbers.region_code_for_number(phonenumbers.parse(phone)))
    resp = await _start(client, plain, phone, method=method)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "phone_e164"]
    assert _msg(resp) == phone_check_routes._NO_COUNTRY


@pytest.mark.parametrize(
    ("error_code", "with_call", "no_call"),
    [
        # Any other code: the phone is named, with a retry for a sender fault.
        ("30006", "_TEXT_REFUSED", "_CARRIER_REFUSED_NO_CALL"),
        # Texts to the country are turned off: the country is named.
        ("21408", "_NO_TEXT_SENDER", "_NO_COUNTRY"),
    ],
)
async def test_a_refused_text_names_the_phone_or_its_country(
    client,
    org_and_key,
    sms_mock,
    async_session,
    call_countries,
    error_code,
    with_call,
    no_call,
):
    """A carrier refusal names the country only when the carrier's code says
    the country or the sender is refused; any other refusal names the phone."""
    _, _, plain = org_and_key
    await _pool(async_session)

    async def _refused(**_kwargs):
        return ProviderSmsResult(
            provider_message_sid=None,
            status="failed",
            segment_count=1,
            error_code=error_code,
        )

    sms_mock.send_sms.side_effect = _refused
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "method"]
    assert _msg(resp) == getattr(phone_check_routes, with_call)

    call_countries.add("FR")
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "phone_e164"]
    assert _msg(resp) == getattr(phone_check_routes, no_call)


async def test_a_code_call_skips_the_lines_of_a_blocked_carrier(
    client, org_and_key, livekit_mock, async_session, monkeypatch
):
    _, _, plain = org_and_key
    await _pool(async_session)
    other = PhoneNumber(
        organization_id=None,
        e164="+12025550189",
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="telnyx",
        provider_resource_id="PN_other",
        provisioning_state="active",
        is_pool=True,
    )
    async_session.add(other)
    await async_session.commit()
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")
    monkeypatch.setattr(settings, "telnyx_sip_username", "hail-sip")

    async def _allowed(provider, _country):
        return provider == "telnyx"

    monkeypatch.setattr(code_methods, "calls_allowed", _allowed)
    assert (await _start(client, plain, FR_PHONE, method="call")).status_code == 201
    dial = livekit_mock.create_sip_participant.call_args.kwargs
    assert dial["from_e164"] == "+12025550189"


async def test_the_carrier_is_asked_with_no_transaction_open(
    async_session, monkeypatch
):
    """A slow carrier answer must not hold a database connection."""
    await _pool(async_session)
    open_during: list[bool] = []

    async def _allowed(_provider, _country):
        open_during.append(async_session.in_transaction())
        return True

    monkeypatch.setattr(code_methods, "calls_allowed", _allowed)
    reach = await code_methods.call_reach(async_session, FR_PHONE)
    assert reach.lines
    assert open_during == [False]


async def test_read_of_an_unknown_check_is_404(client, org_and_key):
    _, _, plain = org_and_key
    resp = await client.get(f"/v1/phone-checks/{uuid.uuid4()}", headers=_auth(plain))
    assert resp.status_code == 404


async def test_call_with_no_pool_line_is_503(
    client, org_and_key, livekit_mock, session_factory
):
    org_id, _, plain = org_and_key
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 503
    livekit_mock.create_sip_participant.assert_not_called()
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org_id)
        == []
    )


async def test_code_reaches_nothing_the_workspace_reads(
    client, org_and_key, livekit_mock, async_session, session_factory
):
    org_id, _, plain = org_and_key
    await _pool(async_session)
    async_session.add(
        WebhookSubscription(
            organization_id=org_id,
            target_url="https://example.com/firehose",
            secret_encrypted="hash",
            event_types=[
                "call.received",
                "call.answered",
                "call.completed",
                "call.failed",
                "call.busy",
                "call.no_answer",
            ],
        )
    )
    await async_session.commit()
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 201
    code = livekit_mock.dispatch_agent.call_args.kwargs["metadata"]["phone_check_code"]

    calls = await _rows(session_factory, Call, Call.organization_id == org_id)
    events = await _rows(
        session_factory, CallEvent, CallEvent.call_id.in_([c.id for c in calls])
    )
    deliveries = await _rows(session_factory, WebhookDelivery)
    audit = await _rows(session_factory, AuditLog, AuditLog.organization_id == org_id)
    checks = await _rows(
        session_factory, PhoneCheck, PhoneCheck.organization_id == org_id
    )
    readable = json.dumps(
        [
            [(c.metadata_, c.voice_config, c.end_reason) for c in calls],
            [e.payload for e in events],
            [d.payload for d in deliveries],
            [a.payload for a in audit],
            [r.code_hash for r in checks],
        ],
        default=str,
    )
    assert code not in readable
    assert [d for d in deliveries if d.event_type.startswith("call.")] == []
    assert await _rows(session_factory, Sms, Sms.organization_id == org_id) == []


def test_post_calls_refuses_phone_check_metadata():
    with pytest.raises(ValidationError, match="reserved"):
        CallCreate(
            to="+12025550123",
            recipient_consent=True,
            metadata={PHONE_CHECK_CALL_META: str(uuid.uuid4())},
        )


# --- Confirm, list, stop -------------------------------------------------------


async def test_confirm_verifies_and_writes_audit(
    client, org_and_key, sms_mock, session_factory
):
    org_id, _, plain = org_and_key
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    resp = await client.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": _code(sms_mock)},
        headers=_auth(plain),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "verified"
    assert resp.json()["verified_at"] is not None
    audit = await _rows(
        session_factory,
        AuditLog,
        AuditLog.organization_id == org_id,
        AuditLog.action == "phone_check.verify",
    )
    assert [a.resource_id for a in audit] == [uuid.UUID(check_id)]


async def test_wrong_codes_are_counted_and_end_the_code(
    client, org_and_key, sms_mock, session_factory
):
    org_id, _, plain = org_and_key
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    code = _code(sms_mock)
    wrong = "000000" if code != "000000" else "111111"
    for left in (4, 3, 2, 1, 0):
        resp = await client.post(
            f"/v1/phone-checks/{check_id}/confirm",
            json={"code": wrong},
            headers=_auth(plain),
        )
        assert resp.status_code == 422
        msg = _msg(resp)
        assert (str(left) in msg) if left else ("Ask for a new code" in msg)
    # The count outlived each request.
    (row,) = await _rows(
        session_factory, PhoneCheck, PhoneCheck.organization_id == org_id
    )
    assert row.code_attempts == 5
    resp = await client.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": code},
        headers=_auth(plain),
    )
    assert resp.status_code == 422
    (row,) = await _rows(
        session_factory, PhoneCheck, PhoneCheck.organization_id == org_id
    )
    assert row.verified_at is None


async def test_expired_code_is_422(client, org_and_key, sms_mock, async_session):
    _, _, plain = org_and_key
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    await async_session.execute(
        update(PhoneCheck)
        .where(PhoneCheck.id == uuid.UUID(check_id))
        .values(code_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    )
    await async_session.commit()
    resp = await client.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": _code(sms_mock)},
        headers=_auth(plain),
    )
    assert resp.status_code == 422
    assert _msg(resp) == "That code expired. Ask for a new code."


async def test_list_and_stop(client, org_and_key, sms_mock, session_factory):
    org_id, _, plain = org_and_key
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    listed = await client.get("/v1/phone-checks", headers=_auth(plain))
    assert listed.status_code == 200
    assert [c["id"] for c in listed.json()["items"]] == [check_id]
    assert listed.json()["next_cursor"] is None

    resp = await client.delete(f"/v1/phone-checks/{check_id}", headers=_auth(plain))
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "stopped"
    audit = await _rows(
        session_factory,
        AuditLog,
        AuditLog.organization_id == org_id,
        AuditLog.action == "phone_check.stop",
    )
    assert [a.resource_id for a in audit] == [uuid.UUID(check_id)]


async def test_list_pages_with_a_cursor(client, org_and_key, sms_mock):
    _, _, plain = org_and_key
    ids = [
        (await _start(client, plain, phone)).json()["id"]
        for phone in (FR_PHONE, "+33612345679", "+33612345670")
    ]
    first = await client.get(
        "/v1/phone-checks", params={"limit": 2}, headers=_auth(plain)
    )
    assert first.status_code == 200
    page = first.json()
    assert [c["id"] for c in page["items"]] == ids[:0:-1]
    assert page["next_cursor"]
    second = await client.get(
        "/v1/phone-checks",
        params={"limit": 2, "cursor": page["next_cursor"]},
        headers=_auth(plain),
    )
    page = second.json()
    assert [c["id"] for c in page["items"]] == ids[:1]
    assert page["next_cursor"] is None


async def test_other_workspace_check_is_404(
    client, org_and_key, sms_mock, async_session
):
    _, _, plain = org_and_key
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    _, _, other = await insert_org_and_key(async_session, org_slug="other")
    confirm = await client.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": _code(sms_mock)},
        headers=_auth(other),
    )
    assert confirm.status_code == 404
    stop = await client.delete(f"/v1/phone-checks/{check_id}", headers=_auth(other))
    assert stop.status_code == 404
    read = await client.get(f"/v1/phone-checks/{check_id}", headers=_auth(other))
    assert read.status_code == 404
    listed = await client.get("/v1/phone-checks", headers=_auth(other))
    assert listed.json()["items"] == []


async def test_code_call_left_open_is_closed_by_the_sweepers(
    client, org_and_key, livekit_mock, async_session, session_factory, monkeypatch
):
    """An API restart mid-call never finalizes it: the stale call sweeper
    closes it with no customer webhook and the pool sweeper frees the line."""
    org_id, _, plain = org_and_key
    pool = await _pool(async_session)
    async_session.add(
        WebhookSubscription(
            organization_id=org_id,
            target_url="https://example.com/firehose",
            secret_encrypted="hash",
            event_types=["call.failed"],
        )
    )
    await async_session.commit()

    async def _crash(*_args, **_kwargs):
        return None

    monkeypatch.setattr(phone_check_routes, "place_code_call", _crash)
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 201
    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    assert call.status == "ringing"
    await async_session.execute(
        update(Call)
        .where(Call.id == call.id)
        .values(requested_at=datetime.now(timezone.utc) - timedelta(hours=1))
    )
    await async_session.commit()

    async with session_factory() as s:
        assert await sweep_stale_calls(s, grace_seconds=120) == [call.id]
        await s.commit()
        assert await sweep_pool_reservations(s, grace_seconds=120) == [pool.id]
        await s.commit()
    (call,) = await _rows(session_factory, Call, Call.id == call.id)
    assert call.status == "failed"
    assert await _rows(session_factory, WebhookDelivery) == []


async def test_second_code_call_waits_for_the_first(
    client, org_and_key, livekit_mock, async_session, session_factory, monkeypatch
):
    """Each code call holds a shared pool line: a workspace rings one phone
    at a time. The refused request keeps no code, no send and no line."""
    org_id, _, plain = org_and_key
    await _pool(async_session)
    spare = PhoneNumber(
        organization_id=None,
        e164="+12025550189",
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="twilio",
        provider_resource_id="PN_pool_2",
        provisioning_state="active",
        is_pool=True,
    )
    async_session.add(spare)
    await async_session.commit()

    async def _still_ringing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(phone_check_routes, "place_code_call", _still_ringing)
    first = await _start(client, plain, FR_PHONE, method="call")
    assert first.status_code == 201

    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 429
    assert _msg(resp) == (
        "A code call is already ringing. Wait for it to end, then try again."
    )
    # The time left on the open call: its bound, as the open count uses it.
    bound = PHONE_CHECK_MAX_DURATION_SECONDS + settings.hail_pool_release_grace_seconds
    assert bound - 2 <= int(resp.headers["Retry-After"]) <= bound + 1
    (row,) = await _rows(
        session_factory, PhoneCheck, PhoneCheck.organization_id == org_id
    )
    assert len(row.send_log) == 1
    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    lines = await _rows(session_factory, PhoneNumber, PhoneNumber.is_pool.is_(True))
    assert sorted(str(n.reserved_call_id) for n in lines) == sorted(
        [str(call.id), "None"]
    )

    # 40 seconds later, the wait is 40 seconds shorter.
    await async_session.execute(
        update(Call)
        .where(Call.id == call.id)
        .values(
            started_at=None,
            requested_at=datetime.now(timezone.utc) - timedelta(seconds=40),
        )
    )
    await async_session.commit()
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 429
    assert bound - 42 <= int(resp.headers["Retry-After"]) <= bound - 39

    # Once the first call ends, a new one goes out.
    await async_session.execute(
        update(Call)
        .where(Call.id == call.id)
        .values(
            status="completed",
            end_reason="normal_hangup",
            ended_at=datetime.now(timezone.utc),
        )
    )
    await async_session.commit()
    again = await _start(client, plain, FR_PHONE, method="call")
    assert again.status_code == 201
    assert len(await _rows(session_factory, Call, Call.organization_id == org_id)) == 2


async def test_stuck_code_call_stops_blocking_after_its_bound(
    client, org_and_key, livekit_mock, async_session, session_factory, monkeypatch
):
    org_id, _, plain = org_and_key
    await _pool(async_session)

    async def _still_ringing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(phone_check_routes, "place_code_call", _still_ringing)
    assert (await _start(client, plain, FR_PHONE, method="call")).status_code == 201
    await async_session.execute(
        update(Call)
        .where(Call.organization_id == org_id)
        .values(requested_at=datetime.now(timezone.utc) - timedelta(hours=1))
    )
    await async_session.commit()
    assert await open_code_calls(async_session, org_id) == 0


async def test_code_call_ends_when_the_voicebot_hangs_up(
    client, org_and_key, livekit_mock, async_session, session_factory, monkeypatch
):
    """The API stops waiting once the room is gone, closes the call with
    the real time and does not delete a room that no longer exists."""
    org_id, _, plain = org_and_key
    await _pool(async_session)
    monkeypatch.setattr(check_calls, "PHONE_CHECK_LINE_SECONDS", 5)
    monkeypatch.setattr(check_calls, "ROOM_POLL_SECONDS", 0.01)
    livekit_mock.room_exists.return_value = False
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 201
    livekit_mock.room_exists.assert_awaited()
    livekit_mock.delete_room.assert_not_called()
    (call,) = await _rows(session_factory, Call, Call.organization_id == org_id)
    assert call.status == "completed"
    assert (call.ended_at - call.answered_at).total_seconds() < 2


@pytest.mark.parametrize(
    "checks, message",
    [
        ({"channel_suspended": True}, "Texts are suspended"),
        ({"suppression_hit": True}, "asked not to be contacted"),
        ({"national_dnc_hit": True}, "do-not-call list"),
        ({"premium_rate_blocked": True}, "kind of number"),
        ({"velocity": {"hour_count": 9, "day_count": 9}}, "short time"),
        ({}, "cannot get a check code"),
    ],
)
def test_gate_denials_are_plain_words(checks, message):
    exc = phone_check_routes._gate_denied(
        GateResult(allowed=False, reason="raw gate text", checks=checks)
    )
    assert exc.status_code == 403
    assert message in exc.detail
    assert "raw gate text" not in exc.detail
