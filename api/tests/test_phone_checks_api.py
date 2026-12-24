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
from hailhq.core import free_codes
from hailhq.core import phone_checks as phone_checks_core
from hailhq.core.agent_caps import AGENT_OUTBOUND_DISABLED_FLAG
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.compliance_gate import GateResult, add_suppression, check_sms_allowed
from hailhq.core.config import settings
from hailhq.core.models import (
    AccountCredit,
    AgentSendLog,
    AuditLog,
    Call,
    CallEvent,
    ChannelSuspension,
    FreeCodeSend,
    Organization,
    PhoneCheck,
    PhoneNumber,
    PlatformFlag,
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
from hailhq.core.sms_ingest import ingest_inbound_sms
from livekit.api import ServerError, SipCallError
from pydantic import ValidationError
from sqlalchemy import select, text, update

from .conftest import insert_org_and_key, seed_sms_trial

# A French number in the range kept for fiction: texts there carry HAIL.
FR_PHONE = "+33639981234"
OTHER_FR_PHONE = "+33639981235"
US_PHONE = "+12025550123"
# An Ofcom drama number. The test that needs a country with neither a
# sender name nor a shared number patches the country lookup for it.
NO_SENDER_PHONE = "+447700900123"
POOL_E164 = "+12025550188"
TRIAL_E164 = "+18005550199"


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setattr(settings, "hail_provider_secret_key", generate_key())


# Not valid numbers to libphonenumber (fiction ranges): read as mobiles so
# the other checks run. The number check itself is tested with real ranges.
_FICTION_PHONES = {FR_PHONE, OTHER_FR_PHONE, "+33639981236", NO_SENDER_PHONE}


@pytest.fixture(autouse=True)
def fiction_phones_are_mobiles(monkeypatch):
    real_valid = phonenumbers.is_valid_number
    real_type = phonenumbers.number_type

    def _fiction(n) -> bool:
        return phonenumbers.format_number(n, 0) in _FICTION_PHONES

    monkeypatch.setattr(
        phonenumbers, "is_valid_number", lambda n: _fiction(n) or real_valid(n)
    )
    monkeypatch.setattr(
        phonenumbers,
        "number_type",
        lambda n: (
            phonenumbers.PhoneNumberType.MOBILE if _fiction(n) else real_type(n)
        ),
    )


@pytest.fixture(autouse=True)
def sender_carrier_set_up(monkeypatch):
    """The sender-name carrier has credentials, as in production."""
    monkeypatch.setattr(settings, "sender_id_sms_carrier", "twilio")
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test_token")


@pytest.fixture(autouse=True)
def no_line_wait(monkeypatch):
    """The code call waits for the line after the answer; tests do not."""
    monkeypatch.setattr(check_calls, "PHONE_CHECK_LINE_SECONDS", 0)


@pytest.fixture
def on_a_plan(monkeypatch):
    """Every workspace is a customer: its code calls may take the only line."""

    async def plan(_db, _org):
        return object()

    monkeypatch.setattr(phone_check_routes, "active_plan", plan)


def _auth(plain: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {plain}"}


def _code(sms_mock) -> str:
    return re.search(r"code is (\d{6})", sms_mock.send_sms.call_args.kwargs["body"])[1]


def _msg(resp) -> str:
    detail = resp.json()["detail"]
    return detail if isinstance(detail, str) else detail[0]["msg"]


async def _pool(session, e164: str = POOL_E164) -> PhoneNumber:
    number = PhoneNumber(
        organization_id=None,
        e164=e164,
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="twilio",
        provider_resource_id=f"PN_{e164}",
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
    resp = await _start(client, plain, "+33 6 39 98 12 34")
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
    client, org_and_key, sms_mock, async_session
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


@pytest.mark.parametrize("phone", [NO_SENDER_PHONE, US_PHONE])
async def test_text_with_no_sender_is_422(
    client, org_and_key, sms_mock, session_factory, monkeypatch, phone
):
    # A country with neither sender, or US with no shared number set up.
    if phone == NO_SENDER_PHONE:
        # The drama number reads as a country Hail sells in, with no sender
        # name and no shared number.
        monkeypatch.setattr(phone_check_routes, "country_of", lambda _phone: "MX")
    org_id, _, plain = org_and_key
    resp = await _start(client, plain, phone)
    assert resp.status_code == 422
    assert (
        _msg(resp) == "Texts to this country cannot carry a code. Use a call instead."
    )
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
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org_id)
        == []
    )
    assert (
        await _rows(session_factory, UsageEvent, UsageEvent.organization_id == org_id)
        == []
    )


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
    phone="+33639981277",
    ago=timedelta(minutes=1),
    refused=False,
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
            refused=refused,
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
        if (lim.scope, lim.kind, lim.window, lim.refused)
        == (scope, kind, window, False)
    )


_HOUR, _DAY = timedelta(hours=1), timedelta(days=1)
_PHONE_HOUR = _size("phone", None, _HOUR)
_PERSON_HOUR = _size("person", "trial", _HOUR)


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
    # A signup's code call leaves a spare line.
    await _pool(async_session, "+12025550189")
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


def _limit_cases():
    """One case per entry of CODE_LIMITS: who sent the codes that fill it."""
    for limit in free_codes.CODE_LIMITS:
        kept = "refused" if limit.refused else "sent"
        yield pytest.param(
            limit, id=f"{limit.scope}-{limit.kind}-{limit.window}-{kept}"
        )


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
    ago = limit.window - timedelta(minutes=10)
    fill = {
        "phone": {"phone": FR_PHONE},
        "sender_phone": {"phone": FR_PHONE, "org": org},
        "workspace": {"org": org},
        "person": {"user": user},
        "country": {},
        "all": {"phone": US_PHONE},
    }[limit.scope]
    await _codes_sent(
        async_session,
        limit.size,
        kind=kind,
        ago=ago,
        refused=limit.refused,
        **fill,
    )

    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 429, resp.text
    scope = {"sender_phone": "phone", "country": "all"}.get(limit.scope, limit.scope)
    assert resp.headers["Hail-Error-Code"] == f"code_limit_{scope}"
    assert 590 <= int(resp.headers["Retry-After"]) <= 601
    assert "Try again in 10 minutes" in _msg(resp)
    _no_cost_words(_msg(resp))
    sms_mock.send_sms.assert_not_called()

    await async_session.execute(
        update(FreeCodeSend).values(
            sent_at=FreeCodeSend.sent_at - timedelta(minutes=11)
        )
    )
    await async_session.commit()
    assert (await _start(client, plain, FR_PHONE)).status_code == 201


async def test_one_person_cannot_stop_a_phones_codes_elsewhere(
    client, async_session, sms_mock
):
    """A person at their limit for a phone, over two workspaces, is refused
    in both; the phone still gets a code from someone else."""
    for window in (_HOUR, _DAY):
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
        _size("workspace", "trial", _HOUR),
        org=org,
        ago=timedelta(minutes=30),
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
    await _codes_sent(async_session, _PERSON_HOUR, user=user)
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
    await _pool(async_session, "+12025550189")
    await _codes_sent(async_session, _PHONE_HOUR, phone=FR_PHONE)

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
    await _codes_sent(async_session, _PERSON_HOUR - 1, user=str(user))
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
    await _codes_sent(async_session, _PERSON_HOUR - 1, user=user)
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
    await _codes_sent(async_session, _PHONE_HOUR, phone=FR_PHONE)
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


async def test_a_refused_code_does_not_count_as_sent(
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
    # Kept for the limits on refused codes only.
    assert [r.refused for r in await _code_rows(session_factory, org)] == [True]
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org)
        == []
    )


def _fill_only(monkeypatch, *limits):
    monkeypatch.setattr(free_codes, "CODE_LIMITS", limits)


async def _carrier_refused(**_kwargs):
    return ProviderSmsResult(
        provider_message_sid=None,
        status="failed",
        segment_count=1,
        error_code="30006",
    )


async def test_refused_codes_are_capped_and_use_up_no_sent_code(
    client, async_session, session_factory, sms_mock, livekit_mock, monkeypatch
):
    """A text the carrier refuses uses up no sent code, but past their own
    limit no more carrier requests go out."""
    _fill_only(
        monkeypatch,
        free_codes._Limit("workspace", "trial", _HOUR, 1),
        free_codes._Limit("workspace", "trial", _HOUR, 2, refused=True),
    )
    org, plain = await _no_number_org(async_session)
    sms_mock.send_sms.side_effect = _carrier_refused
    for _ in range(2):
        assert (await _start(client, plain, FR_PHONE)).status_code == 422
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 429
    assert 0 < int(resp.headers["Retry-After"]) <= 3600
    assert "or get the code by call." in _msg(resp)
    assert sms_mock.send_sms.call_count == 2
    assert [r.refused for r in await _code_rows(session_factory, org)] == [True] * 2
    # The refusal says to use a call: the limit on refused texts allows it.
    for n in range(2):
        await _pool(async_session, f"+1202555018{n}")
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize(
    "call_offered, ending",
    [(True, "or get the code by call."), (False, "Try again in an hour.")],
)
def test_a_refused_text_limit_offers_a_call_only_when_there_is_one(
    call_offered, ending
):
    """A limit on refused code texts stops only texts: its 429 offers a call
    where one can carry the code, and never where none can (trial texting)."""
    scope = free_codes.CODE_LIMITS[0].scope
    limited = free_codes.CodeLimit(scope, 3600, refused=True)
    exc = phone_check_routes.code_limited(limited, call_offered=call_offered)
    assert exc.status_code == 429
    assert exc.detail.endswith(ending)
    assert exc.detail.startswith("Code texts failed")


@pytest.mark.parametrize("status", [400, 401, 422, 429])
async def test_a_raised_carrier_no_counts_nowhere(
    client, async_session, session_factory, sms_mock, status
):
    """The carriers' adapters return a refusal of the phone as a failed
    result. A carrier error they raise is about Hail's own account or setup
    (Twilio 20xxx, a Telnyx answer with no error code): it counts toward no
    limit, not even the refused codes'."""
    org, plain = await _no_number_org(async_session)
    request = httpx.Request("POST", "https://carrier.example/messages")
    sms_mock.send_sms.side_effect = httpx.HTTPStatusError(
        "refused", request=request, response=httpx.Response(status, request=request)
    )
    assert (await _start(client, plain, FR_PHONE)).status_code == 502
    assert await _code_rows(session_factory, org) == []


@pytest.mark.parametrize("method", ["sms", "call"])
async def test_a_failure_on_hails_side_counts_nowhere(
    client, async_session, session_factory, sms_mock, livekit_mock, method
):
    """An outage never locks a person out of their codes."""
    org, plain = await _no_number_org(async_session)
    for n in range(2):
        await _pool(async_session, f"+1202555018{n}")
    sms_mock.send_sms.side_effect = httpx.ConnectError("no route")
    livekit_mock.create_room.side_effect = RuntimeError("room service down")
    status = 502 if method == "sms" else 201
    for _ in range(7):
        resp = await _start(client, plain, FR_PHONE, method=method)
        assert resp.status_code == status, resp.text
    assert await _code_rows(session_factory, org) == []


@pytest.mark.parametrize("country", sorted(free_codes.NO_COUNTRY_LIMIT))
async def test_the_country_limit_skips_cheap_countries(async_session, country):
    size = _size("country", "trial", _HOUR)
    phone = {"US": US_PHONE, "CA": "+16135550123"}[country]
    await _codes_sent(async_session, size, phone=phone)
    refused = await free_codes.code_limit(
        async_session,
        "trial",
        organization_id=uuid.uuid4(),
        user_id=None,
        phone=phone[:-1] + "9",
    )
    assert refused is None


async def test_the_country_limit_counts_one_country(
    client, async_session, sms_mock, monkeypatch, caplog
):
    _fill_only(monkeypatch, free_codes._Limit("country", "trial", _HOUR, 1))
    await seed_sms_trial(async_session, e164=TRIAL_E164)
    await _codes_sent(async_session, 1)
    # A phone cleared by a data request has no country.
    await _codes_sent(async_session, 1, phone=None)
    _, plain = await _no_number_org(async_session)
    with caplog.at_level("ERROR"):
        assert (await _start(client, plain, FR_PHONE)).status_code == 429
    assert "for FR" in caplog.text
    assert (await _start(client, plain, US_PHONE)).status_code == 201


async def test_the_switch_stops_signup_codes_only(
    client, async_session, sms_mock, add_phone_number
):
    async_session.add(
        PlatformFlag(key=free_codes.TRIAL_CODES_DISABLED_FLAG, value="true")
    )
    await async_session.commit()
    _, plain = await _no_number_org(async_session)
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "3600"
    assert resp.headers["Hail-Error-Code"] == "code_limit_all"
    assert _msg(resp) == "Hail cannot send a code right now. Try again in an hour."
    org, customer = await _no_number_org(async_session)
    await add_phone_number(async_session, org, e164="+14155551234")
    assert (await _start(client, customer, FR_PHONE)).status_code == 201


async def test_signup_code_calls_hold_few_pool_lines(
    client, async_session, livekit_mock, add_phone_number, monkeypatch
):
    """Signups' code calls hold at most their lines, in every workspace, and
    never the last one of a carrier. A customer's code call still goes out."""

    async def _still_ringing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(phone_check_routes, "place_code_call", _still_ringing)
    monkeypatch.setattr(phone_checks_core, "MAX_TRIAL_CODE_LINES", 1)
    await _pool(async_session)
    _, one = await _no_number_org(async_session)
    _, two = await _no_number_org(async_session)
    # The only line stays for others.
    resp = await _start(client, one, FR_PHONE, method="call")
    assert resp.status_code == 503
    for n in range(3):
        await _pool(async_session, f"+1202555017{n}")
    resp = await _start(client, one, FR_PHONE, method="call")
    assert resp.status_code == 201, resp.text
    resp = await _start(client, two, OTHER_FR_PHONE, method="call")
    assert resp.status_code == 503
    assert _msg(resp) == phone_check_routes._NO_CALL_LINE
    org, customer = await _no_number_org(async_session)
    await add_phone_number(async_session, org, e164="+14155551234")
    resp = await _start(client, customer, OTHER_FR_PHONE, method="call")
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize(
    "phone, message",
    [
        # Premium rate (a fictional 900 number).
        ("+19005550123", phone_check_routes._PHONE_TYPE),
        # A UK personal number (070).
        ("+447011234567", phone_check_routes._PHONE_TYPE),
        # A possible length, but no such exchange.
        ("+12021234567", phone_check_routes._NO_SUCH_PHONE),
        # An impossible length.
        ("+1202123", phone_check_routes._BAD_PHONE),
    ],
)
async def test_codes_go_only_to_phones_a_person_answers(
    client, org_and_key, add_phone_number, async_session, sms_mock, phone, message
):
    org, _, plain = org_and_key
    await add_phone_number(async_session, org, e164="+14155551234")
    resp = await _start(client, plain, phone)
    assert resp.status_code == 422
    assert _msg(resp) == message


# A US toll-free number and a UK 03 number: a business's main line.
@pytest.mark.parametrize("phone", ["+18005550123", "+443001234567"])
async def test_only_a_customer_checks_a_business_line(
    client, async_session, livekit_mock, add_phone_number, phone
):
    await _pool(async_session)
    org, plain = await _no_number_org(async_session)
    resp = await _start(client, plain, phone, method="call")
    assert resp.status_code == 422
    assert _msg(resp) == phone_check_routes._PHONE_TYPE
    await add_phone_number(async_session, org, e164="+14155551234")
    resp = await _start(client, plain, phone, method="call")
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("method", ["sms", "call"])
async def test_agent_send_caps_cover_codes(
    client, async_session, session_factory, org_and_key, sms_mock, livekit_mock, method
):
    """An agent-origin workspace's codes count in its send caps, and the
    platform kill switch stops them."""
    org_id, _, plain = org_and_key
    await _pool(async_session)
    await _pool(async_session, "+12025550189")
    async_session.add(Organization(id=org_id, origin="agent"))
    await async_session.commit()
    assert (await _start(client, plain, FR_PHONE, method=method)).status_code == 201
    logged = await _rows(
        session_factory, AgentSendLog, AgentSendLog.organization_id == org_id
    )
    channel = "sms" if method == "sms" else "voice"
    assert [(r.channel, r.recipient) for r in logged] == [(channel, FR_PHONE)]
    async_session.add(PlatformFlag(key=AGENT_OUTBOUND_DISABLED_FLAG, value="true"))
    await async_session.commit()
    resp = await _start(client, plain, FR_PHONE, method=method)
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) > 0


async def test_failed_send_after_a_confirm_try_says_the_old_code_is_gone(
    served_app, org_and_key, sms_mock
):
    """A confirm try while the new code is at the carrier keeps the new code
    counted: when the send then fails, the message does not promise that the
    earlier code still works."""
    _, _, plain = org_and_key
    check_id = (await _start(served_app, plain, FR_PHONE)).json()["id"]
    old_code = _code(sms_mock)
    at_carrier, release = asyncio.Event(), asyncio.Event()

    async def _slow_refused(**_kwargs):
        at_carrier.set()
        await release.wait()
        raise httpx.ConnectError("refused")

    sms_mock.send_sms.side_effect = _slow_refused
    second = asyncio.create_task(_start(served_app, plain, FR_PHONE))
    await asyncio.wait_for(at_carrier.wait(), 5)
    confirm = await served_app.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": old_code},
        headers=_auth(plain),
    )
    assert confirm.status_code == 422
    release.set()
    resp = await second
    assert resp.status_code == 502
    assert _msg(resp) == phone_check_routes._SEND_FAILED_NEW_CODE


async def test_cancel_during_sender_setup_keeps_the_previous_code(
    client, org_and_key, sms_mock, session_factory, async_session
):
    """A request cancelled before the text leaves undoes the new code: the
    earlier code still works and the send does not count."""
    _, _, plain = org_and_key
    check_id = (await _start(client, plain, FR_PHONE)).json()["id"]
    first_code = _code(sms_mock)
    sms_mock.sender_id_needs_messaging_service = True
    sms_mock.ensure_messaging_service.side_effect = asyncio.CancelledError
    # The app's middleware turns the cancel into "No response returned".
    with pytest.raises((asyncio.CancelledError, RuntimeError)):
        await _start(client, plain, FR_PHONE)
    # The request's session ends (here the test's shared one), and with it
    # the workspace lock the undo waits for.
    await async_session.rollback()
    await asyncio.wait_for(asyncio.gather(*phone_check_routes._undo_tasks), timeout=10)
    (row,) = await _rows(session_factory, PhoneCheck, PhoneCheck.id == check_id)
    assert len(row.send_log) == 1
    confirm = await client.post(
        f"/v1/phone-checks/{check_id}/confirm",
        json={"code": first_code},
        headers=_auth(plain),
    )
    assert confirm.status_code == 200, confirm.text


@pytest.mark.parametrize(
    "seconds,words",
    [
        (1, "a minute"),
        (60, "a minute"),
        (61, "2 minutes"),
        (3599, "60 minutes"),
        (3600, "an hour"),
        (3601, "2 hours"),
        (86400, "24 hours"),
    ],
)
def test_wait_words(seconds, words):
    assert phone_check_routes._wait_words(seconds) == words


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
        "Hail could not send the code. Any earlier code still works. Try again."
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
    phone in an hour, the next one waits about an hour."""
    _, _, plain = org_and_key
    size = _size("sender_phone", None, _HOUR)
    for _ in range(size):
        assert (await _start(client, plain, FR_PHONE)).status_code == 201
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 429
    assert resp.headers["Hail-Error-Code"] == "code_limit_phone"
    assert 3500 < int(resp.headers["Retry-After"]) <= 3601
    assert sms_mock.send_sms.call_count == size


async def test_missing_secret_is_503(client, org_and_key, sms_mock, monkeypatch):
    _, _, plain = org_and_key
    monkeypatch.setattr(settings, "hail_provider_secret_key", None)
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 503
    sms_mock.send_sms.assert_not_called()


# --- Code by call -----------------------------------------------------------


@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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
@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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
        for phone in (FR_PHONE, "+33639981235", "+33639981236")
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
    listed = await client.get("/v1/phone-checks", headers=_auth(other))
    assert listed.json()["items"] == []


@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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


@pytest.mark.usefixtures("on_a_plan")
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
        ({}, "cannot send a code to this phone"),
    ],
)
def test_gate_denials_are_plain_words(checks, message):
    exc = phone_check_routes._gate_denied(
        GateResult(allowed=False, reason="raw gate text", checks=checks)
    )
    assert exc.status_code == 403
    assert message in exc.detail
    assert "raw gate text" not in exc.detail
