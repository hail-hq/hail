import dataclasses
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from hailhq.api.deps import Principal
from hailhq.api.number_orders import (
    CONSUMED_QUOTE_RETENTION,
    QUOTE_RETENTION,
    _add_business_days,
    acquire_offer,
    purchase_number,
    purge_expired_quotes,
    reconcile_order,
)
from hailhq.core import telephony_catalog, verification_hold
from hailhq.core.billing import get_balance_cents, monthly_fee_ref
from hailhq.core.carrier_routing import CARRIERS, carrier
from hailhq.core.models import (
    AccountCredit,
    CarrierVerification,
    NumberOffer,
    PhoneNumber,
)
from hailhq.core.number_offers import CarrierOffer
from hailhq.core.providers.voice import CarrierRequestError
from hailhq.core.schemas import NumberAcquireRequest, PhoneNumberResponse
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from .conftest import insert_org_and_key


async def seed_quote(
    db,
    org,
    monthly=100,
    setup=50,
    readiness="ready",
    provider="telnyx",
    kind="local",
):
    offer = CarrierOffer(
        provider=provider,
        e164="+351211234567",
        country_code="PT",
        number_type=kind,
        capabilities=["voice"],
        monthly_cents=monthly,
        setup_cents=setup,
        readiness=readiness,
    )
    row = NumberOffer(
        organization_id=org,
        offer=offer.model_dump(mode="json"),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    db.add(row)
    await db.commit()
    return row, offer


async def buy(db, org, quote):
    return await acquire_offer(
        db, org, quote.id, country="PT", kind="local", billed=True
    )


@pytest.mark.parametrize("monthly,setup", [(100001, 0), (99999, 2)])
async def test_full_purchase_balance_before_carrier(
    async_session, org_and_key, monkeypatch, monthly, setup
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org, monthly, setup)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    wire = AsyncMock()
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    with pytest.raises(HTTPException) as exc:
        await buy(async_session, org, row)
    assert exc.value.status_code == 402
    wire.assert_not_awaited()


async def test_pending_order_reserved_once_and_reconciles_to_owned_id(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    order_id, resource_id, order_phone_id = str(uuid4()), str(uuid4()), str(uuid4())
    wire = AsyncMock(
        side_effect=[
            {"data": {"id": order_id, "status": "pending"}},
            {"data": {"id": order_id, "status": "pending"}},
        ]
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    assert number.provisioning_state == "pending"
    assert await get_balance_cents(async_session, org) == 99850
    # Different HTTP idempotency key, same consumed quote: still no new POST.
    again = await buy(async_session, org, row)
    assert again.id == number.id
    assert wire.await_count == 2
    wire.side_effect = [
        {
            "data": {
                "id": order_id,
                "status": "success",
                "requirements_met": True,
                "phone_numbers": [{"id": order_phone_id, "phone_number": number.e164}],
            }
        },
        {
            "data": [
                {"id": resource_id, "phone_number": number.e164, "status": "active"}
            ]
        },
    ]
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "active"
    assert number.provider_resource_id == resource_id
    assert number.provider_resource_id != order_phone_id
    assert await get_balance_cents(async_session, org) == 99850
    debits = (
        (
            await async_session.execute(
                select(AccountCredit).where(
                    AccountCredit.organization_id == org,
                    AccountCredit.source == "monthly_fee",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(debits) == 1 and debits[0].amount_cents == -100
    assert debits[0].ref == monthly_fee_ref(org, number.id, number.acquired_at)
    await reconcile_order(async_session, number, force=True)
    assert wire.await_count == 4


async def test_order_timeout_is_not_retried_or_refunded_without_evidence(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(side_effect=httpx.ReadTimeout("lost response"))
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    assert number.provisioning_state == "pending"
    assert await get_balance_cents(async_session, org) == 99850
    await async_session.refresh(row)
    await buy(async_session, org, row)
    assert wire.await_count == 1


async def test_failed_order_refunds_once(async_session, org_and_key, monkeypatch):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    order_id = str(uuid4())
    wire = AsyncMock(
        side_effect=[{"data": {"id": order_id}}, {"data": {"status": "failure"}}]
    )
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    assert number.provisioning_state == "failed"
    assert await get_balance_cents(async_session, org) == 100000
    await reconcile_order(async_session, number, force=True)
    await buy(async_session, org, row)
    assert await get_balance_cents(async_session, org) == 100000
    assert wire.await_count == 2


async def test_account_rejection_is_diagnosable_refunded_and_safe_for_customer(
    async_session, org_and_key, monkeypatch, caplog
):
    org, key, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    attempts = []
    request_id = "83cfaf11-a778-432a-872b-c6cf42ba2372"

    def handler(request):
        attempts.append(request)
        return httpx.Response(
            400,
            headers={"x-request-id": request_id},
            json={
                "errors": [
                    {
                        "code": "20003",
                        "title": "API Key forbidden",
                        "detail": "private applicant information",
                    }
                ]
            },
        )

    principal = Principal(
        auth_kind="apikey",
        api_key_id=key.id,
        user_id=None,
        organization_id=org,
        scopes=[],
    )
    body = NumberAcquireRequest(quote_id=row.id, country_code="PT", number_type="local")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(
            "hailhq.core.providers.telnyx.get_http_client", lambda: client
        )
        for _ in range(2):
            with pytest.raises(HTTPException) as caught:
                await purchase_number(async_session, principal, body)
            assert caught.value.status_code == 409
            assert "hi@hail.so" in caught.value.detail
            assert "credits" in caught.value.detail.lower()
            assert "restricted" not in caught.value.detail.lower()
            assert "private applicant information" not in caught.value.detail
        await async_session.refresh(row)
        number = await async_session.get(PhoneNumber, row.number_id)
        await async_session.refresh(number)
    assert number.provisioning_state == "failed"
    assert number.provisioning_metadata["failure_code"] == "carrier_account_restricted"
    assert number.provisioning_metadata["carrier_error"] == {
        "status": 400,
        "codes": ["20003"],
        "request_id": request_id,
    }
    assert len(attempts) == 1
    assert await get_balance_cents(async_session, org) == 100000
    assert "20003" in caplog.text and request_id in caplog.text
    assert "private applicant information" not in caplog.text
    assert (
        "carrier_error" not in PhoneNumberResponse.model_validate(number).model_dump()
    )


@pytest.mark.parametrize("status", [408, 409, 500])
async def test_ambiguous_rejection_keeps_hold_and_safe_diagnostics(
    async_session, org_and_key, monkeypatch, status
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    request_id = "83cfaf11-a778-432a-872b-c6cf42ba2372"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                status,
                headers={"x-request-id": request_id},
                json={"errors": [{"code": "50001"}]},
            )
        )
    ) as client:
        monkeypatch.setattr(
            "hailhq.core.providers.telnyx.get_http_client", lambda: client
        )
        number = await buy(async_session, org, row)
    assert number.provisioning_state == "pending"
    assert await get_balance_cents(async_session, org) == 99850
    assert number.provisioning_metadata["carrier_error"] == {
        "status": status,
        "codes": ["50001"],
        "request_id": request_id,
    }
    assert "failure_code" not in number.provisioning_metadata


async def test_quote_is_org_bound_and_expiring(async_session, org_and_key, monkeypatch):
    org, _, _ = org_and_key
    row, _ = await seed_quote(async_session, org)
    with pytest.raises(HTTPException) as exc:
        await buy(async_session, uuid4(), row)
    assert exc.value.status_code == 404
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await async_session.commit()
    with pytest.raises(HTTPException) as exc:
        await buy(async_session, org, row)
    assert exc.value.status_code == 409


async def test_recheck_price_and_verification_before_charging(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    offer.readiness = "verification_required"
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    with pytest.raises(HTTPException) as exc:
        await buy(async_session, org, row)
    assert exc.value.status_code == 409
    assert await get_balance_cents(async_session, org) == 100000
    assert (await async_session.execute(select(PhoneNumber))).scalars().all() == []


@pytest.mark.parametrize(
    "preference,ready",
    [(None, True), (None, False), ("twilio", True), ("twilio", False)],
)
async def test_quote_api_returns_live_recommendation_and_persists_org_scope(
    client, async_session, org_and_key, monkeypatch, preference, ready
):
    org, _, key = org_and_key
    _, offer = await seed_quote(async_session, org)
    blocked = offer.model_copy(
        update={
            "provider": "twilio",
            "monthly_cents": 200,
            "readiness": "ready" if ready else "verification_required",
        }
    )
    monkeypatch.setattr(
        "hailhq.api.routes.numbers.discover_offers",
        AsyncMock(return_value=([blocked, offer], [])),
    )
    response = await client.post(
        "/numbers/quotes",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "country_code": "PT",
            "number_type": "local",
            "capabilities": ["voice"],
            **({"provider": preference} if preference else {}),
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    # ``provider`` is deprecated and ignored: every carrier is compared, and
    # no offer names its carrier or carries a carrier id.
    assert len(result["offers"]) == 2
    for o in result["offers"]:
        assert not {"provider", "verification_id", "address_id"} & o.keys()
    assert "unavailable_providers" not in result
    stored = {
        (await async_session.get(NumberOffer, UUID(o["quote_id"]))).offer["provider"]
        for o in result["offers"]
    }
    assert stored == {"twilio", "telnyx"}
    recommended = next(
        o for o in result["offers"] if o["quote_id"] == result["recommended_quote_id"]
    )
    row = await async_session.get(NumberOffer, UUID(recommended["quote_id"]))
    assert row.organization_id == org
    # The stored quote keeps the carrier for the purchase.
    assert row.offer["provider"] == "telnyx"


async def test_status_lookup_rejection_does_not_refund_accepted_order(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    order_id = str(uuid4())
    request = httpx.Request(
        "GET", f"https://api.telnyx.com/v2/number_orders/{order_id}"
    )
    wire = AsyncMock(
        side_effect=[
            {"data": {"id": order_id}},
            httpx.HTTPStatusError(
                "not visible yet",
                request=request,
                response=httpx.Response(404, request=request),
            ),
        ]
    )
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    assert number.provisioning_state == "pending"
    assert number.provisioning_metadata["order_id"] == order_id
    assert await get_balance_cents(async_session, org) == 99850
    await async_session.refresh(row)
    await buy(async_session, org, row)
    assert wire.await_count == 2


async def age(db, number):
    number.created_at = (
        datetime.now(timezone.utc) - carrier("telnyx").pending_timeout * 2
    )
    await db.commit()


async def test_unfound_telnyx_order_fails_and_refunds_after_timeout(
    async_session, org_and_key, monkeypatch, caplog
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(side_effect=httpx.ReadTimeout("lost response"))
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    assert await get_balance_cents(async_session, org) == 99850
    wire.side_effect = None
    wire.return_value = {"data": []}
    # No carrier record yet, but too early to conclude the POST was lost.
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "pending"
    assert await get_balance_cents(async_session, org) == 99850
    number.created_at = (
        datetime.now(timezone.utc) - carrier("telnyx").pending_timeout / 2
    )
    await async_session.commit()
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "pending"
    await age(async_session, number)
    with caplog.at_level("ERROR"):
        await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "failed"
    assert "needs_review" not in number.provisioning_metadata
    assert await get_balance_cents(async_session, org) == 100000
    assert any(r.levelname == "ERROR" for r in caplog.records)
    await reconcile_order(async_session, number, force=True)
    assert await get_balance_cents(async_session, org) == 100000


async def test_unfound_twilio_order_fails_and_refunds_after_timeout(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org, provider="twilio")
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.purchase_ordered_number",
        AsyncMock(side_effect=CarrierRequestError(503)),
    )
    find = AsyncMock(return_value=None)
    monkeypatch.setattr("hailhq.core.providers.voice.twilio.find_ordered_number", find)
    number = await buy(async_session, org, row)
    assert number.provisioning_state == "pending"
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "pending"
    assert await get_balance_cents(async_session, org) == 99850
    await age(async_session, number)
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "failed"
    assert await get_balance_cents(async_session, org) == 100000


@pytest.mark.parametrize("flag", [None, "absent"])
async def test_success_order_without_requirements_flag_activates_when_owned(
    async_session, org_and_key, monkeypatch, flag
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    order_id, resource_id = str(uuid4()), str(uuid4())
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(return_value={"data": {"id": order_id, "status": "pending"}})
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    order = {"id": order_id, "status": "success"}
    if flag is None:
        order["requirements_met"] = None
    wire.side_effect = [
        {"data": order},
        {
            "data": [
                {"id": resource_id, "phone_number": number.e164, "status": "active"}
            ]
        },
    ]
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "active"
    assert number.provider_resource_id == resource_id


async def test_success_order_with_requirements_unmet_stays_pending(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    order_id = str(uuid4())
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(return_value={"data": {"id": order_id, "status": "pending"}})
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    wire.side_effect = [
        {"data": {"id": order_id, "status": "success", "requirements_met": False}}
    ]
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "pending"


async def test_twilio_order_found_at_carrier_is_activated(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org, provider="twilio")
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.purchase_ordered_number",
        AsyncMock(side_effect=CarrierRequestError(503)),
    )
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.find_ordered_number",
        AsyncMock(return_value="PN_found"),
    )
    number = await buy(async_session, org, row)
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "active"
    assert number.provider_resource_id == "PN_found"


async def test_failed_order_frees_the_number_for_a_new_order(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(
        side_effect=[{"data": {"id": str(uuid4())}}, {"data": {"status": "failure"}}]
    )
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    failed = await buy(async_session, org, row)
    assert failed.provisioning_state == "failed"
    assert failed.provider_resource_id is None
    again, _ = await seed_quote(async_session, org)
    wire.side_effect = [{"data": {"id": str(uuid4()), "status": "pending"}}] * 2
    retry = await buy(async_session, org, again)
    assert retry.id != failed.id
    assert retry.provisioning_state == "pending"


async def test_number_held_by_another_org_is_a_409(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    rival = (await insert_org_and_key(async_session, org_slug="rival"))[0]
    async_session.add(
        PhoneNumber(
            organization_id=rival,
            e164=offer.e164,
            country_code="PT",
            number_type="local",
            provisioning_state="pending",
        )
    )
    await async_session.commit()
    wire = AsyncMock()
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    with pytest.raises(HTTPException) as exc:
        await buy(async_session, org, row)
    assert exc.value.status_code == 409
    wire.assert_not_awaited()


async def test_losing_a_cross_org_insert_race_is_a_409_and_charges_nothing(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    wire = AsyncMock()
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    real_commit, calls = async_session.commit, []

    async def commit():
        calls.append(1)
        # 1st commit ends the pre-discovery step; 2nd inserts the number.
        if len(calls) == 2:
            raise IntegrityError(
                "INSERT", {}, Exception("phone_numbers_e164_live_uniq")
            )
        await real_commit()

    monkeypatch.setattr(async_session, "commit", commit)
    with pytest.raises(HTTPException) as exc:
        await buy(async_session, org, row)
    assert exc.value.status_code == 409
    wire.assert_not_awaited()
    assert await get_balance_cents(async_session, org) == 100000
    await async_session.refresh(row)
    assert row.number_id is None


async def test_discovery_runs_without_the_org_lock_or_a_transaction(
    async_session, org_and_key, monkeypatch, session_factory
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    monkeypatch.setattr(
        "hailhq.core.providers.telnyx.TelnyxClient.request",
        AsyncMock(return_value={"data": {"id": str(uuid4()), "status": "pending"}}),
    )
    seen = {}

    async def discover(*args, **kwargs):
        async with session_factory() as other:
            seen["lock_free"] = (
                await other.execute(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))"),
                    {"k": str(org)},
                )
            ).scalar_one()
            seen["row_free"] = (
                await other.execute(
                    select(NumberOffer.id)
                    .where(NumberOffer.id == row.id)
                    .with_for_update(nowait=True)
                )
            ).scalar_one()
        return [offer], []

    monkeypatch.setattr("hailhq.api.number_orders.discover_offers", discover)
    await buy(async_session, org, row)
    assert seen == {"lock_free": True, "row_free": row.id}


async def test_get_number_survives_a_carrier_outage_while_pending(
    client, async_session, org_and_key, monkeypatch
):
    org, _, key = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(side_effect=httpx.ReadTimeout("lost response"))
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    wire.side_effect = httpx.ConnectError("carrier down")
    response = await client.get(
        f"/numbers/{number.id}", headers={"Authorization": f"Bearer {key}"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["provisioning_state"] == "pending"


async def test_reconciler_polls_share_a_persisted_interval(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(side_effect=httpx.ReadTimeout("lost response"))
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    lookup = AsyncMock(return_value=("pending", None, None))
    monkeypatch.setattr("hailhq.api.number_orders.carrier_outcome", lookup)
    for _ in range(3):
        await reconcile_order(async_session, number)
    assert lookup.await_count == 1
    await async_session.refresh(number)
    number.provisioning_metadata = {
        **number.provisioning_metadata,
        "last_checked_at": (
            datetime.now(timezone.utc) - timedelta(minutes=1)
        ).isoformat(),
    }
    await async_session.commit()
    await reconcile_order(async_session, number)
    assert lookup.await_count == 2


async def test_get_number_never_reconciles_or_writes_money_state(
    client, async_session, org_and_key, monkeypatch
):
    org, _, key = org_and_key
    row, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(side_effect=httpx.ReadTimeout("lost response"))
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    lookup = AsyncMock(return_value=("active", "resource", None))
    monkeypatch.setattr("hailhq.api.number_orders.carrier_outcome", lookup)
    balance = await get_balance_cents(async_session, org)
    response = await client.get(
        f"/numbers/{number.id}", headers={"Authorization": f"Bearer {key}"}
    )
    assert response.status_code == 200
    assert response.json()["provisioning_state"] == "pending"
    lookup.assert_not_awaited()
    assert await get_balance_cents(async_session, org) == balance


async def test_carrier_lookup_outage_at_recheck_is_a_retryable_503_not_a_409(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, _ = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([], ["telnyx"])),
    )
    with pytest.raises(HTTPException) as exc:
        await buy(async_session, org, row)
    assert exc.value.status_code == 503
    assert await get_balance_cents(async_session, org) == 100000
    await async_session.refresh(row)
    assert row.number_id is None


async def test_quote_mismatch_is_a_validation_shaped_422(async_session, org_and_key):
    org, _, _ = org_and_key
    row, _ = await seed_quote(async_session, org)
    with pytest.raises(HTTPException) as exc:
        await acquire_offer(
            async_session,
            org,
            row.id,
            country="PT",
            kind="mobile",
            billed=True,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail[0]["loc"] == ["body", "quote_id"]


async def test_only_stale_quotes_are_purged(async_session, org_and_key):
    org, _, _ = org_and_key
    now = datetime.now(timezone.utc)
    stale = now - QUOTE_RETENTION - timedelta(minutes=1)
    stale_unused, _ = await seed_quote(async_session, org)
    stale_consumed, _ = await seed_quote(async_session, org)
    old_consumed, _ = await seed_quote(async_session, org)
    recent_unused, _ = await seed_quote(async_session, org)
    live, _ = await seed_quote(async_session, org)
    stale_unused.expires_at = stale
    # A consumed quote outlives an unused one: it answers purchase replays.
    stale_consumed.expires_at = stale
    stale_consumed.number_id = uuid4()
    old_consumed.expires_at = now - CONSUMED_QUOTE_RETENTION - timedelta(minutes=1)
    old_consumed.number_id = uuid4()
    recent_unused.expires_at = now - timedelta(minutes=5)
    await async_session.commit()
    assert await purge_expired_quotes() == 2
    kept = set((await async_session.execute(select(NumberOffer.id))).scalars())
    assert kept == {stale_consumed.id, recent_unused.id, live.id}


async def test_transient_recheck_failure_is_not_cached_under_the_idempotency_key(
    client, async_session, org_and_key, monkeypatch, voice_provider_mock
):
    org, _, key = org_and_key
    row, _ = await seed_quote(async_session, org)
    discover = AsyncMock(return_value=([], ["telnyx"]))
    monkeypatch.setattr("hailhq.api.number_orders.discover_offers", discover)
    for _ in range(2):
        response = await client.post(
            "/numbers",
            headers={"Authorization": f"Bearer {key}", "Idempotency-Key": "retry-1"},
            json={
                "country_code": "PT",
                "number_type": "local",
                "quote_id": str(row.id),
            },
        )
        assert response.status_code == 503, response.text
        assert "Idempotency-Replay" not in response.headers
    assert discover.await_count == 2


async def test_recheck_searches_with_the_capabilities_that_were_requested(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    offer.capabilities = ["sms", "voice"]
    row.offer = {**offer.model_dump(mode="json"), "requested_capabilities": ["voice"]}
    await async_session.commit()
    discover = AsyncMock(return_value=([offer], []))
    monkeypatch.setattr("hailhq.api.number_orders.discover_offers", discover)
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    monkeypatch.setattr(
        "hailhq.core.providers.telnyx.TelnyxClient.request",
        AsyncMock(return_value={"data": {"id": str(uuid4()), "status": "pending"}}),
    )
    await buy(async_session, org, row)
    assert discover.await_args.args[3] == ["voice"]


async def test_quote_route_stores_the_requested_capabilities(
    client, async_session, org_and_key, monkeypatch
):
    org, _, key = org_and_key
    _, offer = await seed_quote(async_session, org)
    monkeypatch.setattr(
        "hailhq.api.routes.numbers.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    response = await client.post(
        "/numbers/quotes",
        headers={"Authorization": f"Bearer {key}"},
        json={"country_code": "PT", "number_type": "local", "capabilities": ["voice"]},
    )
    assert response.status_code == 200, response.text
    quote_id = response.json()["offers"][0]["quote_id"]
    row = await async_session.get(NumberOffer, UUID(quote_id))
    assert row.offer["requested_capabilities"] == ["voice"]


async def _quote(client, key, monkeypatch, offers, unavailable=()):
    monkeypatch.setattr(
        "hailhq.api.routes.numbers.discover_offers",
        AsyncMock(return_value=(offers, list(unavailable))),
    )
    response = await client.post(
        "/numbers/quotes",
        headers={"Authorization": f"Bearer {key}"},
        json={"country_code": "PT", "number_type": "local", "capabilities": ["voice"]},
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("unavailable", [[], ["twilio"]])
async def test_quote_route_says_when_a_carrier_did_not_answer(
    client, async_session, org_and_key, monkeypatch, caplog, unavailable
):
    org, _, key = org_and_key
    _, offer = await seed_quote(async_session, org)
    with caplog.at_level("WARNING", logger="hailhq.api.routes.numbers"):
        result = await _quote(client, key, monkeypatch, [offer], unavailable)
    assert result["incomplete"] is bool(unavailable)
    # Which carrier did not answer is only in the log.
    assert "unavailable_providers" not in result
    logged = [r.getMessage() for r in caplog.records if "incomplete" in r.getMessage()]
    if unavailable:
        assert logged == [
            f"number quotes incomplete for org {org}: no answer from twilio"
        ]
    else:
        assert logged == []


def _verification(org, state, provider="telnyx", **over):
    return CarrierVerification(
        organization_id=org,
        provider=provider,
        country_code=over.pop("country_code", "PT"),
        number_type=over.pop("number_type", "local"),
        subject_type="business",
        state=state,
        provider_refs={},
        requirements_version="1",
        **over,
    )


async def test_quote_route_shows_the_live_verification(
    client, async_session, org_and_key, monkeypatch
):
    org, _, key = org_and_key
    other_org, _, _ = await insert_org_and_key(async_session)
    _, offer = await seed_quote(async_session, org, readiness="verification_required")
    offer = offer.model_copy(update={"subject_types": ["business"]})
    twilio_offer = offer.model_copy(
        update={"provider": "twilio", "e164": "+351211234568"}
    )
    now = datetime.now(timezone.utc)
    # One live row per carrier, country and type (a unique index); cancelled
    # and rejected rows never win, even when newer.
    live = _verification(org, "submitted", created_at=now - timedelta(days=2))
    async_session.add_all(
        [
            live,
            _verification(org, "cancelled", created_at=now - timedelta(days=1)),
            _verification(org, "rejected", created_at=now),
            # Another type, another country, an SMS registration and another
            # organization's row do not match.
            _verification(org, "approved", number_type="mobile", created_at=now),
            _verification(org, "approved", country_code="ES", created_at=now),
            _verification(org, "approved", purpose="sms", created_at=now),
            _verification(other_org, "approved", created_at=now),
            _verification(other_org, "approved", provider="twilio", created_at=now),
        ]
    )
    await async_session.commit()

    result = await _quote(client, key, monkeypatch, [offer, twilio_offer])
    # Offers do not name their carrier; tell them apart by number.
    by_e164 = {o["e164"]: o for o in result["offers"]}
    by_carrier = {"telnyx": by_e164[offer.e164], "twilio": by_e164[twilio_offer.e164]}
    assert by_carrier["telnyx"]["verification"] == {
        "id": str(live.id),
        "state": "submitted",
        "subject_type": "business",
        "subject_name": None,
        "held_cents": 0,
    }
    assert by_carrier["telnyx"]["verifications"] == [
        by_carrier["telnyx"]["verification"]
    ]
    assert by_carrier["twilio"]["verifications"] == []
    # A verification with one carrier says nothing about another's offer.
    assert by_carrier["twilio"]["verification"] is None
    # The stored quote still reads as an offer the purchase understands.
    row = await async_session.get(NumberOffer, UUID(by_carrier["telnyx"]["quote_id"]))
    stored = CarrierOffer.model_validate(row.offer)
    assert (stored.provider, stored.e164) == ("telnyx", offer.e164)


async def test_quote_held_cents(client, async_session, org_and_key, monkeypatch):
    org, _, key = org_and_key
    _, offer = await seed_quote(async_session, org, readiness="verification_required")
    offer = offer.model_copy(update={"subject_types": ["business"]})
    held = _verification(org, "submitted", subject_name="Acme")
    plain = _verification(org, "submitted", subject_name="Other Co")
    async_session.add_all([held, plain])
    await async_session.commit()
    await verification_hold.place_hold(
        async_session, org, held.id, 150, channel="voice"
    )
    await async_session.commit()

    result = await _quote(client, key, monkeypatch, [offer])
    (shown,) = result["offers"]
    by_id = {v["id"]: v["held_cents"] for v in shown["verifications"]}
    assert by_id == {str(held.id): 150, str(plain.id): 0}


async def test_quote_route_lists_every_live_verification(
    client, async_session, org_and_key, monkeypatch
):
    """A person and a business verification may both be live. The offer
    lists both, approved first; the deprecated ``verification`` is the one
    approved row the carrier accepts, which a purchase without
    verification_id would use."""
    from hailhq.core.carrier_offer import Approval

    org, _, key = org_and_key
    now = datetime.now(timezone.utc)
    business = _verification(org, "submitted", created_at=now)
    person = _verification(org, "approved", created_at=now - timedelta(days=1))
    person.subject_type = "person"
    async_session.add_all([business, person])
    await async_session.commit()
    _, offer = await seed_quote(async_session, org)
    offer = offer.model_copy(
        update={
            "subject_types": ["business", "person"],
            "approvals": [
                Approval(row_id=person.id, subject_type="person", verification_id="g")
            ],
        }
    )
    result = await _quote(client, key, monkeypatch, [offer])
    (got,) = result["offers"]
    assert got["subject_types"] == ["business", "person"]
    assert [(v["subject_type"], v["state"]) for v in got["verifications"]] == [
        ("person", "approved"),
        ("business", "submitted"),
    ]
    assert got["verification"]["id"] == str(person.id)
    # The carrier ids never leave the server.
    assert "approvals" not in got and "verification_id" not in got


async def test_quote_route_lists_several_people_with_their_names(
    client, async_session, org_and_key, monkeypatch
):
    """Several live verifications of one kind: all listed with their names,
    approved first, then newest. With two approved, a purchase needs
    verification_id, so the deprecated ``verification`` falls back to the
    newest live row."""
    from hailhq.core.carrier_offer import Approval

    org, _, key = org_and_key
    now = datetime.now(timezone.utc)
    ada = _verification(
        org, "approved", subject_name="Ada", created_at=now - timedelta(days=3)
    )
    grace = _verification(
        org, "approved", subject_name="Grace", created_at=now - timedelta(days=2)
    )
    acme = _verification(org, "submitted", subject_name="Acme", created_at=now)
    gone = _verification(org, "cancelled", subject_name="Old", created_at=now)
    for row in (ada, grace):
        row.subject_type = "person"
    async_session.add_all([ada, grace, acme, gone])
    await async_session.commit()
    _, offer = await seed_quote(async_session, org)
    offer = offer.model_copy(
        update={
            "subject_types": ["business", "person"],
            "approvals": [
                Approval(row_id=r.id, subject_type="person", verification_id="g")
                for r in (grace, ada)
            ],
        }
    )
    result = await _quote(client, key, monkeypatch, [offer])
    (got,) = result["offers"]
    assert [
        (v["id"], v["state"], v["subject_type"], v["subject_name"])
        for v in got["verifications"]
    ] == [
        (str(grace.id), "approved", "person", "Grace"),
        (str(ada.id), "approved", "person", "Ada"),
        (str(acme.id), "submitted", "business", "Acme"),
    ]
    assert got["verification"]["id"] == str(acme.id)


async def test_quote_route_lists_only_verifications_that_can_buy_the_offer(
    client, async_session, org_and_key, monkeypatch
):
    """An offer lists the verifications that can buy it: of a subject type
    it accepts, and, once approved, only those the carrier still accepts
    for it. Rows under review of an accepted kind stay listed."""
    from hailhq.core.carrier_offer import Approval

    org, _, key = org_and_key
    now = datetime.now(timezone.utc)
    valid = _verification(org, "approved", subject_name="Valid", created_at=now)
    stale = _verification(org, "approved", subject_name="Stale", created_at=now)
    pending = _verification(org, "submitted", subject_name="Pending", created_at=now)
    person = _verification(org, "approved", subject_name="Ada", created_at=now)
    person_pending = _verification(
        org, "submitted", subject_name="Grace", created_at=now
    )
    for row in (person, person_pending):
        row.subject_type = "person"
    async_session.add_all([valid, stale, pending, person, person_pending])
    await async_session.commit()
    _, offer = await seed_quote(async_session, org)
    offer = offer.model_copy(
        update={
            "subject_types": ["business"],
            "approvals": [
                Approval(row_id=r.id, subject_type=r.subject_type, verification_id="g")
                for r in (valid, person)
            ],
        }
    )
    no_verification = offer.model_copy(
        update={"e164": "+351211234569", "subject_types": [], "approvals": []}
    )
    result = await _quote(client, key, monkeypatch, [offer, no_verification])
    by_e164 = {o["e164"]: o for o in result["offers"]}
    got = by_e164[offer.e164]
    assert [v["subject_name"] for v in got["verifications"]] == ["Valid", "Pending"]
    assert got["verification"]["id"] == str(valid.id)
    # An offer that needs no verification lists none.
    assert by_e164[no_verification.e164]["verifications"] == []
    assert by_e164[no_verification.e164]["verification"] is None


async def test_quote_route_verification_is_null_without_a_live_row(
    client, async_session, org_and_key, monkeypatch
):
    org, _, key = org_and_key
    _, offer = await seed_quote(async_session, org)
    async_session.add(_verification(org, "cancelled"))
    await async_session.commit()
    result = await _quote(client, key, monkeypatch, [offer])
    assert result["offers"][0]["verification"] is None


async def _stub_order(monkeypatch, offer, *responses):
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(side_effect=list(responses))
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    return wire


async def test_pending_order_past_timeout_is_failed_and_refunded_once(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    await _stub_order(monkeypatch, offer, {"data": {"id": str(uuid4())}})
    number = await buy(async_session, org, row)
    assert number.provisioning_state == "pending"
    assert await get_balance_cents(async_session, org) == 100000 - 150
    monkeypatch.setattr(
        "hailhq.api.number_orders.carrier_outcome",
        AsyncMock(return_value=("pending", None, None)),
    )
    # Younger than the timeout: stays pending, hold kept.
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "pending"
    await async_session.execute(
        text("UPDATE phone_numbers SET created_at = :t WHERE id = :id"),
        {
            "t": datetime.now(timezone.utc)
            - carrier("telnyx").pending_timeout
            - timedelta(minutes=1),
            "id": number.id,
        },
    )
    await async_session.commit()
    await async_session.refresh(number)
    await reconcile_order(async_session, number, force=True)
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "failed"
    assert "in time" in number.provisioning_metadata["failure_reason"]
    assert await get_balance_cents(async_session, org) == 100000
    returns = (
        (
            await async_session.execute(
                select(AccountCredit).where(
                    AccountCredit.ref == f"number_reservation_return:{number.id}"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(returns) == 1


async def test_post_numbers_returns_409_for_a_refunded_failed_order(
    client, async_session, org_and_key, monkeypatch
):
    org, _, key = org_and_key
    row, offer = await seed_quote(async_session, org)
    await _stub_order(
        monkeypatch,
        offer,
        {"data": {"id": str(uuid4())}},
        {"data": {"status": "failure"}},
    )
    headers = {"Authorization": f"Bearer {key}", "Idempotency-Key": "failed-order"}
    body = {"country_code": "PT", "quote_id": str(row.id)}
    first = await client.post("/numbers", json=body, headers=headers)
    assert first.status_code == 409, first.text
    assert "refunded" in first.json()["detail"]
    assert "carrier reported the order as failed" in first.json()["detail"]
    assert await get_balance_cents(async_session, org) == 100000
    second = await client.post("/numbers", json=body, headers=headers)
    assert second.status_code == 409
    # A different key replays the consumed quote: still the same 409.
    third = await client.post(
        "/numbers",
        json=body,
        headers={"Authorization": f"Bearer {key}", "Idempotency-Key": "other"},
    )
    assert third.status_code == 409


async def test_replayed_quote_of_a_released_number_is_a_409_not_a_201(
    client, async_session, org_and_key, monkeypatch
):
    org, _, key = org_and_key
    row, offer = await seed_quote(async_session, org)
    await _stub_order(monkeypatch, offer, {"data": {"id": str(uuid4())}})
    body = {"country_code": "PT", "quote_id": str(row.id)}
    first = await client.post(
        "/numbers",
        json=body,
        headers={"Authorization": f"Bearer {key}", "Idempotency-Key": "first"},
    )
    assert first.status_code == 201, first.text
    number = await async_session.get(PhoneNumber, UUID(first.json()["id"]))
    number.provisioning_state = "released"
    number.released_at = datetime.now(timezone.utc)
    await async_session.commit()
    replay = await client.post(
        "/numbers",
        json=body,
        headers={"Authorization": f"Bearer {key}", "Idempotency-Key": "second"},
    )
    assert replay.status_code == 409, replay.text
    assert "released" in replay.json()["detail"]


async def test_quote_number_type_is_taken_from_the_quote(
    client, async_session, org_and_key, monkeypatch
):
    org, _, key = org_and_key
    # PT local is the one type the committed telnyx.json lists (live data);
    # the purchase gate reads the quoted carrier's own catalog.
    row, offer = await seed_quote(async_session, org, kind="local")
    await _stub_order(monkeypatch, offer, {"data": {"id": str(uuid4())}})
    headers = {"Authorization": f"Bearer {key}"}
    conflict = await client.post(
        "/numbers",
        json={"country_code": "PT", "quote_id": str(row.id), "number_type": "mobile"},
        headers=headers,
    )
    assert conflict.status_code == 422
    ok = await client.post(
        "/numbers",
        json={"country_code": "pt", "quote_id": str(row.id)},
        headers=headers,
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["number_type"] == "local"


async def test_quote_purchase_of_a_type_missing_from_the_catalog_is_422(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org, kind="toll_free")
    discover = AsyncMock(return_value=([offer], []))
    monkeypatch.setattr("hailhq.api.number_orders.discover_offers", discover)
    with pytest.raises(HTTPException) as exc:
        await acquire_offer(
            async_session,
            org,
            row.id,
            country="PT",
            kind=None,
            billed=True,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail[0]["loc"] == ["body", "number_type"]
    discover.assert_not_awaited()
    assert await get_balance_cents(async_session, org) == 100000


def _unlisted_pair():
    """A (country, number type) no buyable carrier's catalog lists, with at
    least one other type listed for that country. The catalogs are live
    data, so the pair is looked up, not assumed."""
    kinds = ("local", "mobile", "national", "toll_free")
    for country in ("PT", "SE", "IE", "NL", "DK", "FI", "NO", "CH", "AT", "BE"):
        listed = {
            k for k in kinds if telephony_catalog.capabilities(country, k) is not None
        }
        if listed and listed != set(kinds):
            return country, next(k for k in kinds if k not in listed), listed
    raise AssertionError("every probed country lists every number type")


async def test_quote_route_rejects_unlisted_type_and_accepts_lowercase_country(
    client, org_and_key, monkeypatch
):
    _, _, key = org_and_key
    discover = AsyncMock(return_value=([], []))
    monkeypatch.setattr("hailhq.api.routes.numbers.discover_offers", discover)
    headers = {"Authorization": f"Bearer {key}"}
    country, unlisted_kind, listed = _unlisted_pair()
    unlisted = await client.post(
        "/numbers/quotes",
        json={
            "country_code": country,
            "number_type": unlisted_kind,
            "capabilities": ["voice"],
        },
        headers=headers,
    )
    assert unlisted.status_code == 422
    discover.assert_not_awaited()
    lower = await client.post(
        "/numbers/quotes",
        json={"country_code": country.lower(), "capabilities": ["voice"]},
        headers=headers,
    )
    assert lower.status_code == 200, lower.text
    assert {call.args[1] for call in discover.await_args_list} == {country}
    # Only the types a buyable carrier's catalog lists are searched.
    assert {call.args[2] for call in discover.await_args_list} == listed


async def _age_number(async_session, number):
    await async_session.execute(
        text("UPDATE phone_numbers SET created_at = :t WHERE id = :id"),
        {
            "t": datetime.now(timezone.utc)
            - carrier("telnyx").pending_timeout
            - timedelta(minutes=1),
            "id": number.id,
        },
    )
    await async_session.commit()
    await async_session.refresh(number)


async def test_erroring_lookups_fail_and_refund_after_timeout(
    async_session, org_and_key, monkeypatch, caplog
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    await _stub_order(monkeypatch, offer, {"data": {"id": str(uuid4())}})
    number = await buy(async_session, org, row)
    assert number.provisioning_state == "pending"
    monkeypatch.setattr(
        "hailhq.api.number_orders.carrier_outcome",
        AsyncMock(side_effect=KeyError("status")),
    )
    # Before the timeout the error propagates and the hold is kept.
    with pytest.raises(KeyError):
        await reconcile_order(async_session, number, force=True)
    await async_session.rollback()
    await async_session.refresh(number)
    assert number.provisioning_state == "pending"
    assert await get_balance_cents(async_session, org) == 100000 - 150
    await _age_number(async_session, number)
    with caplog.at_level("ERROR"):
        await reconcile_order(async_session, number, force=True)
        await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "failed"
    assert await get_balance_cents(async_session, org) == 100000
    records = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(records) == 1
    assert records[0].exc_info is not None
    assert str(number.id) in records[0].getMessage()
    assert "operator review" in records[0].getMessage()


async def test_non_didww_timeout_unchanged(async_session, org_and_key, monkeypatch):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    await _stub_order(monkeypatch, offer, {"data": {"id": str(uuid4())}})
    number = await buy(async_session, org, row)
    monkeypatch.setattr(
        "hailhq.api.number_orders.carrier_outcome",
        AsyncMock(return_value=("pending", None, None)),
    )
    await async_session.execute(
        text("UPDATE phone_numbers SET created_at = :t WHERE id = :id"),
        {
            "t": datetime.now(timezone.utc) - timedelta(hours=2, minutes=1),
            "id": number.id,
        },
    )
    await async_session.commit()
    await async_session.refresh(number)
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "failed"


async def test_sms_price_breakdown_reserved_once_and_persisted(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org, monthly=110, setup=300)
    offer.capabilities = ["voice", "sms"]
    offer.monthly_price_version = 2
    offer.base_monthly_cents = 100
    offer.capability_monthly_cents = 10
    row.offer = offer.model_dump(mode="json")
    await async_session.commit()
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(
        side_effect=[
            {"data": {"id": str(uuid4()), "status": "pending"}},
            {"data": {"id": str(uuid4()), "status": "pending"}},
        ]
    )
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    number = await buy(async_session, org, row)
    assert await get_balance_cents(async_session, org) == 99590
    assert number.provisioning_metadata["monthly_cents"] == 110
    assert number.provisioning_metadata["base_monthly_cents"] == 100
    assert number.provisioning_metadata["capability_monthly_cents"] == 10
    assert number.provisioning_metadata["monthly_price_version"] == 2
    again = await buy(async_session, org, row)
    assert again.id == number.id
    assert await get_balance_cents(async_session, org) == 99590


# Unchecked connected-number claims give way to a purchase.


async def _claim(db, org, e164, state="unverified"):
    from hailhq.core.models import SipConnection

    conn = SipConnection(
        organization_id=org,
        label="Office",
        inbound_username=f"hail-{uuid4().hex}",
        encrypted_inbound_password="x",
        default_region="PT",
        livekit_inbound_trunk_id="ST_claim",
    )
    db.add(conn)
    await db.flush()
    number = PhoneNumber(
        organization_id=org,
        e164=e164,
        country_code="PT",
        number_type="local",
        capabilities=["voice"],
        provider="pbx",
        sip_connection_id=conn.id,
        provisioning_state=state,
    )
    db.add(number)
    await db.commit()
    return number.id


async def _state(db, number_id):
    return await db.scalar(
        select(PhoneNumber.provisioning_state)
        .where(PhoneNumber.id == number_id)
        .execution_options(populate_existing=True)
    )


def _pending_wire(monkeypatch, offer):
    monkeypatch.setattr(
        "hailhq.api.number_orders.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    monkeypatch.setattr("hailhq.core.config.settings.telnyx_api_key", "test")
    wire = AsyncMock(return_value={"data": {"id": str(uuid4()), "status": "pending"}})
    monkeypatch.setattr("hailhq.core.providers.telnyx.TelnyxClient.request", wire)
    return wire


@pytest.mark.parametrize("claim_org", ["rival", "self"])
async def test_purchase_takes_over_unverified_claim(
    async_session, org_and_key, monkeypatch, claim_org
):
    import asyncio

    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    owner = (
        org
        if claim_org == "self"
        else (await insert_org_and_key(async_session, org_slug="rival"))[0]
    )
    claim_id = await _claim(async_session, owner, offer.e164)
    _pending_wire(monkeypatch, offer)
    lk = AsyncMock()
    number = await asyncio.wait_for(
        acquire_offer(
            async_session, org, row.id, country="PT", kind="local", billed=True, lk=lk
        ),
        10,
    )
    assert number.provisioning_state == "pending"
    assert await _state(async_session, claim_id) == "released"
    lk.remove_inbound_number.assert_awaited_once_with("ST_claim", offer.e164)


async def test_purchase_blocked_by_running_check(
    async_session, org_and_key, monkeypatch
):
    from hailhq.core.models import Call
    from hailhq.core.sip_connections import CHECK_CALL_META

    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    rival = (await insert_org_and_key(async_session, org_slug="rival"))[0]
    claim_id = await _claim(async_session, rival, offer.e164)
    pool = PhoneNumber(
        organization_id=None,
        e164="+14155550199",
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="twilio",
        provider_resource_id="PN_pool",
        provisioning_state="active",
        is_pool=True,
    )
    async_session.add(pool)
    await async_session.flush()
    async_session.add(
        Call(
            organization_id=rival,
            from_number_id=pool.id,
            from_e164=pool.e164,
            to_e164=offer.e164,
            provider="twilio",
            direction="outbound",
            status="ringing",
            voice_config={},
            max_duration_seconds=90,
            requested_at=datetime.now(timezone.utc),
            metadata_={CHECK_CALL_META: str(claim_id)},
        )
    )
    await async_session.commit()
    wire = _pending_wire(monkeypatch, offer)
    lk = AsyncMock()
    with pytest.raises(HTTPException) as exc:
        await acquire_offer(
            async_session, org, row.id, country="PT", kind="local", billed=True, lk=lk
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == "This number is being checked. Try again in 2 minutes."
    wire.assert_not_awaited()
    lk.remove_inbound_number.assert_not_awaited()
    assert await _state(async_session, claim_id) == "unverified"
    assert await get_balance_cents(async_session, org) == 100000


@pytest.mark.parametrize("problem", ["expired", "consumed", "by_request"])
async def test_failing_purchase_keeps_the_claim(
    async_session, org_and_key, monkeypatch, problem
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    rival = (await insert_org_and_key(async_session, org_slug="rival"))[0]
    claim_id = await _claim(async_session, rival, offer.e164)
    if problem == "expired":
        row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    elif problem == "consumed":
        row.number_id = claim_id
    else:
        row.offer = {**row.offer, "by_request": True}
    await async_session.commit()
    _pending_wire(monkeypatch, offer)
    lk = AsyncMock()
    try:
        await acquire_offer(
            async_session, org, row.id, country="PT", kind="local", billed=True, lk=lk
        )
    except HTTPException:
        assert problem != "consumed"  # a consumed quote replays, no error
    lk.remove_inbound_number.assert_not_awaited()
    assert await _state(async_session, claim_id) == "unverified"


async def _seed_running_check(db, org, e164):
    from hailhq.core.models import Call
    from hailhq.core.sip_connections import CHECK_CALL_META

    claim_id = await _claim(db, org, e164)
    pool = PhoneNumber(
        organization_id=None,
        e164="+14155550198",
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="twilio",
        provider_resource_id="PN_pool2",
        provisioning_state="active",
        is_pool=True,
    )
    db.add(pool)
    await db.flush()
    db.add(
        Call(
            organization_id=org,
            from_number_id=pool.id,
            from_e164=pool.e164,
            to_e164=e164,
            provider="twilio",
            direction="outbound",
            status="ringing",
            voice_config={},
            max_duration_seconds=90,
            requested_at=datetime.now(timezone.utc),
            metadata_={CHECK_CALL_META: str(claim_id)},
        )
    )
    await db.commit()
    return claim_id


async def test_running_check_409_is_not_kept_under_the_idempotency_key(
    client, async_session, org_and_key, monkeypatch, livekit_mock
):
    org, _, key = org_and_key
    row, offer = await seed_quote(async_session, org)
    rival = (await insert_org_and_key(async_session, org_slug="rival"))[0]
    await _seed_running_check(async_session, rival, offer.e164)
    _pending_wire(monkeypatch, offer)
    headers = {"Authorization": f"Bearer {key}", "Idempotency-Key": "busy-1"}
    for _ in range(2):
        resp = await client.post(
            "/numbers",
            json={"country_code": "PT", "quote_id": str(row.id)},
            headers=headers,
        )
        assert resp.status_code == 409
        assert (
            resp.json()["detail"]
            == "This number is being checked. Try again in 2 minutes."
        )
        # Not a replay: once the check ends, the same key can buy.
        assert "Idempotency-Replay" not in resp.headers


@pytest.mark.parametrize("problem", ["expected_total", "no_funds"])
async def test_purchase_that_fails_its_checks_keeps_the_claim(
    async_session, org_and_key, monkeypatch, problem
):
    org, _, _ = org_and_key
    row, offer = await seed_quote(async_session, org)
    rival = (await insert_org_and_key(async_session, org_slug="rival"))[0]
    claim_id = await _claim(async_session, rival, offer.e164)
    _pending_wire(monkeypatch, offer)
    if problem == "no_funds":
        await async_session.execute(
            text("DELETE FROM account_credits WHERE organization_id = :o"), {"o": org}
        )
        await async_session.commit()
    lk = AsyncMock()
    with pytest.raises(HTTPException):
        await acquire_offer(
            async_session,
            org,
            row.id,
            country="PT",
            kind="local",
            billed=True,
            lk=lk,
            expected_total_cents=1 if problem == "expected_total" else None,
        )
    lk.remove_inbound_number.assert_not_awaited()
    assert await _state(async_session, claim_id) == "unverified"


async def _slow_purchase(async_session, org, monkeypatch, order_id):
    """A bought offer the carrier switches on in business days. The
    reconciler reads only ``activation``, not the number type."""
    row, offer = await seed_quote(async_session, org)
    offer = offer.model_copy(update={"activation": "business_days"})
    row.offer = offer.model_dump(mode="json")
    await async_session.commit()
    await _stub_order(monkeypatch, offer, {"data": {"id": order_id}})
    number = await buy(async_session, org, row)
    assert number.provisioning_metadata["offer"]["activation"] == "business_days"
    return number


def _with_cancel(monkeypatch, cancel):
    monkeypatch.setitem(
        CARRIERS, "telnyx", dataclasses.replace(carrier("telnyx"), cancel_order=cancel)
    )


async def _set_created(async_session, number, created):
    await async_session.execute(
        text("UPDATE phone_numbers SET created_at = :t WHERE id = :id"),
        {"t": created, "id": number.id},
    )
    await async_session.commit()
    await async_session.refresh(number)


def test_business_days_skip_the_weekend():
    friday = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
    assert _add_business_days(friday, 3) == datetime(
        2026, 12, 23, 12, tzinfo=timezone.utc
    )
    monday = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
    assert _add_business_days(monday, 3) == datetime(
        2026, 12, 24, 12, tzinfo=timezone.utc
    )


async def test_slow_order_waits_business_days_then_is_cancelled_and_refunded(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    order_id = str(uuid4())
    number = await _slow_purchase(async_session, org, monkeypatch, order_id)
    monkeypatch.setattr(
        "hailhq.api.number_orders.carrier_outcome",
        AsyncMock(return_value=("pending", None, order_id)),
    )
    cancel = AsyncMock()
    _with_cancel(monkeypatch, cancel)
    # Past the 2 hours a fast order gets: still waiting.
    await _set_created(
        async_session, number, datetime.now(timezone.utc) - timedelta(hours=5)
    )
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "pending"
    cancel.assert_not_awaited()
    # Past the business days: cancelled at the carrier, then refunded.
    await _set_created(
        async_session, number, datetime.now(timezone.utc) - timedelta(days=6)
    )
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "failed"
    cancel.assert_awaited_once_with(order_id)
    assert await get_balance_cents(async_session, org) == 100000


async def test_order_that_finishes_while_cancelled_is_activated_not_refunded(
    async_session, org_and_key, monkeypatch
):
    org, _, _ = org_and_key
    order_id = str(uuid4())
    number = await _slow_purchase(async_session, org, monkeypatch, order_id)
    monkeypatch.setattr(
        "hailhq.api.number_orders.carrier_outcome",
        AsyncMock(
            side_effect=[
                ("pending", None, order_id),
                ("active", "owned-1", order_id),
            ]
        ),
    )
    _with_cancel(monkeypatch, AsyncMock(side_effect=RuntimeError("not pending")))
    await _set_created(
        async_session, number, datetime.now(timezone.utc) - timedelta(days=6)
    )
    await reconcile_order(async_session, number, force=True)
    assert number.provisioning_state == "active"
    assert number.provider_resource_id == "owned-1"
    assert await get_balance_cents(async_session, org) == 100000 - 150
