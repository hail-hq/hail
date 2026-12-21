"""POST /sms picks only a sender that can text the destination country, and
refuses before the carrier when none can (``hailhq.core.sms_reach``)."""

from __future__ import annotations

import pytest
from hailhq.core.models import PhoneNumber, Sms, WebhookDelivery, WebhookSubscription
from hailhq.core.providers.sms import ProviderSmsResult
from sqlalchemy import select

from .conftest import insert_org_and_key  # noqa: F401

# Example mobile numbers (libphonenumber's own examples). Each country has no
# dynamic sender ID on the default sender-ID carrier, so a number must send.
AUSTRIA = "+43664123456"  # foreign numbers cannot text it; local ones can
BELGIUM = "+32450001234"  # foreign numbers can text it
SAUDI_ARABIA = "+966512345678"  # no number can text it; none is sold


async def _number(session, org_id, e164, country, provider="twilio") -> PhoneNumber:
    pn = PhoneNumber(
        organization_id=org_id,
        e164=e164,
        country_code=country,
        number_type="mobile" if country != "US" else "local",
        provider=provider,
        provider_resource_id=f"PN_{e164}",
        provisioning_state="active",
        capabilities=["sms", "voice"],
    )
    session.add(pn)
    await session.commit()
    return pn


async def _send(client, key, to, **extra):
    return await client.post(
        "/sms",
        json={"to": to, "body": "hello", "recipient_consent": True, **extra},
        headers={"Authorization": f"Bearer {key}"},
    )


async def test_picks_the_number_that_can_text_the_country(
    client, async_session, org_and_key, sms_mock
) -> None:
    org_id, _, key = org_and_key
    await _number(async_session, org_id, "+14155550111", "US")  # oldest
    await _number(async_session, org_id, "+43664000111", "AT")

    resp = await _send(client, key, AUSTRIA)

    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == "+43664000111"
    assert sms_mock.send_sms.await_args.kwargs["from_e164"] == "+43664000111"


async def test_oldest_number_still_sends_where_it_can(
    client, async_session, org_and_key, sms_mock
) -> None:
    org_id, _, key = org_and_key
    await _number(async_session, org_id, "+14155550111", "US")
    await _number(async_session, org_id, "+43664000111", "AT")

    resp = await _send(client, key, BELGIUM)

    assert resp.status_code == 201, resp.text
    assert resp.json()["from_e164"] == "+14155550111"


@pytest.mark.parametrize(
    ("to", "label", "next_step"),
    [
        (AUSTRIA, "+43 numbers (Austria)", "Get a local number with texting there"),
        (SAUDI_ARABIA, "+966 numbers (Saudi Arabia)", "Contact support"),
    ],
)
async def test_refused_before_the_carrier_when_no_number_can_text_it(
    client, async_session, org_and_key, sms_mock, to, label, next_step
) -> None:
    org_id, _, key = org_and_key
    await _number(async_session, org_id, "+14155550111", "US")

    resp = await _send(client, key, to)

    assert resp.status_code == 422
    detail = resp.json()["detail"][0]
    assert detail["loc"] == ["body", "from"]
    assert f"No number in this workspace can text {label}." in detail["msg"]
    assert next_step in detail["msg"]
    sms_mock.send_sms.assert_not_awaited()
    assert (await async_session.execute(select(Sms))).scalars().all() == []


async def test_carrier_without_reach_rules_is_not_refused(
    client, async_session, org_and_key, sms_mock, monkeypatch
) -> None:
    """No published per-country table for this carrier: sends as before."""
    monkeypatch.setattr("hailhq.api.routes.sms.sms_route", lambda provider: sms_mock)
    org_id, _, key = org_and_key
    await _number(async_session, org_id, "+14155550111", "US", provider="telnyx")

    resp = await _send(client, key, AUSTRIA)

    assert resp.status_code == 201, resp.text
    sms_mock.send_sms.assert_awaited_once()


async def test_named_from_that_cannot_text_the_country_names_one_that_can(
    client, async_session, org_and_key, sms_mock
) -> None:
    org_id, _, key = org_and_key
    await _number(async_session, org_id, "+14155550111", "US")
    await _number(async_session, org_id, "+43664000111", "AT")

    resp = await _send(client, key, AUSTRIA, **{"from": "+14155550111"})

    assert resp.status_code == 422
    msg = resp.json()["detail"][0]["msg"]
    assert msg.startswith("+14155550111 cannot text +43 numbers (Austria).")
    assert "Send from +43664000111, or leave from out." in msg
    sms_mock.send_sms.assert_not_awaited()


async def test_named_from_that_cannot_text_a_sender_id_country_names_the_sender_id(
    client, async_session, org_and_key, sms_mock
) -> None:
    """No number can text the UK, but without ``from`` the UK gets the
    workspace's own sender ID: the refusal says so instead of asking for a
    local number. With no sender ID of its own, it asks for a number: Hail's
    sender name is never offered."""
    org_id, _, key = org_and_key
    await _number(async_session, org_id, "+14155550111", "US")

    resp = await _send(client, key, "+447400123456", **{"from": "+14155550111"})
    assert resp.status_code == 422
    msg = resp.json()["detail"][0]["msg"]
    assert msg.startswith("+14155550111 cannot text +44 numbers (United Kingdom).")
    assert "sender ID" not in msg

    patched = await client.patch(
        "/sms/sender-id",
        json={"custom_sender_id": "NORTHGATE"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert patched.status_code == 200, patched.text
    resp = await _send(client, key, "+447400123456", **{"from": "+14155550111"})
    assert resp.status_code == 422
    msg = resp.json()["detail"][0]["msg"]
    assert msg.endswith("Leave from out to send from your sender ID.")
    sms_mock.send_sms.assert_not_awaited()


async def test_unroutable_carrier_code_gets_a_failure_reason(
    client, async_session, org_and_key, sms_mock
) -> None:
    """A carrier refusal that slips past the table still names the reason, on
    the text record and on the sms.failed webhook."""
    org_id, _, key = org_and_key
    await _number(async_session, org_id, "+14155550111", "US")
    async_session.add(
        WebhookSubscription(
            organization_id=org_id,
            target_url="https://example.com/hook",
            secret_encrypted="hash",
            event_types=["sms.failed"],
        )
    )
    await async_session.commit()
    sms_mock.send_sms.side_effect = None
    sms_mock.send_sms.return_value = ProviderSmsResult(
        provider_message_sid=None,
        status="failed",
        segment_count=0,
        error_code="21612",
    )

    resp = await _send(client, key, BELGIUM)

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "failed"
    assert body["failure_reason"] == "sender_cannot_reach_destination"
    assert body["failure_message"].startswith("This number cannot text phones")
    got = await client.get(
        f"/sms/{body['id']}", headers={"Authorization": f"Bearer {key}"}
    )
    assert got.json()["failure_reason"] == "sender_cannot_reach_destination"
    hook = (
        await async_session.execute(
            select(WebhookDelivery).where(WebhookDelivery.event_type == "sms.failed")
        )
    ).scalar_one()
    assert hook.payload["data"]["failure_reason"] == "sender_cannot_reach_destination"


async def test_other_carrier_codes_get_no_failure_reason(
    client, async_session, org_and_key, sms_mock
) -> None:
    org_id, _, key = org_and_key
    await _number(async_session, org_id, "+14155550111", "US")
    sms_mock.send_sms.side_effect = None
    sms_mock.send_sms.return_value = ProviderSmsResult(
        provider_message_sid="SM_x",
        status="failed",
        segment_count=1,
        error_code="30006",
    )

    resp = await _send(client, key, BELGIUM)

    assert resp.json()["failure_reason"] is None
    assert resp.json()["failure_message"] is None


async def test_sql_filter_matches_the_rule_for_every_country(async_session) -> None:
    """``can_text_clause`` (the picker's SQL) and ``number_can_text`` (the
    named-``from`` check) agree for every destination with an example number,
    from numbers of several countries and carriers."""
    import uuid

    import phonenumbers
    from hailhq.core.sms_reach import can_text_clause, number_can_text

    org_id = uuid.uuid4()
    senders = [("twilio", c) for c in ("US", "CA", "GB", "AT", "LU", "SA", "IE")]
    senders.append(("telnyx", "US"))
    for i, (provider, country) in enumerate(senders):
        async_session.add(
            PhoneNumber(
                organization_id=org_id,
                e164=f"+1415555{i:04d}",
                country_code=country,
                number_type="local",
                provider=provider,
                provider_resource_id=f"PN_parity_{i}",
                provisioning_state="active",
            )
        )
    await async_session.commit()
    rows = (
        (
            await async_session.execute(
                select(PhoneNumber).where(PhoneNumber.organization_id == org_id)
            )
        )
        .scalars()
        .all()
    )

    checked = 0
    for region in sorted(phonenumbers.SUPPORTED_REGIONS):
        example = phonenumbers.example_number_for_type(
            region, phonenumbers.PhoneNumberType.MOBILE
        )
        if example is None:
            continue
        to = phonenumbers.format_number(example, phonenumbers.PhoneNumberFormat.E164)
        picked = set(
            (
                await async_session.execute(
                    select(PhoneNumber.id).where(
                        PhoneNumber.organization_id == org_id, can_text_clause(to)
                    )
                )
            ).scalars()
        )
        expected = {
            n.id for n in rows if number_can_text(n.provider, n.country_code, to)
        }
        assert picked == expected, region
        checked += 1
    assert checked > 200


async def test_us_refusal_keeps_the_trial_hint(
    client, async_session, org_and_key, sms_mock
) -> None:
    """No workspace number can text the US, but the trial can still send:
    the refusal names the reach problem and keeps the trial-text hint."""
    from hailhq.core.sms_trial import TRIAL_HINT

    from .conftest import seed_sms_trial

    await seed_sms_trial(async_session)
    org_id, _, key = org_and_key
    await _number(async_session, org_id, "+43664000111", "AT")

    resp = await _send(client, key, "+14155550142")

    assert resp.status_code == 422
    msg = resp.json()["detail"][0]["msg"]
    assert msg.startswith("No number in this workspace can text +1 numbers")
    assert msg.endswith(" " + TRIAL_HINT)
    sms_mock.send_sms.assert_not_awaited()
