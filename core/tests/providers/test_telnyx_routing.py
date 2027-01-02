import asyncio
import base64
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hailhq.core.carrier_offer import Approval
from hailhq.core.carrier_routing import carrier, sms_route
from hailhq.core.config import settings
from hailhq.core.number_offers import CarrierOffer, rank_offers
from hailhq.core.providers.sms.status_map import map_telnyx_message_status
from hailhq.core.providers.sms.telnyx import TelnyxSmsProvider
from hailhq.core.providers.telnyx import (
    TelnyxClient,
    close_http_client,
    get_http_client,
    verify_webhook,
)
from hailhq.core.providers.voice import twilio as twilio_module
from hailhq.core.providers.voice.telnyx import telnyx_offers, telnyx_stock
from hailhq.core.providers.voice.twilio import twilio_offers, twilio_stock
from twilio.base.exceptions import (
    TwilioException,
    TwilioRestException,
    TwilioServiceException,
)


def test_signature_rejects_tampering_and_replay():
    private = Ed25519PrivateKey.generate()
    public = base64.b64encode(private.public_key().public_bytes_raw()).decode()
    raw, timestamp = b'{"data":{"id":"1"}}', "1000"
    sig = base64.b64encode(private.sign(timestamp.encode() + b"|" + raw)).decode()
    assert verify_webhook(raw, sig, timestamp, public, now=1000)
    assert not verify_webhook(raw + b" ", sig, timestamp, public, now=1000)
    assert not verify_webhook(raw, sig, timestamp, public, now=1301)
    assert not verify_webhook(raw, sig, timestamp, public, now=699)
    assert not verify_webhook(raw, "bad", timestamp, public, now=1000)
    assert not verify_webhook(raw, sig, "bad", public, now=1000)


def test_voice_route_never_uses_twilio_trunk_for_telnyx(monkeypatch):
    monkeypatch.setattr(settings, "livekit_twilio_sip_outbound_trunk_id", "ST_twilio")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")
    monkeypatch.setattr(settings, "telnyx_sip_username", "hail-sip")
    assert carrier("telnyx").voice_route() == (
        "ST_telnyx",
        {"X-Telnyx-Username": "hail-sip"},
    )
    assert carrier("twilio").voice_route() == ("ST_twilio", {})
    monkeypatch.setattr(settings, "telnyx_sip_username", "")
    with pytest.raises(ValueError):
        carrier("telnyx").voice_route()
    with pytest.raises(ValueError):
        carrier("unknown").voice_route()


def offer(provider="telnyx", monthly=100, setup=0, readiness="ready"):
    return CarrierOffer(
        provider=provider,
        e164="+351211234567",
        country_code="PT",
        number_type="local",
        capabilities=["voice"],
        monthly_cents=monthly,
        setup_cents=setup,
        readiness=readiness,
    )


def test_ranking_and_override_never_prefer_blocked_cheapest():
    blocked = offer(monthly=10, readiness="verification_required")
    cheap = offer(monthly=100)
    expensive = offer(provider="twilio", monthly=150)
    setup = offer(monthly=100, setup=50)
    assert rank_offers([blocked, expensive, setup, cheap]) == [
        cheap,
        setup,
        expensive,
        blocked,
    ]
    assert rank_offers([blocked, expensive, cheap], "twilio") == [expensive]


async def test_sms_uses_messaging_api_and_no_mutation_retry():
    seen = []

    def respond(request):
        seen.append(request)
        assert request.headers["Authorization"] == "Bearer secret"
        body = json.loads(request.content)
        assert body == {
            "from": "+351211234567",
            "to": "+447700900456",
            "text": "hello",
            "type": "SMS",
            "webhook_url": "https://api.hail.so/sms/telnyx",
        }
        return httpx.Response(
            200,
            json={
                "data": {"id": "message-id", "to": [{"status": "queued"}], "parts": 2}
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        provider = TelnyxSmsProvider(TelnyxClient("secret", http))
        result = await provider.send_sms(
            "+351211234567", "+447700900456", "hello", "https://api.hail.so/sms/telnyx"
        )
    assert result.segment_count == 2
    assert result.provider_message_sid == "message-id"
    assert seen[0].url.path == "/v2/messages"
    assert len(seen) == 1


async def test_sender_id_send_names_the_messaging_profile():
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"data": {"id": "message-id", "to": [{"status": "queued"}]}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        provider = TelnyxSmsProvider(TelnyxClient("secret", http))
        assert provider.sender_id_needs_messaging_service is True
        await provider.send_sms(
            "ACME", "+447700900456", "hello", messaging_service_sid="profile-id"
        )
    assert seen[0]["from"] == "ACME"
    assert seen[0]["messaging_profile_id"] == "profile-id"


@pytest.mark.parametrize(
    "group_owner,group_status,expected",
    [
        ("own", "approved", "ready"),
        ("other", "approved", "verification_required"),
        ("own", "pending-approval", "verification_required"),
    ],
)
@pytest.mark.parametrize(
    "field_type,friction",
    [("textual", "information"), ("document", "documents"), ("new_type", "unknown")],
)
async def test_live_portugal_rules_and_org_group(
    monkeypatch, group_owner, group_status, expected, field_type, friction
):
    org = uuid4()
    monkeypatch.setattr(settings, "telnyx_api_key", "secret")
    monkeypatch.setattr(settings, "telnyx_connection_id", "connection")
    monkeypatch.setattr(settings, "telnyx_sip_username", "sip-user")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")

    group_id = str(uuid4())

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            data = [
                {
                    "phone_number": "+351211234567",
                    "features": [{"name": "voice"}, {"name": "emergency"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "2.30",
                        "upfront_cost": "1.00",
                    },
                }
            ]
        elif request.url.path.endswith("requirement_groups"):
            data = [
                {
                    "id": group_id,
                    "country_code": "PT",
                    "phone_number_type": "local",
                    "action": "ordering",
                    "status": group_status,
                    "customer_reference": (
                        f"hail-{org}" if group_owner == "own" else "hail-someone-else"
                    ),
                    "regulatory_requirements": [{"requirement_id": "address"}],
                }
            ]
        else:
            assert request.url.params["filter[country_code]"] == "PT"
            assert request.url.params["filter[phone_number_type]"] == "local"
            data = [
                {
                    "country_code": "PT",
                    "phone_number_type": "local",
                    "action": "ordering",
                    "regulatory_requirements": [
                        {
                            "id": "address",
                            "name": "Local business address",
                            "field_type": field_type,
                        }
                    ],
                }
            ]
        return httpx.Response(200, json={"data": data})

    # Hail's approved rows: the business one names this group, the person
    # one a group Telnyx does not list. Each is matched by its own id.
    business = Approval(
        row_id=uuid4(), subject_type="business", verification_id=group_id
    )
    person = Approval(
        row_id=uuid4(), subject_type="person", verification_id=str(uuid4())
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await telnyx_offers(
            org,
            "PT",
            "local",
            ["voice"],
            http,
            approvals=[person, business],
        )
    assert len(result) == 1
    assert result[0].regulatory_friction == (
        "none" if expected == "ready" else friction
    )
    assert result[0].readiness == expected
    assert result[0].subject_types == ["business", "person"]
    assert result[0].approvals == ([business] if expected == "ready" else [])
    assert result[0].monthly_cents == 230
    assert result[0].setup_cents == 100


@pytest.mark.parametrize(
    "requirements,friction",
    [
        ({"end_user": [], "supporting_document": []}, "none"),
        (
            {"end_user": [{"name": "Business"}], "supporting_document": []},
            "information",
        ),
        (
            {"end_user": [], "supporting_document": [{"name": "Proof of address"}]},
            "documents",
        ),
    ],
)
async def test_twilio_live_rules_classify_verification_effort(
    monkeypatch, requirements, friction
):

    api = MagicMock()
    api.available_phone_numbers.return_value.local.list.return_value = [
        SimpleNamespace(
            phone_number="+12125550100",
            capabilities={"voice": True, "SMS": True},
            address_requirements="none",
            # Twilio sends some places in capitals, with the country as region.
            locality="NEW YORK",
            region="US",
        )
    ]
    api.pricing.v1.phone_numbers.countries.return_value.fetch.return_value = (
        SimpleNamespace(
            price_unit="USD",
            phone_number_prices=[{"number_type": "local", "current_price": "1.15"}],
        )
    )
    api.numbers.v2.regulatory_compliance.regulations.list.return_value = [
        SimpleNamespace(
            sid="RN_us", end_user_type="business", requirements=requirements
        )
    ]
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.TwilioClient", lambda *a, **kw: api
    )
    offers = await twilio_offers(uuid4(), "US", "local", ["voice"], e164="+12125550100")
    assert offers[0].regulatory_friction == friction
    assert offers[0].readiness == (
        "ready" if friction == "none" else "verification_required"
    )
    assert offers[0].monthly_cents == 115
    assert (offers[0].locality, offers[0].region) == ("New York", None)
    if friction == "none":
        api.numbers.v2.regulatory_compliance.bundles.list.assert_not_called()
    assert (
        api.available_phone_numbers.return_value.local.list.call_args.kwargs["contains"]
        == "+12125550100"
    )


def _twilio_gb_mobile(monkeypatch, bundles):
    api = MagicMock()
    api.available_phone_numbers.return_value.mobile.list.return_value = [
        SimpleNamespace(
            phone_number="+447700900001",
            capabilities={"voice": True, "SMS": True},
            address_requirements="none",
            locality=None,
            region=None,
        )
    ]
    api.pricing.v1.phone_numbers.countries.return_value.fetch.return_value = (
        SimpleNamespace(
            price_unit="USD",
            phone_number_prices=[{"number_type": "mobile", "current_price": "2.50"}],
        )
    )
    compliance = api.numbers.v2.regulatory_compliance
    compliance.regulations.list.return_value = [
        SimpleNamespace(
            sid="RN_person",
            end_user_type="individual",
            requirements={"end_user": [{"name": "Individual"}]},
        ),
        SimpleNamespace(
            sid="RN_business",
            end_user_type="business",
            requirements={"end_user": [{"name": "Business"}]},
        ),
    ]
    compliance.bundles.list.return_value = bundles
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.TwilioClient", lambda *a, **kw: api
    )
    return api


async def test_twilio_person_bundle_makes_the_offer_ready(monkeypatch):
    """GB mobile: a person's approved bundle is used. Regulations are listed
    for every end-user type, not only business."""
    org = uuid4()
    api = _twilio_gb_mobile(
        monkeypatch,
        [
            SimpleNamespace(
                sid="BU_person", friendly_name=f"hail-{org}", regulation_sid="RN_person"
            )
        ],
    )
    person = Approval(
        row_id=uuid4(), subject_type="person", verification_id="BU_person"
    )
    (offer,) = await twilio_offers(org, "GB", "mobile", ["voice"], approvals=[person])
    assert offer.readiness == "ready"
    assert offer.subject_types == ["business", "person"]
    assert offer.approvals == [person]
    kwargs = api.numbers.v2.regulatory_compliance.regulations.list.call_args.kwargs
    assert "end_user_type" not in kwargs


async def test_twilio_approval_must_match_its_bundle_and_kind(monkeypatch):
    """Each Hail approval is checked by its own bundle sid, and the bundle
    must be for that subject type. A bundle Hail has no row for is unused."""
    org = uuid4()
    _twilio_gb_mobile(
        monkeypatch,
        [
            # Approved at Twilio, no Hail row.
            SimpleNamespace(
                sid="BU_orphan",
                friendly_name=f"hail-{org}",
                regulation_sid="RN_business",
            ),
            # Hail calls it a person's, but it was made for a business.
            SimpleNamespace(
                sid="BU_mixed",
                friendly_name=f"hail-{org}",
                regulation_sid="RN_business",
            ),
        ],
    )
    (offer,) = await twilio_offers(
        org,
        "GB",
        "mobile",
        ["voice"],
        approvals=[
            Approval(row_id=uuid4(), subject_type="person", verification_id="BU_mixed")
        ],
    )
    assert offer.readiness == "verification_required"
    assert offer.approvals == []
    (offer,) = await twilio_offers(org, "GB", "mobile", ["voice"])
    assert offer.readiness == "verification_required"


def test_equal_ready_prices_use_twilio_but_cheaper_telnyx_wins():
    twilio = offer(provider="twilio", monthly=100)
    telnyx = offer(monthly=100)
    assert rank_offers([telnyx, twilio])[0] == twilio
    telnyx.monthly_cents = 90
    assert rank_offers([twilio, telnyx])[0] == telnyx


def test_info_only_verification_precedes_cheaper_document_uploads():
    info = offer(provider="twilio", monthly=200, readiness="verification_required")
    info.regulatory_friction = "information"
    docs = offer(monthly=50, readiness="verification_required")
    docs.regulatory_friction = "documents"
    unknown = offer(monthly=10, readiness="verification_required")
    assert rank_offers([unknown, docs, info]) == [info, docs, unknown]
    docs.readiness = (
        "ready"  # This organization's approved group removes remaining work.
    )
    assert rank_offers([info, docs])[0] == docs


def telnyx_json_client(respond):
    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


async def test_owned_telnyx_number_ids_are_numeric_not_uuids():
    numeric = "1293384261075731499"
    seen = []

    def respond(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"data": {}})

    async with telnyx_json_client(respond) as http:
        client = TelnyxClient("secret", http)
        await client.release_number(numeric)
        await TelnyxSmsProvider(client).attach_number("profile-id", numeric)
    assert seen == [
        ("DELETE", f"/v2/phone_numbers/{numeric}"),
        ("PATCH", f"/v2/phone_numbers/{numeric}/messaging"),
    ]
    with pytest.raises(ValueError):
        await TelnyxClient("secret").release_number("  ")


async def test_new_messaging_profile_sends_required_destinations():
    bodies = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"data": []})
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"id": "profile-id"}})

    async with telnyx_json_client(respond) as http:
        provider = TelnyxSmsProvider(TelnyxClient("secret", http))
        assert await provider.ensure_messaging_service(uuid4(), None) == "profile-id"
    assert bodies[0]["whitelisted_destinations"] == ["*"]


@pytest.mark.parametrize(
    "status,body,expected_code",
    [
        (400, {"errors": [{"code": "40008", "title": "Invalid"}]}, "40008"),
        (422, {}, None),
    ],
)
async def test_message_rejection_is_a_failed_result_but_auth_and_5xx_raise(
    status, body, expected_code
):
    def respond(request):
        return httpx.Response(status, json=body)

    async with telnyx_json_client(respond) as http:
        provider = TelnyxSmsProvider(TelnyxClient("secret", http))
        if expected_code is None:
            with pytest.raises(httpx.HTTPStatusError):
                await provider.send_sms("+351211234567", "+447700900456", "hi")
            return
        result = await provider.send_sms("+351211234567", "+447700900456", "hi")
    assert (result.status, result.error_code) == ("failed", expected_code)
    assert result.provider_message_sid is None
    for transport_status in (401, 429, 500):
        async with telnyx_json_client(
            lambda request, status=transport_status: httpx.Response(
                status, json={"errors": [{"code": "10009"}]}
            )
        ) as http:
            provider = TelnyxSmsProvider(TelnyxClient("secret", http))
            with pytest.raises(httpx.HTTPStatusError):
                await provider.send_sms("+351211234567", "+447700900456", "hi")


def test_signature_check_rejects_an_absurd_timestamp_instead_of_raising():
    assert not verify_webhook(b"{}", "AAAA", "1" + "0" * 400, "AAAA")


async def test_zero_price_number_is_skipped_not_a_carrier_failure(
    monkeypatch,
):
    monkeypatch.setattr(settings, "telnyx_api_key", "secret")
    monkeypatch.setattr(settings, "telnyx_connection_id", "connection")
    monkeypatch.setattr(settings, "telnyx_sip_username", "sip-user")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")
    monkeypatch.setattr(settings, "telnyx_public_key", "")

    def number(e164, monthly):
        return {
            "phone_number": e164,
            "features": [{"name": n} for n in ("voice", "sms", "emergency")],
            "cost_information": {
                "currency": "USD",
                "monthly_cost": monthly,
                "upfront_cost": "0",
            },
        }

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            data = [number("+351211234560", "0.004"), number("+351211234567", "2.30")]
            data = data[: int(request.url.params["filter[limit]"])]
        elif request.url.path.endswith("requirement_groups"):
            data = []
        else:
            data = [
                {
                    "country_code": "PT",
                    "phone_number_type": "local",
                    "action": "ordering",
                    "regulatory_requirements": [],
                }
            ]
        return httpx.Response(200, json={"data": data})

    async with telnyx_json_client(respond) as http:
        result = await telnyx_offers(uuid4(), "PT", "local", ["voice"], http)
    # The free number is skipped, not an error for the whole carrier. The offer
    # stores only what was requested, not every feature the number has.
    assert [(o.e164, o.capabilities) for o in result] == [("+351211234567", ["voice"])]


async def test_number_without_ordering_rules_is_ready(monkeypatch):
    """Telnyx answers ``[]`` from /regulatory_requirements for a number that
    needs no paperwork (US local). That is a ready offer, not unknown coverage."""
    monkeypatch.setattr(settings, "telnyx_api_key", "secret")
    monkeypatch.setattr(settings, "telnyx_connection_id", "connection")
    monkeypatch.setattr(settings, "telnyx_sip_username", "sip-user")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")
    monkeypatch.setattr(settings, "telnyx_public_key", "")

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            data = [
                {
                    "phone_number": "+15808002066",
                    "features": [{"name": n} for n in ("voice", "sms", "emergency")],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "1.00000",
                        "upfront_cost": "1.00000",
                    },
                }
            ]
        elif request.url.path.endswith("requirement_groups"):
            data = []
        else:
            data = []
        return httpx.Response(200, json={"data": data})

    async with telnyx_json_client(respond) as http:
        result = await telnyx_offers(uuid4(), "US", "local", ["voice"], http)
    assert [
        (o.e164, o.readiness, o.regulatory_friction, o.requirements) for o in result
    ] == [("+15808002066", "ready", "none", [])]


async def test_sms_only_request_does_not_store_voice_capability(monkeypatch):
    monkeypatch.setattr(settings, "telnyx_api_key", "secret")
    monkeypatch.setattr(settings, "telnyx_public_key", "public")
    monkeypatch.setattr(settings, "telnyx_connection_id", "")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "")
    monkeypatch.setattr(settings, "telnyx_sip_username", "")

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            data = [
                {
                    "phone_number": "+351211234567",
                    "features": [{"name": n} for n in ("voice", "sms")],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "2.30",
                        "upfront_cost": "0",
                    },
                }
            ]
        elif request.url.path.endswith("requirement_groups"):
            data = []
        else:
            data = [
                {
                    "country_code": "PT",
                    "phone_number_type": "local",
                    "action": "ordering",
                    "regulatory_requirements": [],
                }
            ]
        return httpx.Response(200, json={"data": data})

    async with telnyx_json_client(respond) as http:
        result = await telnyx_offers(uuid4(), "PT", "local", ["sms"], http)
    assert [o.capabilities for o in result] == [["sms"]]


async def test_twilio_number_type_not_sold_in_country_is_empty_inventory(monkeypatch):
    api = MagicMock()
    # The SDK's list() raises a bare TwilioException carrying the page response
    # (this is what Twilio returns for PT/Local, which it does not sell).
    api.available_phone_numbers.return_value.mobile.list.side_effect = TwilioException(
        "Unable to fetch page", SimpleNamespace(status_code=404)
    )
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.TwilioClient", lambda *a, **kw: api
    )
    assert await twilio_offers(uuid4(), "US", "mobile", ["voice"]) == []
    api.available_phone_numbers.return_value.mobile.list.side_effect = (
        TwilioRestException(404, "/AvailablePhoneNumbers/US/Mobile.json", "Not found")
    )
    assert await twilio_offers(uuid4(), "US", "mobile", ["voice"]) == []
    api.available_phone_numbers.return_value.mobile.list.side_effect = TwilioException(
        "Unable to fetch page", SimpleNamespace(status_code=401)
    )
    with pytest.raises(TwilioException):
        await twilio_offers(uuid4(), "US", "mobile", ["voice"])
    api.available_phone_numbers.return_value.mobile.list.side_effect = (
        TwilioRestException(401, "/AvailablePhoneNumbers/US/Mobile.json", "Auth")
    )
    with pytest.raises(TwilioRestException):
        await twilio_offers(uuid4(), "US", "mobile", ["voice"])


async def test_only_first_usable_result_becomes_the_offer(monkeypatch):
    monkeypatch.setattr(settings, "telnyx_api_key", "secret")
    monkeypatch.setattr(settings, "telnyx_public_key", "public")
    monkeypatch.setattr(settings, "telnyx_connection_id", "")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "")
    monkeypatch.setattr(settings, "telnyx_sip_username", "")
    limits = []

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            limits.append(request.url.params["filter[limit]"])
            data = [
                {
                    "phone_number": e164,
                    "features": [{"name": "sms"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "2.30",
                        "upfront_cost": "0",
                    },
                }
                for e164 in ("+351211234560", "+351211234561", "+351211234562")
            ]
            data = data[: int(request.url.params["filter[limit]"])]
        elif request.url.path.endswith("requirement_groups"):
            data = []
        else:
            data = [
                {
                    "country_code": "PT",
                    "phone_number_type": "local",
                    "action": "ordering",
                    "regulatory_requirements": [],
                }
            ]
        return httpx.Response(200, json={"data": data})

    async with telnyx_json_client(respond) as http:
        result = await telnyx_offers(uuid4(), "PT", "local", ["sms"], http)
    assert limits == ["3"]
    assert [o.e164 for o in result] == ["+351211234560"]


def test_unknown_carrier_is_rejected_everywhere():
    with pytest.raises(ValueError, match="Unsupported number carrier"):
        carrier("unknown")
    with pytest.raises(ValueError, match="Unsupported SMS carrier"):
        sms_route("unknown")


def test_carrier_registry_status_paths_and_order_mode():
    assert carrier("twilio").sms_status_path == "sms/status"
    assert carrier("telnyx").sms_status_path == "sms/telnyx"
    assert not carrier("twilio").async_orders
    assert carrier("telnyx").async_orders


@pytest.mark.parametrize(
    "raw, mapped",
    [
        ("delivered", "delivered"),
        ("delivery_failed", "undelivered"),
        ("expired", "undelivered"),
        ("sending_failed", "failed"),
        ("queued", None),
        (None, None),
    ],
)
def test_telnyx_message_status_map(raw, mapped):
    assert map_telnyx_message_status(raw) == mapped


async def test_shared_http_client_is_reused_and_closed():
    first = get_http_client()
    assert get_http_client() is first
    await close_http_client()
    assert first.is_closed
    second = get_http_client()
    assert second is not first
    await close_http_client()


@pytest.mark.parametrize(
    "selected,monthly", [(["voice"], 100), (["sms"], 110), (["voice", "sms"], 110)]
)
async def test_telnyx_quote_prices_selected_sms_separately(
    monkeypatch, selected, monthly
):
    for key in (
        "telnyx_api_key",
        "telnyx_public_key",
        "telnyx_connection_id",
        "livekit_telnyx_sip_outbound_trunk_id",
        "telnyx_sip_username",
    ):
        monkeypatch.setattr(settings, key, "test-only")

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            data = [
                {
                    "phone_number": "+13405550100",
                    "features": [{"name": "voice"}, {"name": "sms"}, {"name": "mms"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "1.00",
                        "upfront_cost": "3.00",
                    },
                }
            ]
        else:
            data = []
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await telnyx_offers(uuid4(), "VI", "local", selected, http)
    assert result[0].monthly_cents == monthly
    assert result[0].setup_cents == 300
    assert result[0].capabilities == sorted(selected)
    assert result[0].base_monthly_cents == 100
    assert result[0].capability_monthly_cents == monthly - 100
    assert result[0].monthly_price_version == 2


def _gb_national_transport(org, group_ids, rules):
    """Telnyx answers for one GB national number: its ``rules``, and the org's
    approved groups ``group_ids``, which answer the "address" rule. Like
    Telnyx, it refuses a rules lookup by number and group together."""

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            data = [
                {
                    "phone_number": "+443301234567",
                    "features": [{"name": "voice"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "1.00",
                        "upfront_cost": "1.00",
                    },
                }
            ]
        elif request.url.path.endswith("requirement_groups"):
            data = [
                {
                    "id": gid,
                    "country_code": "GB",
                    "phone_number_type": "national",
                    "action": "ordering",
                    "status": "approved",
                    "customer_reference": f"hail-{org}",
                    "regulatory_requirements": [{"requirement_id": "address"}],
                }
                for gid in group_ids
            ]
        elif "filter[requirement_group_id]" in request.url.params:
            return httpx.Response(400, json={"errors": [{"code": "10015"}]})
        else:
            data = [
                {
                    "country_code": "GB",
                    "phone_number_type": "national",
                    "action": "ordering",
                    "regulatory_requirements": rules,
                }
            ]
        return httpx.Response(200, json={"data": data})

    return httpx.MockTransport(respond)


def _telnyx_settings(monkeypatch):
    monkeypatch.setattr(settings, "telnyx_api_key", "secret")
    monkeypatch.setattr(settings, "telnyx_connection_id", "connection")
    monkeypatch.setattr(settings, "telnyx_sip_username", "sip-user")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")


async def test_gb_national_offer_is_for_companies_only(monkeypatch):
    # Telnyx declines private individuals for UK numbers, even when its
    # rules list nothing a person cannot give.
    _telnyx_settings(monkeypatch)
    org = uuid4()
    rules = [{"id": "address", "name": "Proof of address", "field_type": "document"}]
    async with httpx.AsyncClient(
        transport=_gb_national_transport(org, [], rules)
    ) as http:
        (result,) = await telnyx_offers(org, "GB", "national", ["voice"], http)
    assert result.subject_types == ["business"]
    assert result.readiness == "verification_required"


async def test_gb_national_person_approval_does_not_make_offer_ready(monkeypatch):
    # An approved person group (from before this rule) must not let a
    # purchase go out without a company verification.
    _telnyx_settings(monkeypatch)
    org = uuid4()
    person_group = str(uuid4())
    person = Approval(
        row_id=uuid4(), subject_type="person", verification_id=person_group
    )
    rules = [{"id": "address", "name": "Proof of address", "field_type": "document"}]
    async with httpx.AsyncClient(
        transport=_gb_national_transport(org, [person_group], rules)
    ) as http:
        (result,) = await telnyx_offers(
            org, "GB", "national", ["voice"], http, approvals=[person]
        )
    assert result.subject_types == ["business"]
    assert result.readiness == "verification_required"
    assert result.approvals == []


async def test_gb_national_business_approval_makes_offer_ready(monkeypatch):
    # The group answers the number's only rule. The offer is still for
    # companies only.
    _telnyx_settings(monkeypatch)
    org = uuid4()
    group = str(uuid4())
    business = Approval(row_id=uuid4(), subject_type="business", verification_id=group)
    rules = [{"id": "address", "name": "Proof of address", "field_type": "document"}]
    async with httpx.AsyncClient(
        transport=_gb_national_transport(org, [group], rules)
    ) as http:
        (result,) = await telnyx_offers(
            org, "GB", "national", ["voice"], http, approvals=[business]
        )
    assert result.subject_types == ["business"]
    assert result.readiness == "ready"
    assert result.requirements == []
    assert result.approvals == [business]


async def test_approved_group_must_answer_every_rule_of_the_number(monkeypatch):
    _telnyx_settings(monkeypatch)
    org = uuid4()
    group = str(uuid4())
    business = Approval(row_id=uuid4(), subject_type="business", verification_id=group)
    rules = [
        {"id": "address", "name": "Proof of address", "field_type": "document"},
        {"id": "local-id", "name": "Local id", "field_type": "textual"},
    ]
    async with httpx.AsyncClient(
        transport=_gb_national_transport(org, [group], rules)
    ) as http:
        (result,) = await telnyx_offers(
            org, "GB", "national", ["voice"], http, approvals=[business]
        )
    assert result.readiness == "verification_required"
    assert result.approvals == []


async def test_gb_national_without_rules_is_not_offered(monkeypatch):
    # No rules would sell a company-only number to anyone: the result is
    # skipped.
    _telnyx_settings(monkeypatch)
    org = uuid4()
    async with httpx.AsyncClient(transport=_gb_national_transport(org, [], [])) as http:
        assert await telnyx_offers(org, "GB", "national", ["voice"], http) == []


async def test_telnyx_offers_ask_for_more_and_ask_the_rules_once(monkeypatch):
    """A digit search asks for a bigger page (some numbers are dropped) and
    asks for the rules once, by country and type."""
    monkeypatch.setattr(settings, "telnyx_api_key", "secret")
    monkeypatch.setattr(settings, "telnyx_connection_id", "connection")
    monkeypatch.setattr(settings, "telnyx_sip_username", "sip-user")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")
    limits, rule_lookups = [], []

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            limits.append(request.url.params["filter[limit]"])
            data = [
                {
                    "phone_number": f"+3512112{i}2026",
                    "features": [{"name": "voice"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "2.30",
                        "upfront_cost": "1.00",
                    },
                }
                for i in range(5)
            ]
        else:
            rule_lookups.append(dict(request.url.params))
            data = []
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await telnyx_offers(
            uuid4(), "PT", "local", ["voice"], http, ends_with="2026", count=2
        )
    assert limits == ["30"]
    assert [o.e164 for o in result] == ["+351211202026", "+351211212026"]
    assert rule_lookups == [
        {
            "filter[country_code]": "PT",
            "filter[phone_number_type]": "local",
            "filter[action]": "ordering",
        }
    ]


async def test_twilio_digit_search_patterns(monkeypatch):
    api = MagicMock()
    listing = api.available_phone_numbers.return_value.local.list
    listing.return_value = []
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.TwilioClient", lambda *a, **kw: api
    )
    await twilio_offers(uuid4(), "US", "local", ["voice"], ends_with="2026")
    assert listing.call_args.kwargs["contains"] == "2026$"
    assert listing.call_args.kwargs["limit"] == 30
    assert "area_code" not in listing.call_args.kwargs
    await twilio_offers(uuid4(), "US", "local", ["voice"], contains="777")
    assert listing.call_args.kwargs["contains"] == "%777%"
    # US/CA: the area code has its own filter, so the digits keep the pattern.
    await twilio_offers(
        uuid4(), "US", "local", ["voice"], area_code="415", ends_with="2026"
    )
    assert listing.call_args.kwargs["contains"] == "2026$"
    assert listing.call_args.kwargs["area_code"] == "415"
    # Elsewhere the area code is checked on the results.
    api.available_phone_numbers.return_value.local.list.reset_mock()
    await twilio_offers(
        uuid4(), "GB", "local", ["voice"], area_code="20", contains="777"
    )
    assert listing.call_args.kwargs["contains"] == "%777%"
    assert "area_code" not in listing.call_args.kwargs


async def test_twilio_digit_search_keeps_real_matches_up_to_count(monkeypatch):
    api = MagicMock()

    def number(e164):
        return SimpleNamespace(
            phone_number=e164,
            capabilities={"voice": True, "SMS": True},
            address_requirements="none",
            locality=None,
            region=None,
        )

    api.available_phone_numbers.return_value.local.list.return_value = [
        # "1212" spans the country code: not in the national digits.
        number("+12125550100"),
        number("+14151212001"),
        number("+14151212002"),
        number("+14151212003"),
    ]
    api.pricing.v1.phone_numbers.countries.return_value.fetch.return_value = (
        SimpleNamespace(
            price_unit="USD",
            phone_number_prices=[{"number_type": "local", "current_price": "1.15"}],
        )
    )
    api.numbers.v2.regulatory_compliance.regulations.list.return_value = []
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.TwilioClient", lambda *a, **kw: api
    )
    offers = await twilio_offers(
        uuid4(), "US", "local", ["voice"], contains="1212", count=2
    )
    assert [o.e164 for o in offers] == ["+14151212001", "+14151212002"]


async def test_telnyx_stock_asks_only_the_inventory_search(monkeypatch):
    """Stock is the search alone: no requirement groups, no rules per
    number. The price filter still applies (it is in the search answer)."""
    monkeypatch.setattr(settings, "telnyx_api_key", "secret")
    monkeypatch.setattr(settings, "telnyx_connection_id", "connection")
    monkeypatch.setattr(settings, "telnyx_sip_username", "sip-user")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")
    monkeypatch.setattr(settings, "telnyx_public_key", "public")
    seen = []

    def number(e164, monthly, state):
        return {
            "phone_number": e164,
            "features": [{"name": "voice"}, {"name": "sms"}],
            "cost_information": {
                "currency": "USD",
                "monthly_cost": monthly,
                "upfront_cost": "0",
            },
            "region_information": [{"region_type": "state", "region_name": state}],
        }

    def respond(request):
        seen.append((request.url.path, dict(request.url.params)))
        data = [
            number("+12125550100", "1.00", "NY"),
            number("+12015550100", "0.004", "NJ"),
            number("+12125550101", "1.00", None),
        ]
        return httpx.Response(200, json={"data": data})

    async with telnyx_json_client(respond) as http:
        regions = await telnyx_stock(
            "US", "local", ["voice", "sms"], http, city="New York", count=5
        )
    # The free number is dropped, as offers drops it.
    assert regions == ["NY", None]
    assert [path for path, _ in seen] == ["/v2/available_phone_numbers"]
    params = seen[0][1]
    assert params["filter[locality]"] == "New York"
    assert params["filter[limit]"] == "5"


@pytest.mark.parametrize(
    ("unset", "capabilities"),
    [
        ("telnyx_api_key", ["voice"]),
        ("livekit_telnyx_sip_outbound_trunk_id", ["voice"]),
        ("telnyx_public_key", ["sms"]),
    ],
)
async def test_telnyx_stock_keeps_the_routing_gates(monkeypatch, unset, capabilities):
    monkeypatch.setattr(settings, "telnyx_api_key", "secret")
    monkeypatch.setattr(settings, "telnyx_connection_id", "connection")
    monkeypatch.setattr(settings, "telnyx_sip_username", "sip-user")
    monkeypatch.setattr(settings, "livekit_telnyx_sip_outbound_trunk_id", "ST_telnyx")
    monkeypatch.setattr(settings, "telnyx_public_key", "public")
    monkeypatch.setattr(settings, unset, "")

    def respond(request):
        raise AssertionError("no request when this deployment cannot route it")

    async with telnyx_json_client(respond) as http:
        assert await telnyx_stock("US", "local", capabilities, http) == []


def _twilio_api(monkeypatch, numbers, price_unit="USD", price="1.15"):
    api = MagicMock()
    api.available_phone_numbers.return_value.local.list.return_value = numbers
    api.pricing.v1.phone_numbers.countries.return_value.fetch.return_value = (
        SimpleNamespace(
            price_unit=price_unit,
            phone_number_prices=[{"number_type": "local", "current_price": price}],
        )
    )
    monkeypatch.setattr("hailhq.core.providers.voice.twilio._priced", {})
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(
        "hailhq.core.providers.voice.twilio.TwilioClient", lambda *a, **kw: api
    )
    return api


def _twilio_number(e164, region):
    return SimpleNamespace(
        phone_number=e164,
        capabilities={"voice": True, "SMS": True},
        address_requirements="none",
        locality="New York",
        region=region,
    )


async def test_twilio_stock_asks_no_rules_and_keeps_the_price_check(monkeypatch):
    number = _twilio_number

    # Twilio sometimes puts the country where the state goes: no region.
    api = _twilio_api(
        monkeypatch, [number("+12125550100", "NY"), number("+12125550101", "US")]
    )
    regions = await twilio_stock(
        "US", "local", ["voice", "sms"], city="New York", region="NY", count=5
    )
    assert regions == ["NY", None]
    listing = api.available_phone_numbers.return_value.local.list
    assert listing.call_args.kwargs["in_locality"] == "New York"
    assert listing.call_args.kwargs["in_region"] == "NY"
    assert listing.call_args.kwargs["limit"] == 5
    assert not api.numbers.mock_calls
    # The country's price is asked once, then kept.
    await twilio_stock("US", "local", ["voice"], city="Boston", region="MA")
    assert api.pricing.v1.phone_numbers.countries.return_value.fetch.call_count == 1


async def test_twilio_stock_fails_while_its_price_is_unknown(monkeypatch):
    """A failed price lookup fails the stock search (Twilio is unavailable,
    the answer is not kept). The failure is kept a minute, so parallel
    checks do not each ask Twilio again."""
    api = _twilio_api(monkeypatch, [_twilio_number("+12125550100", "NY")])
    fetch = api.pricing.v1.phone_numbers.countries.return_value.fetch
    fetch.side_effect = TwilioRestException(
        500, "/PhoneNumbers/Countries/US", "Server error"
    )
    with pytest.raises(TwilioRestException):
        await twilio_stock("US", "local", ["voice"])
    listing = api.available_phone_numbers.return_value.local.list
    assert listing.call_count == 1
    with pytest.raises(twilio_module.TwilioPriceUnavailable) as kept:
        await twilio_stock("US", "local", ["voice"])
    assert isinstance(kept.value.__cause__, TwilioRestException)
    # No price request again, and no inventory request it would drop.
    assert fetch.call_count == 1
    assert listing.call_count == 1


async def test_twilio_stock_treats_an_unreadable_price_as_none(monkeypatch):
    api = _twilio_api(
        monkeypatch, [_twilio_number("+12125550100", "NY")], price="not a price"
    )
    assert await twilio_stock("US", "local", ["voice"]) == []
    assert await twilio_stock("US", "local", ["voice"]) == []
    fetch = api.pricing.v1.phone_numbers.countries.return_value.fetch
    assert fetch.call_count == 1


@pytest.mark.parametrize(("unit", "price"), [("EUR", "1.15"), ("USD", "0")])
async def test_twilio_stock_is_empty_where_offers_cannot_be_priced(
    monkeypatch, unit, price
):
    """``offers`` sells nothing without a positive US dollar price: the
    stock search finds nothing there either."""
    _twilio_api(
        monkeypatch,
        [_twilio_number("+12125550100", "NY")],
        price_unit=unit,
        price=price,
    )
    assert await twilio_stock("US", "local", ["voice"]) == []


async def test_twilio_stock_keeps_the_empty_inventory_rule(monkeypatch):
    api = _twilio_api(monkeypatch, [])
    api.available_phone_numbers.return_value.local.list.side_effect = (
        TwilioRestException(404, "/AvailablePhoneNumbers/GB/Local.json", "Not found")
    )
    assert await twilio_stock("GB", "local", ["voice"]) == []
    monkeypatch.setattr(settings, "twilio_auth_token", "")
    assert await twilio_stock("GB", "local", ["voice"]) == []


async def test_twilio_asks_for_numbers_price_and_rules_side_by_side(monkeypatch):
    # Each answer waits until all three were asked: one after another would
    # break the barrier.
    together = threading.Barrier(3, timeout=5)

    def answer(value):
        def reply(*args, **kwargs):
            together.wait()
            return value

        return reply

    api = MagicMock()
    api.available_phone_numbers.return_value.local.list.side_effect = answer(
        [
            SimpleNamespace(
                phone_number="+12125550100",
                capabilities={"voice": True},
                address_requirements="none",
                locality="New York",
                region="NY",
            )
        ]
    )
    api.pricing.v1.phone_numbers.countries.return_value.fetch.side_effect = answer(
        SimpleNamespace(
            price_unit="USD",
            phone_number_prices=[{"number_type": "local", "current_price": "1.15"}],
        )
    )
    api.numbers.v2.regulatory_compliance.regulations.list.side_effect = answer([])
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(twilio_module, "TwilioClient", lambda *a, **kw: api)

    (offer,) = await twilio_offers(uuid4(), "US", "local", ["voice"])

    assert (offer.readiness, offer.monthly_cents) == ("ready", 115)


async def test_twilio_with_no_numbers_needs_no_price_or_rules(monkeypatch):
    api = MagicMock()
    api.available_phone_numbers.return_value.local.list.return_value = []
    down = TwilioException("Unable to fetch record")
    api.pricing.v1.phone_numbers.countries.return_value.fetch.side_effect = down
    api.numbers.v2.regulatory_compliance.regulations.list.side_effect = down
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(twilio_module, "TwilioClient", lambda *a, **kw: api)

    assert await twilio_offers(uuid4(), "US", "local", ["voice"]) == []


async def test_telnyx_rules_wait_out_a_rate_limit(monkeypatch):
    for key in (
        "telnyx_api_key",
        "telnyx_connection_id",
        "livekit_telnyx_sip_outbound_trunk_id",
        "telnyx_sip_username",
    ):
        monkeypatch.setattr(settings, key, "test-only")
    refused = []

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            data = [
                {
                    "phone_number": "+15125550100",
                    "features": [{"name": "voice"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "1.00",
                        "upfront_cost": "0",
                    },
                }
            ]
            return httpx.Response(200, json={"data": data})
        if not refused:
            refused.append(True)
            return httpx.Response(429, headers={"x-ratelimit-reset": "0"}, json={})
        return httpx.Response(200, json={"data": []})

    async with telnyx_json_client(respond) as http:
        (offer,) = await telnyx_offers(uuid4(), "US", "local", ["voice"], http)

    assert offer.readiness == "ready"


def _us_numbers(*last: int) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": [
                {
                    "phone_number": f"+1512555010{i}",
                    "features": [{"name": "voice"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "1.00",
                        "upfront_cost": "0",
                    },
                }
                for i in last
            ]
        },
    )


async def test_telnyx_numbers_rules_and_groups_are_asked_side_by_side(monkeypatch):
    _telnyx_settings(monkeypatch)
    asked = set()
    everyone = asyncio.Event()

    async def respond(request):
        asked.add(request.url.path.rsplit("/", 1)[-1])
        if len(asked) == 3:
            everyone.set()
        await asyncio.wait_for(everyone.wait(), 5)
        if request.url.path.endswith("available_phone_numbers"):
            return _us_numbers(*range(10))
        return httpx.Response(200, json={"data": []})

    person = Approval(row_id=uuid4(), subject_type="person", verification_id="g")
    async with telnyx_json_client(respond) as http:
        offers = await telnyx_offers(
            uuid4(), "US", "local", ["voice"], http, count=10, approvals=[person]
        )

    assert len(offers) == 10
    assert asked == {
        "available_phone_numbers",
        "regulatory_requirements",
        "requirement_groups",
    }


async def test_the_check_before_a_purchase_asks_for_the_numbers_own_rules(monkeypatch):
    _telnyx_settings(monkeypatch)
    about = []

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            return _us_numbers(0)
        about.append(dict(request.url.params))
        return httpx.Response(200, json={"data": []})

    async with telnyx_json_client(respond) as http:
        (offer,) = await telnyx_offers(
            uuid4(), "US", "local", ["voice"], http, e164="+15125550100"
        )

    assert offer.e164 == "+15125550100"
    assert about == [
        {"filter[phone_number]": "+15125550100", "filter[action]": "ordering"}
    ]


@pytest.mark.parametrize("count", [None, 10])
@pytest.mark.parametrize("filed_under", ["US", None])
async def test_a_listed_number_of_another_countrys_range_follows_its_own_rules(
    monkeypatch, count, filed_under
):
    """The country that lists the number has rules, the number has none: the
    list says what the check before a purchase says."""
    _telnyx_settings(monkeypatch)
    e164 = "+18005550100"

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            data = [
                {
                    "phone_number": e164,
                    "features": [{"name": "voice"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "1.00",
                        "upfront_cost": "0",
                    },
                    "region_information": (
                        [{"region_type": "country_code", "region_name": filed_under}]
                        if filed_under
                        else []
                    ),
                }
            ]
        elif "filter[phone_number]" in request.url.params:
            data = []
        else:
            letter = {"id": "letter", "name": "Letter", "field_type": "document"}
            data = [
                {
                    "country_code": "KN",
                    "phone_number_type": "toll_free",
                    "action": "ordering",
                    "regulatory_requirements": [letter],
                }
            ]
        return httpx.Response(200, json={"data": data})

    async with telnyx_json_client(respond) as http:
        look = (uuid4(), "KN", "toll_free", ["voice"], http)
        (listed,) = await telnyx_offers(*look, count=count)
        (checked,) = await telnyx_offers(*look, e164=e164)
    assert listed == checked
    assert listed.readiness == "ready"
    assert listed.subject_types == []


@pytest.mark.parametrize("e164", ["+590590275555", "+590590875555"])
async def test_a_range_two_countries_share_is_not_listed_where_it_cannot_be_bought(
    monkeypatch, e164
):
    """Telnyx lists the number under one country of the shared range and gives
    it the rules of the other: the purchase check refuses it, so the list
    leaves it out."""
    _telnyx_settings(monkeypatch)
    rule = {"phone_number_type": "local", "action": "ordering"}

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            data = [
                {
                    "phone_number": e164,
                    "features": [{"name": "voice"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "1.00",
                        "upfront_cost": "0",
                    },
                    "region_information": [
                        {"region_type": "country_code", "region_name": "BL"}
                    ],
                }
            ]
        else:
            own = "filter[phone_number]" in request.url.params
            data = [
                {
                    **rule,
                    "country_code": "GP" if own else "BL",
                    "regulatory_requirements": [],
                }
            ]
        return httpx.Response(200, json={"data": data})

    async with telnyx_json_client(respond) as http:
        look = (uuid4(), "BL", "local", ["voice"], http)
        assert await telnyx_offers(*look, count=10) == []
        assert await telnyx_offers(*look, e164=e164) == []


def _voice_numbers(*numbers: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": [
                {
                    "phone_number": e164,
                    "features": [{"name": "voice"}],
                    "cost_information": {
                        "currency": "USD",
                        "monthly_cost": "1.00",
                        "upfront_cost": "0",
                    },
                }
                for e164 in numbers
            ]
        },
    )


@pytest.mark.parametrize("search", [{}, {"ends_with": "56", "count": 1}])
async def test_a_skipped_number_falls_to_the_next(monkeypatch, search):
    """The first number is in a range another country shares and has that
    country's rules: the next number is offered instead."""
    _telnyx_settings(monkeypatch)

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            return _voice_numbers("+447797123456", "+447457123456")
        data = []
        if "filter[phone_number]" in request.url.params:
            data = [{"country_code": "JE", "phone_number_type": "mobile"}]
        return httpx.Response(200, json={"data": data})

    async with telnyx_json_client(respond) as http:
        (offer,) = await telnyx_offers(
            uuid4(), "GB", "mobile", ["voice"], http, **search
        )
    assert offer.e164 == "+447457123456"


@pytest.mark.parametrize("covered", [True, False])
async def test_plain_look_goes_on_to_a_number_the_group_covers(monkeypatch, covered):
    """The first number's own rules ask more than the approved group answers.
    The next number is offered when the group covers it; else the first stays."""
    _telnyx_settings(monkeypatch)
    org, group = uuid4(), str(uuid4())
    kind = {"country_code": "GB", "phone_number_type": "mobile", "action": "ordering"}

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            return _voice_numbers("+447797123456", "+447457123456")
        if request.url.path.endswith("requirement_groups"):
            data = [
                {
                    **kind,
                    "id": group,
                    "status": "approved",
                    "customer_reference": f"hail-{org}",
                    "regulatory_requirements": [{"requirement_id": "address"}],
                }
            ]
        else:
            ids = ["address"]
            if "filter[phone_number]" in request.url.params or not covered:
                ids.append("local-id")
            rules = [{"id": i, "name": i, "field_type": "textual"} for i in ids]
            data = [{**kind, "regulatory_requirements": rules}]
        return httpx.Response(200, json={"data": data})

    business = Approval(row_id=uuid4(), subject_type="business", verification_id=group)
    async with telnyx_json_client(respond) as http:
        (offer,) = await telnyx_offers(
            org, "GB", "mobile", ["voice"], http, approvals=[business]
        )
    assert offer.e164 == ("+447457123456" if covered else "+447797123456")
    assert (offer.readiness == "ready") is covered


async def test_country_rules_that_fail_do_not_stop_numbers_with_their_own(monkeypatch):
    _telnyx_settings(monkeypatch)

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            return _voice_numbers("+18005550100")
        if "filter[phone_number]" in request.url.params:
            return httpx.Response(200, json={"data": []})
        return httpx.Response(500, json={})

    async with telnyx_json_client(respond) as http:
        (offer,) = await telnyx_offers(
            uuid4(), "CA", "toll_free", ["voice"], http, count=10
        )
    assert offer.readiness == "ready"


async def test_lists_at_once_share_one_cap_on_numbers_own_rules(monkeypatch):
    _telnyx_settings(monkeypatch)
    running = most = 0

    async def respond(request):
        nonlocal running, most
        if request.url.path.endswith("available_phone_numbers"):
            return _voice_numbers(*(f"+1800555010{i}" for i in range(10)))
        if "filter[phone_number]" in request.url.params:
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.01)
            running -= 1
        return httpx.Response(200, json={"data": []})

    async with telnyx_json_client(respond) as http:
        found = await asyncio.gather(
            *(
                telnyx_offers(uuid4(), "CA", "toll_free", ["voice"], http, count=10)
                for _ in range(5)
            )
        )
    assert [len(offers) for offers in found] == [10] * 5
    assert most == 20


async def test_telnyx_rules_for_another_country_sell_nothing(monkeypatch):
    """Rules that name another country are unknown coverage, never "none"."""
    _telnyx_settings(monkeypatch)

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            return _us_numbers(0, 1)
        other = {"country_code": "ES", "phone_number_type": "local"}
        return httpx.Response(200, json={"data": [other]})

    async with telnyx_json_client(respond) as http:
        assert await telnyx_offers(uuid4(), "US", "local", ["voice"], http) == []


@pytest.mark.parametrize("stock", [True, False])
async def test_telnyx_rules_that_fail_count_only_with_numbers(monkeypatch, stock):
    _telnyx_settings(monkeypatch)

    def respond(request):
        if request.url.path.endswith("available_phone_numbers"):
            return _us_numbers(*([0] if stock else []))
        return httpx.Response(500, json={})

    async with telnyx_json_client(respond) as http:
        look = telnyx_offers(uuid4(), "US", "local", ["voice"], http)
        if stock:
            with pytest.raises(httpx.HTTPStatusError):
                await look
        else:
            assert await look == []


@pytest.mark.parametrize("status", [200, 500])
async def test_telnyx_with_no_numbers_does_not_wait_for_the_rules(monkeypatch, status):
    _telnyx_settings(monkeypatch)
    running = 0

    async def respond(request):
        nonlocal running
        if request.url.path.endswith("available_phone_numbers"):
            await asyncio.sleep(0.01)
            return httpx.Response(status, json={"data": []})
        running += 1
        try:
            await asyncio.Event().wait()
        finally:
            running -= 1

    async with telnyx_json_client(respond) as http:
        look = asyncio.wait_for(
            telnyx_offers(uuid4(), "US", "local", ["voice"], http), 2
        )
        if status == 200:
            assert await look == []
        else:
            with pytest.raises(httpx.HTTPStatusError):
                await look
    assert running == 0


def _twilio_fr_local(monkeypatch, org, address_rule, address_country):
    """One France local number with an address rule, an approved business
    bundle, and the country of the address filed with it."""
    api = MagicMock()
    api.available_phone_numbers.return_value.local.list.return_value = [
        SimpleNamespace(
            phone_number="+33155550100",
            capabilities={"voice": True},
            address_requirements=address_rule,
            locality="Paris",
            region=None,
        )
    ]
    api.pricing.v1.phone_numbers.countries.return_value.fetch.return_value = (
        SimpleNamespace(
            price_unit="USD",
            phone_number_prices=[{"number_type": "local", "current_price": "1.35"}],
        )
    )
    compliance = api.numbers.v2.regulatory_compliance
    compliance.regulations.list.return_value = [
        SimpleNamespace(
            sid="RN_business",
            end_user_type="business",
            requirements={"supporting_document": [{"name": "Proof of address"}]},
        )
    ]
    compliance.bundles.list.return_value = [
        SimpleNamespace(
            sid="BU_business", friendly_name=f"hail-{org}", regulation_sid="RN_business"
        )
    ]
    if address_country is None:
        api.addresses.return_value.fetch.side_effect = TwilioRestException(
            404, "https://x", "not found"
        )
    else:
        api.addresses.return_value.fetch.return_value = SimpleNamespace(
            iso_country=address_country
        )
    monkeypatch.setattr(settings, "twilio_account_sid", "AC_test")
    monkeypatch.setattr(settings, "twilio_auth_token", "test")
    monkeypatch.setattr(twilio_module, "TwilioClient", lambda *a, **kw: api)
    monkeypatch.setattr(twilio_module, "_address_countries", {})
    return api


@pytest.mark.parametrize(
    "address_rule,address_country,ready",
    [
        ("local", "FR", True),
        ("local", "DE", False),
        ("foreign", "DE", True),
        ("foreign", "FR", False),
        ("any", "DE", True),
        # An address the carrier no longer has, and a rule not known here.
        ("local", None, False),
        ("other", "FR", False),
    ],
)
async def test_twilio_approved_address_meets_a_numbers_address_rule(
    monkeypatch, address_rule, address_country, ready
):
    """A number that asks for an address is ready once an approved
    verification's address meets its rule, and the purchase sends it."""
    org = uuid4()
    api = _twilio_fr_local(monkeypatch, org, address_rule, address_country)
    business = Approval(
        row_id=uuid4(),
        subject_type="business",
        verification_id="BU_business",
        address_id="AD_business",
    )
    (offer,) = await twilio_offers(org, "FR", "local", ["voice"], approvals=[business])
    assert offer.readiness == ("ready" if ready else "verification_required")
    assert offer.requirements == ([] if ready else ["Verified address for this number"])
    assert offer.approvals == [business]
    api.addresses.assert_called_with("AD_business")


async def test_twilio_address_rule_is_not_met_without_an_address(monkeypatch):
    org = uuid4()
    api = _twilio_fr_local(monkeypatch, org, "local", "FR")
    no_address = Approval(
        row_id=uuid4(), subject_type="business", verification_id="BU_business"
    )
    (offer,) = await twilio_offers(
        org, "FR", "local", ["voice"], approvals=[no_address]
    )
    assert offer.readiness == "verification_required"
    assert offer.requirements == ["Verified address for this number"]
    api.addresses.assert_not_called()


async def test_twilio_address_gone_is_read_in_the_newer_error_format(monkeypatch):
    """An address the carrier no longer has fits no number, also when the
    carrier says so in its newer error format (RFC 9457)."""
    org = uuid4()
    api = _twilio_fr_local(monkeypatch, org, "local", "FR")
    api.addresses.return_value.fetch.side_effect = TwilioServiceException(
        "https://x", "Not found", 404, 20404
    )
    business = Approval(
        row_id=uuid4(),
        subject_type="business",
        verification_id="BU_business",
        address_id="AD_business",
    )
    (offer,) = await twilio_offers(org, "FR", "local", ["voice"], approvals=[business])
    assert offer.readiness == "verification_required"
    assert offer.requirements == ["Verified address for this number"]


async def test_twilio_number_with_no_address_rule_sends_no_address(monkeypatch):
    """The approval's address goes with the purchase only when the number
    asks for one."""
    org = uuid4()
    api = _twilio_fr_local(monkeypatch, org, "none", "FR")
    business = Approval(
        row_id=uuid4(),
        subject_type="business",
        verification_id="BU_business",
        address_id="AD_business",
    )
    (offer,) = await twilio_offers(org, "FR", "local", ["voice"], approvals=[business])
    assert offer.readiness == "ready"
    assert [a.address_id for a in offer.approvals] == [None]
    api.addresses.assert_not_called()


async def test_twilio_reads_an_address_country_once(monkeypatch):
    org = uuid4()
    api = _twilio_fr_local(monkeypatch, org, "local", "FR")
    business = Approval(
        row_id=uuid4(),
        subject_type="business",
        verification_id="BU_business",
        address_id="AD_business",
    )
    for _ in range(2):
        (offer,) = await twilio_offers(
            org, "FR", "local", ["voice"], approvals=[business]
        )
        assert offer.readiness == "ready"
    api.addresses.assert_called_once_with("AD_business")
