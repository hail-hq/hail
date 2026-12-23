"""Routes for phone checks: send a code by text or call, confirm, list, stop."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from hailhq.api import check_calls
from hailhq.api.routes import phone_checks as phone_check_routes
from hailhq.core import free_codes
from hailhq.core import welcome_calls as welcome_rules
from hailhq.core.billing import CALL_META_BILLED
from hailhq.core.call_trial import CALL_TRIAL_LIMIT
from hailhq.core.compliance_gate import GateResult, add_suppression, check_sms_allowed
from hailhq.core.config import settings
from hailhq.core.free_codes import FREE_TRIAL_CODES, FREE_TRIAL_CODES_PER_PHONE_DAY
from hailhq.core.models import (
    AuditLog,
    Call,
    CallEvent,
    ChannelSuspension,
    FreeCodeSend,
    OrganizationPlan,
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


@pytest.fixture
def no_trial_codes(monkeypatch):
    """The welcome rule alone: the workspace gets no free trial codes."""

    async def _never(db, principal):
        return False

    monkeypatch.setattr(phone_check_routes, "_trial_code", _never)


@pytest.mark.parametrize("method", ["sms", "call"])
async def test_no_funds_is_402(
    client, async_session, sms_mock, livekit_mock, add_phone_number, method
):
    """Codes are free, but only a paying workspace can send one (a workspace
    with a number of its own gets no free trial codes)."""
    org, _, plain = await insert_org_and_key(
        async_session, org_slug="broke", initial_credit_cents=0
    )
    await add_phone_number(async_session, org, e164="+14155551234")
    resp = await _start(client, plain, FR_PHONE, method=method)
    assert resp.status_code == 402
    sms_mock.send_sms.assert_not_called()
    livekit_mock.create_sip_participant.assert_not_called()


@pytest.mark.parametrize("method", ["sms", "call"])
async def test_welcome_call_phone_code_is_free(
    client, async_session, sms_mock, no_trial_codes, livekit_mock, method
):
    """A new user with no credits gets a code to the phone of their waiting
    welcome call (Hail pays for it, as for the call). Any other phone, or a
    welcome call that no longer waits, still needs credits or a plan."""
    org, _, plain = await insert_org_and_key(
        async_session, org_slug="new-signup", initial_credit_cents=0
    )
    other = "+33639981299"
    welcome = WelcomeCall(
        user_id=uuid.uuid4(),
        organization_id=org,
        phone_e164=FR_PHONE,
        first_name="Sam",
        workspace_name="Northgate Dental",
        email="sam@example.com",
        due_at=datetime.now(timezone.utc),
    )
    async_session.add(welcome)
    await async_session.commit()
    await _pool(async_session)

    resp = await _start(client, plain, FR_PHONE, method=method)
    assert resp.status_code == 201, resp.text
    assert (await _start(client, plain, other, method=method)).status_code == 402

    welcome.status = "answered"
    await async_session.commit()
    assert (await _start(client, plain, FR_PHONE, method=method)).status_code == 402


async def _welcome_org(session, **row):
    org, _, plain = await insert_org_and_key(
        session, org_slug=f"signup-{uuid.uuid4().hex[:8]}", initial_credit_cents=0
    )
    session.add(
        WelcomeCall(
            user_id=uuid.uuid4(),
            organization_id=org,
            phone_e164=FR_PHONE,
            first_name="Sam",
            workspace_name="Northgate Dental",
            email="sam@example.com",
            due_at=datetime.now(timezone.utc),
            **row,
        )
    )
    await session.commit()
    return org, plain


async def test_free_welcome_codes_stop_after_a_few_sends(
    client, async_session, sms_mock
):
    """Only the first few codes are free: then the funds rule applies, while
    the welcome call itself keeps waiting for a proof."""
    org, plain = await _welcome_org(async_session)
    for _ in range(welcome_rules.FREE_CODES):
        assert (await _start(client, plain, FR_PHONE)).status_code == 201
    assert (await _start(client, plain, FR_PHONE)).status_code == 402
    row = (
        await async_session.execute(
            select(WelcomeCall).where(WelcomeCall.organization_id == org)
        )
    ).scalar_one()
    assert row.status == "scheduled"


async def test_free_welcome_codes_are_recounted_under_the_lock(
    client, async_session, sms_mock, monkeypatch, no_trial_codes
):
    """A parallel request already used the last free code: the check made
    before the lock said free, the recount under it does not."""
    from hailhq.api.routes import phone_checks as route

    org, plain = await _welcome_org(async_session)
    since = datetime.now(timezone.utc).isoformat()
    async_session.add(
        PhoneCheck(
            organization_id=org,
            phone_e164=FR_PHONE,
            method="sms",
            send_log=[{"at": since, "method": "sms"}] * welcome_rules.FREE_CODES,
        )
    )
    await async_session.commit()

    async def before_the_lock(db, organization_id, phone, *, sent_now=False):
        return (
            True
            if not sent_now
            else await real(db, organization_id, phone, sent_now=True)
        )

    real = route.awaits_proof
    monkeypatch.setattr(route, "awaits_proof", before_the_lock)
    assert (await _start(client, plain, FR_PHONE)).status_code == 402
    sms_mock.send_sms.assert_not_called()
    async_session.expire_all()
    row = (
        await async_session.execute(
            select(PhoneCheck).where(PhoneCheck.organization_id == org)
        )
    ).scalar_one()
    assert len(row.send_log) == welcome_rules.FREE_CODES


async def test_a_moved_welcome_call_shares_the_free_codes(
    client, async_session, sms_mock, no_trial_codes
):
    """Codes sent to the mistyped phone count: a corrected phone gets only
    the free codes left."""
    org, plain = await _welcome_org(async_session)
    for _ in range(welcome_rules.FREE_CODES - 1):
        assert (await _start(client, plain, FR_PHONE)).status_code == 201
    row = (
        await async_session.execute(
            select(WelcomeCall).where(WelcomeCall.organization_id == org)
        )
    ).scalar_one()
    row.phone_e164 = OTHER_FR_PHONE
    await async_session.commit()
    assert (await _start(client, plain, OTHER_FR_PHONE)).status_code == 201
    assert (await _start(client, plain, OTHER_FR_PHONE)).status_code == 402


async def test_free_welcome_codes_count_per_phone_across_workspaces(
    client, async_session, sms_mock, no_trial_codes
):
    """A phone another signup's call moved away from gets no fresh codes."""
    _, plain = await _welcome_org(async_session)
    async_session.add(
        PhoneCheck(
            organization_id=uuid.uuid4(),
            phone_e164=FR_PHONE,
            method="sms",
            send_log=[{"at": datetime.now(timezone.utc).isoformat(), "method": "sms"}]
            * welcome_rules.FREE_CODES,
        )
    )
    await async_session.commit()
    assert (await _start(client, plain, FR_PHONE)).status_code == 402
    sms_mock.send_sms.assert_not_called()


async def test_free_welcome_codes_to_one_phone_share_one_total(
    client, async_session, sms_mock, no_trial_codes
):
    """Signups in several workspaces naming one phone share FREE_CODES a
    day for it: another workspace's sends and this one's add up."""
    _, plain = await _welcome_org(async_session)
    async_session.add(
        PhoneCheck(
            organization_id=uuid.uuid4(),
            phone_e164=FR_PHONE,
            method="sms",
            send_log=[{"at": datetime.now(timezone.utc).isoformat(), "method": "sms"}]
            * (welcome_rules.FREE_CODES - 1),
        )
    )
    await async_session.commit()
    assert (await _start(client, plain, FR_PHONE)).status_code == 201
    assert (await _start(client, plain, FR_PHONE)).status_code == 402
    assert sms_mock.send_sms.call_count == 1


async def test_free_welcome_codes_end_with_the_window(
    client, async_session, sms_mock, no_trial_codes
):
    _, plain = await _welcome_org(
        async_session,
        created_at=datetime.now(timezone.utc)
        - welcome_rules.FREE_CODE_WINDOW
        - timedelta(minutes=1),
    )
    assert (await _start(client, plain, FR_PHONE)).status_code == 402
    sms_mock.send_sms.assert_not_called()


async def test_codes_sent_over_a_day_before_the_welcome_call_do_not_count(
    client, async_session, sms_mock
):
    org, plain = await _welcome_org(async_session)
    async_session.add(
        PhoneCheck(
            organization_id=org,
            phone_e164=FR_PHONE,
            method="sms",
            send_log=[
                {"at": (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()}
            ]
            * 3,
        )
    )
    await async_session.commit()
    assert (await _start(client, plain, FR_PHONE)).status_code == 201


# --- Free codes for trial calls ----------------------------------------


async def _no_number_org(session, slug=None, user=None):
    org, _, plain = await insert_org_and_key(
        session,
        org_slug=slug or f"trial-{uuid.uuid4().hex[:8]}",
        initial_credit_cents=0,
        **({"auth_user_id": user} if user else {}),
    )
    return org, plain


def _sent(n, *, ago=timedelta(0)):
    at = (datetime.now(timezone.utc) - ago).isoformat()
    return [{"at": at, "method": "sms"}] * n


async def _free_codes_sent(
    session,
    n,
    *,
    kind="trial",
    org=None,
    user=None,
    phone="+33639981277",
    ago=timedelta(minutes=1),
):
    """``n`` free codes already sent (by default by someone else, from
    another workspace, to another phone)."""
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


async def _free_rows(session_factory, org):
    return await _rows(
        session_factory, FreeCodeSend, FreeCodeSend.organization_id == org
    )


@pytest.mark.parametrize("method", ["sms", "call"])
async def test_a_trial_phone_code_is_free(
    client, async_session, session_factory, sms_mock, livekit_mock, method
):
    """A workspace with no number of its own and no credits proves its
    phone for free trial calls: the code is free, in any country Hail
    sells in, and kept as a free code of the person who asked."""
    user = str(uuid.uuid4())
    org, plain = await _no_number_org(async_session, user=user)
    await _pool(async_session)
    resp = await _start(client, plain, FR_PHONE, method=method)
    assert resp.status_code == 201, resp.text
    [row] = await _free_rows(session_factory, org)
    assert (row.kind, str(row.user_id), row.phone_e164) == ("trial", user, FR_PHONE)


async def test_free_trial_codes_end_at_the_workspace_total(
    client, async_session, sms_mock
):
    """FREE_TRIAL_CODES per workspace, ever: old sends, welcome codes and
    codes to other phones count."""
    org, plain = await _no_number_org(async_session)
    await _free_codes_sent(
        async_session,
        FREE_TRIAL_CODES - 1,
        kind="welcome",
        org=org,
        ago=timedelta(days=30),
    )
    assert (await _start(client, plain, FR_PHONE)).status_code == 201
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 402
    # Says what ran out and the next step, with a code to tell it apart.
    assert resp.headers["Hail-Error-Code"] == "free_codes_used_up"
    assert _msg(resp) == phone_check_routes._FREE_CODE_REFUSALS["used_up"][1]()
    assert _msg(resp).startswith("Your free codes are used up. Get a number at ")
    assert sms_mock.send_sms.call_count == 1


async def test_used_up_free_codes_found_under_the_lock_say_so(
    client, async_session, livekit_mock, monkeypatch
):
    """The read before the lock saw room, the recount under it did not
    (a parallel request took the last code): the same 402 and code, here
    for a code call."""
    org, plain = await _no_number_org(async_session)
    await _pool(async_session)
    await _free_codes_sent(async_session, FREE_TRIAL_CODES, org=org)

    async def room(*_args, **_kwargs):
        return None

    monkeypatch.setattr(phone_check_routes, "trial_code_refusal", room)
    resp = await _start(client, plain, FR_PHONE, method="call")
    assert resp.status_code == 402
    assert resp.headers["Hail-Error-Code"] == "free_codes_used_up"


async def test_used_up_free_codes_on_a_plan_keep_the_credits_text(
    client, async_session, sms_mock
):
    """A workspace on a plan with no number, whose plan does not cover the
    code: a number would not help, so the 402 keeps the credits text."""
    org, plain = await _no_number_org(async_session)
    await _free_codes_sent(async_session, FREE_TRIAL_CODES, org=org)
    now = datetime.now(timezone.utc)
    async_session.add(
        OrganizationPlan(
            organization_id=org,
            tier="pro",
            step_hours=10,
            billing_interval="month",
            status="active",
            stripe_customer_id="cus_test",
            stripe_subscription_id=f"sub_{uuid.uuid4().hex}",
            started_at=now,
            current_period_end=now + timedelta(days=30),
        )
    )
    await async_session.commit()
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 402
    assert "Hail-Error-Code" not in resp.headers
    sms_mock.send_sms.assert_not_called()


async def test_free_trial_codes_over_many_days_end_at_the_workspace_total(
    client, async_session, sms_mock
):
    """Sends to one phone spread over more than a day: the phone check
    drops the old ones, the free codes kept for good do not, so the free
    codes end."""
    org, plain = await _no_number_org(async_session)
    for _ in range(FREE_TRIAL_CODES):
        assert (await _start(client, plain, FR_PHONE)).status_code == 201
        # A day and more passes: the send leaves every daily limit.
        two_days_ago = datetime.now(timezone.utc) - timedelta(days=2)
        await async_session.execute(
            update(PhoneCheck)
            .where(PhoneCheck.organization_id == org)
            .values(send_log=_sent(1, ago=timedelta(days=2)), updated_at=two_days_ago)
        )
        await async_session.execute(
            update(FreeCodeSend)
            .where(FreeCodeSend.organization_id == org)
            .values(sent_at=two_days_ago)
        )
        await async_session.commit()
    assert (await _start(client, plain, FR_PHONE)).status_code == 402
    assert sms_mock.send_sms.call_count == FREE_TRIAL_CODES


@pytest.mark.parametrize(
    "cap,ago",
    [
        ("FREE_CODES_PER_HOUR", timedelta(minutes=1)),
        ("FREE_CODES_PER_DAY", timedelta(hours=3)),
    ],
)
async def test_free_codes_stop_at_the_cap_across_every_workspace(
    client, async_session, sms_mock, monkeypatch, caplog, cap, ago
):
    """Past the free codes of every workspace in an hour or a day, a code
    needs credits, and the log says the cap was reached."""
    monkeypatch.setattr(free_codes, cap, 2)
    await _free_codes_sent(async_session, 1, ago=ago)
    await _free_codes_sent(async_session, 1, ago=ago)
    _, plain = await _no_number_org(async_session)
    with caplog.at_level("ERROR"):
        resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 402
    # Nothing the person can do but pay: the credits text, no code.
    assert "Hail-Error-Code" not in resp.headers
    sms_mock.send_sms.assert_not_called()
    assert "free code cap reached" in caplog.text


async def test_a_person_keeps_their_free_code_count_after_leaving_a_workspace(
    client, async_session, sms_mock
):
    """The person's free codes count wherever they sent them, ever: a
    workspace they left or deleted still counts."""
    user = str(uuid.uuid4())
    # Sent from a workspace that is gone: no member row, no phone check.
    await _free_codes_sent(async_session, FREE_TRIAL_CODES, user=user)
    _, plain = await _no_number_org(async_session, user=user)
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 402
    assert resp.headers["Hail-Error-Code"] == "free_codes_used_up"
    sms_mock.send_sms.assert_not_called()


async def test_concurrent_free_codes_of_one_person_share_one_total(
    async_session, session_factory
):
    """Two workspaces of one person ask at once for the last free code: the
    second waits for the first to commit, then counts it."""
    user = uuid.uuid4()
    await _free_codes_sent(async_session, FREE_TRIAL_CODES - 1, user=str(user))
    now = datetime.now(timezone.utc)

    def reserve(db):
        return free_codes.reserve_free_code(
            db,
            "trial",
            organization_id=uuid.uuid4(),
            user_id=user,
            phone=FR_PHONE,
            sent_at=now,
        )

    async with session_factory() as first, session_factory() as second:
        assert await reserve(first) is None
        waiting = asyncio.create_task(reserve(second))
        await asyncio.sleep(0.3)
        assert not waiting.done()
        await first.commit()
        assert await asyncio.wait_for(waiting, 5) == "used_up"
        await second.rollback()


async def test_concurrent_requests_of_one_person_get_one_last_free_code(
    async_session, session_factory, sms_mock, served_app
):
    user = str(uuid.uuid4())
    await _free_codes_sent(async_session, FREE_TRIAL_CODES - 1, user=user)
    _, one = await _no_number_org(async_session, user=user)
    _, two = await _no_number_org(async_session, user=user)
    replies = await asyncio.gather(
        _start(served_app, one, FR_PHONE), _start(served_app, two, OTHER_FR_PHONE)
    )
    assert sorted(r.status_code for r in replies) == [201, 402]
    assert sms_mock.send_sms.call_count == 1


async def test_welcome_codes_stay_out_of_the_caps_across_workspaces(
    client, async_session, session_factory, sms_mock, monkeypatch
):
    """Welcome codes keep their own limits: the trial codes' caps across
    every workspace never refuse them. They are kept as free codes too."""
    monkeypatch.setattr(free_codes, "FREE_CODES_PER_HOUR", 0)
    org, plain = await _welcome_org(async_session)
    assert (await _start(client, plain, FR_PHONE)).status_code == 201
    [row] = await _free_rows(session_factory, org)
    assert row.kind == "welcome"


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


async def test_a_stalled_code_text_does_not_hold_up_other_workspaces(
    async_session, sms_mock, served_app
):
    """A free code commits before the carrier call: while one workspace's
    send hangs, another workspace's free code goes out."""
    _, slow = await _no_number_org(async_session)
    _, fast = await _no_number_org(async_session)
    stalled, release = _stall_sends_to(sms_mock, FR_PHONE)
    first = asyncio.create_task(_start(served_app, slow, FR_PHONE))
    await asyncio.wait_for(stalled.wait(), 5)
    second = await asyncio.wait_for(_start(served_app, fast, OTHER_FR_PHONE), 5)
    assert second.status_code == 201, second.text
    release.set()
    assert (await first).status_code == 201


async def test_a_paid_code_never_holds_the_free_code_lock_while_it_sends(
    async_session, session_factory, sms_mock, served_app, monkeypatch
):
    """A code that asked for a free slot, found none and fell back to
    credits sends with no lock held."""
    monkeypatch.setattr(free_codes, "FREE_CODES_PER_HOUR", 0)
    # No number of its own, so it asks for a free slot first; credits pay.
    org, _, plain = await insert_org_and_key(
        async_session, org_slug="trial-paid", initial_credit_cents=10_000
    )
    stalled, release = _stall_sends_to(sms_mock, FR_PHONE)
    sending = asyncio.create_task(_start(served_app, plain, FR_PHONE))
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
    release.set()
    assert (await sending).status_code == 201
    assert got is True
    assert await _free_rows(session_factory, org) == []


async def test_a_busy_lock_on_free_codes_is_503(
    client, async_session, session_factory, sms_mock, monkeypatch
):
    """The lock on free codes does not come in time: try again, nothing
    sent."""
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


async def test_no_free_codes_left_never_waits_on_the_lock(
    client, async_session, session_factory, sms_mock, monkeypatch
):
    """A workspace with no free codes left and no credits gets 402 at once:
    it issues no code and never waits on the lock on free codes, so retries
    cannot hold that lock up for everyone."""
    monkeypatch.setattr(free_codes, "_LOCK_TIMEOUT", "100ms")
    org, plain = await _no_number_org(async_session)
    await _free_codes_sent(async_session, FREE_TRIAL_CODES, org=org)
    async with session_factory() as holder:
        await holder.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtextextended('phone_check_free_codes', 0))"
            )
        )
        resp = await _start(client, plain, FR_PHONE)
        await holder.rollback()
    assert resp.status_code == 402, resp.text
    sms_mock.send_sms.assert_not_called()
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org)
        == []
    )


async def test_a_free_code_that_never_left_does_not_count(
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
    assert await _free_rows(session_factory, org) == []
    assert (
        await _rows(session_factory, PhoneCheck, PhoneCheck.organization_id == org)
        == []
    )


async def test_free_trial_codes_to_one_phone_share_one_total(
    client, async_session, sms_mock
):
    """A phone gets FREE_TRIAL_CODES_PER_PHONE_DAY free codes a day from
    every workspace."""
    _, plain = await _no_number_org(async_session)
    await _free_codes_sent(
        async_session, FREE_TRIAL_CODES_PER_PHONE_DAY, kind="welcome", phone=FR_PHONE
    )
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 402
    assert resp.headers["Hail-Error-Code"] == "free_codes_phone_today"
    assert _msg(resp) == (
        "This phone got its free codes for today. Try another phone, or try "
        "again tomorrow."
    )
    sms_mock.send_sms.assert_not_called()


async def test_no_free_trial_codes_once_the_trial_calls_are_used(
    client, async_session, sms_mock, add_phone_number
):
    """No trial calls left for the workspace: its codes need credits."""
    org, plain = await _no_number_org(async_session)
    pool = await _pool(async_session)
    for i in range(CALL_TRIAL_LIMIT):
        async_session.add(
            Call(
                organization_id=org,
                from_number_id=pool.id,
                provider=pool.provider,
                direction="outbound",
                to_e164=f"+3363998130{i}",
                from_e164=POOL_E164,
                status="completed",
                end_reason="normal_hangup",
                voice_config={},
                metadata_={"call_trial": True},
            )
        )
    await async_session.commit()
    assert (await _start(client, plain, FR_PHONE)).status_code == 402


async def test_slow_sender_setup_is_cut_off_and_keeps_nothing(
    client, org_and_key, sms_mock, session_factory, monkeypatch
):
    """The sender set-up runs under the workspace lock too: a slow carrier
    is cut off before anything is sent or counted."""
    org_id, _, plain = org_and_key
    monkeypatch.setattr(phone_check_routes, "_CODE_TEXT_SEND_SECONDS", 0.05)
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
    monkeypatch.setattr(phone_check_routes, "_CODE_TEXT_SEND_SECONDS", 0.05)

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


async def test_too_many_codes_is_429_with_retry_after(client, org_and_key, sms_mock):
    _, _, plain = org_and_key
    for _ in range(5):
        assert (await _start(client, plain, FR_PHONE)).status_code == 201
    resp = await _start(client, plain, FR_PHONE)
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) > 0
    assert sms_mock.send_sms.call_count == 5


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
