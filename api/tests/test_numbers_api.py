"""Tests for POST/GET /numbers — generic cross-channel number provisioning."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from hailhq.api.numbers import resolve_org_number
from hailhq.core import telephony_catalog
from hailhq.core.models import NumberOffer, PhoneNumber
from hailhq.core.providers.sms.base import SmsProvisioningError

from .conftest import insert_org_and_key


async def _stored_messaging_sid(session, number_id) -> str | None:
    """The number's messaging service id, read from the DB: the public API
    no longer returns it."""
    from uuid import UUID as _UUID

    from hailhq.core.models import PhoneNumber as _PhoneNumber
    from sqlalchemy import select as _select

    return (
        await session.execute(
            _select(_PhoneNumber.messaging_service_sid)
            .where(_PhoneNumber.id == _UUID(str(number_id)))
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


@pytest.fixture(autouse=True)
def pinned_catalog(tmp_path, monkeypatch):
    """Pin the telephony catalog to a fixed fixture so these tests exercise
    route logic, not whatever the committed costs/twilio.json currently
    says — a routine carrier-sync data PR must not break API CI."""
    data = {
        "version": 2,
        "license": "CC-BY-4.0",
        "numbers": [
            {
                "country_code": "US",
                "number_type": "local",
                "usd_per_month": "1.15",
                "voice": True,
                "sms": True,
                "mms": True,
            },
            {
                "country_code": "SE",
                "number_type": "mobile",
                "usd_per_month": "3.00",
                "voice": False,
                "sms": True,
                "mms": False,
            },
        ],
        "a2p_10dlc": [],
    }
    (tmp_path / "twilio.json").write_text(json.dumps(data))
    (tmp_path / "telnyx.json").write_text(json.dumps({**data, "numbers": []}))
    monkeypatch.setenv("HAIL_TELEPHONY_CATALOG_DIR", str(tmp_path))
    telephony_catalog._load.cache_clear()
    yield
    telephony_catalog._load.cache_clear()


@pytest.fixture()
def buy_number(client, async_session, org_and_key, monkeypatch, voice_provider_mock):
    """Buy a Twilio-quoted US/local number through POST /numbers."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    from hailhq.core.models import NumberOffer
    from hailhq.core.number_offers import CarrierOffer

    purchase = AsyncMock(return_value="PN_test_acquired")
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.purchase_ordered_number", purchase
    )

    async def _buy(
        key=None,
        org=None,
        headers=None,
        e164="+14155550001",
        monthly=115,
        carrier_down=False,
        reuse_quote=False,
        setup=0,
        expected_total_cents=None,
        extra=None,
    ):
        org = org or org_and_key[0]
        key = key or org_and_key[2]
        offer = CarrierOffer(
            provider="twilio",
            e164=e164,
            country_code="US",
            number_type="local",
            capabilities=["voice", "sms"],
            monthly_cents=monthly,
            setup_cents=setup,
            readiness="ready",
        )
        monkeypatch.setattr(
            "hailhq.api.number_orders.discover_offers",
            AsyncMock(return_value=([], ["twilio"]) if carrier_down else ([offer], [])),
        )
        if reuse_quote:
            quote = _buy.last_quote
        else:
            quote = NumberOffer(
                organization_id=org,
                offer=offer.model_dump(mode="json"),
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
            async_session.add(quote)
            await async_session.commit()
            _buy.last_quote = quote
        payload = {"country_code": "US", "quote_id": str(quote.id)}
        if expected_total_cents is not None:
            payload["expected_total_cents"] = expected_total_cents
        payload.update(extra or {})
        return await client.post(
            "/numbers",
            json=payload,
            headers={"Authorization": f"Bearer {key}", **(headers or {})},
        )

    _buy.purchase = purchase
    return _buy


async def test_acquire_number_requires_auth(client) -> None:
    resp = await client.post(
        "/numbers", json={"quote_id": str(uuid.uuid4()), "country_code": "US"}
    )
    assert resp.status_code == 401


async def test_acquire_without_quote_id_is_422(client, org_and_key) -> None:
    """The legacy no-quote purchase is gone: the body must carry a quote_id."""
    _, _, plaintext = org_and_key
    resp = await client.post(
        "/numbers",
        json={"country_code": "US", "number_type": "local"},
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 422, resp.text
    assert "quote_id" in resp.text


async def test_acquire_unknown_quote_is_404(client, org_and_key) -> None:
    _, _, plaintext = org_and_key
    resp = await client.post(
        "/numbers",
        json={"country_code": "US", "quote_id": str(uuid.uuid4())},
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 404, resp.text


async def test_acquire_number_402_zero_balance(
    client, async_session, buy_number
) -> None:
    """A zero-balance org must not purchase a number: 402 before the carrier
    is ever reached."""
    from .conftest import insert_org_and_key

    org, _, plaintext = await insert_org_and_key(
        async_session, org_slug="broke-numbers", initial_credit_cents=0
    )
    resp = await buy_number(key=plaintext, org=org)
    assert resp.status_code == 402, resp.text
    assert "credits" in resp.json()["detail"].lower()
    buy_number.purchase.assert_not_awaited()


async def test_acquire_number_happy_path(buy_number) -> None:
    resp = await buy_number()
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["e164"] == "+14155550001"
    assert body["is_dedicated"] is True
    assert set(body["capabilities"]) == {"voice", "sms"}


async def test_purchase_sets_sms_up_on_sms_capable_number(
    buy_number, sms_mock, async_session
) -> None:
    """Nobody clicks "Enable SMS": the number joins the org's messaging
    service as soon as it is active."""
    resp = await buy_number()
    assert resp.status_code == 201, resp.text
    assert "messaging_service_sid" not in resp.json()
    assert (
        await _stored_messaging_sid(async_session, resp.json()["id"])
        == "MG_test_service"
    )
    sms_mock.attach_number.assert_awaited_once()
    assert (
        sms_mock.attach_number.await_args.kwargs["messaging_service_sid"]
        == "MG_test_service"
    )


async def test_acquire_number_idempotent_replay(buy_number) -> None:
    """Same Idempotency-Key on a retried acquire must NOT purchase a second
    number: the replay returns the cached number without calling the carrier."""
    headers = {"Idempotency-Key": "acquire-retry-key"}
    first = await buy_number(headers=headers)
    assert first.status_code == 201, first.text
    second = await buy_number(headers=headers, reuse_quote=True)
    assert second.status_code == 201, second.text
    assert second.headers.get("idempotency-replay") == "true"
    assert second.json()["id"] == first.json()["id"]
    buy_number.purchase.assert_awaited_once()


async def test_release_number_204_marks_released(
    client, org_and_key, voice_provider_mock, buy_number
) -> None:
    _, _, plaintext = org_and_key
    headers = {"Authorization": f"Bearer {plaintext}"}
    acquired = await buy_number()
    assert acquired.status_code == 201, acquired.text
    number_id = acquired.json()["id"]

    resp = await client.delete(f"/numbers/{number_id}", headers=headers)
    assert resp.status_code == 204, resp.text
    voice_provider_mock.release_number.assert_awaited_once_with("PN_test_acquired")

    got = await client.get(f"/numbers/{number_id}", headers=headers)
    assert got.status_code == 200
    assert got.json()["provisioning_state"] == "released"

    # Idempotent: a second DELETE is a no-op 204, no second carrier call.
    again = await client.delete(f"/numbers/{number_id}", headers=headers)
    assert again.status_code == 204
    voice_provider_mock.release_number.assert_awaited_once()


async def test_reacquire_same_e164_after_release(
    client, org_and_key, voice_provider_mock, buy_number
) -> None:
    """Twilio recycles released numbers: a released row is a tombstone and
    must not block re-acquiring the same e164 (partial unique index,
    migration 0041). Before, the INSERT hit the full UNIQUE after the
    carrier purchase — a 500 and an orphaned paid number."""
    _, _, plaintext = org_and_key
    headers = {"Authorization": f"Bearer {plaintext}"}

    first = await buy_number()
    assert first.status_code == 201, first.text
    resp = await client.delete(f"/numbers/{first.json()['id']}", headers=headers)
    assert resp.status_code == 204

    # A fresh quote for the same e164.
    second = await buy_number()
    assert second.status_code == 201, second.text
    assert second.json()["e164"] == first.json()["e164"]
    assert second.json()["id"] != first.json()["id"]


async def test_enable_sms_on_released_number_422(
    client, org_and_key, voice_provider_mock, buy_number
) -> None:
    """A released number's PN is deleted at Twilio — enable-sms must be a
    clean 422, not a TwilioRestException 500 from attach_number."""
    _, _, plaintext = org_and_key
    headers = {"Authorization": f"Bearer {plaintext}"}
    acquired = await buy_number()
    assert acquired.status_code == 201, acquired.text
    number_id = acquired.json()["id"]
    resp = await client.delete(f"/numbers/{number_id}", headers=headers)
    assert resp.status_code == 204

    enable = await client.post(f"/numbers/{number_id}/enable-sms", headers=headers)
    assert enable.status_code == 422, enable.text
    assert "released" in enable.json()["detail"][0]["msg"].lower()


async def test_release_number_404_other_org(
    client, async_session, org_and_key, voice_provider_mock, buy_number
) -> None:
    from .conftest import insert_org_and_key

    acquired = await buy_number()
    assert acquired.status_code == 201, acquired.text
    number_id = acquired.json()["id"]

    _, _, intruder_key = await insert_org_and_key(
        async_session, org_slug="other-org-release"
    )
    resp = await client.delete(
        f"/numbers/{number_id}", headers={"Authorization": f"Bearer {intruder_key}"}
    )
    assert resp.status_code == 404
    voice_provider_mock.release_number.assert_not_awaited()


_CARRIER_FIELDS = {"provider", "messaging_service_sid"}


async def test_number_responses_do_not_name_the_carrier(
    buy_number, client, org_and_key
) -> None:
    """``provider`` in the body is deprecated: accepted, ignored (the quote
    is a Twilio one and is bought), and never echoed."""
    _, _, plaintext = org_and_key
    auth = {"Authorization": f"Bearer {plaintext}"}
    resp = await buy_number(extra={"provider": "telnyx"})
    assert resp.status_code == 201, resp.text
    assert not _CARRIER_FIELDS & resp.json().keys()
    got = await client.get(f"/numbers/{resp.json()['id']}", headers=auth)
    assert got.status_code == 200
    assert not _CARRIER_FIELDS & got.json().keys()
    listed = await client.get("/numbers", headers=auth)
    assert [n["id"] for n in listed.json()["items"]] == [resp.json()["id"]]
    assert not _CARRIER_FIELDS & listed.json()["items"][0].keys()


async def test_release_on_an_unsupported_carrier_does_not_name_it(
    client, async_session, org_and_key, caplog
) -> None:
    from hailhq.core.models import PhoneNumber

    org_id, _, plaintext = org_and_key
    number = PhoneNumber(
        organization_id=org_id,
        e164="+14155551112",
        country_code="US",
        number_type="local",
        provider="legacyco",
        provider_resource_id="X1",
        provisioning_state="active",
    )
    async_session.add(number)
    await async_session.commit()
    with caplog.at_level("WARNING", logger="hailhq.api.routes.numbers"):
        resp = await client.delete(
            f"/numbers/{number.id}",
            headers={"Authorization": f"Bearer {plaintext}"},
        )
    assert resp.status_code == 409
    assert "legacyco" not in resp.text
    logged = [r.getMessage() for r in caplog.records if "legacyco" in r.getMessage()]
    assert len(logged) == 1 and str(number.id) in logged[0]


async def test_get_number_not_found(client, org_and_key) -> None:
    _, _, plaintext = org_and_key
    resp = await client.get(
        f"/numbers/{uuid.uuid4()}", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert resp.status_code == 404


async def test_list_numbers_scoped_to_org(client, async_session, org_and_key) -> None:
    from hailhq.core.models import PhoneNumber

    org_id, _, plaintext = org_and_key
    async_session.add(
        PhoneNumber(
            organization_id=org_id,
            e164="+14155551111",
            country_code="US",
            number_type="local",
            provider_resource_id="PN_a",
            provisioning_state="active",
        )
    )
    await async_session.commit()

    resp = await client.get(
        "/numbers", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert resp.status_code == 200
    assert len(resp.json()["items"]) == 1


async def test_enable_sms_rejects_number_without_sms_capability(
    client, async_session, org_and_key
) -> None:
    from hailhq.core.models import PhoneNumber

    org_id, _, plaintext = org_and_key
    pn = PhoneNumber(
        organization_id=org_id,
        e164="+14155552222",
        country_code="US",
        number_type="local",
        provider_resource_id="PN_voice_only",
        provisioning_state="active",
        capabilities=["voice"],  # no sms
    )
    async_session.add(pn)
    await async_session.commit()

    resp = await client.post(
        f"/numbers/{pn.id}/enable-sms", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert resp.status_code == 422
    assert "does not support sms" in resp.json()["detail"][0]["msg"].lower()


async def test_enable_sms_creates_messaging_service_and_attaches(
    client, async_session, org_and_key, sms_mock
) -> None:
    from hailhq.core.models import PhoneNumber

    org_id, _, plaintext = org_and_key
    pn = PhoneNumber(
        organization_id=org_id,
        e164="+14155553333",
        country_code="US",
        number_type="local",
        provider_resource_id="PN_sms_ok",
        provisioning_state="active",
        capabilities=["voice", "sms"],
    )
    async_session.add(pn)
    await async_session.commit()

    sms_mock.ensure_messaging_service.return_value = "MG_new_service"

    resp = await client.post(
        f"/numbers/{pn.id}/enable-sms", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert resp.status_code == 200, resp.text
    assert "messaging_service_sid" not in resp.json()
    assert (
        await _stored_messaging_sid(async_session, resp.json()["id"])
        == "MG_new_service"
    )
    sms_mock.attach_number.assert_awaited_once_with(
        messaging_service_sid="MG_new_service", provider_resource_id="PN_sms_ok"
    )


async def test_enable_sms_carrier_refusal_is_502_with_reason(
    client, async_session, org_and_key, sms_mock
) -> None:
    """A carrier refusal (unknown number sid, number already in a service)
    is a 502 with a plain message: no 500, no carrier name or reason."""
    from hailhq.core.models import PhoneNumber

    org_id, _, plaintext = org_and_key
    pn = PhoneNumber(
        organization_id=org_id,
        e164="+14155553334",
        country_code="US",
        number_type="local",
        provider_resource_id="PN_gone",
        provisioning_state="active",
        capabilities=["voice", "sms"],
    )
    async_session.add(pn)
    await async_session.commit()

    sms_mock.ensure_messaging_service.return_value = "MG_new_service"
    sms_mock.attach_number.side_effect = SmsProvisioningError(
        "The requested resource /Services/MG_new_service/PhoneNumbers was not found"
    )

    resp = await client.post(
        f"/numbers/{pn.id}/enable-sms", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert detail == (
        "SMS could not be enabled on this number right now. "
        "Try again later or contact support."
    )
    assert "was not found" not in detail and "Twilio" not in detail
    await async_session.refresh(pn)
    assert pn.messaging_service_sid is None


async def test_enable_sms_reuses_existing_org_messaging_service(
    client, async_session, org_and_key, sms_mock
) -> None:
    """A second number in the same org attaches to the org's EXISTING Messaging
    Service (one per org) rather than creating a second one."""
    from hailhq.core.models import PhoneNumber

    org_id, _, plaintext = org_and_key
    already_enabled = PhoneNumber(
        organization_id=org_id,
        e164="+14155554444",
        country_code="US",
        number_type="local",
        provider_resource_id="PN_first",
        provisioning_state="active",
        capabilities=["voice", "sms"],
        messaging_service_sid="MG_org_shared",
    )
    second = PhoneNumber(
        organization_id=org_id,
        e164="+14155555555",
        country_code="US",
        number_type="local",
        provider_resource_id="PN_second",
        provisioning_state="active",
        capabilities=["voice", "sms"],
    )
    async_session.add_all([already_enabled, second])
    await async_session.commit()

    sms_mock.ensure_messaging_service.return_value = "MG_org_shared"

    resp = await client.post(
        f"/numbers/{second.id}/enable-sms",
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 200, resp.text
    assert "messaging_service_sid" not in resp.json()
    assert (
        await _stored_messaging_sid(async_session, resp.json()["id"]) == "MG_org_shared"
    )
    # The org's existing service SID was passed through, not None → no new service.
    sms_mock.ensure_messaging_service.assert_awaited_once_with(
        organization_id=org_id, existing_sid="MG_org_shared"
    )
    sms_mock.attach_number.assert_awaited_once_with(
        messaging_service_sid="MG_org_shared", provider_resource_id="PN_second"
    )


async def test_enable_sms_is_idempotent_when_already_enabled(
    client, async_session, org_and_key, sms_mock
) -> None:
    """Re-enabling an already-enabled number does not re-attach (which Twilio
    would reject); it sets the service's inbound settings again."""
    from hailhq.core.models import PhoneNumber

    org_id, _, plaintext = org_and_key
    pn = PhoneNumber(
        organization_id=org_id,
        e164="+14155556666",
        country_code="US",
        number_type="local",
        provider_resource_id="PN_done",
        provisioning_state="active",
        capabilities=["voice", "sms"],
        messaging_service_sid="MG_done",
    )
    async_session.add(pn)
    await async_session.commit()

    resp = await client.post(
        f"/numbers/{pn.id}/enable-sms", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert resp.status_code == 200, resp.text
    assert "messaging_service_sid" not in resp.json()
    assert await _stored_messaging_sid(async_session, resp.json()["id"]) == "MG_done"
    sms_mock.ensure_messaging_service.assert_awaited_once_with(
        organization_id=org_id, existing_sid="MG_done"
    )
    sms_mock.attach_number.assert_not_awaited()


@pytest.mark.parametrize("credit, expected", [(114, 402), (115, 201), (1000, 201)])
async def test_number_purchase_debits_full_price(
    async_session, buy_number, credit, expected
):
    from hailhq.core.billing import get_balance_cents

    from .conftest import insert_org_and_key

    org, _, key = await insert_org_and_key(async_session, initial_credit_cents=credit)
    response = await buy_number(key=key, org=org)
    assert response.status_code == expected, response.text
    assert await get_balance_cents(async_session, org) == credit - (
        115 if expected == 201 else 0
    )
    if expected == 402:
        buy_number.purchase.assert_not_awaited()


async def test_purchase_failure_does_not_charge(org_and_key, async_session, buy_number):
    from hailhq.core.billing import get_balance_cents

    org, _, _ = org_and_key
    before = await get_balance_cents(async_session, org)
    response = await buy_number(carrier_down=True)
    assert response.status_code == 503
    assert await get_balance_cents(async_session, org) == before
    buy_number.purchase.assert_not_awaited()


async def test_purchase_debit_uses_monthly_rater_key_and_replay_does_not_charge_twice(
    org_and_key,
    async_session,
    buy_number,
):
    from hailhq.core.models import AccountCredit, PhoneNumber
    from sqlalchemy import select

    org, _, _ = org_and_key
    headers = {"Idempotency-Key": "debit-once"}
    first = await buy_number(headers=headers)
    assert first.status_code == 201
    second = await buy_number(headers=headers, reuse_quote=True)
    assert second.status_code == 201
    number = await async_session.get(PhoneNumber, uuid.UUID(first.json()["id"]))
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
    assert len(debits) == 1
    assert debits[0].amount_cents == -115
    assert (
        debits[0].ref
        == f"monthly_fee:{org}:{number.id}:dedicated_number:{number.acquired_at:%Y-%m}"
    )


async def test_delete_failed_number_dismisses_without_a_carrier_call(
    client, async_session, org_and_key, add_phone_number, voice_provider_mock
) -> None:
    org, _, plaintext = org_and_key
    headers = {"Authorization": f"Bearer {plaintext}"}
    number = await add_phone_number(async_session, org, state="failed")
    resp = await client.delete(f"/numbers/{number.id}", headers=headers)
    assert resp.status_code == 204, resp.text
    voice_provider_mock.release_number.assert_not_awaited()
    await async_session.refresh(number)
    assert number.released_at is not None
    got = await client.get(f"/numbers/{number.id}", headers=headers)
    assert got.status_code == 200
    # Idempotent, same as a normal release.
    again = await client.delete(f"/numbers/{number.id}", headers=headers)
    assert again.status_code == 204


async def test_list_numbers_hides_dismissed_failed_but_keeps_released(
    client, async_session, org_and_key, add_phone_number, voice_provider_mock
) -> None:
    org, _, plaintext = org_and_key
    headers = {"Authorization": f"Bearer {plaintext}"}
    failed = await add_phone_number(
        async_session, org, e164="+14155550001", state="failed"
    )
    released = await add_phone_number(
        async_session, org, e164="+14155550002", state="released"
    )
    listed = await client.get("/numbers", headers=headers)
    assert {i["id"] for i in listed.json()["items"]} == {
        str(failed.id),
        str(released.id),
    }
    # Dismiss the failed row: it disappears; the released tombstone stays.
    assert (
        await client.delete(f"/numbers/{failed.id}", headers=headers)
    ).status_code == 204
    listed = await client.get("/numbers", headers=headers)
    assert [i["id"] for i in listed.json()["items"]] == [str(released.id)]


async def test_expected_total_matching_quote_proceeds(
    org_and_key, async_session, buy_number
):
    from hailhq.core.billing import get_balance_cents

    org, _, _ = org_and_key
    before = await get_balance_cents(async_session, org)
    response = await buy_number(monthly=115, setup=50, expected_total_cents=165)
    assert response.status_code == 201, response.text
    assert await get_balance_cents(async_session, org) == before - 165
    buy_number.purchase.assert_awaited_once()


@pytest.mark.parametrize("expected", [0, 115, 164, 166])
async def test_expected_total_mismatch_is_409_and_spends_nothing(
    org_and_key, async_session, buy_number, expected
):
    from hailhq.core.billing import get_balance_cents

    org, _, _ = org_and_key
    before = await get_balance_cents(async_session, org)
    response = await buy_number(monthly=115, setup=50, expected_total_cents=expected)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "price differs from your expected total" in detail
    assert detail == (
        "price differs from your expected total: the quote is $1.65 "
        "($1.15 monthly + $0.50 setup); request a new quote"
    )
    assert await get_balance_cents(async_session, org) == before
    buy_number.purchase.assert_not_awaited()


async def test_expected_total_mismatch_checked_before_carrier_lookup(
    org_and_key, async_session, buy_number
):
    """A stale total is refused from the stored quote, with no live re-quote."""
    from hailhq.api import number_orders

    response = await buy_number(monthly=115, setup=0, expected_total_cents=1)
    assert response.status_code == 409
    number_orders.discover_offers.assert_not_awaited()


async def test_replay_of_consumed_quote_ignores_a_wrong_expected_total(
    org_and_key, async_session, buy_number
):
    from hailhq.core.billing import get_balance_cents

    org, _, _ = org_and_key
    first = await buy_number(monthly=115, setup=50, expected_total_cents=165)
    assert first.status_code == 201, first.text
    after_first = await get_balance_cents(async_session, org)
    replay = await buy_number(
        monthly=115, setup=50, expected_total_cents=1, reuse_quote=True
    )
    assert replay.status_code in (200, 201), replay.text
    assert replay.json()["id"] == first.json()["id"]
    assert await get_balance_cents(async_session, org) == after_first
    buy_number.purchase.assert_awaited_once()


async def test_omitted_expected_total_behaves_as_before(buy_number):
    response = await buy_number(monthly=115, setup=50)
    assert response.status_code == 201, response.text


async def test_negative_expected_total_is_422(client, org_and_key) -> None:
    _, _, key = org_and_key
    response = await client.post(
        "/numbers",
        json={
            "country_code": "US",
            "quote_id": str(uuid.uuid4()),
            "expected_total_cents": -1,
        },
        headers={"Authorization": f"Bearer {key}"},
    )
    assert response.status_code == 422, response.text


async def test_retry_after_mismatch_with_corrected_total_and_new_key_works(
    buy_number,
):
    first = await buy_number(
        monthly=115,
        setup=50,
        expected_total_cents=115,
        headers={"Idempotency-Key": "mismatch-key"},
    )
    assert first.status_code == 409
    second = await buy_number(
        monthly=115,
        setup=50,
        expected_total_cents=165,
        reuse_quote=True,
        headers={"Idempotency-Key": "corrected-key"},
    )
    assert second.status_code == 201, second.text
    buy_number.purchase.assert_awaited_once()


async def test_same_key_replay_after_mismatch_returns_cached_409(buy_number):
    headers = {"Idempotency-Key": "mismatch-replay"}
    first = await buy_number(
        monthly=115, setup=0, expected_total_cents=1, headers=headers
    )
    second = await buy_number(
        monthly=115,
        setup=0,
        expected_total_cents=1,
        reuse_quote=True,
        headers=headers,
    )
    assert first.status_code == second.status_code == 409
    assert first.json() == second.json()
    buy_number.purchase.assert_not_awaited()


@pytest.fixture
def ch_catalog(pinned_catalog, tmp_path, monkeypatch):
    from hailhq.core import number_options as number_options_mod

    row = {
        "country_code": "CH",
        "number_type": "local",
        "usd_per_month": "1.00",
        "voice": True,
        "sms": False,
        "mms": False,
        "verification_required": True,
        "requirements": {
            "person": {"accepted": True, "items": ["id_document"]},
            "business": {"accepted": True, "items": ["company_name"]},
        },
    }
    (tmp_path / "twilio.json").write_text(json.dumps({"version": 3, "numbers": [row]}))
    (tmp_path / "didww.json").write_text(json.dumps({"version": 3, "numbers": []}))
    telephony_catalog._load.cache_clear()
    monkeypatch.setattr(
        number_options_mod, "get_verification_provider", lambda name: object()
    )


async def test_number_options_lists_types_without_carrier_names(
    client, org_and_key, async_session, ch_catalog
) -> None:
    from hailhq.core.models import CarrierVerification

    org_id, _, plaintext = org_and_key
    async_session.add(
        CarrierVerification(
            organization_id=org_id,
            provider="twilio",
            country_code="CH",
            number_type="local",
            subject_type="business",
            subject_name="Acme AG",
            purpose="number",
            state="approved",
            provider_refs={},
            requirements_version="x",
        )
    )
    await async_session.commit()
    resp = await client.get(
        "/numbers/options",
        params={"country_code": "ch"},
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["country_code"] == "CH" and body["needs_paperwork"] is True
    (t,) = body["types"]
    assert t["number_type"] == "local"
    assert t["for"]["person"]["status"] == "needs_check"
    assert t["for"]["person"]["paperwork"] == [
        {"key": "id_document", "label": "ID card or passport"}
    ]
    assert t["for"]["business"]["status"] == "ready"
    assert t["for"]["business"]["verification"]["subject_name"] == "Acme AG"
    assert t["for"]["business"]["verification"]["subject_type"] == "business"
    assert not re.search("twilio|telnyx|didww", resp.text, re.IGNORECASE)


async def test_number_options_bad_country_is_422(client, org_and_key) -> None:
    _, _, plaintext = org_and_key
    resp = await client.get(
        "/numbers/options",
        params={"country_code": "C"},
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 422, resp.text


async def test_number_options_unknown_capability_is_422(client, org_and_key) -> None:
    _, _, plaintext = org_and_key
    resp = await client.get(
        "/numbers/options",
        params={"country_code": "CH", "capabilities": ["voice", "fax"]},
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 422, resp.text


async def test_number_options_passes_capabilities_through(
    client, org_and_key, ch_catalog, monkeypatch
) -> None:
    from hailhq.api.routes import numbers as numbers_mod

    seen = []
    real = numbers_mod.number_options

    def spy(cc, verifications, capabilities=None):
        seen.append(capabilities)
        return real(cc, verifications, capabilities)

    monkeypatch.setattr(numbers_mod, "number_options", spy)
    _, _, plaintext = org_and_key
    resp = await client.get(
        "/numbers/options",
        params={"country_code": "CH", "capabilities": ["voice", "sms"]},
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 200, resp.text
    assert seen == [["voice", "sms"]]
    assert resp.json()["types"] == []


async def test_number_options_three_capabilities_is_422(client, org_and_key) -> None:
    _, _, plaintext = org_and_key
    resp = await client.get(
        "/numbers/options",
        params={"country_code": "CH", "capabilities": ["voice", "sms", "voice"]},
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert resp.status_code == 422, resp.text


async def test_number_options_requires_auth(client) -> None:
    resp = await client.get("/numbers/options", params={"country_code": "CH"})
    assert resp.status_code == 401


def test_number_options_openapi_uses_for_key() -> None:
    from hailhq.api.main import app

    schemas = app.openapi()["components"]["schemas"]
    assert "for" in schemas["TypeOptions"]["properties"]


@pytest.fixture
def ch_two_carriers(pinned_catalog, tmp_path, monkeypatch):
    from hailhq.core import number_options as number_options_mod

    def row(usd, person, business):
        return {
            "country_code": "CH",
            "number_type": "local",
            "usd_per_month": usd,
            "voice": True,
            "sms": False,
            "mms": False,
            "verification_required": True,
            "requirements": {"person": person, "business": business},
        }

    twilio = row(
        "1.00",
        {"accepted": True, "items": ["id_document", "birth_date"]},
        {"accepted": True, "items": ["company_name"]},
    )
    telnyx = row(
        "3.00",
        {"accepted": True, "items": ["id_document"]},
        {"accepted": False, "items": []},
    )
    (tmp_path / "twilio.json").write_text(
        json.dumps({"version": 3, "numbers": [twilio]})
    )
    (tmp_path / "telnyx.json").write_text(
        json.dumps({"version": 3, "numbers": [telnyx]})
    )
    (tmp_path / "didww.json").write_text(json.dumps({"version": 3, "numbers": []}))
    telephony_catalog._load.cache_clear()
    monkeypatch.setattr(
        number_options_mod, "get_verification_provider", lambda name: object()
    )

    from unittest.mock import AsyncMock

    from hailhq.core.carrier_offer import CarrierOffer

    def offer(provider, e164, cents, subjects):
        return CarrierOffer(
            provider=provider,
            e164=e164,
            country_code="CH",
            number_type="local",
            capabilities=["voice"],
            monthly_cents=cents,
            setup_cents=0,
            readiness="verification_required",
            subject_types=subjects,
        )

    offers = [
        offer("twilio", "+41215550001", 100, ["person", "business"]),
        offer("telnyx", "+41215550002", 300, ["person"]),
    ]
    monkeypatch.setattr(
        "hailhq.api.routes.numbers.discover_offers",
        AsyncMock(return_value=(offers, [])),
    )


async def _quotes(client, key, **extra):
    return await client.post(
        "/numbers/quotes",
        json={
            "country_code": "CH",
            "number_type": "local",
            "capabilities": ["voice"],
            **extra,
        },
        headers={"Authorization": f"Bearer {key}"},
    )


async def _options(client, key):
    resp = await client.get(
        "/numbers/options",
        params={"country_code": "CH"},
        headers={"Authorization": f"Bearer {key}"},
    )
    (t,) = resp.json()["types"]
    return t["for"]


async def test_quotes_without_subject_unchanged(
    client, org_and_key, ch_two_carriers
) -> None:
    resp = await _quotes(client, org_and_key[2])
    assert resp.status_code == 200, resp.text
    offers = resp.json()["offers"]
    assert [o["e164"] for o in offers] == ["+41215550001", "+41215550002"]
    assert all(o["paperwork"] is None for o in offers)


async def test_quote_of_one_number_looks_where_it_was_listed(
    client, async_session, org_and_key, ch_two_carriers, monkeypatch
) -> None:
    """A carrier may find an exact number only in the list of its place. The
    workspace's own last quote knows it, also after it expired."""
    org, _, key = org_and_key
    picked = "+41215550001"
    now = datetime.now(timezone.utc)
    other_org, _, _ = await insert_org_and_key(async_session)
    for owner, place, minutes in (
        (org, "Vevey", -90),
        (org, "Lausanne", -30),
        (org, None, -5),
        (other_org, "Geneva", 5),
    ):
        offer = {"e164": picked, "locality": place}
        async_session.add(
            NumberOffer(
                organization_id=owner,
                offer=offer,
                expires_at=now + timedelta(minutes=minutes),
            )
        )
    await async_session.commit()
    asked = AsyncMock(return_value=([], []))
    monkeypatch.setattr("hailhq.api.routes.numbers.discover_offers", asked)
    for e164, place in ((picked, "Lausanne"), ("+41215550009", None)):
        resp = await _quotes(client, key, e164=e164)
        assert resp.status_code == 200, resp.text
        assert asked.await_args.kwargs["e164"] == e164
        assert asked.await_args.kwargs["city"] == place


async def test_quotes_subject_drops_unaccepted(
    client, org_and_key, ch_two_carriers
) -> None:
    resp = await _quotes(client, org_and_key[2], subject_type="business")
    assert resp.status_code == 200, resp.text
    assert [o["e164"] for o in resp.json()["offers"]] == ["+41215550001"]


async def test_quotes_subject_ranking_matches_options(
    client, org_and_key, ch_two_carriers
) -> None:
    key = org_and_key[2]
    for subject in ("person", "business"):
        best = (await _options(client, key))[subject]
        resp = await _quotes(client, key, subject_type=subject)
        first = resp.json()["offers"][0]
        assert first["monthly_cents"] == best["monthly_cents"]
        assert first["paperwork"] == best["paperwork"]
    person = await _quotes(client, key, subject_type="person")
    # Twilio costs $1 with two papers, Telnyx $3 with one: cheaper first.
    assert next(o["e164"] for o in person.json()["offers"]) == "+41215550001"


async def test_quotes_paperwork_from_catalog(
    client, org_and_key, ch_two_carriers
) -> None:
    resp = await _quotes(client, org_and_key[2], subject_type="person")
    by_number = {o["e164"]: o["paperwork"] for o in resp.json()["offers"]}
    assert by_number["+41215550001"] == [
        {"key": "id_document", "label": "ID card or passport"},
        {"key": "birth_date", "label": by_number["+41215550001"][1]["label"]},
    ]
    assert by_number["+41215550002"] == [
        {"key": "id_document", "label": "ID card or passport"}
    ]
    assert not re.search("twilio|telnyx|didww", resp.text, re.IGNORECASE)


async def test_quotes_unknown_subject_is_422(client, org_and_key) -> None:
    resp = await _quotes(client, org_and_key[2], subject_type="robot")
    assert resp.status_code == 422


async def test_quotes_recommend_only_offers_ready_for_the_subject(
    client, org_and_key, async_session, ch_two_carriers, monkeypatch
) -> None:
    from unittest.mock import AsyncMock

    from hailhq.core.carrier_offer import Approval, CarrierOffer
    from hailhq.core.models import CarrierVerification

    org_id, _, key = org_and_key
    ver = CarrierVerification(
        organization_id=org_id,
        provider="twilio",
        country_code="CH",
        number_type="local",
        subject_type="business",
        subject_name="Acme AG",
        purpose="number",
        state="approved",
        provider_refs={},
        requirements_version="x",
    )
    async_session.add(ver)
    await async_session.commit()
    offer = CarrierOffer(
        provider="twilio",
        e164="+41215550001",
        country_code="CH",
        number_type="local",
        capabilities=["voice"],
        monthly_cents=100,
        setup_cents=0,
        readiness="ready",
        subject_types=["person", "business"],
        approvals=[Approval(row_id=ver.id, subject_type="business")],
    )
    monkeypatch.setattr(
        "hailhq.api.routes.numbers.discover_offers",
        AsyncMock(return_value=([offer], [])),
    )
    plain = (await _quotes(client, key)).json()
    assert plain["recommended_quote_id"] is not None
    person = (await _quotes(client, key, subject_type="person")).json()
    assert person["recommended_quote_id"] is None
    business = (await _quotes(client, key, subject_type="business")).json()
    assert business["recommended_quote_id"] is not None


async def test_quotes_mark_numbers_that_need_a_second_verification(
    client, org_and_key, async_session, ch_two_carriers, monkeypatch
) -> None:
    """Approved with one carrier: its number comes first and is recommended.
    The other carrier's number stays in the list, marked."""
    from unittest.mock import AsyncMock

    from hailhq.core.carrier_offer import Approval, CarrierOffer
    from hailhq.core.models import CarrierVerification

    org_id, _, key = org_and_key

    def offer(provider: str, e164: str, monthly: int, **extra) -> CarrierOffer:
        return CarrierOffer(
            provider=provider,
            e164=e164,
            country_code="CH",
            number_type="local",
            capabilities=["voice"],
            monthly_cents=monthly,
            setup_cents=0,
            subject_types=["person"],
            **extra,
        )

    other = offer("twilio", "+41215550001", 100, readiness="verification_required")
    found = AsyncMock(return_value=([other], []))
    monkeypatch.setattr("hailhq.api.routes.numbers.discover_offers", found)
    before = (await _quotes(client, key, subject_type="person")).json()
    assert [o["reverification"] for o in before["offers"]] == [False]

    ver = CarrierVerification(
        organization_id=org_id,
        provider="telnyx",
        country_code="CH",
        number_type="local",
        subject_type="person",
        subject_name="Sam Lee",
        purpose="number",
        state="approved",
        provider_refs={},
        requirements_version="x",
    )
    async_session.add(ver)
    await async_session.commit()
    mine = offer(
        "telnyx",
        "+41215550002",
        300,
        readiness="ready",
        approvals=[Approval(row_id=ver.id, subject_type="person")],
    )
    found.return_value = ([other, mine], [])
    for extra in ({}, {"subject_type": "person"}):
        body = (await _quotes(client, key, **extra)).json()
        assert [(o["e164"], o["reverification"]) for o in body["offers"]] == [
            ("+41215550002", False),
            ("+41215550001", True),
        ]
        assert body["recommended_quote_id"] == body["offers"][0]["quote_id"]
    # The approved carrier did not answer: the mark still warns.
    found.return_value = ([other], ["telnyx"])
    alone = (await _quotes(client, key, subject_type="person")).json()
    assert [o["reverification"] for o in alone["offers"]] == [True]


async def test_quotes_reverification_only_when_another_one_would_help(
    client, org_and_key, async_session, ch_two_carriers, monkeypatch
) -> None:
    """A number can wait for something a verification does not give (a
    carrier address). It is not marked when its own verification is
    approved, or when it takes none."""
    from unittest.mock import AsyncMock

    from hailhq.core.carrier_offer import Approval, CarrierOffer
    from hailhq.core.models import CarrierVerification

    org_id, _, key = org_and_key
    ver = CarrierVerification(
        organization_id=org_id,
        provider="twilio",
        country_code="CH",
        number_type="local",
        subject_type="person",
        subject_name="Sam Lee",
        purpose="number",
        state="approved",
        provider_refs={},
        requirements_version="x",
    )
    async_session.add(ver)
    await async_session.commit()

    def offer(e164: str, **extra) -> CarrierOffer:
        return CarrierOffer(
            provider="twilio",
            e164=e164,
            country_code="CH",
            number_type="local",
            capabilities=["voice"],
            monthly_cents=100,
            setup_cents=0,
            readiness="verification_required",
            requirements=["Verified address for this number"],
            **extra,
        )

    offers = [
        offer(
            "+41215550001",
            subject_types=["person"],
            approvals=[Approval(row_id=ver.id, subject_type="person")],
        ),
        offer("+41215550002"),
        # The carrier no longer accepts the approval: this one needs another.
        offer("+41215550003", subject_types=["person"]),
    ]
    monkeypatch.setattr(
        "hailhq.api.routes.numbers.discover_offers",
        AsyncMock(return_value=(offers, [])),
    )
    for extra in ({}, {"subject_type": "person"}):
        body = (await _quotes(client, key, **extra)).json()
        assert {o["e164"]: o["reverification"] for o in body["offers"]} == {
            "+41215550001": False,
            "+41215550002": False,
            "+41215550003": True,
        }


async def test_quotes_subject_drops_offer_the_catalog_does_not_accept(
    client, org_and_key, ch_two_carriers, monkeypatch
) -> None:
    from unittest.mock import AsyncMock

    from hailhq.core.carrier_offer import CarrierOffer

    # Telnyx lists business as not accepted, but the live offer carries both
    # subjects (as a by-request offer does).
    offers = [
        CarrierOffer(
            provider="telnyx",
            e164="+41215550002",
            country_code="CH",
            number_type="local",
            capabilities=["voice"],
            monthly_cents=300,
            setup_cents=0,
            readiness="verification_required",
            subject_types=["person", "business"],
        )
    ]
    monkeypatch.setattr(
        "hailhq.api.routes.numbers.discover_offers",
        AsyncMock(return_value=(offers, [])),
    )
    resp = await _quotes(client, org_and_key[2], subject_type="business")
    assert resp.status_code == 200, resp.text
    assert resp.json()["offers"] == []


async def _pbx_number(
    session,
    org_id,
    *,
    host,
    outbound_trunk,
    e164,
    state="active",
    inbound_trunk="ST_in_pbx",
):
    from hailhq.core.models import SipConnection

    conn = SipConnection(
        organization_id=org_id,
        label="Main office",
        inbound_username=f"hail-{uuid.uuid4().hex[:12]}",
        encrypted_inbound_password="token",
        default_region="US",
        pbx_host=host,
        livekit_inbound_trunk_id=inbound_trunk,
        livekit_outbound_trunk_id=outbound_trunk,
    )
    session.add(conn)
    await session.flush()
    number = PhoneNumber(
        organization_id=org_id,
        e164=e164,
        country_code="US",
        number_type="local",
        capabilities=["voice"],
        provider="pbx",
        sip_connection_id=conn.id,
        provisioning_state=state,
    )
    session.add(number)
    await session.commit()
    return number


async def test_route_number_refuses_unverified(client, org_and_key, async_session):
    org_id, _, plaintext = org_and_key
    headers = {"Authorization": f"Bearer {plaintext}"}
    number = await _pbx_number(
        async_session,
        org_id,
        host=None,
        outbound_trunk=None,
        e164="+14155550100",
        state="unverified",
    )
    r = await client.patch(
        f"/numbers/{number.id}",
        json={"voice_agent_id": str(uuid.uuid4())},
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert "not checked yet" in r.text
    assert r.json()["detail"][0]["loc"] == ["path", "number_id"]


async def test_default_caller_id_skips_answer_only_pbx_number(
    async_session, org_and_key, add_phone_number
):
    org_id, _, _ = org_and_key
    await _pbx_number(
        async_session, org_id, host=None, outbound_trunk=None, e164="+14155550100"
    )
    await add_phone_number(async_session, org_id, e164="+14155550101")
    found = await resolve_org_number(async_session, org_id, None)
    assert found.provider == "twilio"


async def test_default_caller_id_is_never_a_pbx_number(
    async_session, org_and_key, add_phone_number
):
    """A connected number is the caller ID only when ``from`` names it: an
    older one with an outbound address still loses to a carrier number."""
    org_id, _, _ = org_and_key
    pbx = await _pbx_number(
        async_session,
        org_id,
        host="pbx.example.com",
        outbound_trunk="ST_out_pbx",
        e164="+14155550100",
    )
    await add_phone_number(async_session, org_id, e164="+14155550101")
    assert (await resolve_org_number(async_session, org_id, None)).provider == "twilio"
    named = await resolve_org_number(async_session, org_id, "+14155550100")
    assert named.id == pbx.id


async def test_default_caller_id_with_only_pbx_numbers_is_none(
    async_session, org_and_key
):
    """With no carrier number, a call without ``from`` uses the shared pool."""
    org_id, _, _ = org_and_key
    await _pbx_number(
        async_session,
        org_id,
        host="pbx.example.com",
        outbound_trunk="ST_out_pbx",
        e164="+14155550100",
    )
    assert await resolve_org_number(async_session, org_id, None) is None


async def test_release_endpoint_removes_pbx_number(
    client, org_and_key, async_session, livekit_mock
):
    org_id, _, plaintext = org_and_key
    number = await _pbx_number(
        async_session, org_id, host=None, outbound_trunk=None, e164="+14155550100"
    )
    r = await client.delete(
        f"/numbers/{number.id}", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert r.status_code == 204, r.text
    await async_session.refresh(number)
    assert number.provisioning_state == "released"
    livekit_mock.remove_inbound_number.assert_awaited_once_with(
        "ST_in_pbx", "+14155550100"
    )


async def test_release_pbx_number_livekit_failure_is_502(
    client, org_and_key, async_session, livekit_mock
):
    org_id, _, plaintext = org_and_key
    number = await _pbx_number(
        async_session, org_id, host=None, outbound_trunk=None, e164="+14155550100"
    )
    livekit_mock.remove_inbound_number.side_effect = RuntimeError("down")
    r = await client.delete(
        f"/numbers/{number.id}", headers={"Authorization": f"Bearer {plaintext}"}
    )
    assert r.status_code == 502, r.text
    await async_session.refresh(number)
    assert number.provisioning_state == "active"


async def test_number_reads_accept_connected_rows(client, org_and_key, async_session):
    org_id, _, plaintext = org_and_key
    headers = {"Authorization": f"Bearer {plaintext}"}
    unverified = await _pbx_number(
        async_session,
        org_id,
        host=None,
        outbound_trunk=None,
        e164="+14155550100",
        state="unverified",
    )
    await _pbx_number(
        async_session, org_id, host=None, outbound_trunk=None, e164="+14155550101"
    )
    assert (await client.get("/numbers", headers=headers)).status_code == 200
    r = await client.get(f"/numbers/{unverified.id}", headers=headers)
    assert r.json()["provisioning_state"] == "unverified"


async def test_enable_sms_on_connected_number_is_refused(
    client, org_and_key, async_session
):
    org_id, _, plaintext = org_and_key
    number = await _pbx_number(
        async_session, org_id, host=None, outbound_trunk=None, e164="+14155550100"
    )
    r = await client.post(
        f"/numbers/{number.id}/enable-sms",
        headers={"Authorization": f"Bearer {plaintext}"},
    )
    assert r.status_code == 422, r.text


@pytest.mark.parametrize(
    "status,sold,by,state",
    [
        ("approved", None, "row", "approved"),
        ("rejected", None, "row", "rejected"),
        ("rejected", "active", "row", "approved"),
        ("rejected", "released", "row", "approved"),
        ("rejected", "active", "carrier id", "approved"),
        ("rejected", "active", "another", "rejected"),
        ("rejected", "during the read", "row", "approved"),
        ("rejected", "pending", "row", "approved"),
        ("rejected", "failed", "row", "rejected"),
        (None, None, "row", "approved"),
    ],
)
async def test_a_quote_reads_an_old_approval_again(
    client,
    org_and_key,
    async_session,
    ch_two_carriers,
    monkeypatch,
    status,
    sold,
    by,
    state,
) -> None:
    """An approval the carrier will not sell with is rejected at the quote,
    so the customer can file again. An outage changes nothing, and one that
    a number was bought with is good."""
    from hailhq.api.routes import numbers
    from hailhq.core.models import CarrierVerification
    from hailhq.core.providers.verification import (
        ProviderStatus,
        VerificationProviderError,
    )

    class Plugin:
        def recheck_approved(self, refs):
            return "address_validated" not in refs

        async def status(self, refs):
            if status is None:
                raise VerificationProviderError("down")
            if status == "approved":
                refs["address_validated"] = True
                return ProviderStatus(state="approved")
            if sold == "during the read":
                async_session.add(bought("pending"))
                await async_session.commit()
            return ProviderStatus(state="rejected", reason="Check the address.")

        async def purchase_handle(self, refs):
            return {"verification_id": "g", "address_id": None}

    monkeypatch.setattr(numbers, "get_verification_provider", lambda *a: Plugin())
    org_id, _, key = org_and_key
    approved_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    ver = CarrierVerification(
        organization_id=org_id,
        provider="telnyx",
        country_code="CH",
        number_type="local",
        subject_type="person",
        subject_name="Sam Lee",
        purpose="number",
        state="approved",
        approved_at=approved_at,
        provider_refs={"group_id": "group-1", "address_id": "a"},
        requirements_version="x",
    )
    async_session.add(ver)
    await async_session.flush()
    offer = {
        "row": {"verification_row_id": str(ver.id)},
        "carrier id": {"verification_id": "group-1"},
        "another": {"verification_id": "group-2"},
    }[by]

    def bought(order_state: str) -> PhoneNumber:
        return PhoneNumber(
            organization_id=org_id,
            e164="+41215550009",
            country_code="CH",
            number_type="local",
            provider="telnyx",
            provider_resource_id="n-1",
            provisioning_state=order_state,
            capabilities=["voice"],
            provisioning_metadata={"offer": offer},
        )

    if sold and sold != "during the read":
        async_session.add(bought(sold))
    await async_session.commit()
    assert (await _quotes(client, key)).status_code == 200
    await async_session.refresh(ver)
    assert ver.state == state
    assert ver.approved_at == approved_at
    assert ver.provider_refs.get("address_validated", False) is (status == "approved")
    if state == "rejected":
        assert ver.rejection_reason == "Check the address."
